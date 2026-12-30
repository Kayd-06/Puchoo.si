"""Bounded, thread-safe caches for workspace schemas and repeated query answers.

The caches sit behind a small backend interface (:class:`CacheBackend`) so the
in-memory default (:class:`InMemoryTTLCache`) can later be swapped for a shared
store such as Redis without changing any caller.

Safety rules baked into the keys and invalidation:

* Every key starts with the tenant id and the workspace id, so one tenant or
  workspace can never read another one's cached schema or answer.
* Every workspace data change bumps that workspace's *generation*. Cached
  answers carry the generation they were computed under, and schema entries are
  dropped, so stale data is never served after an upload, replace, delete,
  Tally import, merge or workspace delete.
* Everything is bounded (max entries) and expires (TTL).
* ``PUCHOO_CACHE_ENABLED=off`` turns both caches off and restores the old
  behaviour exactly.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable

CACHE_ENABLED_ENV = "PUCHOO_CACHE_ENABLED"
SCHEMA_TTL_ENV = "PUCHOO_SCHEMA_CACHE_TTL_SECONDS"
SCHEMA_MAX_ENV = "PUCHOO_SCHEMA_CACHE_MAX_ENTRIES"
QUERY_TTL_ENV = "PUCHOO_QUERY_CACHE_TTL_SECONDS"
QUERY_MAX_ENV = "PUCHOO_QUERY_CACHE_MAX_ENTRIES"

DEFAULT_SCHEMA_TTL_SECONDS = 600.0
DEFAULT_SCHEMA_MAX_ENTRIES = 256
DEFAULT_QUERY_TTL_SECONDS = 300.0
DEFAULT_QUERY_MAX_ENTRIES = 512

_OFF_VALUES = {"0", "off", "false", "no", "disabled"}

logger = logging.getLogger(__name__)


def cache_enabled() -> bool:
    """Caches are on unless ``PUCHOO_CACHE_ENABLED`` is off/0/false/no/disabled."""

    return os.getenv(CACHE_ENABLED_ENV, "").strip().lower() not in _OFF_VALUES


def _env_number(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return max(minimum, min(value, maximum))


@runtime_checkable
class CacheBackend(Protocol):
    """Minimal store a cache backend must provide (in-memory now, Redis later)."""

    def get(self, key: str) -> Any | None:
        """Return the stored value, or None when missing or expired."""

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        """Store ``value`` under ``key`` for ``ttl_seconds``."""

    def delete(self, key: str) -> None:
        """Remove one key (no error when it is absent)."""

    def delete_prefix(self, prefix: str) -> int:
        """Remove every key starting with ``prefix``; return how many were removed."""

    def clear(self) -> None:
        """Remove everything."""


@dataclass
class _Entry:
    value: Any
    expires_at: float


class InMemoryTTLCache:
    """Process-local cache with per-entry TTL and least-recently-used eviction."""

    def __init__(
        self,
        *,
        max_entries: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    def _purge_expired(self, now: float) -> None:
        for key in [key for key, entry in self._entries.items() if entry.expires_at <= now]:
            del self._entries[key]

    def get(self, key: str) -> Any | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            if entry.expires_at <= self._clock():
                del self._entries[key]
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return deepcopy(entry.value)

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            self._entries[key] = _Entry(deepcopy(value), now + float(ttl_seconds))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [key for key in self._entries if key.startswith(prefix)]
            for key in keys:
                del self._entries[key]
            return len(keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired(self._clock())
            return len(self._entries)


def _part(value: object) -> str:
    """Encode one key part so separators inside ids can never merge two keys."""

    return json.dumps("" if value is None else str(value), ensure_ascii=True)


def workspace_prefix(kind: str, tenant_id: object, workspace_id: object) -> str:
    return f"{kind}|{_part(tenant_id)}|{_part(workspace_id)}|"


def normalize_question(question: str) -> str:
    """Make trivially different spellings of the same question share one key.

    Unicode is normalised, surrounding and repeated whitespace collapsed and
    case ignored. Wording itself is kept, so different questions never merge.
    """

    text = unicodedata.normalize("NFKC", str(question or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


class QuerySchemaCache:
    """Schema snapshots and repeated read-only answers, scoped per workspace."""

    def __init__(
        self,
        *,
        schema_backend: CacheBackend | None = None,
        query_backend: CacheBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._schema_backend = schema_backend
        self._query_backend = query_backend
        self._lock = threading.RLock()
        # (tenant, workspace) -> generation. Never evicted, so a version number
        # is never reused for different data.
        self._generations: dict[tuple[str, str], int] = {}
        # workspace id -> tenant id, learned when a schema is stored, so the
        # legacy session cache (keyed by workspace id only) can be scoped too.
        self._workspace_tenants: dict[str, str] = {}
        self._redis_state: Any = None
        self._redis_unavailable = False
        self._redis_fallback_started = False
        self._redis_seen: dict[tuple[str, str], int] = {}
        self._explicit_backends = schema_backend is not None and query_backend is not None

    # -- backends -----------------------------------------------------------
    def _shared_redis(self) -> Any:
        """Connect lazily to the optional shared Redis; None means local only."""

        if self._redis_state is not None:
            return self._redis_state
        if self._redis_unavailable or self._explicit_backends:
            return None
        url = os.getenv("PUCHOO_REDIS_URL", "").strip() or os.getenv("REDIS_URL", "").strip()
        if not url:
            return None
        with self._lock:
            if self._redis_state is not None:
                return self._redis_state
            if self._redis_unavailable:
                return None
            try:
                from apps.core.redis_cache import RedisState, connect_redis

                self._redis_state = RedisState(connect_redis(url))
            except Exception as exc:
                # Never log the URL or exception message: both can contain credentials.
                logger.warning("redis_cache_unavailable type=%s; using in-memory cache", type(exc).__name__)
                self._redis_unavailable = True
            return self._redis_state

    def _prepare_fallback(self, state: Any) -> None:
        if state is not None and state.failed and not self._redis_fallback_started:
            self._redis_fallback_started = True
            # Invalidate computations that read a shared generation before the
            # switch. The fallback caches start empty.
            for key in set(self._generations) | set(self._redis_seen):
                self._generations[key] = max(self._generations.get(key, 0), self._redis_seen.get(key, 0)) + 1

    @property
    def schema_backend(self) -> CacheBackend:
        if self._schema_backend is None:
            state = self._shared_redis()
            if state is not None:
                with self._lock:
                    if self._schema_backend is None:
                        from apps.core.redis_cache import SCHEMA_NAMESPACE, RedisCacheBackend, RedisFallbackBackend

                        fallback = InMemoryTTLCache(
                            max_entries=int(_env_number(SCHEMA_MAX_ENV, DEFAULT_SCHEMA_MAX_ENTRIES, minimum=1, maximum=100_000)),
                            clock=self._clock,
                        )
                        self._schema_backend = RedisFallbackBackend(
                            RedisCacheBackend(state.client, namespace=SCHEMA_NAMESPACE), fallback, state
                        )
                    return self._schema_backend
            self._redis_unavailable = True
            self._schema_backend = InMemoryTTLCache(
                max_entries=int(_env_number(SCHEMA_MAX_ENV, DEFAULT_SCHEMA_MAX_ENTRIES, minimum=1, maximum=100_000)),
                clock=self._clock,
            )
        return self._schema_backend

    @property
    def query_backend(self) -> CacheBackend:
        if self._query_backend is None:
            state = self._shared_redis()
            if state is not None:
                with self._lock:
                    if self._query_backend is None:
                        from apps.core.redis_cache import QUERY_NAMESPACE, RedisCacheBackend, RedisFallbackBackend

                        fallback = InMemoryTTLCache(
                            max_entries=int(_env_number(QUERY_MAX_ENV, DEFAULT_QUERY_MAX_ENTRIES, minimum=1, maximum=1_000_000)),
                            clock=self._clock,
                        )
                        self._query_backend = RedisFallbackBackend(
                            RedisCacheBackend(state.client, namespace=QUERY_NAMESPACE), fallback, state
                        )
                    return self._query_backend
            self._redis_unavailable = True
            self._query_backend = InMemoryTTLCache(
                max_entries=int(_env_number(QUERY_MAX_ENV, DEFAULT_QUERY_MAX_ENTRIES, minimum=1, maximum=1_000_000)),
                clock=self._clock,
            )
        return self._query_backend

    @staticmethod
    def schema_ttl() -> float:
        return _env_number(SCHEMA_TTL_ENV, DEFAULT_SCHEMA_TTL_SECONDS, minimum=1, maximum=86_400)

    @staticmethod
    def query_ttl() -> float:
        return _env_number(QUERY_TTL_ENV, DEFAULT_QUERY_TTL_SECONDS, minimum=1, maximum=86_400)

    # -- generations --------------------------------------------------------
    def generation(self, tenant_id: object, workspace_id: object) -> int:
        with self._lock:
            key = (str(tenant_id or ""), str(workspace_id))
            state = self._shared_redis()
            if state is not None:
                if state.active:
                    try:
                        from apps.core.redis_cache import GENERATION_NAMESPACE, TENANT_NAMESPACE

                        # Register first, so another process can invalidate work
                        # that has started but has not stored a result yet.
                        mapping = TENANT_NAMESPACE + _part(key[1]) + "|" + _part(key[0])
                        state.client.set(mapping, json.dumps(key[0], ensure_ascii=False))
                        raw = state.client.get(_generation_key(GENERATION_NAMESPACE, key))
                        value = int(raw) if raw is not None else 0
                        self._redis_seen[key] = value
                        return value
                    except Exception as exc:
                        state.fail(exc, "generation")
                self._prepare_fallback(state)
            return self._generations.get(key, 0)

    def tenant_for_workspace(self, workspace_id: object) -> str | None:
        with self._lock:
            local = self._workspace_tenants.get(str(workspace_id))
            state = self._shared_redis()
            if local is None and state is not None and state.active:
                try:
                    tenants = _shared_tenants(state.client, str(workspace_id))
                    if tenants:
                        return sorted(tenants)[0]
                except Exception as exc:
                    state.fail(exc, "tenant_lookup")
            return local

    def _remember_shared_tenant(self, tenant_id: object, workspace_id: object) -> bool:
        state = self._redis_state
        if state is None:
            return True
        if state.active:
            try:
                from apps.core.redis_cache import TENANT_NAMESPACE

                tenant = str(tenant_id or "")
                key = TENANT_NAMESPACE + _part(str(workspace_id)) + "|" + _part(tenant)
                state.client.set(key, json.dumps(tenant, ensure_ascii=False))
            except Exception as exc:
                state.fail(exc, "tenant_mapping")
                self._prepare_fallback(state)
                return False
            return True
        # Skip this write if another backend operation just switched to fallback.
        was_started = self._redis_fallback_started
        self._prepare_fallback(state)
        return was_started

    def _invalidate_shared(self, state: Any, workspace: str, tenant_id: object) -> None:
        tenants = {str(tenant_id)} if tenant_id else set()
        known = self._workspace_tenants.pop(workspace, None)
        if known is not None:
            tenants.add(known)
        tenants.update(tenant for tenant, ws in set(self._generations) | set(self._redis_seen) if ws == workspace)
        if state.active:
            try:
                tenants.update(_shared_tenants(state.client, workspace))
            except Exception as exc:
                state.fail(exc, "tenant_lookup")
        if not tenants:
            tenants.add("")
        self._prepare_fallback(state)
        for tenant in tenants:
            key = (tenant, workspace)
            if state.active:
                try:
                    from apps.core.redis_cache import GENERATION_NAMESPACE

                    value = int(state.client.incr(_generation_key(GENERATION_NAMESPACE, key)))
                    self._redis_seen[key] = value
                except Exception as exc:
                    state.fail(exc, "invalidate")
            self._prepare_fallback(state)
            if state.failed:
                self._generations[key] = max(self._generations.get(key, 0), self._redis_seen.get(key, 0)) + 1
            else:
                self._generations[key] = self._redis_seen[key]
            self.schema_backend.delete_prefix(workspace_prefix("schema", tenant, workspace))
            self.query_backend.delete_prefix(workspace_prefix("proposal", tenant, workspace))
            self.query_backend.delete_prefix(workspace_prefix("answer", tenant, workspace))
        self._prepare_fallback(state)

    def invalidate_workspace(self, workspace_id: object, tenant_id: object = None) -> None:
        """Forget one workspace's schema and answers and bump its generation."""

        workspace = str(workspace_id)
        with self._lock:
            state = self._shared_redis()
            if state is not None:
                self._invalidate_shared(state, workspace, tenant_id)
                return
            tenants = {str(tenant_id)} if tenant_id else set()
            known = self._workspace_tenants.pop(workspace, None)
            if known is not None:
                tenants.add(known)
            tenants.update(tenant for tenant, ws in self._generations if ws == workspace)
            if not tenants:
                tenants.add("")
            for tenant in tenants:
                key = (tenant, workspace)
                self._generations[key] = self._generations.get(key, 0) + 1
                self.schema_backend.delete_prefix(workspace_prefix("schema", tenant, workspace))
                self.query_backend.delete_prefix(workspace_prefix("proposal", tenant, workspace))
                self.query_backend.delete_prefix(workspace_prefix("answer", tenant, workspace))

    def clear(self) -> None:
        with self._lock:
            self._generations.clear()
            self._workspace_tenants.clear()
            state = self._shared_redis()
            if state is not None:
                self._redis_seen.clear()
                if state.active:
                    try:
                        from apps.core.redis_cache import GENERATION_NAMESPACE, TENANT_NAMESPACE, delete_matching

                        delete_matching(state.client, GENERATION_NAMESPACE)
                        delete_matching(state.client, TENANT_NAMESPACE)
                    except Exception as exc:
                        state.fail(exc, "clear")
                self._prepare_fallback(state)
            self.schema_backend.clear()
            self.query_backend.clear()

    # -- schema snapshots ---------------------------------------------------
    def _schema_key(self, tenant_id: object, workspace_id: object, generation: int, variant: str) -> str:
        return workspace_prefix("schema", tenant_id, workspace_id) + f"{generation}|{_part(variant)}"

    def get_schema(self, tenant_id: object, workspace_id: object, *, variant: str = "") -> str | None:
        if not cache_enabled():
            return None
        generation = self.generation(tenant_id, workspace_id)
        value = self.schema_backend.get(self._schema_key(tenant_id, workspace_id, generation, variant))
        return value if isinstance(value, str) else None

    def set_schema(
        self,
        tenant_id: object,
        workspace_id: object,
        schema: str,
        *,
        variant: str = "",
        generation: int | None = None,
    ) -> bool:
        """Store a snapshot unless the workspace changed since ``generation`` was read."""

        if not cache_enabled() or not isinstance(schema, str):
            return False
        with self._lock:
            current = self.generation(tenant_id, workspace_id)
            if generation is not None and generation != current:
                return False
            self._workspace_tenants.setdefault(str(workspace_id), str(tenant_id or ""))
            if self._redis_state is not None and not self._remember_shared_tenant(tenant_id, workspace_id):
                return False
            self.schema_backend.set(
                self._schema_key(tenant_id, workspace_id, current, variant), schema, self.schema_ttl()
            )
            return True

    # -- query proposals and answers ---------------------------------------
    def query_key(
        self,
        kind: str,
        *,
        tenant_id: object,
        workspace_id: object,
        role: object,
        question: str,
        language: object,
        clarifications: object = None,
        guardrails: object = None,
        extra: object = None,
    ) -> str:
        generation = self.generation(tenant_id, workspace_id)
        parts = [
            str(generation),
            _part(role),
            _part(normalize_question(question)),
            _part(language or "en"),
            _part(json.dumps(clarifications or [], sort_keys=True, default=str)),
            _part(json.dumps(guardrails or {}, sort_keys=True, default=str)),
            _part(json.dumps(extra, sort_keys=True, default=str) if extra is not None else ""),
        ]
        return workspace_prefix(kind, tenant_id, workspace_id) + "|".join(parts)

    def get_query(self, key: str) -> Any | None:
        if not cache_enabled():
            return None
        return self.query_backend.get(key)

    def set_query(self, key: str, value: Any, *, tenant_id: object, workspace_id: object, generation: int) -> bool:
        """Store a proposal/answer only if the workspace data did not change meanwhile."""

        if not cache_enabled():
            return False
        with self._lock:
            if generation != self.generation(tenant_id, workspace_id):
                return False
            self._workspace_tenants.setdefault(str(workspace_id), str(tenant_id or ""))
            if self._redis_state is not None and not self._remember_shared_tenant(tenant_id, workspace_id):
                return False
            self.query_backend.set(key, value, self.query_ttl())
            return True


def _generation_key(namespace: str, key: tuple[str, str]) -> str:
    return f"{namespace}{_part(key[0])}|{_part(key[1])}"


def _shared_tenants(client: Any, workspace: str) -> set[str]:
    from apps.core.redis_cache import TENANT_NAMESPACE, decode, escape_glob

    start = TENANT_NAMESPACE + _part(workspace) + "|"
    tenants: set[str] = set()
    for raw in client.scan_iter(match=escape_glob(start) + "*", count=500):
        key = decode(raw)
        if not isinstance(key, str) or not key.startswith(start):
            continue
        tenant = json.loads(key[len(start):])
        if not isinstance(tenant, str):
            raise ValueError("Invalid tenant mapping.")
        tenants.add(tenant)
    return tenants


query_schema_cache = QuerySchemaCache()
