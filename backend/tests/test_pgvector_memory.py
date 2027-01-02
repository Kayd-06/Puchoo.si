"""Memory store interface, backend selection, and pgvector conversation memory."""

import os
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, text

from apps.core import chat_memory
from apps.core.chat_memory import (
    ApprovedConversationMemory,
    ChatMemoryError,
    MemoryStore,
    create_memory_store,
    memory_backend_name,
)
from apps.core.pgvector_schema import TABLE
from backend import database


def _record(record_id, question, **extra):
    return {
        "id": record_id,
        "question": question,
        "interpreted_request": question,
        "verification": {"summary": "Verified against returned data."},
        "executed_at": "2026-09-28T00:00:00+00:00",
        "sql": "SELECT private_value FROM students",
        "rows": [{"private_value": "do-not-store"}],
        **extra,
    }


# --- Interface and selection (no database needed) ---


def test_default_backend_is_chroma(monkeypatch, tmp_path):
    monkeypatch.delenv("PUCHOO_MEMORY_BACKEND", raising=False)
    monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "chroma"))
    assert memory_backend_name() == "chroma"
    assert isinstance(create_memory_store(), ApprovedConversationMemory)


def test_unknown_backend_is_rejected(monkeypatch):
    monkeypatch.setenv("PUCHOO_MEMORY_BACKEND", "pinecone")
    with pytest.raises(ChatMemoryError, match="chroma"):
        memory_backend_name()


def test_pgvector_backend_is_selected_by_setting(monkeypatch):
    monkeypatch.setenv("PUCHOO_MEMORY_BACKEND", "pgvector")
    created = {}

    class FakePg:
        def __init__(self):
            created["yes"] = True

    monkeypatch.setattr("apps.core.pgvector_memory.PgVectorConversationMemory", FakePg)
    assert isinstance(create_memory_store(), FakePg)
    assert created


def test_chroma_store_matches_memory_store_interface(tmp_path):
    store = ApprovedConversationMemory(tmp_path / "chroma")
    for name in ("save_approved_conversation", "search_approved_conversations", "delete_workspace_memory",
                 "delete_approved_conversation", "cleanup_deleted"):
        assert callable(getattr(store, name)), name
    assert isinstance(store, MemoryStore)


def test_pgvector_store_matches_memory_store_interface():
    from apps.core.pgvector_memory import PgVectorConversationMemory

    for name in ("save_approved_conversation", "search_approved_conversations", "delete_workspace_memory",
                 "delete_approved_conversation", "cleanup_deleted"):
        assert callable(getattr(PgVectorConversationMemory, name)), name


def test_pgvector_backend_refuses_sqlite(monkeypatch, tmp_path):
    from apps.core.pgvector_memory import PgVectorConversationMemory
    from backend.database import make_engine

    engine = make_engine("sqlite:///" + (tmp_path / "x.db").as_posix())
    with pytest.raises(ChatMemoryError, match="PostgreSQL"):
        PgVectorConversationMemory(engine)


# --- Migration on SQLite ---


def test_migration_skips_vector_table_on_sqlite_and_downgrades(tmp_path):
    original_url = database.engine.url.render_as_string(hide_password=False)
    try:
        database.configure_database("sqlite:///" + (tmp_path / "m.db").as_posix())
        database.init_db()
        with database.engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "20270102_query_plan_usage"
        assert TABLE not in inspect(database.engine).get_table_names()
        config = database._alembic_config()
        command.downgrade(config, "20261230_0021")
        command.upgrade(config, "head")
        assert TABLE not in inspect(database.engine).get_table_names()
    finally:
        database.configure_database(original_url)


# --- Live pgvector tests ---

PG_URL = os.getenv("TEST_PGVECTOR_POSTGRES_URL")
needs_pgvector = pytest.mark.skipif(not PG_URL, reason="TEST_PGVECTOR_POSTGRES_URL not configured (pgvector Postgres)")


