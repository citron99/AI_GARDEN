import hashlib
import hmac
import time
from collections import defaultdict, deque
from functools import lru_cache
from threading import Lock

from fastapi import HTTPException
from redis import Redis

from app.config import settings

_attempts: dict[str, deque[float]] = defaultdict(deque)
_lock = Lock()


@lru_cache(maxsize=4)
def _redis_client(url: str) -> Redis:
    """Клиент Redis на каждый брокер: соединение и пул переиспользуются."""
    return Redis.from_url(
        url,
        socket_connect_timeout=1,
        socket_timeout=1,
        health_check_interval=30,
    )


def reset_redis_clients() -> None:
    """Test/development helper; drops cached clients after config changes."""
    _redis_client.cache_clear()


def _key(scope: str, identifier: str) -> str:
    digest = hmac.new(settings.ai_safety_secret.encode(), identifier.casefold().encode(), hashlib.sha256).hexdigest()
    return f"rate:{scope}:{digest}"


def enforce_rate_limit(
    scope: str,
    identifier: str,
    *,
    limit: int,
    window: int,
    unavailable_detail: str = "Защита от злоупотреблений временно недоступна",
) -> None:
    key = _key(scope, identifier)
    if settings.diagnosis_execution_mode == "celery":
        try:
            client = _redis_client(settings.celery_broker_url)
            # TTL должен ставиться той же командой, что создаёт счётчик: если между
            # INCR и отдельным EXPIRE обрывается соединение, ключ остаётся без срока
            # жизни — и блокировка по нему тоже никогда не сбрасывается.
            client.set(key, 0, nx=True, ex=window)
            count = int(client.incr(key))
            if count > limit:
                raise HTTPException(429, "Слишком много попыток. Повторите позже")
            return
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, unavailable_detail) from exc
    now = time.monotonic()
    with _lock:
        values = _attempts[key]
        while values and values[0] <= now - window:
            values.popleft()
        if len(values) >= limit:
            raise HTTPException(429, "Слишком много попыток. Повторите позже")
        values.append(now)


def enforce_auth_rate_limit(scope: str, identifier: str) -> None:
    enforce_rate_limit(
        scope,
        identifier,
        limit=settings.auth_rate_limit_attempts,
        window=settings.auth_rate_limit_window_seconds,
        unavailable_detail="Защита авторизации временно недоступна",
    )


def reset_local_rate_limits() -> None:
    """Test/development helper; production limits live in Redis."""
    with _lock:
        _attempts.clear()
