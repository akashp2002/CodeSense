"""Small in-process sliding-window rate limiter.

State lives in this process, which matches how CodeSense runs (one uvicorn
worker). Move it to Redis before running several API workers.
"""
import threading
import time
from collections import deque

from fastapi import Depends, HTTPException, Request, status

from codesense.auth import get_current_user
from codesense.database import User

_MAX_TRACKED_KEYS = 10_000
_hits: dict[tuple[str, str], deque[float]] = {}
_lock = threading.Lock()


def allow(scope: str, key: str, limit: int, window_seconds: int) -> bool:
    now = time.monotonic()
    with _lock:
        if len(_hits) >= _MAX_TRACKED_KEYS:
            # Every window in use is at most an hour long.
            for stale in [k for k, seen in _hits.items() if not seen or now - seen[-1] > 3_600]:
                del _hits[stale]
        seen = _hits.setdefault((scope, key), deque())
        while seen and now - seen[0] > window_seconds:
            seen.popleft()
        if len(seen) >= limit:
            return False
        seen.append(now)
        return True


def reset() -> None:
    with _lock:
        _hits.clear()


def _reject(window_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many requests. Please wait and try again.",
        headers={"Retry-After": str(window_seconds)},
    )


def limit_by_ip(scope: str, limit: int, window_seconds: int):
    def dependency(request: Request) -> None:
        host = request.client.host if request.client else "unknown"
        if not allow(scope, host, limit, window_seconds):
            raise _reject(window_seconds)

    return Depends(dependency)


def limit_by_user(scope: str, limit: int, window_seconds: int):
    def dependency(user: User = Depends(get_current_user)) -> None:
        if not allow(scope, str(user.id), limit, window_seconds):
            raise _reject(window_seconds)

    return Depends(dependency)
