"""One-off copy of approved ChromaDB conversation memory into pgvector.

Reads the existing Chroma collection and upserts every scoped record into the
PostgreSQL pgvector table. Chroma is only read, never changed. Embeddings are
recomputed with the same local token-hash embedding the app uses today.

Usage (DATABASE_URL must point at the PostgreSQL database):
    python scripts/copy_chroma_memory_to_pgvector.py [--chroma PATH] [--dry-run]

Safe to run more than once: rows are upserted by (tenant, workspace, record id).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def copy_chroma_to_pgvector(chroma_path: Path | str | None = None, *, engine=None, dry_run: bool = False) -> dict[str, int]:
    import chromadb
    from chromadb.config import Settings

    from apps.core.chat_memory import COLLECTION_NAME, DEFAULT_CHROMA_PATH, _embedding
    from apps.core.pgvector_memory import PgVectorConversationMemory, _vector_literal
    from apps.core.pgvector_schema import TABLE, vector_schema
    from sqlalchemy import text

    directory = Path(chroma_path or os.getenv("CHROMA_PATH", DEFAULT_CHROMA_PATH))
    stats = {"read": 0, "copied": 0, "skipped": 0}
    if not directory.exists():
        return stats
    client = chromadb.PersistentClient(path=str(directory), settings=Settings(anonymized_telemetry=False))
    try:
        collection = client.get_collection(COLLECTION_NAME)
    except Exception:
        return stats
    data = collection.get(include=["documents", "metadatas"])
    ids = data.get("ids") or []
    documents = data.get("documents") or []
    metadatas = data.get("metadatas") or []

    rows = []
    for record_id, document, metadata in zip(ids, documents, metadatas):
        stats["read"] += 1
        metadata = metadata or {}
        tenant_id = metadata.get("tenant_id")
        workspace_id = metadata.get("workspace_id")
        status = metadata.get("status", "approved")
        if not tenant_id or not workspace_id or not record_id or not document or status != "approved":
            stats["skipped"] += 1
            continue
        rows.append({
            "tenant_id": str(tenant_id),
            "workspace_id": str(workspace_id),
            "record_id": str(record_id)[:120],
            "actor_user_id": str(metadata.get("actor_user_id") or "")[:120],
            "document": document,
            "created_at": str(metadata.get("created_at") or "")[:64],
            "memory_generation": int(metadata.get("memory_generation", 0) or 0),
            "embedding": _vector_literal(_embedding(document)),
        })

    if dry_run:
        stats["copied"] = 0
        stats["would_copy"] = len(rows)
        return stats

    if engine is None:
        from backend import database

        engine = database.engine
    PgVectorConversationMemory(engine)  # checks PostgreSQL + pgvector and creates the table if missing
    statement = text(
        f"""
        INSERT INTO {TABLE}
            (tenant_id, workspace_id, record_id, actor_user_id, document,
             created_at, status, memory_generation, embedding)
        VALUES
            (:tenant_id, :workspace_id, :record_id, :actor_user_id, :document,
             :created_at, 'approved', :memory_generation, CAST(:embedding AS vector))
        ON CONFLICT (tenant_id, workspace_id, record_id) DO UPDATE SET
            actor_user_id = EXCLUDED.actor_user_id,
            document = EXCLUDED.document,
            created_at = EXCLUDED.created_at,
            status = 'approved',
            memory_generation = EXCLUDED.memory_generation,
            embedding = EXCLUDED.embedding
        """
    )
    with engine.begin() as connection:
        statement = text(statement.text.replace("AS vector)", f"AS {vector_schema(connection)}.vector)"))
        for row in rows:
            connection.execute(statement, row)
            stats["copied"] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chroma", type=Path, default=None, help="Chroma directory (default: CHROMA_PATH or .pucho/chroma)")
    parser.add_argument("--dry-run", action="store_true", help="Count what would be copied without writing")
    args = parser.parse_args()
    stats = copy_chroma_to_pgvector(args.chroma, dry_run=args.dry_run)
    print(
        "Chroma records read: {read}, copied to pgvector: {copied}, skipped (missing scope or not approved): {skipped}".format(**stats)
        + (f", would copy: {stats['would_copy']}" if "would_copy" in stats else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
