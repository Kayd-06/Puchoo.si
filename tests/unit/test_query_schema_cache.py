"""Schema snapshot cache and repeated-answer cache (synthetic data only)."""

from __future__ import annotations

import threading
import re
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.routers import query as query_router
from apps.api.routers import workspaces as workspace_router
from apps.api.session import session_manager
from apps.core import cache as cache_module
from apps.core import workspaces as workspace_core
from apps.core.cache import InMemoryTTLCache, QuerySchemaCache, normalize_question, query_schema_cache
from apps.core.query_planning import ComplexityDecision
from backend.database import configure_database, init_db
from backend.main import create_app
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload


# --------------------------------------------------------------------------
# Cache primitives
# --------------------------------------------------------------------------

class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_in_memory_cache_expires_entries_after_ttl():
    clock = FakeClock()
    cache = InMemoryTTLCache(max_entries=10, clock=clock)
    cache.set("a", {"rows": [1]}, ttl_seconds=5)
    assert cache.get("a") == {"rows": [1]}
    clock.now += 5
    assert cache.get("a") is None


def test_in_memory_cache_is_bounded_and_evicts_least_recently_used():
    cache = InMemoryTTLCache(max_entries=2)
    cache.set("a", 1, 60)
    cache.set("b", 2, 60)
    cache.get("a")  # a becomes most recently used
    cache.set("c", 3, 60)
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3
    assert len(cache) == 2


