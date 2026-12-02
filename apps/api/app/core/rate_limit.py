from collections import defaultdict, deque
from threading import Lock
import time

from fastapi import HTTPException, Request, status

from app.core.config import settings

_BUCKETS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_LOCK = Lock()


def reset_rate_limits() -> None:
    """Clear tracked request windows (used between isolated tests)."""
    with _LOCK:
        _BUCKETS.clear()


def rate_limit(scope: str, max_requests: int = 30, window_seconds: int = 60):
    """Enforce a per-IP sliding-window request cap for sensitive endpoints."""

    def dependency(request: Request) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        client_host = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (scope, client_host)
        with _LOCK:
            bucket = _BUCKETS[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests. Please wait and try again.",
                )
            bucket.append(now)

    return dependency
