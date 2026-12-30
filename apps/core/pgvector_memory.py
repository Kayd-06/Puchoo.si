"""Optional pgvector (PostgreSQL) store for approved conversation memory.

Same contract as the ChromaDB store in apps.core.chat_memory, including the
same local token-hash embeddings (64 dimensions). Every statement filters by
both tenant_id and workspace_id, and only rows with status 'approved' are read.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, text

from apps.core.pgvector_schema import TABLE, ensure_memory_table, vector_schema


def _vector_literal(values: list[float]) -> str:
    return "[" + ",".join(repr(float(value)) for value in values) + "]"


class PgVectorConversationMemory:
    """PostgreSQL + pgvector repository that requires tenant and workspace scope on every call."""

    def __init__(self, engine=None) -> None:
        from apps.core.chat_memory import ChatMemoryError

        if engine is None:
            from backend import database

            engine = database.engine
        if engine.dialect.name != "postgresql":
            raise ChatMemoryError("The pgvector memory backend needs a PostgreSQL DATABASE_URL.")
        self._engine = engine
        try:
            with engine.begin() as connection:
                ready = ensure_memory_table(connection)
        except ChatMemoryError:
            raise
        except Exception as exc:
            raise ChatMemoryError("Could not initialize approved conversation memory.") from exc
        if not ready:
            raise ChatMemoryError("The pgvector extension is not available in this PostgreSQL database.")
        with engine.connect() as connection:
            self._vector_schema = vector_schema(connection)

    # Reuse the Chroma helpers so both stores build identical documents and scope checks.
    @staticmethod
    def _helpers():
        from apps.core import chat_memory

        return chat_memory

    @property
    def _vt(self) -> str:
        return self._vector_schema + ".vector"

    @property
    def _vs(self) -> str:
        return self._vector_schema

    def _scope(self, tenant_id: str, workspace_id: str) -> dict[str, str]:
        cm = self._helpers()
        if not tenant_id or not workspace_id:
            raise cm.ChatMemoryError("Tenant and workspace scope are required for conversation memory.")
        return {"tenant_id": tenant_id, "workspace_id": workspace_id}

    def save_approved_conversation(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_user_id: str,
        record: dict[str, Any],
    ) -> None:
        cm = self._helpers()
        scope = self._scope(tenant_id, workspace_id)
        record_id = cm._compact_text(record.get("id"), 120)
        if not record_id:
            raise cm.ChatMemoryError("Approved conversation requires a record id.")
        question = cm._compact_text(record.get("question"))
        interpreted = cm._compact_text(record.get("interpreted_request"))
        planning_question = cm._compact_text(record.get("processing_question"))
        # Same rule as Chroma: the verifier summary can quote result values, so it is not stored.
        document = "\n".join(
            item
            for item in (
                f"Question: {question}" if question else "",
                f"Interpretation: {interpreted}" if interpreted else "",
                f"Planning question: {planning_question}" if planning_question else "",
            )
            if item
        )
        if not document:
            raise cm.ChatMemoryError("Approved conversation has no safe text to store.")
        params = {
            **scope,
            "record_id": record_id,
            "actor_user_id": cm._compact_text(actor_user_id, 120),
            "document": document,
            "created_at": cm._compact_text(record.get("executed_at") or record.get("created_at"), 64),
            "memory_generation": int(record.get("memory_generation", 0)),
            "embedding": _vector_literal(cm._embedding(document)),
        }
        try:
            with self._engine.begin() as connection:
                connection.execute(
                    text(
                        f"""
                        INSERT INTO {TABLE}
                            (tenant_id, workspace_id, record_id, actor_user_id, document,
                             created_at, status, memory_generation, embedding)
                        VALUES
                            (:tenant_id, :workspace_id, :record_id, :actor_user_id, :document,
                             :created_at, 'approved', :memory_generation, CAST(:embedding AS {self._vt}))
                        ON CONFLICT (tenant_id, workspace_id, record_id) DO UPDATE SET
                            actor_user_id = EXCLUDED.actor_user_id,
                            document = EXCLUDED.document,
                            created_at = EXCLUDED.created_at,
                            status = 'approved',
                            memory_generation = EXCLUDED.memory_generation,
                            embedding = EXCLUDED.embedding
                        """
                    ),
                    params,
                )
        except Exception as exc:
            raise cm.ChatMemoryError("Could not persist approved conversation memory.") from exc

    def search_approved_conversations(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        query: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Return only the caller's tenant/workspace matches, never cross-tenant results."""
        cm = self._helpers()
        scope = self._scope(tenant_id, workspace_id)
        clean_query = cm._compact_text(query)
        if not clean_query:
            return []
        try:
            with self._engine.connect() as connection:
                rows = connection.execute(
                    text(
                        f"""
                        SELECT record_id, document, created_at, memory_generation,
                               embedding OPERATOR({self._vs}.<->) CAST(:query AS {self._vt}) AS l2_distance
                        FROM {TABLE}
                        WHERE tenant_id = :tenant_id
                          AND workspace_id = :workspace_id
                          AND status = 'approved'
                        ORDER BY embedding OPERATOR({self._vs}.<->) CAST(:query AS {self._vt}), record_id
                        LIMIT :limit
                        """
                    ),
                    {**scope, "query": _vector_literal(cm._embedding(clean_query)), "limit": max(1, min(limit, 10))},
                ).all()
        except Exception as exc:
            raise cm.ChatMemoryError("Could not read approved conversation memory.") from exc
        # pgvector <-> is L2 distance; Chroma reports squared L2, which rag.py thresholds on.
        return [
            {
                "id": row.record_id,
                "content": row.document,
                "created_at": row.created_at or None,
                "distance": float(row.l2_distance) ** 2,
                "memory_generation": int(row.memory_generation or 0),
            }
            for row in rows
        ]

    def delete_workspace_memory(self, *, tenant_id: str, workspace_id: str) -> None:
        cm = self._helpers()
        scope = self._scope(tenant_id, workspace_id)
        try:
            with self._engine.begin() as connection:
                connection.execute(
                    text(f"DELETE FROM {TABLE} WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id"),
                    scope,
                )
        except Exception as exc:
            raise cm.ChatMemoryError("Could not clear approved conversation memory.") from exc

    def delete_approved_conversation(self, *, tenant_id: str, workspace_id: str, record_id: str) -> None:
        """Delete one approved conversation inside its tenant/workspace scope only."""
        cm = self._helpers()
        scope = self._scope(tenant_id, workspace_id)
        clean_record_id = cm._compact_text(record_id, 120)
        if not clean_record_id:
            raise cm.ChatMemoryError("Conversation memory requires a record id.")
        try:
            with self._engine.begin() as connection:
                connection.execute(
                    text(
                        f"DELETE FROM {TABLE} WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                        "AND record_id = :record_id"
                    ),
                    {**scope, "record_id": clean_record_id},
                )
        except Exception as exc:
            raise cm.ChatMemoryError("Could not delete approved conversation memory.") from exc

    def cleanup_deleted(self, intent) -> tuple[bool, int]:
        """Physically remove suppressed rows for one deletion intent (caller holds STATE_LOCK).

        Mirrors the Chroma cleanup: single-record intents remove that record only if
        its generation is not newer than the intent; bulk intents remove rows from
        older generations in batches of 200 and never touch the current generation.
        """
        cm = self._helpers()
        from backend import database
        from backend.memory_deletions import generation

        scope = self._scope(intent.tenant_id, intent.workspace_id)
        with self._engine.begin() as connection:
            if intent.record_id:
                connection.execute(
                    text(
                        f"DELETE FROM {TABLE} WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                        "AND record_id = :record_id AND memory_generation <= :generation"
                    ),
                    {**scope, "record_id": intent.record_id, "generation": int(intent.generation)},
                )
                return True, 0
            with database.SessionLocal() as db:
                current = generation(db, intent.tenant_id, intent.workspace_id)
            if current <= intent.generation:
                raise cm.ChatMemoryError("Deletion generation policy is unavailable.")
            rows = connection.execute(
                text(
                    f"SELECT record_id FROM {TABLE} WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                    "AND memory_generation <> :current ORDER BY record_id LIMIT 200"
                ),
                {**scope, "current": current},
            ).all()
            ids = [row.record_id for row in rows]
            if ids:
                connection.execute(
                    text(
                        f"DELETE FROM {TABLE} WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                        "AND memory_generation <> :current AND record_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {**scope, "current": current, "ids": ids},
                )
        return len(ids) < 200, 0
