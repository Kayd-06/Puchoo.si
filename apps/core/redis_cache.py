"""Optional shared Redis cache. Values are stored as JSON under per-cache namespaces."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)

REDIS_URL_ENV = "PUCHOO_REDIS_URL"
FALLBACK_REDIS_URL_ENV = "REDIS_URL"
SCHEMA_NAMESPACE = "puchoo:cache:schema:"
QUERY_NAMESPACE = "puchoo:cache:query:"
GENERATION_NAMESPACE = "puchoo:cache:gen:"
TENANT_NAMESPACE = "puchoo:cache:tenant:"

_DELETE_BATCH = 500


def redis_url() -> str:
    """PUCHOO_REDIS_URL wins; REDIS_URL is used when it is unset or empty."""

    return os.getenv(REDIS_URL_ENV, "").strip() or os.getenv(FALLBACK_REDIS_URL_ENV, "").strip()


def connect_redis(url: str, *, socket_timeout: float = 1.0) -> Any:
    """Create and check a Redis client with short timeouts."""

    import redis

    client = redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=1.0,
        retry_on_timeout=False,
    )
    try:
        # URL query parameters override keyword arguments in redis-py. Enforce
        # the timeout and decoded responses anyway.
        pool = getattr(client, "connection_pool", None)
        if pool is not None:
            options: dict[str, Any] = {
                "decode_responses": True,
                "socket_timeout": socket_timeout,
                "socket_connect_timeout": 1.0,
                "retry_on_timeout": False,
            }
            try:
                from redis.backoff import NoBackoff
                from redis.retry import Retry

                options["retry"] = Retry(NoBackoff(), 0)
                options["retry_on_error"] = []
            except ImportError:
                pass
            pool.connection_kwargs.update(options)
        client.ping()
    except Exception:
        try:
            client.close()
        except Exception:
            pass
        raise
    return client


def escape_glob(value: str) -> str:
    return re.sub(r"([\\*?\[\]])", r"\\\1", value)


def decode(value: Any) -> Any:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else value


def delete_matching(client: Any, namespace: str, prefix: str = "") -> int:
    """Delete keys with SCAN and batched DEL. Never use KEYS."""

    start = namespace + prefix
    pattern = escape_glob(start) + "*"
    removed = 0
    pending: set[str] = set()

    def flush() -> None:
        nonlocal removed
        if pending:
            removed += int(client.delete(*pending) or 0)
            pending.clear()

    for raw in client.scan_iter(match=pattern, count=500):
        key = decode(raw)
        if isinstance(key, str) and key.startswith(start):
            pending.add(key)
            if len(pending) >= _DELETE_BATCH:
                flush()
    flush()
    return removed


class RedisCacheBackend:
    """Redis implementation of CacheBackend. Errors are raised to the caller;
    RedisFallbackBackend wraps this class for use by the application."""

    def __init__(self, client: Any = None, *, namespace: str = "puchoo:cache:schema:", url: str | None = None) -> None:
        if client is None:
            selected = url or redis_url()
            if not selected:
                raise ValueError("A Redis client or Redis URL is required.")
            client = connect_redis(selected)
        self.client = client
        self.namespace = namespace

    def _key(self, key: str) -> str:
        return self.namespace + key

    def get(self, key: str) -> Any | None:
        full = self._key(key)
        raw = self.client.get(full)
        if raw is None:
            return None
        try:
            return json.loads(decode(raw))
        except (ValueError, TypeError, RecursionError):
            logger.warning("redis_cache_corrupt_value type=invalid_json")
            self.client.delete(full)
            return None

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        seconds = max(1, math.ceil(ttl_seconds))
        encoded = json.dumps(value, ensure_ascii=False)
        self.client.setex(self._key(key), seconds, encoded)

    def delete(self, key: str) -> None:
        self.client.delete(self._key(key))

    def delete_prefix(self, prefix: str) -> int:
        return delete_matching(self.client, self.namespace, prefix)

    def clear(self) -> None:
        delete_matching(self.client, self.namespace)


class RedisState:
    """One connection shared by a cache's two namespaces and its counters.

    After a runtime failure the whole cache switches to process memory until
    the process restarts, so requests do not keep waiting on a dead server.
    """

    def __init__(self, client: Any) -> None:
        self.client = client
        self.failed = False
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []

    @property
    def active(self) -> bool:
        return not self.failed

    def listen(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.append(callback)
            if self.failed:
                callback()

    def fail(self, exc: Exception, operation: str) -> None:
        with self._lock:
            if self.failed:
                return
            self.failed = True
            logger.warning(
                "redis_cache_failed operation=%s type=%s; using in-memory cache",
                operation,
                type(exc).__name__,
            )
            for callback in self._listeners:
                callback()


class RedisFallbackBackend:
    """Use Redis, and switch to bounded process memory if Redis raises."""

    def __init__(self, redis_backend: RedisCacheBackend, fallback: Any, state: RedisState | None = None) -> None:
        self.redis_backend = redis_backend
        self.fallback = fallback
        self.state = state or RedisState(redis_backend.client)
        self.state.listen(self._start_fallback)
        self._lock = threading.RLock()

    def _start_fallback(self) -> None:
        self.fallback.clear()

    def _run(self, operation: str, *args: Any) -> Any:
        with self._lock:
            if self.state.active:
                try:
                    return getattr(self.redis_backend, operation)(*args)
                except Exception as exc:
                    self.state.fail(exc, operation)
            try:
                return getattr(self.fallback, operation)(*args)
            except Exception as exc:
                logger.warning("redis_cache_fallback_failed operation=%s type=%s", operation, type(exc).__name__)
                return 0 if operation == "delete_prefix" else None

    def get(self, key: str) -> Any | None:
        return self._run("get", key)

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        with self._lock:
            if self.state.active and ttl_seconds > 0:
                try:
                    json.dumps(value, ensure_ascii=False)
                except (TypeError, ValueError, RecursionError) as exc:
                    # A value JSON cannot represent is simply not cached. Keep
                    # the shared cache running for every other value.
                    logger.warning("redis_cache_skip_value type=%s", type(exc).__name__)
                    self._run("delete", key)
                    return
            self._run("set", key, value, ttl_seconds)

    def delete(self, key: str) -> None:
        self._run("delete", key)

    def delete_prefix(self, prefix: str) -> int:
        return int(self._run("delete_prefix", prefix) or 0)

    def clear(self) -> None:
        self._run("clear")

    def __len__(self) -> int:
        # Only used by diagnostics and tests.
        with self._lock:
            if self.state.active:
                try:
                    ns = self.redis_backend.namespace
                    return len({
                        decode(key)
                        for key in self.redis_backend.client.scan_iter(match=escape_glob(ns) + "*", count=500)
                        if str(decode(key)).startswith(ns)
                    })
                except Exception as exc:
                    self.state.fail(exc, "len")
            return len(self.fallback)
