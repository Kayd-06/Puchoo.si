# Puchoo.si

Puchoo.si is a multilingual analytics workspace built with React and FastAPI. Users connect a data source, ask a question by typing or speaking, and receive results from guarded read-only SQL. The public landing page includes a product walkthrough, language and Sarvam AI sections, FAQs, and an interactive letterform footer.

**Submitting a question automatically runs guarded read-only SQL.** SQL inspection is available afterward through **View query**. No mandatory Run/Cancel or second approval UI is part of the normal flow. Verification is advisory: distinguish a verified result from a mismatch or unavailable verification.

## Requirements

- Python **3.11 or newer** and a virtual environment.
- Node.js **22 or newer**, with npm.
- SMTP access for account verification and recovery emails.
- Provider credentials for the features you enable; see [Configuration](#configuration).

Run commands from the repository root. CI currently checks Python 3.11 and Node.js 22.

## Local setup

### macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
npm ci --prefix frontend
```

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
npm ci --prefix frontend
```

Create `.env` only if it does not already exist; preserve existing local configuration. Set the required credentials in that uncommitted file. Never put provider keys in frontend variables or source files.

Open two terminals at the repository root:

```bash
# Terminal 1: FastAPI, http://127.0.0.1:8001
npm run dev:backend
```

```bash
# Terminal 2: Vite, http://localhost:5173
npm run dev:frontend
```

The backend launcher detects `.venv` or the legacy `venv` directory on Windows, macOS, and Linux. Without either environment, it falls back to `python` on Windows or `python3` on macOS/Linux. The authentication test command uses the same interpreter selection and accepts additional pytest arguments:

```bash
npm run test:auth
npm run test:auth -- -k workspace
```

Backend startup applies Alembic migrations. For a manual migration with the virtual environment activated:

```bash
python -m alembic -c backend/alembic.ini upgrade head
```

Open [localhost:5173](http://localhost:5173). Vite proxies `/api` to `127.0.0.1:8001`. Port 8001 keeps Puchoo separate from other FastAPI projects on port 8000. To use another port, set `PUCHOO_API_PORT` to the same value in both terminal sessions before starting the servers. Restart Vite after changing the port. Check backend health with:

```bash
curl http://127.0.0.1:8001/api/health
```

To create the frontend production bundle:

```bash
npm --prefix frontend run build
```

The output is `frontend/dist`. A production host must serve SPA routes and forward `/api` requests to FastAPI; the Vite development proxy is not a production proxy.

## Configuration

Use `.env.example` as the configuration inventory. Backend configuration reads the root `.env`, then `backend/.env`; the latter wins for duplicate file values. Existing process environment variables take precedence over both files.

| Settings                                                                  | Purpose                                                                                                                                                                                         |
| ------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PUCHOO_SQL_PROVIDER`                                                     | `deepseek` by default; also supports `local` and `claude`. The removed `groq` provider is rejected.                                                                                             |
| `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL`, `DEEPSEEK_PLANNER_MODEL`            | Default hosted SQL generation/planning. The example model is `deepseek-flash`.                                                                                                                  |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_VERIFIER_MODEL`                           | Independent verification when configured. Otherwise verification falls back to DeepSeek, with optional `DEEPSEEK_VERIFIER_MODEL`.                                                               |
| `LOCAL_SQL_MODEL_URL`, `LOCAL_SQL_MODEL_NAME`, `LOCAL_SQL_REQUEST_STYLE`  | Local OpenAI-compatible model endpoint when `PUCHOO_SQL_PROVIDER=local`. Additional attempt, token, and schema limits are in `.env.example`.                                                    |
| `GNANI_API_KEY`                                                           | Gnani/Vachana speech transcription and spoken answers.                                                                                                                                          |
| `SARVAM_API_KEY`, `SARVAM_TRANSLATION_MODEL`                              | Text translation: questions to English, then answer text, labels, and cells back to the selected language. Sarvam does not handle speech.                                                       |
| `DATABASE_URL`                                                            | Application accounts, workspace metadata, and history. Defaults to SQLite at `backend/puchoo_auth.db`; PostgreSQL is also supported.                                                            |
| `FRONTEND_ORIGINS`                                                        | Allowed frontend origins; local defaults include `localhost:5173` and `127.0.0.1:5173`.                                                                                                         |
| `JWT_ISSUER`                                                              | JWT issuer; defaults to `puchoo.si`. Changing it invalidates existing session cookies.                                                                                                          |
| `SESSION_SECRET`, `OTP_SECRET`                                            | Session signing and OTP protection. Replace all shipped placeholders.                                                                                                                           |
| `ENVIRONMENT`, `COOKIE_SECURE`                                            | Production requires `ENVIRONMENT=production`, `COOKIE_SECURE=true`, HTTPS, and non-default secrets.                                                                                             |
| `SMTP_SERVER`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` | Delivery of signup/login verification and recovery emails. Set an authorized `SMTP_FROM` mailbox unless `SMTP_USERNAME` is already a mailbox; there is no hardcoded fallback sender domain.     |
| `SMTP_USE_TLS`, `SMTP_USE_SSL`                                            | STARTTLS (usually port 587) or implicit TLS (usually 465); enable only one. TLS validates certificates and server identity.                                                                     |
| `ALLOWED_DB_HOSTS`                                                        | Explicitly allowed private/loopback database destinations. Leave empty unless intentionally connecting to one.                                                                                  |
| `DB_SSL_REQUIRED`, `DB_SSL_ROOT_CERT`, `DB_SSL_CA`                        | Workspace database TLS and trusted CA bundles. PostgreSQL uses hostname-verifying `verify-full`; legacy accepted `DB_SSL_MODE` values normalize to it. MySQL verifies certificate identity too. |

A selected hosted SQL provider without its required credentials returns a configuration error for model-dependent questions. English typed questions do not need the speech/translation providers. Non-English queries need translation configured; voice and spoken playback need Gnani.

Analytics requests use disclosed defaults for routine sales metrics, active customers, and calendar periods. Vague rankings ("best region"), vague performance wording ("doing well") and comparisons without a baseline still ask a follow-up with choice buttons. Several separate questions sent together run as separate analyses. Relative dates use the server reference date in Asia/Kolkata. The planner can return a complete answer, an explicitly labeled partial answer with omitted inputs, or a direct explanation that the data cannot support an answer. Missing campaign attribution, refunds, or policy rules are never fabricated. Essential institution-specific rules may still require clarification.

### Data flow and persistence

- The configured SQL model receives the question and a selected schema summary. Verification can send SQL and up to 50 result rows to the verifier provider.
- Gnani receives recorded audio or answer text requested for playback. Sarvam receives text requested for translation.
- Persistent Chroma memory stores scoped question/interpretation/verification context, excluding result rows, generated SQL, connection strings, and secrets. Retrieval is filtered by tenant and workspace; it remains untrusted background for fresh queries.
- Relational history and browser chat state can retain displayed results. Clearing the visible chat and deleting saved history are separate actions.
- Server database credentials remain in process memory; server sources require reconnection after restart.
- Runtime state lives under configured paths, including the application database and `.pucho`. Keep these private and outside the served frontend directory.

## Optional Redis cache and background worker

By default, Puchoo.si keeps workspace schemas and repeated query answers in the memory of one process. To share this cache between processes, set `PUCHOO_REDIS_URL` in the environment and restart the API:

```bash
export PUCHOO_REDIS_URL=redis://localhost:6379/0
```

`PUCHOO_REDIS_URL` is the preferred setting. `REDIS_URL` is used only when `PUCHOO_REDIS_URL` is not set. If neither is set, the application behaves as before. `PUCHOO_CACHE_ENABLED=off` still turns the caches off.

Redis stores cache values as JSON with the existing schema and query time limits. The cache-wide `clear()` operation removes only Puchoo.si cache keys. If Redis is unavailable at startup, the API logs a warning and uses memory instead. If Redis fails while the API is running, that cache also switches to memory and stays there until the API restarts, so API requests can continue.

Processes share cached data and invalidation only when they all use the same Redis database. Redis keeps a change counter for each workspace, and invalidating a workspace updates that counter and removes its cached entries. Reading a workspace's change counter records which tenant owns the workspace, and each stored entry records it too, so another process can invalidate a workspace even when it was not given a tenant id and the first process has not stored a result yet. If no tenant id is given and no process has recorded that workspace, Redis cannot know which tenant to invalidate; pass the tenant id when possible.

If Redis is down when a workspace changes, the change may not reach the shared cache. Other processes can then keep older shared entries until their time limit ends. The two application callers usually pass the tenant id, but one of them can omit it when the workspace is not loaded in its process.

Sharing this cache does not share uploaded files, user sessions, or other application state. Keep running one API worker as described under [Backup and recovery](#backup-and-recovery). Do not expose Redis to the public internet. The cache can contain schema text and query answers, so use authentication and TLS for any Redis server outside your machine. Do not enable an eviction policy that deletes keys without an expiry, because the change counters and queued jobs have no expiry.

### Background worker

`apps.core.jobs.enqueue(job_type, payload)` adds a JSON job to the Redis list `puchoo:jobs`. Without Redis, or when Redis cannot be reached, the same registered handler runs immediately in the calling process. Only a harmless `ping` handler is registered by default.

```bash
python -m apps.core.jobs            # keep processing jobs
python -m apps.core.jobs --ping     # send a test ping job
python -m apps.core.jobs --burst    # process waiting jobs, then exit
```

To add a job type, register a handler with `@register("name")` in `apps/core/jobs.py`, or import the module that registers it there, so both the API and the worker know about it. The queue processes jobs in first-in, first-out order. A failed job is logged by error type and is not retried. If a worker stops in the middle of a job, that job is lost.

File uploads, Tally imports, and other API requests do not use this queue. Uploads remain synchronous because they return the workspace immediately, and sessions are kept in a single process.

### Local Docker Compose

Start an optional local Redis server and worker from the repository root:

```bash
docker compose -f docker-compose.redis.yml up
```

Redis is available only on `127.0.0.1:6379` and keeps its data in a Docker volume. To run the API on your machine with this Redis server, set `PUCHOO_REDIS_URL=redis://localhost:6379/0`. The Compose worker installs a minimal set of packages each time it starts. Install the full requirements for the worker if your own handlers need them. To start only Redis:

```bash
docker compose -f docker-compose.redis.yml up -d redis
```

Stop these local services with `docker compose -f docker-compose.redis.yml down`.

## Responsive interface

Phone and tablet layouts below 1024px use a workspace drawer for navigation and active-source switching. Larger screens retain the sidebar. Account forms, settings, source connections, and results reflow for narrow screens; wide query tables scroll within their result cards. Touch controls, keyboard focus handling, and safe-area spacing support compact devices without changing role permissions.

## Accounts and roles

Signup and login use email verification before opening an authenticated session. Sessions use signed JWTs in HttpOnly cookies with server-side revocation; the frontend does not store session tokens in local storage. State-changing requests require the CSRF cookie/header pair. API authorization remains authoritative regardless of UI visibility.

| Role          | Access                                                                                                           |
| ------------- | ---------------------------------------------------------------------------------------------------------------- |
| Owner / admin | Manage data sources, guardrails, invite codes and members; ask questions and review history.                     |
| Editor        | Ask questions, inspect SQL/results, and review shared history; cannot upload or administer data sources/members. |
| Viewer        | Review shared history/results and manage their own account; cannot submit queries or administer sources.         |

Foreign-tenant workspace resources return 404; insufficient same-tenant permissions return 403. Invalid or absent sessions return 401.

## Data sources and execution limits

Upload **CSV or XLSX** files, or connect a supported PostgreSQL/MySQL server. XLS and arbitrary SQLite database uploads are unsupported; export those tables as CSV/XLSX first. Only owners/admins can upload or manage sources. Tabular imports produce managed private SQLite datasets.

Uploads are grouped by **company**. A company is one data source with one table per file, so a single question can use the sales register, ledgers and stock list together. You can choose up to 10 files at once: each file gets its own preview (Tally checks, header-row picker or plain table), you can cancel any of them, and the rest are saved into the chosen company or a new one. Files that fail are listed with the reason and do not stop the others. Adding files never deletes or replaces what is already in the company. When you upload, pick an existing company or "+ New company". Uploading the same Tally report for a new period adds rows to its table (duplicate vouchers are skipped); a different report becomes a new table. If the report header names a different company, you are asked to confirm first. Settings lists the files in the active company (rows, period, date added) and lets owners and admins replace or remove one file, or move another uploaded source into the company.

| Setting                              | Default / hard ceiling                                                |
| ------------------------------------ | --------------------------------------------------------------------- |
| `UPLOAD_MAX_FILES`                   | 10 files at once (can be lowered, not raised)                         |
| `UPLOAD_MAX_BYTES`                   | 26,214,400 bytes per file (25 MiB)                                    |
| `UPLOAD_XLSX_MAX_UNCOMPRESSED_BYTES` | 33,554,432 bytes (32 MiB)                                             |
| `UPLOAD_XLSX_MAX_COMPRESSION_RATIO`  | 100                                                                   |
| `UPLOAD_MAX_SHEETS`                  | 50                                                                    |
| `UPLOAD_MAX_ROWS`                    | 1,000,000 per sheet/CSV                                               |
| `UPLOAD_MAX_COLUMNS`                 | 500                                                                   |
| `UPLOAD_MAX_CELLS`                   | 250,000 across all sheets/files                                       |
| `QUERY_STATEMENT_TIMEOUT_SECONDS`    | 15 seconds; workspace settings can only lower the configured ceiling  |
| `QUERY_MAX_ROWS`                     | 5,000 returned rows; capped results are flagged as truncated          |
| `PENDING_QUERY_TTL_SECONDS`          | 600 seconds; the UI normally consumes the execution token immediately |

Upload configuration can lower, but cannot raise, the parser's hard safety ceilings. Preflight checks reject oversized/unsupported content before full frame allocation.

SQLGlot validates read-only statements, functions, tables, and columns. System catalogs, writes, executable comments, and unsafe functions are rejected. Execution tokens bind the SQL to the authenticated actor, tenant, and workspace and are single-use. Failed queries may receive one guarded correction only when safety and semantic-preservation checks succeed.

Use dedicated read-only database accounts with access only to the intended tables. PostgreSQL, MySQL/MariaDB, and managed SQLite execution also enforce read-only modes, timeouts, and result limits.

## Backup and recovery

Run **one API process/worker**. Multi-process cache/state coordination and deployment recovery require separate validation.

The included offline backup supports a **SQLite application database**, its authority/deletion state, referenced managed uploaded SQLite datasets, and the paired Chroma directory. It excludes `.env`, server credentials, unreferenced uploads, and PostgreSQL servers. PostgreSQL authority requires a separately validated backup procedure.

Stop **all API, indexing, and maintenance writers** before creating a snapshot. Use the actual configured database, Chroma, and upload paths, with a trusted private backup destination outside the repository/web root:

```bash
python -m scripts.create_backup --database /srv/puchoo/auth.db \
  --chroma /srv/puchoo/chroma --uploads /srv/puchoo/uploads \
  --destination /secure/backups/2026-11-10T180000 --writers-stopped
```

Before restoring, reconcile the newest deletion/privacy ledger with the snapshot. Older snapshots cannot know about later deletions. The acknowledgement below records an operator review; it does not perform reconciliation. If evidence is unavailable, keep restored data offline until privacy review and any necessary purge/rebuild are complete.

```bash
python -m scripts.restore_latest_backup --backup-dir /secure/backups \
  --destination /srv/recovery/reviewed-2026-11-10 --acknowledge-privacy-review
```

The restore destination must not exist. Only versioned manifested snapshots qualify; corrupt latest snapshots do not silently fall back. After a successful restore, configure `DATABASE_URL` for `destination/auth.db`, `CHROMA_PATH` for `destination/chroma`, and `PUCHOO_UPLOAD_DIRECTORY` for `destination/datasets`. Verify startup, accounts, source scope, history, and deletion suppression before reconnecting users. Reconnect server sources manually.

Keep backups private, encrypted, access-controlled, and subject to a retention policy. Never delete a `.maintenance.lock` sidecar while a writer or backup may hold it; it can invalidate process coordination.

## Testing and repository layout

With the Python virtual environment activated:

```bash
python -m pytest -q
npm --prefix frontend test -- --run
npm --prefix frontend run lint
npm --prefix frontend run build
npm --prefix frontend run format:check
```

Some integration tests require the `TEST_AUTH_POSTGRES_URL` / `TEST_PERSISTENCE_POSTGRES_URL` variables and a disposable PostgreSQL database. TLS fixtures require OpenSSL and permission to bind loopback listeners. Tests use synthetic credentials; do not point fixtures at production services.

CI runs migration checks, Python tests, frontend tests/lint/build/formatting, and dependency audits. It currently retains documented Chroma HTTP-server advisory exceptions in `.github/workflows/ci.yml`; review those before release. Automated checks do not replace real-provider, mobile, deployment, or recovery validation.

| Path                      | Purpose                                                                               |
| ------------------------- | ------------------------------------------------------------------------------------- |
| `frontend/`               | React/Vite landing page, accounts, analytics UI, component tests, and assets.         |
| `backend/`                | FastAPI application, authentication, persistence, migrations, and integration tests.  |
| `apps/api/`, `apps/core/` | Product routes, query planning/execution, providers, guardrails, and memory.          |
| `tests/unit/`             | Python regression coverage for core logic and operational scripts.                    |
| `scripts/`                | Backend launcher, migrations, offline backup/restore, and Linux upload-budget probes. |
| `.github/`                | CI and dependency-update configuration.                                               |

Generated verification output under `reports/`, Python caches, dependencies, local environment files, and runtime data are ignored by Git. This README is the repository's consolidated setup and maintenance guide.

The presentation/video script is [gnani_script.md](gnani_script.md). Keep this file during repository cleanups.

## Review a spreadsheet and share a summary

1. Sign in as an owner or admin. In Connect, select [the synthetic sales example](tests/fixtures/sales-review.csv) and choose Create company.
2. Review the eight rows before saving. The final day has sales of 55 against a seven-day average of 100, so expect a 45% drop alert. Select the city correction and import. The original CSV stays unchanged.
3. Choose Ask your data, select “Show total sales by product” and run the question. Expect Pen with sales of 755. The suggestions use the current table and column names. Selecting one only fills the input.
4. Choose Share report. Check the verification status, remove any sensitive information, then copy or save the edited summary as a PDF. Opening WhatsApp sends the draft text to WhatsApp in a URL that may appear in browser history. Sending to a recipient is a separate step.

Plain CSV and XLSX previews check up to 25,000 rows per sheet and 300,000 cells per file. A partial check shows its coverage and offers no changes or business alerts. Each fully checked sheet offers up to 24 corrections for duplicate rows and case or spacing variants. Missing entries, repeated IDs and unrecognised dates are flagged for manual review. Dates are interpreted year-first or day-first. Tally reports and custom-header layouts retain their separate previews.

Alerts are import-time checks. Sales, revenue or refund totals must differ by at least 40% from the previous seven recorded days' average. Attendance below 60% is counted by record. The app does not infer unique students or monitor the source in the background.

## Choose a SQL model

When `PUCHOO_QUERY_PLANS_ENABLED` is false or unset, Ask Data offers a choice between Qwen2.5 Coder on the backend server and DeepSeek. The picker starts on the server default from `PUCHOO_SQL_PROVIDER` (DeepSeek unless configured otherwise). Until you choose a model, the browser does not send one, so the server keeps that default. If the server default is Claude, the picker also offers a Server default (Claude) option. Both choices use the same read-only query checks. If a provider is unavailable, select the other model and retry. Qwen uses `PUCHOO_FREE_MODEL_URL` and `PUCHOO_FREE_MODEL_NAME`, then `LOCAL_SQL_MODEL_URL` and `LOCAL_SQL_MODEL_NAME`, and otherwise Ollama at `http://127.0.0.1:11434/v1/chat/completions` with `qwen2.5-coder:7b`. That endpoint is on the backend server, not the user's computer. DeepSeek requires `DEEPSEEK_API_KEY` on the backend.

Run `npm run dev:ollama` to start the local service, or `npm run dev:ollama -- list` to list installed models. The command uses the checkout’s `.pucho/ollama/ollama-ssd` launcher if present and otherwise finds Ollama on your PATH. Set `PUCHOO_OLLAMA_BIN` if you use a different location.

## Free and paid SQL model plans

Enable the plan split with `PUCHOO_QUERY_PLANS_ENABLED=true` in the backend environment. Start Ollama on the backend host and run `ollama pull qwen2.5-coder:7b` to make the default free model available. If Ollama runs on another machine, set `PUCHOO_FREE_MODEL_URL` to its private OpenAI-compatible chat endpoint. Model hosting is separate from the frontend.

Every account starts on Free when plan routing is enabled. Free has 500 submitted questions per account per UTC day by default. Set `PUCHOO_FREE_DAILY_QUERIES` to adjust this cap. A question that produces SQL counts once, including failed model attempts. A clarification prompt is not charged; the follow-up that produces SQL counts as that one question. Questions rejected before SQL generation, such as an unprocessable question, are not charged. Automatic SQL retries and repairs are included in the original submission. Automatic SQL retries and repairs are included in the original submission.

To grant Paid access, add the account ID to the comma-separated `PUCHOO_PAID_USER_IDS` backend setting and configure `DEEPSEEK_API_KEY`. Team members inherit the plan of their organization owner, so listing the owner is enough for that organization. The signed-in account ID is available as `id` in `GET /api/v1/auth/me`. Restart the API after configuration changes. Billing and self-service upgrades require a separate integration. Normal rate limits still apply to Paid.

Both plans use the existing read-only SQL guardrails. Free SQL requests never fall back to DeepSeek, and free results skip hosted AI verification. Paid uses DeepSeek when SQL generation or independent verification needs a model. Schema-based answers can run without a model on either plan. Voice and translation use their existing services when requested.

### Qwen spreadsheet accuracy

Qwen proposes SQL for tabular uploads such as CSV and XLSX. Puchoo validates the SQL and builds the answer from the rows the database returns. For spreadsheet uploads, Puchoo also checks for hard-coded answers and common errors in simple totals, including when the server default model is used. If the model still cannot produce an acceptable query after its bounded retries, Puchoo asks for a clearer question or reports that it could not build an answer. These checks cover specific errors. Review the query and use independently calculated answers to evaluate new workloads.

The free model defaults to `qwen2.5-coder:7b`. To compare the larger version on a host with spare memory, pull `qwen2.5-coder:14b` with Ollama and set `PUCHOO_FREE_MODEL_NAME=qwen2.5-coder:14b`. Check both query accuracy and latency before switching a shared deployment.

For a short Apple Silicon LoRA experiment, install MLX-LM in an isolated environment and generate a synthetic dataset. The generator keeps validation and test schemas separate from training and reads no customer files.

```bash
PYTHONPATH=. python scripts/prepare-qwen-sql-training.py /tmp/puchoo-qwen-data
mlx_lm.lora --model mlx-community/Qwen2.5-Coder-7B-Instruct-4bit \
  --data /tmp/puchoo-qwen-data --train --mask-prompt --num-layers 4 \
  --batch-size 1 --iters 16 --max-seq-length 2048 --adapter-path /tmp/puchoo-qwen-adapter
```

Use an environment with MLX-LM and Puchoo's SQL parser installed to compare the base checkpoint and the adapter on held-out tables. Run the same command twice and add `--adapter /tmp/puchoo-qwen-adapter` on the second run. It checks returned rows against known SQL results and counts incorrect and blocked answers separately.

```bash
PYTHONPATH=. python scripts/prepare-qwen-sql-training.py /tmp/puchoo-qwen-data \
  --model mlx-community/Qwen2.5-Coder-7B-Instruct-4bit
```

Treat the small dataset as a training and evaluation smoke test. Before serving an adapter, validate it on independently reviewed examples covering your formats, joins, date ranges and missing-data cases.
