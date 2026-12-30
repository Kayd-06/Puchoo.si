# pgvector conversation memory (optional)

By default, approved conversation memory is stored in local ChromaDB. This
feature adds a second option that stores the same memory in PostgreSQL using
the `pgvector` extension. ChromaDB stays the default, so nothing changes
unless you turn pgvector on.

## What stays the same

- Only approved conversations are stored, and only their safe text (question,
  interpretation, planning question). Result rows, SQL, and verifier summaries
  are never stored.
- Every read, write, and delete is limited to one tenant and one workspace.
- The same local token-hash embedding is used (64 numbers, no model download,
  nothing sent to an outside service). pgvector returns the same distances as
  ChromaDB, so the relevance cutoff in `apps/core/rag.py` behaves the same.
- Deleted history stays deleted: the durable deletion rules in
  `backend/memory_deletions.py` apply to both stores.

## Requirements

- PostgreSQL with the `pgvector` extension available (for example the
  `pgvector/pgvector:pg16` Docker image, or a managed PostgreSQL that offers
  `pgvector`).
- `DATABASE_URL` pointing at that PostgreSQL database.

## How to enable it

1. Run migrations as usual (`alembic upgrade head` or app startup). Migration
   `20261230_0019` creates the `conversation_memory_vectors` table and an HNSW
   index when the database is PostgreSQL and pgvector is available.
   - On SQLite it skips the table and logs a message.
   - On PostgreSQL without pgvector it skips the table and logs a message,
     unless `PUCHOO_MEMORY_BACKEND=pgvector` is set, in which case it fails
     loudly so the problem is noticed.
   - A fresh database created from scratch is stamped at head, so the
     migration does not run on it. In that case the pgvector store creates the
     same table the first time it is used.
2. If the app already has approved memory in ChromaDB, copy it once:

   ```bash
   python scripts/copy_chroma_memory_to_pgvector.py --dry-run
   python scripts/copy_chroma_memory_to_pgvector.py
   ```

   Use `--chroma PATH` if ChromaDB lives outside `CHROMA_PATH` / `.pucho/chroma`.
   The script only reads ChromaDB and can be run again safely.
3. Set `PUCHOO_MEMORY_BACKEND=pgvector` and restart the backend.
4. To go back, set `PUCHOO_MEMORY_BACKEND=chroma` (or remove it) and restart.
   Note that conversations saved while pgvector was on stay in PostgreSQL and
   are not copied back to ChromaDB.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `PUCHOO_MEMORY_BACKEND` | `chroma` | `chroma` or `pgvector` |
| `CHROMA_PATH` | `.pucho/chroma` | ChromaDB folder, also read by the copy script |
| `DATABASE_URL` | local SQLite | Must be PostgreSQL with pgvector for the pgvector backend |

## Tests

The pgvector tests run only when `TEST_PGVECTOR_POSTGRES_URL` points at a
disposable PostgreSQL with pgvector, and skip otherwise:

```bash
docker run -d --name pgvector -e POSTGRES_PASSWORD=pgtest_only -e POSTGRES_USER=pgtest -e POSTGRES_DB=puchoo_pgvector -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16
TEST_PGVECTOR_POSTGRES_URL=postgresql+psycopg://pgtest:pgtest_only@127.0.0.1:55432/puchoo_pgvector python -m pytest -q backend/tests/test_pgvector_memory.py
```

CI currently uses `postgres:17-alpine`, which does not include pgvector, so
those tests are skipped in CI until the CI Postgres service uses a
`pgvector/pgvector` image and sets `TEST_PGVECTOR_POSTGRES_URL`.

## Migration note

Open PRs #91 and #96 also add revision `0019`. Whichever lands later may need
its migration re-chained (new revision id and `down_revision`) at merge time.
