"""Per-user token bucket in Redis, made atomic by a Lua script.

Why a token bucket: it permits a short burst (up to `max_tokens` questions back to back) while capping the
sustained rate at `refill_rate`. A fixed-window counter either blocks legitimate bursts or allows double the
limit across a window boundary; a leaky bucket queues work, which is wrong for an API that should answer
"not now" immediately.

Why Lua: read-refill-decrement-write must be one step. Two concurrent requests that both read "1 token left"
before either writes would both pass. Redis runs a script to completion without interleaving other
commands, so the check and the update cannot race, even across several API processes.
"""
from __future__ import annotations

import time
from collections.abc import Callable

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from core.exceptions import DatabaseError

# KEYS[1] bucket key. ARGV: max_tokens, refill_rate (tokens/second), now (seconds, float).
# Returns {allowed (1|0), retry_after_seconds}.
TOKEN_BUCKET_SCRIPT = """
local key = KEYS[1]
local max_tokens = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])

local data = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if tokens == nil or last_refill == nil then
    tokens = max_tokens
    last_refill = now
end

local elapsed = math.max(0, now - last_refill)
local refilled = math.min(max_tokens, tokens + elapsed * refill_rate)

if refilled >= 1 then
    redis.call('HSET', key, 'tokens', refilled - 1, 'last_refill', now)
    redis.call('EXPIRE', key, 3600)
    return {1, 0}
else
    local wait_seconds = math.ceil((1 - refilled) / refill_rate)
    redis.call('HSET', key, 'tokens', refilled, 'last_refill', now)
    redis.call('EXPIRE', key, 3600)
    return {0, wait_seconds}
end
"""

KEY_PREFIX = "ratelimit:"


class TokenBucket:
    def __init__(
        self,
        redis_client: aioredis.Redis,
        max_tokens: int,
        refill_rate: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.redis = redis_client
        self.max_tokens = max_tokens
        self.refill_rate = refill_rate  # tokens per second
        # Injectable so tests can advance time deterministically. All API processes must share a clock
        # within a second or so; Redis's own TIME would remove even that assumption.
        self._clock = clock
        # EVALSHA with an automatic EVAL fallback when Redis has not cached the script yet.
        self._script = self.redis.register_script(TOKEN_BUCKET_SCRIPT)

    async def consume(self, user_id: int) -> tuple[bool, int]:
        """(allowed, retry_after_seconds); retry_after is 0 when allowed."""
        try:
            result = await self._script(
                keys=[f"{KEY_PREFIX}{user_id}"],
                args=[self.max_tokens, self.refill_rate, self._clock()],
            )
        except RedisError as exc:
            raise DatabaseError(f"rate limiter unavailable: {exc}") from exc
        return bool(result[0]), int(result[1])
