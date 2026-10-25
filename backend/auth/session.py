"""Server-side sessions in Redis.

Security properties:
- Sessions are server-side. The cookie holds only a random ID, so deleting the Redis key (logout, or an
  admin revoking it) makes a stolen cookie useless immediately. A signed JWT could not be revoked
  before its expiry.
- Sliding TTL: every successful read pushes the expiry forward, so active users stay signed in and idle
  sessions expire on their own.
- The GitHub token is encrypted at rest with a key derived from JWT_SECRET_KEY, so a Redis dump or a
  `MONITOR` session does not hand out working GitHub credentials.
- Session IDs come from `secrets.token_urlsafe(32)` (256 bits of CSPRNG output) and a new one is issued
  on every login, which rules out session fixation.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
from dataclasses import asdict, dataclass
from functools import lru_cache

import redis.asyncio as aioredis
from cryptography.fernet import Fernet, InvalidToken
from redis.exceptions import RedisError

from core.config import get_settings
from core.exceptions import ConfigurationError, DatabaseError
from core.logging import get_logger

logger = get_logger("auth.session")

SESSION_PREFIX = "session:"
_MAX_SESSION_ID_LENGTH = 128

# One client per event loop: a redis.asyncio connection pool is bound to the loop that created it.
_clients: dict[int, aioredis.Redis] = {}


def get_redis() -> aioredis.Redis:
    loop_id = id(asyncio.get_running_loop())
    client = _clients.get(loop_id)
    if client is None:
        client = aioredis.from_url(get_settings().redis_url, decode_responses=True)
        _clients[loop_id] = client
    return client


@lru_cache
def _cipher() -> Fernet:
    secret = get_settings().jwt_secret_key
    if len(secret) < 32:
        raise ConfigurationError("JWT_SECRET_KEY must be set to at least 32 characters")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


@dataclass
class SessionData:
    user_id: int
    username: str
    avatar_url: str
    github_access_token: str  # needed for per-repo permission checks; never sent to the browser
    created_at: str  # ISO-8601


def _key(session_id: str) -> str:
    return f"{SESSION_PREFIX}{session_id}"


async def create_session(data: SessionData) -> str:
    session_id = secrets.token_urlsafe(32)
    stored = asdict(data)
    stored["github_access_token"] = _cipher().encrypt(data.github_access_token.encode()).decode()
    try:
        await get_redis().set(_key(session_id), json.dumps(stored), ex=get_settings().session_ttl_seconds)
    except RedisError as exc:
        raise DatabaseError(f"session store unavailable: {exc}") from exc
    logger.info("session created", extra={"user_id": data.user_id, "username": data.username})
    return session_id


async def get_session(session_id: str) -> SessionData | None:
    if not session_id or len(session_id) > _MAX_SESSION_ID_LENGTH:
        return None
    try:
        # GETEX reads and refreshes the TTL in one atomic step (sliding expiry).
        raw = await get_redis().getex(_key(session_id), ex=get_settings().session_ttl_seconds)
    except RedisError as exc:
        # Fail closed: without the store we cannot prove the session is valid.
        raise DatabaseError(f"session store unavailable: {exc}") from exc
    if raw is None:
        return None
    try:
        stored = json.loads(raw)
        stored["github_access_token"] = _cipher().decrypt(stored["github_access_token"].encode()).decode()
        return SessionData(**stored)
    except (ValueError, KeyError, TypeError, InvalidToken):
        # Unreadable (e.g. JWT_SECRET_KEY rotated): treat as signed out rather than erroring every request.
        logger.warning("discarding unreadable session")
        await delete_session(session_id)
        return None


async def delete_session(session_id: str) -> None:
    if not session_id or len(session_id) > _MAX_SESSION_ID_LENGTH:
        return
    try:
        await get_redis().delete(_key(session_id))
    except RedisError as exc:
        raise DatabaseError(f"session store unavailable: {exc}") from exc
