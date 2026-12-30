# Known-answer accuracy benchmark

This folder holds a fixed set of 40 questions with known correct answers, so
Puchoo.si's text-to-SQL accuracy can be measured the same way after every
change.

## What is inside

- `datasets/shop/*.csv`: synthetic shop data (customers, products, sales
  invoices, invoice items, payments, expenses).
- `datasets/school/*.csv`: synthetic school data (students, marks, attendance,
  fees). Grades are stored as `Grade 8`, `Grade 9` and `Grade 10`.
- `build_fixtures.py`: writes the CSV files and builds one SQLite database per
  dataset in a temporary folder. The databases are rebuilt on every run, so
  nothing depends on local state.
- `cases.json`: the 40 benchmark cases. Each case has an id, dataset, category,
  question and expected behavior (`answer`, `clarification` or `unavailable`).
  Answer cases also store the verified reference SQL, its column names and the
  expected rows.
- `run_benchmark.py`: the runner.

All names, amounts and dates are invented. No real or Tally data is used.

Categories: simple lookups, filters, aggregations, joins, date windows,
Indian and school synonyms (for example "class 10", "std 10", "clients"),
ambiguous questions that should get a clarifying question, and out-of-scope or
missing-data questions that should be refused or reported as unavailable.

## Offline mode (no model, no API calls)

```bash
python -m benchmarks.run_benchmark --mode offline
# or
python scripts/run_accuracy_benchmark.py --mode offline
```

Offline mode checks the benchmark itself:

- every reference SQL query passes the read-only guardrails in
  `apps/core/guardrails.py` (including the schema allowlist) and runs on the
  synthetic SQLite database;
- the result columns and rows match the stored expected output exactly;
- every clarification case is still detected as needing clarification by the
  app's deterministic clarification rules;
- every unavailable case is not mistaken for a clarification, and the output
  notes whether it is blocked as off topic, reported as a missing concept, or
  left to the planner or model.

It finishes in well under a second and exits with code 1 if any case fails.
`tests/unit/test_accuracy_benchmark.py` runs the same checks inside `pytest`,
so a broken benchmark case fails CI.

## Live mode (scores the configured SQL model)

```bash
python -m benchmarks.run_benchmark --mode live
python -m benchmarks.run_benchmark --mode live --show-sql --json-out /tmp/benchmark.json
python -m benchmarks.run_benchmark --mode live --min-accuracy 80
```

Live mode uses the SQL model configured in the environment, the same way the
API does (`PUCHOO_SQL_PROVIDER`, default DeepSeek, with its API key in the
backend `.env`). It sends each question through the same generation steps as
the query API: scope check, clarifications, deterministic report SQL, the
planner for complex questions, SQL generation with bounded repair, and
guardrail validation. The proposed SQL is then run read-only on the synthetic
database. Chat-memory retrieval is skipped, and the separate approval and
verifier steps are not scored.

Scoring:

- answer cases pass when a query is proposed and every expected value appears
  in the matching result row (column names, column order and extra columns
  such as ids are ignored; numbers are compared to 2 decimal places);
- clarification cases pass when the app asks a clarifying question;
- unavailable cases pass when the app refuses or reports the answer as
  unavailable.

The report prints each case, accuracy %, a pass/fail breakdown by category,
and latency (total, median and max). Live mode exits with code 0 unless
`--min-accuracy` is set and the score is lower. Live mode calls the model, so
it can cost API credits and is not run in CI.

## Changing the data or cases

Edit the data in `build_fixtures.py`, then run
`python -m benchmarks.build_fixtures --write-csv` to refresh the CSV files.
After changing data, recompute the expected rows for affected cases and update
`cases.json`, then run offline mode to confirm everything still matches.
