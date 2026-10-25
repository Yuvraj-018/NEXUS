from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from core.config import get_settings
from core.exceptions import LLMError, LLMRateLimitError
from core.logging import get_logger

logger = get_logger("core.llm")

Message = dict[str, str]

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_BACKOFF_SECONDS = 10.0
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
# gpt-oss emits zero-width spaces, non-breaking hyphens and 【lenticular】 brackets, which break
# `[path:10-20]` citation parsing and copy-paste of identifiers.
_ZERO_WIDTH = re.compile("[​‌‍⁠﻿]")
_UNICODE_HYPHENS = str.maketrans({"‐": "-", "‑": "-", "【": "[", "】": "]"})


def normalize_text(text: str) -> str:
    return _ZERO_WIDTH.sub("", text).translate(_UNICODE_HYPHENS)


def _describe(exc: Exception) -> str:
    # httpx timeouts stringify to "", which made fallback failures unreadable in logs.
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


async def _groq(client: httpx.AsyncClient, model: str, messages: list[Message], json_mode: bool,
                temperature: float, max_tokens: int, attempts: int) -> str:
    s = get_settings()
    body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if s.groq_reasoning_effort:
        body["reasoning_effort"] = s.groq_reasoning_effort
    headers = {"Authorization": f"Bearer {s.groq_api_key}"}
    last = "no attempt made"
    for attempt in range(attempts):
        try:
            response = await client.post(s.groq_api_url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            last = _describe(exc)
        else:
            if response.status_code == 200:
                try:
                    return response.json()["choices"][0]["message"]["content"] or ""
                except (KeyError, IndexError, ValueError) as exc:
                    raise LLMError(f"malformed Groq response from {model}: {_describe(exc)}") from exc
            if response.status_code not in _RETRYABLE_STATUS:
                raise LLMError(f"Groq {model} returned {response.status_code}: {response.text[:300]}")
            last = f"HTTP {response.status_code}: {response.text[:200]}"
            retry_after = response.headers.get("retry-after", "")
            if retry_after.replace(".", "", 1).isdigit() and attempt < attempts - 1:
                delay = min(float(retry_after), _MAX_BACKOFF_SECONDS)
                logger.warning("groq retrying after backoff",
                               extra={"model": model, "attempt": attempt + 1, "delay_s": delay, "status": response.status_code})
                await asyncio.sleep(delay)
                continue
        if attempt < attempts - 1:
            delay = min(2 ** attempt, _MAX_BACKOFF_SECONDS)
            logger.warning("groq retrying after backoff", extra={"model": model, "attempt": attempt + 1, "delay_s": delay, "error": last})
            await asyncio.sleep(delay)
    raise LLMRateLimitError(f"Groq {model} unavailable after {attempts} attempts: {last}")


async def _ollama(messages: list[Message], json_mode: bool, temperature: float, max_tokens: int) -> str:
    s = get_settings()
    body: dict[str, Any] = {
        "model": s.ollama_llm_model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": 16384},
    }
    if json_mode:
        body["format"] = "json"
    try:
        async with httpx.AsyncClient(timeout=s.ollama_llm_timeout_seconds) as client:
            response = await client.post(f"{s.ollama_url}/api/chat", json=body)
            response.raise_for_status()
            return response.json()["message"]["content"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise LLMError(f"Ollama fallback {s.ollama_llm_model} failed: {_describe(exc)}") from exc


async def chat(messages: list[Message], *, json_mode: bool = False, temperature: float = 0.1,
               max_tokens: int = 2048, fast: bool = False) -> str:
    """Preferred Groq model with backoff -> the other Groq model -> local Ollama model.

    `fast` routes cheap structured steps (routing, reflection) to the small model so they draw on a
    separate per-model rate-limit bucket from final synthesis.
    """
    s = get_settings()
    if s.groq_api_key:
        preferred, other = (s.groq_fallback_model, s.groq_model) if fast else (s.groq_model, s.groq_fallback_model)
        async with httpx.AsyncClient(timeout=s.llm_timeout_seconds) as client:
            for model, attempts in ((preferred, s.llm_max_retries), (other, 1)):
                try:
                    return normalize_text(
                        await _groq(client, model, messages, json_mode, temperature, max_tokens, attempts)
                    )
                except LLMError as exc:
                    logger.warning("groq model failed, falling back", extra={"model": model, "error": str(exc)})
    return normalize_text(await _ollama(messages, json_mode, temperature, max_tokens))


async def _groq_stream(client: httpx.AsyncClient, model: str, messages: list[Message], temperature: float,
                       max_tokens: int) -> AsyncIterator[str]:
    s = get_settings()
    body: dict[str, Any] = {
        "model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": True,
    }
    if s.groq_reasoning_effort:
        body["reasoning_effort"] = s.groq_reasoning_effort
    async with client.stream("POST", s.groq_api_url, json=body,
                             headers={"Authorization": f"Bearer {s.groq_api_key}"}) as response:
        if response.status_code != 200:
            detail = (await response.aread()).decode("utf-8", errors="replace")[:300]
            error = LLMRateLimitError if response.status_code in _RETRYABLE_STATUS else LLMError
            raise error(f"Groq {model} returned {response.status_code}: {detail}")
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            data = line[len("data: "):]
            if data == "[DONE]":
                return
            try:
                delta = json.loads(data)["choices"][0]["delta"].get("content")
            except (json.JSONDecodeError, KeyError, IndexError) as exc:
                raise LLMError(f"malformed Groq stream chunk from {model}: {_describe(exc)}") from exc
            if delta:
                yield delta


async def chat_stream(messages: list[Message], *, temperature: float = 0.1, max_tokens: int = 2048,
                      fast: bool = False) -> AsyncIterator[str]:
    """Like chat(), but yields text as it is generated.

    Fallback (retry, other model, Ollama) only happens before the first token: once text has reached the
    caller, a broken stream is raised instead of silently restarting with different wording.
    """
    s = get_settings()
    if s.groq_api_key:
        preferred, other = (s.groq_fallback_model, s.groq_model) if fast else (s.groq_model, s.groq_fallback_model)
        async with httpx.AsyncClient(timeout=s.llm_timeout_seconds) as client:
            for model, attempts in ((preferred, s.llm_max_retries), (other, 1)):
                for attempt in range(attempts):
                    started = False
                    try:
                        async for delta in _groq_stream(client, model, messages, temperature, max_tokens):
                            started = True
                            yield normalize_text(delta)
                        return
                    except (LLMError, httpx.HTTPError) as exc:
                        if started:
                            raise LLMError(f"Groq {model} stream broke mid-answer: {_describe(exc)}") from exc
                        logger.warning("groq stream failed before first token",
                                       extra={"model": model, "attempt": attempt + 1, "error": _describe(exc)})
                        if attempt < attempts - 1:
                            await asyncio.sleep(min(2 ** attempt, _MAX_BACKOFF_SECONDS))
    yield normalize_text(await _ollama(messages, False, temperature, max_tokens))


async def chat_json(messages: list[Message], *, temperature: float = 0.0, max_tokens: int = 1024,
                    fast: bool = False) -> dict[str, Any]:
    raw = await chat(messages, json_mode=True, temperature=temperature, max_tokens=max_tokens, fast=fast)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        match = _JSON_OBJECT.search(raw)
        if match is None:
            raise LLMError(f"LLM did not return JSON: {raw[:200]}") from None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM returned malformed JSON: {raw[:200]}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("LLM JSON response was not an object")
    return parsed
