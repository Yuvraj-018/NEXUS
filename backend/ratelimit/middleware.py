from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from auth.dependencies import get_current_user
from auth.session import SessionData
from ratelimit.token_bucket import TokenBucket


def get_token_bucket(request: Request) -> TokenBucket:
    return request.app.state.token_bucket


async def rate_limit_query(
    current_user: SessionData = Depends(get_current_user),
    bucket: TokenBucket = Depends(get_token_bucket),
) -> None:
    """Consumes one token per question. Depends on get_current_user, so unauthenticated callers get 401
    before the limiter runs and can never drain anyone's bucket."""
    allowed, retry_after = await bucket.consume(current_user.user_id)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Rate limit exceeded",
                "message": f"Too many queries. Try again in {retry_after} seconds.",
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )
