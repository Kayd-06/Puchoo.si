"""Add the optional pgvector table for approved conversation memory.

The table is only used when PUCHOO_MEMORY_BACKEND=pgvector. ChromaDB stays the
default, so this migration must never break a database that cannot host
pgvector (SQLite, or PostgreSQL without the extension installed).

Choice: the migration is gated on the database, not on the setting.
- SQLite: skip with a log message.
- PostgreSQL where the vector extension is neither installed nor installable,
  or where this role may not create it: skip with a log message, unless
  PUCHOO_MEMORY_BACKEND=pgvector, in which case fail loudly because the
  operator asked for pgvector and it cannot work.
- PostgreSQL with pgvector: CREATE EXTENSION IF NOT EXISTS vector and create
  the table.

Gating on the setting instead would mean a later switch to pgvector needs the
migration to be re-run, which Alembic will not do once the revision is stamped.
As a second safety net, the pgvector store creates the same table on first use
if it is missing (for example on a fresh database that was stamped at head).
"""

import logging
import os

from alembic import op

from apps.core.pgvector_schema import TABLE, create_memory_table, pgvector_requested, vector_extension_ready

revision = "20261230_0019"
down_revision = "20261121_0018"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.pgvector_memory")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        logger.info("pgvector memory: skipping vector table on %s (only PostgreSQL supports pgvector).", bind.dialect.name)
        return
    if not vector_extension_ready(bind):
        if pgvector_requested():
            raise RuntimeError(
                "PUCHOO_MEMORY_BACKEND=pgvector but the pgvector extension is not available in this PostgreSQL database."
            )
        logger.info("pgvector memory: pgvector extension not available; skipping vector table (ChromaDB stays in use).")
        return
    create_memory_table(bind)


def downgrade():
    bind = op.get_bind()
    import sqlalchemy as sa

    if TABLE in set(sa.inspect(bind).get_table_names()):
        op.drop_table(TABLE)
    # The vector extension is left installed; other tables may use it.