@pytest.fixture
def pg(monkeypatch):
    from sqlalchemy.engine import make_url
    from sqlalchemy.schema import CreateSchema, DropSchema

    base = database.make_engine(PG_URL)
    schema = "pgv_" + uuid4().hex
    with base.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.execute(CreateSchema(schema))
    url = make_url(PG_URL).update_query_dict({"options": "-csearch_path=" + schema + ",public"}).render_as_string(hide_password=False)
    original_url = database.engine.url.render_as_string(hide_password=False)
    database.configure_database(url)
    database.init_db()
    try:
        yield database.engine
    finally:
        database.configure_database(original_url)
        with base.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        base.dispose()


@needs_pgvector
def test_pgvector_migration_creates_table_and_hnsw_index_and_downgrades(pg):
    # A fresh database is created from metadata and stamped at head, so run the migration itself.
    config = database._alembic_config()
    command.downgrade(config, "20261230_0021")
    command.upgrade(config, "head")
    assert TABLE in inspect(pg).get_table_names()
    with pg.connect() as connection:
        indexdef = connection.scalar(text(
            "SELECT indexdef FROM pg_indexes WHERE tablename = :t AND indexname = 'ix_conversation_memory_vectors_embedding'"
        ), {"t": TABLE})
    assert "hnsw" in indexdef
    config = database._alembic_config()
    command.downgrade(config, "20261230_0021")
    assert TABLE not in inspect(pg).get_table_names()
    command.upgrade(config, "head")
    assert TABLE in inspect(pg).get_table_names()


@needs_pgvector
def test_pgvector_store_is_scoped_to_tenant_and_workspace(pg):
    from apps.core.pgvector_memory import PgVectorConversationMemory

    memory = PgVectorConversationMemory(pg)
    memory.save_approved_conversation(tenant_id="tenant-a", workspace_id="workspace-a", actor_user_id="user-a",
                                      record=_record("approved-a", "Show attendance this month"))
    memory.save_approved_conversation(tenant_id="tenant-b", workspace_id="workspace-b", actor_user_id="user-b",
                                      record=_record("approved-b", "Show confidential grades"))
    memory.save_approved_conversation(tenant_id="tenant-a", workspace_id="workspace-b", actor_user_id="user-a",
                                      record=_record("approved-c", "Show confidential grades"))
    # Same record id in another tenant must not overwrite or leak.
    memory.save_approved_conversation(tenant_id="tenant-b", workspace_id="workspace-a", actor_user_id="user-b",
                                      record=_record("approved-a", "Show confidential grades"))

    own = memory.search_approved_conversations(tenant_id="tenant-a", workspace_id="workspace-a", query="attendance")
    assert [m["id"] for m in own] == ["approved-a"]
    assert "attendance" in own[0]["content"]
    assert "private_value" not in own[0]["content"] and "do-not-store" not in own[0]["content"]
    assert memory.search_approved_conversations(tenant_id="tenant-a", workspace_id="workspace-c", query="grades") == []
    assert [m["id"] for m in memory.search_approved_conversations(
        tenant_id="tenant-b", workspace_id="workspace-a", query="grades")] == ["approved-a"]

    with pytest.raises(ChatMemoryError):
        memory.search_approved_conversations(tenant_id="", workspace_id="workspace-a", query="attendance")

    # Deleting in the wrong scope does nothing.
    memory.delete_approved_conversation(tenant_id="tenant-b", workspace_id="workspace-a", record_id="approved-a")
    assert [m["id"] for m in memory.search_approved_conversations(
        tenant_id="tenant-a", workspace_id="workspace-a", query="attendance")] == ["approved-a"]

    memory.delete_workspace_memory(tenant_id="tenant-a", workspace_id="workspace-a")
    assert memory.search_approved_conversations(tenant_id="tenant-a", workspace_id="workspace-a", query="attendance") == []
    assert [m["id"] for m in memory.search_approved_conversations(
        tenant_id="tenant-b", workspace_id="workspace-b", query="grades")] == ["approved-b"]


