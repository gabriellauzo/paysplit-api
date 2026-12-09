"""Tiny in-memory sliding-window rate limiter (per client IP, per action).
Fine for one server instance. With several instances, move the counters to Redis."""
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

_hits: dict = defaultdict(deque)
_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limit(name: str, max_calls: int, window_seconds: int):
    """Use as a dependency: _rl=Depends(rate_limit("login", 10, 60))"""
    def dependency(request: Request):
        key = (name, _client_ip(request))
        now = time.monotonic()
        with _lock:
            q = _hits[key]
            while q and now - q[0] > window_seconds:
                q.popleft()
            too_many = len(q) >= max_calls
            if not too_many:
                q.append(now)
        if too_many:
            raise HTTPException(status_code=429, detail="Too many requests. Please try again later.",
                                headers={"Retry-After": str(window_seconds)})
    return dependency


def reset() -> None:
    with _lock:
        _hits.clear()