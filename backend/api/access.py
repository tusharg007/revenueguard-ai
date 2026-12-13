import hmac
import time

from fastapi import Header, HTTPException, Request

from backend.config import get_settings


def operator(x_operator_token: str = Header("")) -> bool:
    secret = get_settings().OPERATOR_TOKEN
    return bool(secret and hmac.compare_digest(secret.encode(), x_operator_token.encode()))


def require_operator(x_operator_token: str = Header("")) -> None:
    if not operator(x_operator_token):
        raise HTTPException(401, "Operator access required")


async def limit(request: Request):
    redis = request.app.state.redis
    bucket = int(time.time() // 60)
    key = f"limit:{request.scope['route'].path}:{request.client.host}:{bucket}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 120)
    except Exception:
        raise HTTPException(503, "Rate limiter unavailable") from None
    if count > 5:
        raise HTTPException(429, "Try again next minute")