def test_in_memory_cache_returns_copies_and_is_thread_safe():
    cache = InMemoryTTLCache(max_entries=1000)
    cache.set("k", {"rows": [1]}, 60)
    cache.get("k")["rows"].append(2)
    assert cache.get("k") == {"rows": [1]}

    def worker(offset: int) -> None:
        for i in range(200):
            cache.set(f"t{offset}-{i}", i, 60)
            cache.get(f"t{offset}-{i}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(cache) == 1000


def test_backend_protocol_allows_swapping_the_store():
    class DictBackend:
        def __init__(self):
            self.data = {}

        def get(self, key):
            return self.data.get(key)

        def set(self, key, value, ttl_seconds):
            self.data[key] = value

        def delete(self, key):
            self.data.pop(key, None)

        def delete_prefix(self, prefix):
            keys = [k for k in self.data if k.startswith(prefix)]
            for k in keys:
                del self.data[k]
            return len(keys)

        def clear(self):
            self.data.clear()

    backend = DictBackend()
    assert isinstance(backend, cache_module.CacheBackend)
    cache = QuerySchemaCache(schema_backend=backend, query_backend=DictBackend())
    cache.set_schema("tenant-a", "ws-1", "Table: sales")
    assert cache.get_schema("tenant-a", "ws-1") == "Table: sales"
    assert backend.data, "schema went through the custom backend"


def test_schema_cache_is_scoped_by_tenant_and_workspace():
    cache = QuerySchemaCache()
    cache.set_schema("tenant-a", "ws-1", "Table: a_sales")
    assert cache.get_schema("tenant-b", "ws-1") is None
    assert cache.get_schema("tenant-a", "ws-2") is None
    assert cache.get_schema("tenant-a", "ws-1") == "Table: a_sales"


def test_query_keys_never_collide_across_tenants_workspaces_roles_or_languages():
    cache = QuerySchemaCache()
    base = dict(tenant_id="t1", workspace_id="w1", role="owner", question="Total sales", language=None)
    key = cache.query_key("answer", **base)
    assert cache.query_key("answer", **{**base, "question": "  total   SALES "}) == key
    for change in (
        {"tenant_id": "t2"},
        {"workspace_id": "w2"},
        {"role": "editor"},
        {"language": "hi-IN"},
        {"question": "Total sales by region"},
    ):
        assert cache.query_key("answer", **{**base, **change}) != key
    # Separators inside ids cannot merge two different scopes.
    assert cache.query_key("answer", **{**base, "tenant_id": "t1|x", "workspace_id": "w1"}) != \
        cache.query_key("answer", **{**base, "tenant_id": "t1", "workspace_id": "x|w1"})
    cache.invalidate_workspace("w1", "t1")
    assert cache.query_key("answer", **base) != key, "generation is part of the key"
    assert normalize_question(" Total\nSales ") == "total sales"


def test_store_after_invalidation_is_refused():
    cache = QuerySchemaCache()
    generation = cache.generation("t1", "w1")
    cache.invalidate_workspace("w1", "t1")
    assert cache.set_query("answer|x", {"rows": []}, tenant_id="t1", workspace_id="w1", generation=generation) is False
    assert cache.set_schema("t1", "w1", "Table: old", generation=generation) is False


def test_disable_switch_turns_both_caches_off(monkeypatch):
    cache = QuerySchemaCache()
    monkeypatch.setenv("PUCHOO_CACHE_ENABLED", "off")
    assert cache_module.cache_enabled() is False
    cache.set_schema("t1", "w1", "Table: sales")
    assert cache.get_schema("t1", "w1") is None
    assert cache.set_query("k", 1, tenant_id="t1", workspace_id="w1", generation=0) is False
    assert cache.get_query("k") is None
    monkeypatch.setenv("PUCHOO_CACHE_ENABLED", "on")
    assert cache_module.cache_enabled() is True


class CapturedCodes(dict):
    pass


@pytest.fixture
def otp_codes(monkeypatch):
    """Capture sign-up codes instead of sending email (tests/unit has no backend conftest)."""

    from backend.emailer import EmailDeliveryError

    sent = CapturedCodes()

    def refuse(*_args, **_kwargs):
        raise EmailDeliveryError("SMTP is disabled during tests")

    monkeypatch.setattr("backend.emailer.smtplib.SMTP", refuse)
    monkeypatch.setattr("backend.emailer.smtplib.SMTP_SSL", refuse)
    monkeypatch.setattr("backend.emailer.send_otp_email", lambda to_email, otp_code: sent.__setitem__(to_email, otp_code))
    return sent


# --------------------------------------------------------------------------
# API behaviour
# --------------------------------------------------------------------------

class FakeSQLClient:
    provider_name = "fake model"

    def __init__(self) -> None:
        self.calls = 0

    def generate_sql(self, *, schema, question, feedback=None, previous_sql=None):
        self.calls += 1
        table = re.search(r"Table: (\w+)", schema).group(1)
        return f"SELECT region, SUM(amount) AS total FROM {table} GROUP BY region ORDER BY region"


class FakeVerifier:
    def __init__(self) -> None:
        self.calls = 0

    def verify(self, **_kwargs):
        self.calls += 1

        class Result:
            def as_dict(self):
                return {"status": "VERIFIED", "summary": "ok", "details": ""}

        return Result()


class FakeMemory:
    def search_approved_conversations(self, **_kwargs):
        return []

    def save_approved_conversation(self, **_kwargs):
        return None


def _signup(client: TestClient, otp_codes) -> str:
    email = f"owner-{uuid4().hex[:10]}@cachetest.example"
    response = client.post(
        "/api/v1/auth/signup",
        json=signup_payload(full_name="Cache Owner", email=email, workspace_type="business", workspace_name="Cache Co"),
        headers=csrf_headers(client),
    )
    assert response.status_code == 202, response.text
    finish_signup(client, email, otp_codes)
    return email


def _upload(client: TestClient, name: str, csv: bytes) -> str:
    response = client.post(
        "/api/workspaces/upload",
        data={"name": name},
        files={"file": (f"{name}.csv", csv, "text/csv")},
        headers=csrf_headers(client),
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _ask(client: TestClient, workspace_id: str, question: str = "Show total amount per region") -> dict:
    generated = client.post(
        f"/api/query/{workspace_id}/generate", json={"question": question}, headers=csrf_headers(client)
    )
    assert generated.status_code == 200, generated.text
    proposal = generated.json()
    assert proposal["status"] == "pending_approval"
    approved = client.post(
        f"/api/query/{workspace_id}/pending/{proposal['pending_id']}/approve",
        json={"sql_hash": proposal["sql_hash"]},
        headers=csrf_headers(client),
    )
    assert approved.status_code == 200, approved.text
    return {"proposal": proposal, "answer": approved.json()}


def _rows(answer: dict) -> list[tuple]:
    return sorted((row["region"], row["total"]) for row in answer["record"]["rows"])


SALES_A = b"region,amount\nnorth,10\nsouth,20\nnorth,5\n"
SALES_B = b"region,amount\neast,1\nwest,2\n"


class Env:
    def __init__(self, client, otp_codes, fake, verifier, executions, schema_reads):
        self.client = client
        self.otp_codes = otp_codes
        self.fake = fake
        self.verifier = verifier
        self.executions = executions
        self.schema_reads = schema_reads


@pytest.fixture
def env(tmp_path, monkeypatch, otp_codes):
    from backend.rate_limit import authenticated_limiter, connection_limiter, limiter, public_limiter

    for item in (limiter, connection_limiter, public_limiter, authenticated_limiter):
        item.reset()
    monkeypatch.setattr(workspace_core, "LOCAL_WORKSPACE_DIRECTORY", tmp_path)
    monkeypatch.delenv("PUCHOO_CACHE_ENABLED", raising=False)
    configure_database(f"sqlite:///{tmp_path / 'accounts.db'}")
    init_db()
    monkeypatch.setattr("apps.api.session.save_local_state", lambda **kwargs: None)
    query_schema_cache.clear()
    session_manager.schema_snapshots.clear()

    fake = FakeSQLClient()
    verifier = FakeVerifier()
    monkeypatch.setattr(query_router, "get_sql_client", lambda: fake)
    monkeypatch.setattr(query_router, "schema_guided_fallback_sql", lambda *_a, **_k: None)
    monkeypatch.setattr(query_router, "classify_complexity", lambda *_a, **_k: ComplexityDecision("simple", 0, ()))
    monkeypatch.setattr(query_router, "get_verifier", lambda: verifier)
    monkeypatch.setattr(query_router, "get_chat_memory", lambda: FakeMemory())

    executions: list[str] = []
    original_execute = query_router.ReadOnlyExecutor.execute

    def counting_execute(self, sql, **kwargs):
        executions.append(sql)
        return original_execute(self, sql, **kwargs)

    monkeypatch.setattr(query_router.ReadOnlyExecutor, "execute", counting_execute)

    schema_reads: list[str] = []
    original_snapshot = workspace_core.get_schema_snapshot

    def counting_snapshot(uri, **kwargs):
        schema_reads.append(uri)
        return original_snapshot(uri, **kwargs)

    monkeypatch.setattr(query_router, "get_schema_snapshot", counting_snapshot)
    monkeypatch.setattr(workspace_router, "get_schema_snapshot", counting_snapshot)

    with TestClient(create_app(include_product=True)) as client:
        _signup(client, otp_codes)
        yield Env(client, otp_codes, fake, verifier, executions, schema_reads)
    query_schema_cache.clear()


def test_schema_cache_hit_avoids_redundant_schema_reads_and_invalidates_on_upload(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)

    first = client.get(f"/api/workspaces/{workspace_id}/schema")
    assert first.status_code == 200
    reads_after_first = len(env.schema_reads)
    assert reads_after_first >= 1
    second = client.get(f"/api/workspaces/{workspace_id}/schema")
    assert second.json() == first.json()
    assert len(env.schema_reads) == reads_after_first, "second schema request must be served from cache"

    # Asking a question also reuses the cached schema.
    _ask(client, workspace_id)
    assert len(env.schema_reads) == reads_after_first

    # Adding a file to the company changes its data: the schema is read again.
    added = client.post(
        "/api/workspaces/upload",
        data={"name": "sales", "target_workspace_id": workspace_id},
        files={"file": ("targets.csv", b"region,target\nnorth,50\n", "text/csv")},
        headers=csrf_headers(client),
    )
    assert added.status_code == 200, added.text
    refreshed = client.get(f"/api/workspaces/{workspace_id}/schema")
    assert len(env.schema_reads) > reads_after_first
    assert "Table: targets" in refreshed.json()["schema"]


def test_schema_cache_respects_ttl(env, monkeypatch):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    clock = FakeClock()
    monkeypatch.setattr(query_schema_cache, "_clock", clock)
    monkeypatch.setattr(query_schema_cache.schema_backend, "_clock", clock)
    monkeypatch.setenv("PUCHOO_SCHEMA_CACHE_TTL_SECONDS", "30")

    client.get(f"/api/workspaces/{workspace_id}/schema")
    reads = len(env.schema_reads)
    clock.now += 10
    client.get(f"/api/workspaces/{workspace_id}/schema")
    assert len(env.schema_reads) == reads
    clock.now += 31
    client.get(f"/api/workspaces/{workspace_id}/schema")
    assert len(env.schema_reads) == reads + 1, "expired schema must be read again"


def test_repeated_question_returns_same_answer_without_model_or_database(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    first = _ask(client, workspace_id)
    assert _rows(first["answer"]) == [("north", 15), ("south", 20)]
    assert env.fake.calls == 1 and len(env.executions) == 1

    second = _ask(client, workspace_id, "  show TOTAL amount per region ")
    assert env.fake.calls == 1, "cached proposal must not call the SQL model again"
    assert len(env.executions) == 1, "cached answer must not run the query again"
    assert env.verifier.calls == 1
    assert second["proposal"]["cache_hit"] is True
    assert second["proposal"]["pending_id"] != first["proposal"]["pending_id"], "approval is still required"
    assert second["proposal"]["sql"] == first["proposal"]["sql"]
    assert _rows(second["answer"]) == _rows(first["answer"])
    assert second["answer"]["record"]["cache_hit"] is True
    assert second["answer"]["record"]["id"] != first["answer"]["record"]["id"]
    assert second["answer"]["presentation"]["headline"] == first["answer"]["presentation"]["headline"]

    history = client.get(f"/api/history/{workspace_id}")
    assert history.status_code == 200
    assert len(history.json()) == 2, "a cached answer is still recorded in history"


def test_cached_proposal_still_needs_approval_before_rows_are_returned(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    _ask(client, workspace_id)
    again = client.post(
        f"/api/query/{workspace_id}/generate",
        json={"question": "Show total amount per region"},
        headers=csrf_headers(client),
    ).json()
    assert again["cache_hit"] is True
    assert "rows" not in again and again["status"] == "pending_approval"
    assert len(env.executions) == 1


def test_query_cache_never_shares_answers_between_workspaces_or_tenants(env):
    client = env.client
    workspace_a = _upload(client, "sales_a", SALES_A)
    workspace_b = _upload(client, "sales_b", SALES_B)
    assert _rows(_ask(client, workspace_a)["answer"]) == [("north", 15), ("south", 20)]

    other = _ask(client, workspace_b)
    assert other["proposal"].get("cache_hit") is not True
    assert _rows(other["answer"]) == [("east", 1), ("west", 2)]

    # A different tenant with a workspace that has the same name and question.
    with TestClient(create_app(include_product=True)) as stranger:
        _signup(stranger, env.otp_codes)
        workspace_c = _upload(stranger, "sales_a", SALES_B)
        foreign = _ask(stranger, workspace_c)
        assert foreign["proposal"].get("cache_hit") is not True
        assert _rows(foreign["answer"]) == [("east", 1), ("west", 2)]
        # And the stranger cannot reach the first tenant's workspace at all.
        denied = stranger.post(
            f"/api/query/{workspace_a}/generate",
            json={"question": "Show total amount per region"},
            headers=csrf_headers(stranger),
        )
        assert denied.status_code == 404


def test_query_cache_respects_ttl(env, monkeypatch):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    clock = FakeClock()
    monkeypatch.setattr(query_schema_cache.query_backend, "_clock", clock)
    monkeypatch.setenv("PUCHOO_QUERY_CACHE_TTL_SECONDS", "60")
    _ask(client, workspace_id)
    clock.now += 30
    _ask(client, workspace_id)
    assert env.fake.calls == 1 and len(env.executions) == 1
    clock.now += 61
    _ask(client, workspace_id)
    assert env.fake.calls == 2 and len(env.executions) == 2


def test_query_cache_invalidates_when_file_is_replaced(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    _ask(client, workspace_id)
    replaced = client.post(
        f"/api/workspaces/{workspace_id}/reupload",
        files={"file": ("sales.csv", b"region,amount\nnorth,100\nsouth,7\n", "text/csv")},
        headers=csrf_headers(client),
    )
    assert replaced.status_code == 200, replaced.text
    after = _ask(client, workspace_id)
    assert after["proposal"].get("cache_hit") is not True
    assert len(env.executions) == 2
    assert _rows(after["answer"]) == [("north", 100), ("south", 7)]


def test_query_cache_invalidates_when_file_is_added_or_deleted(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    _ask(client, workspace_id)

    added = client.post(
        "/api/workspaces/import/confirm",
        data={"target_workspace_id": workspace_id},
        files={"file": ("extra.csv", b"region,amount\neast,3\n", "text/csv")},
        headers=csrf_headers(client),
    )
    assert added.status_code == 200, added.text
    after_add = _ask(client, workspace_id)
    assert after_add["proposal"].get("cache_hit") is not True
    assert len(env.executions) == 2
    assert _rows(after_add["answer"]) == _rows(_ask(client, workspace_id)["answer"])
    executions_before_delete = len(env.executions)

    files = client.get(f"/api/workspaces/{workspace_id}/files")
    assert files.status_code == 200, files.text
    table = next(item["table"] for item in files.json()["files"] if "extra" in item["table"])
    removed = client.delete(f"/api/workspaces/{workspace_id}/files/{table}", headers=csrf_headers(client))
    assert removed.status_code == 200, removed.text
    after_delete = _ask(client, workspace_id)
    assert after_delete["proposal"].get("cache_hit") is not True
    assert len(env.executions) == executions_before_delete + 1
    assert _rows(after_delete["answer"])


def test_query_cache_is_dropped_when_workspace_is_deleted(env):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    _ask(client, workspace_id)
    tenant = session_manager.get_workspace(workspace_id)["owner_user_id"]
    before = query_schema_cache.generation(tenant, workspace_id)
    deleted = client.delete(f"/api/workspaces/{workspace_id}", headers=csrf_headers(client))
    assert deleted.status_code == 204, deleted.text
    assert query_schema_cache.generation(tenant, workspace_id) > before
    assert len(query_schema_cache.query_backend) == 0


def test_disable_switch_restores_uncached_behaviour(env, monkeypatch):
    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    monkeypatch.setenv("PUCHOO_CACHE_ENABLED", "off")
    _ask(client, workspace_id)
    second = _ask(client, workspace_id)
    assert env.fake.calls == 2 and len(env.executions) == 2
    assert second["proposal"].get("cache_hit") is not True
    assert len(query_schema_cache.query_backend) == 0

    reads = len(env.schema_reads)
    client.get(f"/api/workspaces/{workspace_id}/schema")
    client.get(f"/api/workspaces/{workspace_id}/schema")
    # With the cache off, the existing session schema snapshot still applies.
    assert len(env.schema_reads) == reads + 1


def test_approvals_prepared_before_the_first_run_each_execute(env):
    """Separate approvals of the same question made before any answer existed all run."""

    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client = env.client
    workspace_id = _upload(client, "sales", SALES_A)
    proposals = []
    for _ in range(4):
        response = client.post(
            f"/api/query/{workspace_id}/generate",
            json={"question": "Show total amount per region"},
            headers=csrf_headers(client),
        )
        assert response.status_code == 200, response.text
        proposals.append(response.json())
    barrier = Barrier(4, timeout=10)

    def approve(proposal):
        barrier.wait()
        return client.post(
            f"/api/query/{workspace_id}/pending/{proposal['pending_id']}/approve",
            json={"sql_hash": proposal["sql_hash"]},
            headers=csrf_headers(client),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(approve, proposals))
    assert [response.status_code for response in responses] == [200] * 4
    assert len(env.executions) == 4

    # A genuinely repeated question asked after the answers exist is served from cache.
    repeated = _ask(client, workspace_id)
    assert repeated["answer"]["record"]["cache_hit"] is True
    assert len(env.executions) == 4