@needs_pgvector
def test_pgvector_only_returns_approved_rows(pg):
    from apps.core.pgvector_memory import PgVectorConversationMemory

    memory = PgVectorConversationMemory(pg)
    memory.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u",
                                      record=_record("pending-one", "Show attendance this month"))
    with pg.begin() as connection:
        connection.execute(text(f"UPDATE {TABLE} SET status = 'pending'"))
    assert memory.search_approved_conversations(tenant_id="t", workspace_id="w", query="attendance") == []


@needs_pgvector
def test_pgvector_matches_chroma_ranking_and_distance(pg, tmp_path):
    from apps.core.pgvector_memory import PgVectorConversationMemory

    chroma = ApprovedConversationMemory(tmp_path / "chroma")
    pgm = PgVectorConversationMemory(pg)
    samples = {
        "s1": "Show attendance this month",
        "s2": "Show late arrivals this month",
        "s3": "Total fee collection by class",
        "s4": "List students with pending fees",
    }
    for rid, q in samples.items():
        for store in (chroma, pgm):
            store.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u", record=_record(rid, q))
    for query in ("attendance month", "fees pending students", "fee collection"):
        a = chroma.search_approved_conversations(tenant_id="t", workspace_id="w", query=query, limit=4)
        b = pgm.search_approved_conversations(tenant_id="t", workspace_id="w", query=query, limit=4)
        assert sorted(m["distance"] for m in a) == pytest.approx(sorted(m["distance"] for m in b), abs=1e-5)
        assert {m["id"] for m in a} == {m["id"] for m in b}
        # Ties may be ordered differently, but distances must be non-decreasing and equal pairwise.
        assert [m["distance"] for m in a] == pytest.approx([m["distance"] for m in b], abs=1e-5)
        for x, y in zip(a, b):
            assert x["distance"] == pytest.approx(y["distance"], abs=1e-5)
            if x["id"] == y["id"]:
                assert x["content"] == y["content"]


@needs_pgvector
def test_copy_script_moves_chroma_memory_into_pgvector(pg, tmp_path):
    import importlib.util
    from pathlib import Path

    from apps.core.pgvector_memory import PgVectorConversationMemory

    chroma_dir = tmp_path / "chroma"
    chroma = ApprovedConversationMemory(chroma_dir)
    chroma.save_approved_conversation(tenant_id="t1", workspace_id="w1", actor_user_id="u",
                                      record=_record("a", "Show attendance this month", memory_generation=2))
    chroma.save_approved_conversation(tenant_id="t2", workspace_id="w2", actor_user_id="u",
                                      record=_record("b", "Show confidential grades"))
    spec = importlib.util.spec_from_file_location(
        "copy_chroma_memory_to_pgvector", Path(__file__).resolve().parents[2] / "scripts" / "copy_chroma_memory_to_pgvector.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    dry = module.copy_chroma_to_pgvector(chroma_dir, engine=pg, dry_run=True)
    assert dry["read"] == 2 and dry["would_copy"] == 2
    stats = module.copy_chroma_to_pgvector(chroma_dir, engine=pg)
    assert stats == {"read": 2, "copied": 2, "skipped": 0}
    module.copy_chroma_to_pgvector(chroma_dir, engine=pg)  # idempotent

    pgm = PgVectorConversationMemory(pg)
    got = pgm.search_approved_conversations(tenant_id="t1", workspace_id="w1", query="attendance")
    assert [m["id"] for m in got] == ["a"] and got[0]["memory_generation"] == 2
    assert pgm.search_approved_conversations(tenant_id="t2", workspace_id="w1", query="attendance") == []
    with pg.connect() as connection:
        assert connection.scalar(text(f"SELECT COUNT(*) FROM {TABLE}")) == 2
    # Source Chroma data is untouched.
    assert chroma.search_approved_conversations(tenant_id="t1", workspace_id="w1", query="attendance")[0]["id"] == "a"


@needs_pgvector
def test_pgvector_cleanup_removes_old_generations_only(pg):
    from types import SimpleNamespace

    from apps.core.pgvector_memory import PgVectorConversationMemory
    from backend.models import MemoryGeneration

    pgm = PgVectorConversationMemory(pg)
    pgm.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u",
                                   record=_record("old", "Show attendance", memory_generation=0))
    pgm.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u",
                                   record=_record("other", "Show attendance", memory_generation=0))
    with database.SessionLocal() as db:
        db.add(MemoryGeneration(tenant_id="t", workspace_id="w", generation=1))
        db.commit()
    pgm.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u",
                                   record=_record("new", "Show attendance", memory_generation=1))
    pgm.save_approved_conversation(tenant_id="other-t", workspace_id="w", actor_user_id="u",
                                   record=_record("old", "Show attendance", memory_generation=0))

    done, _ = pgm.cleanup_deleted(SimpleNamespace(tenant_id="t", workspace_id="w", record_id=None, generation=0))
    assert done
    with pg.connect() as connection:
        rows = connection.execute(text(f"SELECT tenant_id, record_id FROM {TABLE} ORDER BY tenant_id, record_id")).all()
    assert [(r.tenant_id, r.record_id) for r in rows] == [("other-t", "old"), ("t", "new")]

    # Single-record intent does not delete a newer generation that reused the id.
    done, _ = pgm.cleanup_deleted(SimpleNamespace(tenant_id="t", workspace_id="w", record_id="new", generation=0))
    assert done
    assert [m["id"] for m in pgm.search_approved_conversations(tenant_id="t", workspace_id="w", query="attendance")] == ["new"]

