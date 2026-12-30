"""Schema for the optional pgvector conversation memory table.

Shared by the Alembic migration and by the pgvector store, which creates the
table on first use when it is missing (for example on a fresh database that
was created from metadata and stamped at head, so migrations never ran).
"""

from __future__ import annotations

import logging
import os

import sqlalchemy as sa

logger = logging.getLogger(__name__)

TABLE = "conversation_memory_vectors"
EMBEDDING_DIMENSION = 64


def pgvector_requested() -> bool:
    return os.getenv("PUCHOO_MEMORY_BACKEND", "chroma").strip().lower() == "pgvector"


def vector_extension_ready(bind) -> bool:
    """True when the vector extension is installed or could be installed now."""
    if bind.execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar():
        return True
    if not bind.execute(sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).scalar():
        return False
    try:
        with bind.begin_nested():
            bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        return True
    except Exception as exc:  # e.g. the role is not allowed to create extensions
        logger.warning("pgvector memory: could not create the vector extension (%s).", type(exc).__name__)
        return bind.execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar() is not None


def vector_schema(bind) -> str:
    """Schema that holds the vector extension, so types work even if search_path omits it."""
    name = bind.execute(sa.text(
        "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'vector'"
    )).scalar()
    return '"' + str(name or "public").replace('"', '""') + '"'


def create_memory_table(bind) -> None:
    """Create the vector table and its indexes if they are missing (PostgreSQL with pgvector)."""
    vector_type = f"{vector_schema(bind)}.vector"
    ops = f"{vector_schema(bind)}.vector_l2_ops"
    if TABLE not in set(sa.inspect(bind).get_table_names()):
        bind.execute(sa.text(
            f"""
            CREATE TABLE {TABLE} (
                tenant_id VARCHAR(36) NOT NULL,
                workspace_id VARCHAR(100) NOT NULL,
                record_id VARCHAR(120) NOT NULL,
                actor_user_id VARCHAR(120),
                document TEXT NOT NULL,
                created_at VARCHAR(64),
                status VARCHAR(20) NOT NULL DEFAULT 'approved',
                memory_generation INTEGER NOT NULL DEFAULT 0,
                embedding {vector_type}({EMBEDDING_DIMENSION}) NOT NULL,
                PRIMARY KEY (tenant_id, workspace_id, record_id)
            )
            """
        ))
    bind.execute(sa.text(
        f"CREATE INDEX IF NOT EXISTS ix_conversation_memory_vectors_scope ON {TABLE} (tenant_id, workspace_id)"
    ))
    # Chroma ranks with squared L2 distance; L2 ordering is the same, so use vector_l2_ops.
    bind.execute(sa.text(
        f"CREATE INDEX IF NOT EXISTS ix_conversation_memory_vectors_embedding ON {TABLE} "
        f"USING hnsw (embedding {ops})"
    ))


def ensure_memory_table(bind) -> bool:
    """Make sure the table exists. Returns False when this database cannot host pgvector."""
    if bind.dialect.name != "postgresql":
        return False
    if TABLE in set(sa.inspect(bind).get_table_names()):
        return True
    if not vector_extension_ready(bind):
        return False
    create_memory_table(bind)
    return True
