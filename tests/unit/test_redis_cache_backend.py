"""Optional Redis cache backend tests with synthetic data and no Redis server."""

from __future__ import annotations

import json
import logging
import sys

import pytest

from apps.core import redis_cache
from apps.core.cache import CacheBackend, InMemoryTTLCache, QuerySchemaCache
from apps.core.redis_cache import RedisCacheBackend, RedisFallbackBackend
from tests.unit.redis_fakes import CLIENT_KINDS, FakeRedisClient, make_client


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("PUCHOO_REDIS_URL", "REDIS_URL", "PUCHOO_CACHE_ENABLED"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(params=CLIENT_KINDS)
def client(request):
    return make_client(request.param)


@pytest.fixture
def fake(monkeypatch):
    fake_client = FakeRedisClient()
    monkeypatch.setattr(redis_cache, "connect_redis", lambda url, **kwargs: fake_client)
    monkeypatch.setenv("PUCHOO_REDIS_URL", "redis://localhost:6379/0")
    return fake_client


def test_json_roundtrip_get_set_delete(client):
    cache = RedisCacheBackend(client, namespace="puchoo:cache:query:")
    assert isinstance(cache, CacheBackend)
    value = {"rows": [[1, "नमस्ते"]], "ok": True, "none": None}
    assert cache.get("missing") is None
    cache.set("k", value, 60)
    assert cache.get("k") == value
    raw = client.get("puchoo:cache:query:k")
    assert raw == json.dumps(value, ensure_ascii=False)
    assert "नमस्ते" in raw
    cache.delete("k")
    cache.delete("k")
    assert cache.get("k") is None


def test_ttl_uses_integer_seconds_and_expires():
    client = FakeRedisClient()
    cache = RedisCacheBackend(client)
    cache.set("fraction", "a", 0.2)
    cache.set("rounded", "b", 2.1)
    cache.set("zero", "c", 0)
    cache.set("negative", "d", -5)
    ttls = {cmd[1]: cmd[2] for cmd in client.commands if cmd[0] == "setex"}
    assert ttls == {"puchoo:cache:schema:fraction": 1, "puchoo:cache:schema:rounded": 3}
    assert cache.get("zero") is None and cache.get("negative") is None
    client.advance(1)
    assert cache.get("fraction") is None
    assert cache.get("rounded") == "b"
    client.advance(2)
    assert cache.get("rounded") is None


def test_fakeredis_ttl(client):
    cache = RedisCacheBackend(client)
    cache.set("k", "v", 10.4)
    assert 1 <= client.ttl("puchoo:cache:schema:k") <= 11


@pytest.mark.parametrize("raw", ["{not json", b""])
def test_corrupt_json_is_a_miss_and_is_deleted(client, raw):
    cache = RedisCacheBackend(client)
    client.set("puchoo:cache:schema:bad", raw)
    assert cache.get("bad") is None
    assert client.get("puchoo:cache:schema:bad") is None


def test_namespaces_are_isolated_and_clear_only_own_keys(client):
    schema = RedisCacheBackend(client, namespace="puchoo:cache:schema:")
    query = RedisCacheBackend(client, namespace="puchoo:cache:query:")
    client.set("unrelated", "keep")
    schema.set("same", 1, 60)
    query.set("same", 2, 60)
    assert schema.get("same") == 1
    assert query.get("same") == 2
    schema.clear()
    assert schema.get("same") is None
    assert query.get("same") == 2
    assert client.get("unrelated") == "keep"


def test_delete_prefix_uses_scan_and_literal_glob_characters(monkeypatch):
    client = FakeRedisClient()
    cache = RedisCacheBackend(client)
    other = RedisCacheBackend(client, namespace="puchoo:cache:query:")
    special = "id*?" + chr(91) + "ab" + chr(93) + chr(92) + "|"
    keys = [special + "1", special + "2", "idXXa|1", "ida|1", "id*??a|1", "plain|1", "plain|2"]
    for key in keys:
        cache.set(key, key, 60)
    other.set(special + "1", "other", 60)
    assert cache.delete_prefix(special) == 2
    assert cache.get(special + "1") is None
    for key in keys[2:]:
        assert cache.get(key) == key
    assert other.get(special + "1") == "other"
    assert cache.delete_prefix("plain|") == 2
    assert cache.delete_prefix("absent") == 0
    assert any(cmd[0] == "scan_iter" for cmd in client.commands)
    assert not any(cmd[0] == "keys" for cmd in client.commands)


def test_delete_prefix_with_each_client(client, monkeypatch):
    cache = RedisCacheBackend(client)
    monkeypatch.setattr(client, "keys", lambda *a, **k: (_ for _ in ()).throw(AssertionError("KEYS used")))
    cache.set("a*[1]|x", 1, 60)
    cache.set("a-other|x", 2, 60)
    cache.set("a1|x", 3, 60)
    assert cache.delete_prefix("a*") == 1
    assert cache.get("a-other|x") == 2
    assert cache.get("a1|x") == 3


def test_no_url_keeps_in_memory_default(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Redis should not be contacted")

    monkeypatch.setattr(redis_cache, "connect_redis", unexpected)
    cache = QuerySchemaCache()
    assert isinstance(cache.schema_backend, InMemoryTTLCache)
    assert isinstance(cache.query_backend, InMemoryTTLCache)
    assert cache.generation("t", "w") == 0
    cache.invalidate_workspace("w", "t")
    assert cache.generation("t", "w") == 1


@pytest.mark.parametrize("env_name", ["PUCHOO_REDIS_URL", "REDIS_URL"])
def test_configured_url_selects_shared_redis(monkeypatch, client, env_name):
    import redis

    calls = []

    def from_url(url, **kwargs):
        calls.append((url, kwargs))
        return client

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    monkeypatch.setenv(env_name, "redis://localhost:6379/0")
    first = QuerySchemaCache()
    second = QuerySchemaCache()
    assert isinstance(first.schema_backend, RedisFallbackBackend)
    assert isinstance(first.query_backend, RedisFallbackBackend)
    assert first.set_schema("tenant", "ws", "Table: synthetic")
    assert second.get_schema("tenant", "ws") == "Table: synthetic"
    assert calls
    for _, kwargs in calls:
        assert kwargs["decode_responses"] is True
        assert kwargs["socket_timeout"] == 1.0
        assert kwargs["socket_connect_timeout"] == 1.0


def test_preferred_url_wins(monkeypatch):
    seen = []
    monkeypatch.setenv("PUCHOO_REDIS_URL", "redis://preferred:6379/0")
    monkeypatch.setenv("REDIS_URL", "redis://secondary:6379/0")

    def connect(url, **kwargs):
        seen.append(url)
        return FakeRedisClient()

    monkeypatch.setattr(redis_cache, "connect_redis", connect)
    assert isinstance(QuerySchemaCache().schema_backend, RedisFallbackBackend)
    assert seen == ["redis://preferred:6379/0"]


def test_connection_enforces_timeouts_even_with_url_options():
    redis = pytest.importorskip("redis")
    # Use a real client object, but stub the network ping.
    original = redis.Redis.ping
    redis.Redis.ping = lambda self, **kwargs: True
    try:
        client = redis_cache.connect_redis(
            "redis://localhost:6379/0?socket_timeout=100&socket_connect_timeout=100&decode_responses=false"
        )
        options = client.connection_pool.connection_kwargs
        assert options["socket_timeout"] == 1.0
        assert options["socket_connect_timeout"] == 1.0
        assert options["decode_responses"] is True
        client.close()
    finally:
        redis.Redis.ping = original


def test_explicit_backends_are_not_overridden(fake):
    schema = InMemoryTTLCache()
    query = InMemoryTTLCache()
    cache = QuerySchemaCache(schema_backend=schema, query_backend=query)
    assert cache.schema_backend is schema
    assert cache.query_backend is query
    cache.invalidate_workspace("w", "t")
    assert cache.generation("t", "w") == 1
    assert fake.data == {}

    partial = QuerySchemaCache(schema_backend=schema)
    assert partial.schema_backend is schema
    assert isinstance(partial.query_backend, RedisFallbackBackend)


def test_unreachable_redis_falls_back_without_logging_url(monkeypatch, caplog):
    import redis

    secret_url = "redis://:synthetic-password@localhost:6379/0"
    monkeypatch.setenv("PUCHOO_REDIS_URL", secret_url)
    broken = FakeRedisClient()
    broken.broken = True
    monkeypatch.setattr(redis.Redis, "from_url", lambda url, **kwargs: broken)
    with caplog.at_level(logging.WARNING):
        cache = QuerySchemaCache()
        assert isinstance(cache.schema_backend, InMemoryTTLCache)
        assert isinstance(cache.query_backend, InMemoryTTLCache)
    assert "ConnectionError" in caplog.text
    assert "synthetic-password" not in caplog.text
    assert cache.set_schema("t", "w", "schema")
    assert cache.get_schema("t", "w") == "schema"


def test_missing_redis_package_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setitem(sys.modules, "redis", None)
    with caplog.at_level(logging.WARNING):
        cache = QuerySchemaCache()
        assert isinstance(cache.schema_backend, InMemoryTTLCache)
    assert "ImportError" in caplog.text or "ModuleNotFoundError" in caplog.text


@pytest.mark.parametrize("operation", ["get", "set", "delete", "delete_prefix", "clear"])
def test_runtime_failure_falls_back(fake, operation, caplog):
    cache = QuerySchemaCache()
    assert cache.set_schema("t", "w", "shared schema")
    backend = cache.schema_backend
    fake.broken = True
    args = {
        "get": ("k",),
        "set": ("k", "v", 30),
        "delete": ("k",),
        "delete_prefix": ("k",),
        "clear": (),
    }[operation]
    with caplog.at_level(logging.WARNING):
        getattr(backend, operation)(*args)
    assert "ConnectionError" in caplog.text
    backend.set("local", {"a": 1}, 30)
    assert backend.get("local") == {"a": 1}
    assert cache.set_schema("t", "w", "local schema")
    assert cache.get_schema("t", "w") == "local schema"
    cache.invalidate_workspace("w", "t")
    assert cache.get_schema("t", "w") is None


def test_non_json_value_is_skipped_without_disabling_redis(fake):
    cache = QuerySchemaCache()
    assert cache.set_query("answer|x", {"old": True}, tenant_id="t", workspace_id="w", generation=0)
    assert cache.set_query("answer|x", {"bad": object()}, tenant_id="t", workspace_id="w", generation=0)
    assert cache.get_query("answer|x") is None
    assert cache.set_query("answer|y", {"ok": 1}, tenant_id="t", workspace_id="w", generation=0)
    assert cache.get_query("answer|y") == {"ok": 1}
    assert cache.query_backend.state.active

def test_invalidation_is_visible_to_another_process(fake):
    first = QuerySchemaCache()
    second = QuerySchemaCache()
    generation = first.generation("t1", "w1")
    assert first.set_schema("t1", "w1", "old schema", generation=generation)
    key = first.query_key("answer", tenant_id="t1", workspace_id="w1", role="owner", question="total", language=None)
    assert first.set_query(key, {"rows": [1]}, tenant_id="t1", workspace_id="w1", generation=generation)
    assert first.set_schema("t2", "w2", "other schema")

    second.invalidate_workspace("w1", "t1")

    assert first.generation("t1", "w1") == generation + 1
    assert first.get_schema("t1", "w1") is None
    assert first.get_query(key) is None
    assert first.get_schema("t2", "w2") == "other schema"
    assert first.set_schema("t1", "w1", "stale", generation=generation) is False
    assert first.set_query(key, {"rows": [0]}, tenant_id="t1", workspace_id="w1", generation=generation) is False


def test_invalidation_without_tenant_uses_shared_mapping(fake):
    first = QuerySchemaCache()
    first.set_schema("tenant-a", "w*", "a")
    first.set_schema("tenant-b", "w*", "b")
    first.set_schema("tenant-a", "w-other", "c")

    second = QuerySchemaCache()
    assert second.tenant_for_workspace("w*") in {"tenant-a", "tenant-b"}
    second.invalidate_workspace("w*")

    assert first.get_schema("tenant-a", "w*") is None
    assert first.get_schema("tenant-b", "w*") is None
    assert first.generation("tenant-a", "w*") == 1
    assert first.generation("tenant-b", "w*") == 1
    assert first.get_schema("tenant-a", "w-other") == "c"


def test_generation_failure_uses_local_generation(fake):
    cache = QuerySchemaCache()
    cache.invalidate_workspace("w", "t")
    assert cache.generation("t", "w") == 1
    fake.broken = True
    local = cache.generation("t", "w")
    assert isinstance(local, int)
    assert local > 1
    cache.invalidate_workspace("w", "t")
    assert cache.generation("t", "w") > local


def test_clear_removes_only_cache_namespace_data(fake):
    cache = QuerySchemaCache()
    cache.set_schema("t", "w", "schema")
    cache.set_query("answer|x", [1, 2], tenant_id="t", workspace_id="w", generation=0)
    cache.invalidate_workspace("w2", "t")
    fake.set("unrelated", "keep")
    fake.lpush("puchoo:jobs", "queued job")
    assert any(key.startswith("puchoo:cache:gen:") for key in fake.data)

    cache.clear()

    assert set(fake.data) == {"unrelated", "puchoo:jobs"}
    assert cache.generation("t", "w2") == 0


def _session():
    from apps.api.session import SessionManager

    session = SessionManager.__new__(SessionManager)
    session.workspaces = {"ws-session": {"id": "ws-session", "owner_user_id": "tenant-a"}}
    session.schema_snapshots = {}
    session._schema_stamps = {}
    return session


@pytest.mark.parametrize("tenant", ["tenant-a", None])
def test_session_drops_snapshot_after_remote_redis_invalidation(fake, monkeypatch, tenant):
    from apps.core import cache as cache_module

    first = QuerySchemaCache()
    second = QuerySchemaCache()
    monkeypatch.setattr(cache_module, "query_schema_cache", first)
    session = _session()
    key = "schema_ws-session"

    session.set_schema("ws-session", "Table: old")
    assert session.get_schema("ws-session") == "Table: old"
    assert key in session._schema_stamps

    second.invalidate_workspace("ws-session", tenant)

    assert first.get_schema("tenant-a", "ws-session", variant=session._schema_variant()) is None
    assert session.get_schema("ws-session") is None
    assert key not in session.schema_snapshots
    assert key not in session._schema_stamps

    session.set_schema("ws-session", "Table: new")
    assert session.get_schema("ws-session") == "Table: new"


def test_session_drops_snapshot_after_redis_fallback(fake, monkeypatch):
    from apps.core import cache as cache_module

    cache = QuerySchemaCache()
    monkeypatch.setattr(cache_module, "query_schema_cache", cache)
    session = _session()
    session.set_schema("ws-session", "Table: old")
    fake.broken = True
    assert session.get_schema("ws-session") is None
    assert "schema_ws-session" not in session.schema_snapshots


def test_session_keeps_legacy_snapshot_without_stamp_with_redis(fake, monkeypatch):
    from apps.core import cache as cache_module

    cache = QuerySchemaCache()
    monkeypatch.setattr(cache_module, "query_schema_cache", cache)
    session = _session()
    session.schema_snapshots["schema_ws-session"] = "Table: legacy"
    cache.invalidate_workspace("ws-session", "tenant-a")
    assert session.get_schema("ws-session") == "Table: legacy"


def test_reading_generation_registers_tenant_before_storing(fake, monkeypatch):
    first = QuerySchemaCache()
    second = QuerySchemaCache()
    generation = first.generation("tenant-a", "ws-started")
    answer_key = first.query_key(
        "answer", tenant_id="tenant-b", workspace_id="ws-started", role="owner", question="total", language=None
    )

    second.invalidate_workspace("ws-started")

    assert first.set_schema("tenant-a", "ws-started", "stale", generation=generation) is False
    assert first.set_query(
        answer_key, {"rows": [1]}, tenant_id="tenant-b", workspace_id="ws-started", generation=generation
    ) is False
    assert first.generation("tenant-a", "ws-started") == generation + 1
