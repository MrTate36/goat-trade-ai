"""Fixed-window rate limiter. Uses Redis when REDIS_URL is set, else in-process memory."""
from __future__ import annotations

import threading
import time

from fastapi import HTTPException, Request

from ..config import settings

_mem: dict[str, tuple[int, float]] = {}
_lock = threading.Lock()
_redis = None
if settings.redis_url:
    try:  # optional dependency
        import redis  # type: ignore

        _redis = redis.Redis.from_url(settings.redis_url)
    except Exception:  # pragma: no cover
        _redis = None


def hit(key: str, limit: int, window_s: int) -> bool:
    """Return True if allowed."""
    if _redis is not None:
        try:
            k = f"rl:{key}:{int(time.time() // window_s)}"
            n = _redis.incr(k)
            if n == 1:
                _redis.expire(k, window_s)
            return n <= limit
        except Exception:
            pass  # fall back to memory if redis is down
    now = time.time()
    with _lock:
        count, start = _mem.get(key, (0, now))
        if now - start >= window_s:
            count, start = 0, now
        count += 1
        _mem[key] = (count, start)
        return count <= limit


def reset() -> None:
    with _lock:
        _mem.clear()


def limiter(name: str, limit: int, window_s: int = 60):
    def dep(request: Request) -> None:
        ip = request.client.host if request.client else "unknown"
        if not hit(f"{name}:{ip}", limit, window_s):
            raise HTTPException(status_code=429, detail="Too many requests - slow down")

    return dep