PLAIN_PG_URL = os.getenv("TEST_PLAIN_POSTGRES_URL")


@pytest.mark.skipif(not PLAIN_PG_URL, reason="TEST_PLAIN_POSTGRES_URL not configured (PostgreSQL without pgvector)")
@pytest.mark.parametrize("backend", ["chroma", "pgvector"])
def test_migration_on_postgres_without_pgvector(backend, monkeypatch):
    from sqlalchemy.engine import make_url
    from sqlalchemy.schema import CreateSchema, DropSchema

    base = database.make_engine(PLAIN_PG_URL)
    with base.connect() as connection:
        if connection.scalar(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")):
            pytest.skip("this PostgreSQL has pgvector available")
    schema = "plain_" + uuid4().hex
    with base.begin() as connection:
        connection.execute(CreateSchema(schema))
    url = make_url(PLAIN_PG_URL).update_query_dict({"options": "-csearch_path=" + schema}).render_as_string(hide_password=False)
    original_url = database.engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("PUCHOO_MEMORY_BACKEND", backend)
    try:
        database.configure_database(url)
        database.init_db()
        config = database._alembic_config()
        command.stamp(config, "20261230_0021")
        if backend == "pgvector":
            with pytest.raises(Exception, match="pgvector"):
                command.upgrade(config, "head")
        else:
            command.upgrade(config, "head")
            assert TABLE not in inspect(database.engine).get_table_names()
            with database.engine.connect() as connection:
                assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "20270102_query_plan_usage"
    finally:
        database.configure_database(original_url)
        with base.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        base.dispose()


@needs_pgvector
def test_pgvector_store_creates_table_when_fresh_database_was_stamped(pg):
    from apps.core.pgvector_memory import PgVectorConversationMemory

    with pg.begin() as connection:
        connection.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
    memory = PgVectorConversationMemory(pg)
    assert TABLE in inspect(pg).get_table_names()
    memory.save_approved_conversation(tenant_id="t", workspace_id="w", actor_user_id="u",
                                      record=_record("a", "Show attendance"))
    assert [m["id"] for m in memory.search_approved_conversations(tenant_id="t", workspace_id="w", query="attendance")] == ["a"]
