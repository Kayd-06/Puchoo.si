"""Known-answer accuracy benchmark runner for Puchoo.si.

Offline mode (default) checks the benchmark itself: every reference SQL query
must pass the read-only guardrails, run on the synthetic SQLite databases, and
return exactly the stored expected rows. It makes no network or model calls.

Live mode sends every benchmark question through the same generation steps the
API uses, with the SQL model configured in the environment, and scores the
answers against the known results.

Examples:
    python -m benchmarks.run_benchmark --mode offline
    python -m benchmarks.run_benchmark --mode live
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchmarks.build_fixtures import DATASETS, build_all

BENCHMARK_DIR = Path(__file__).resolve().parent
CASES_PATH = BENCHMARK_DIR / "cases.json"
CATEGORIES = (
    "lookup", "filter", "aggregation", "join", "date_window", "synonym", "clarification", "unavailable",
)
BEHAVIORS = ("answer", "clarification", "unavailable")
EXPECTED_CASE_COUNT = 40


@dataclass
class CaseResult:
    case_id: str
    category: str
    dataset: str
    passed: bool
    detail: str = ""
    latency_ms: float = 0.0
    observed_behavior: str = ""
    sql: str = ""


@dataclass
class BenchmarkReport:
    mode: str
    results: list[CaseResult] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for item in self.results if item.passed)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def accuracy(self) -> float:
        return 100.0 * self.passed / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.total > 0 and self.passed == self.total


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload["cases"] if isinstance(payload, dict) else payload
    if not isinstance(cases, list):
        raise ValueError("Benchmark cases file must contain a list of cases.")
    return cases


def validate_case_definitions(cases: list[dict[str, Any]]) -> list[str]:
    """Return structural problems with the case list (empty when it is valid)."""

    problems: list[str] = []
    if len(cases) != EXPECTED_CASE_COUNT:
        problems.append(f"expected {EXPECTED_CASE_COUNT} cases, found {len(cases)}")
    ids = [case.get("id") for case in cases]
    duplicates = [case_id for case_id, count in Counter(ids).items() if count > 1]
    if duplicates:
        problems.append(f"duplicate case ids: {', '.join(map(str, duplicates))}")
    for case in cases:
        case_id = case.get("id", "?")
        if case.get("dataset") not in DATASETS:
            problems.append(f"{case_id}: unknown dataset {case.get('dataset')!r}")
        if case.get("category") not in CATEGORIES:
            problems.append(f"{case_id}: unknown category {case.get('category')!r}")
        behavior = case.get("expected_behavior")
        if behavior not in BEHAVIORS:
            problems.append(f"{case_id}: unknown expected behavior {behavior!r}")
        if not str(case.get("question", "")).strip():
            problems.append(f"{case_id}: empty question")
        if behavior == "answer":
            if not str(case.get("reference_sql") or "").strip():
                problems.append(f"{case_id}: answer case has no reference SQL")
            if not isinstance(case.get("expected_rows"), list) or not case.get("expected_columns"):
                problems.append(f"{case_id}: answer case has no expected output")
        elif case.get("reference_sql"):
            problems.append(f"{case_id}: {behavior} case should not carry reference SQL")
    missing = [category for category in CATEGORIES if category not in {case.get("category") for case in cases}]
    if missing:
        problems.append("missing categories: " + ", ".join(missing))
    return problems


def normalize_value(value: Any) -> Any:
    """Make numbers comparable across int/float/Decimal and text representations."""

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            number = float(text.replace(",", ""))
        except ValueError:
            return text.casefold()
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value).casefold()
    return round(number, 2)


def _row_values(row: Any, columns: list[str] | None = None) -> list[Any]:
    if isinstance(row, dict):
        values = [row[column] for column in columns] if columns else list(row.values())
    else:
        values = list(row)
    return [normalize_value(value) for value in values]


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= 0.011
    return a == b


def rows_match_exactly(expected: list[list[Any]], actual: list[list[Any]], *, order_sensitive: bool) -> bool:
    """Offline check: same rows, same column order, same values."""

    left = [[normalize_value(v) for v in row] for row in expected]
    right = [[normalize_value(v) for v in row] for row in actual]
    if len(left) != len(right):
        return False
    if not order_sensitive:
        def key(row: list[Any]) -> str:
            return json.dumps(row, sort_keys=True, default=str)
        left, right = sorted(left, key=key), sorted(right, key=key)
    return all(
        len(e) == len(a) and all(_same(x, y) for x, y in zip(e, a))
        for e, a in zip(left, right)
    )


def expected_values_present(
    expected: list[list[Any]], actual_rows: list[Any], actual_columns: list[str], *, order_sensitive: bool
) -> bool:
    """Live check: every expected value appears in the matching result row.

    Column names and order may differ from the reference SQL, and the model may
    add helpful columns (such as an id next to a name), so each expected row
    must be contained in one distinct actual row.
    """

    del order_sensitive  # Live answers are compared without relying on row order.
    if len(expected) != len(actual_rows):
        return False
    actual = [_row_values(row, actual_columns if isinstance(row, dict) else None) for row in actual_rows]
    remaining = list(range(len(actual)))
    for expected_row in expected:
        wanted = [normalize_value(v) for v in expected_row]
        found = None
        for index in remaining:
            pool = list(actual[index])
            contained = True
            for value in wanted:
                hit = next((i for i, candidate in enumerate(pool) if _same(value, candidate)), None)
                if hit is None:
                    contained = False
                    break
                pool.pop(hit)
            if contained:
                found = index
                break
        if found is None:
            return False
        remaining.remove(found)
    return True


def run_offline(cases: list[dict[str, Any]] | None = None) -> BenchmarkReport:
    """Validate the benchmark definitions against the synthetic databases."""

    from apps.core.executor import ReadOnlyExecutor
    from apps.core.workspaces import get_schema_catalog, get_schema_snapshot, sqlite_uri

    cases = load_cases() if cases is None else cases
    report = BenchmarkReport(mode="offline")
    problems = validate_case_definitions(cases)
    if problems:
        report.results.append(CaseResult("definitions", "definitions", "-", False, "; ".join(problems)))

    with tempfile.TemporaryDirectory(prefix="puchoo_benchmark_") as tmp:
        databases = build_all(Path(tmp))
        schemas = {
            name: get_schema_snapshot(sqlite_uri(str(path))) for name, path in databases.items()
        }
        executors = {
            name: ReadOnlyExecutor(sqlite_uri(str(path)), catalog=get_schema_catalog(sqlite_uri(str(path))))
            for name, path in databases.items()
        }
        for case in cases:
            started = time.perf_counter()
            result = CaseResult(str(case.get("id")), str(case.get("category")), str(case.get("dataset")), True)
            try:
                if case.get("dataset") not in executors:
                    raise ValueError(f"unknown dataset {case.get('dataset')!r}")
                if case.get("expected_behavior") == "answer":
                    executor = executors[case["dataset"]]
                    guarded = executor.validate_query_plan(case["reference_sql"])
                    executed = executor.execute(guarded.sql, exact=True, limit_clamped=guarded.limit_clamped)
                    if executed.truncated:
                        raise AssertionError("reference result was truncated")
                    if list(executed.columns) != list(case["expected_columns"]):
                        raise AssertionError(
                            f"columns {executed.columns} != expected {case['expected_columns']}"
                        )
                    actual = [[row[column] for column in executed.columns] for row in executed.rows]
                    if not rows_match_exactly(
                        case["expected_rows"], actual, order_sensitive=bool(case.get("order_sensitive"))
                    ):
                        raise AssertionError(f"rows differ from expected output: {actual!r}")
                    result.detail = f"{len(actual)} row(s) verified"
                    result.sql = guarded.sql
                elif case.get("expected_behavior") == "clarification":
                    from apps.core.clarifications import resolve_clarifications
                    from apps.core.workspaces import get_schema_snapshot

                    schema = schemas[case["dataset"]]
                    _, clarification = resolve_clarifications(schema, case["question"], [])
                    if not clarification or clarification["reason"] == "concept_not_in_data":
                        raise AssertionError("question is not detected as needing clarification")
                    result.detail = f"expects clarification ({clarification['reason']})"
                else:
                    from apps.core.clarifications import resolve_clarifications
                    from apps.core.question_scope import classify_question_scope

                    schema = schemas[case["dataset"]]
                    scope = classify_question_scope(schema, case["question"])
                    _, clarification = resolve_clarifications(schema, case["question"], [])
                    if clarification and clarification["reason"] != "concept_not_in_data":
                        raise AssertionError("unavailable question is treated as a clarification")
                    if scope.blocking:
                        result.detail = "expects unavailable (off topic, blocked before SQL)"
                    elif clarification:
                        result.detail = "expects unavailable (concept not in data)"
                    else:
                        result.detail = "expects unavailable (missing data, decided by the planner or model)"
            except Exception as exc:  # noqa: BLE001 - every failure is reported per case
                result.passed = False
                result.detail = f"{type(exc).__name__}: {exc}"
            result.latency_ms = (time.perf_counter() - started) * 1000
            report.results.append(result)
    return report


@dataclass
class PipelineOutcome:
    behavior: str
    sql: str = ""
    rows: list[dict[str, Any]] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    detail: str = ""


def answer_with_pipeline(schema: str, question: str, executor: Any, client_factory: Any) -> PipelineOutcome:
    """Run one question through the same generation steps as the query API.

    Mirrors ``generate_query`` in ``apps/api/routers/query.py``: scope check,
    clarifications, deterministic report SQL, planner for complex questions,
    SQL generation with bounded repair, and guardrail validation. Chat-memory
    retrieval is skipped so the score depends only on the question and schema.
    The benchmark scores the generated proposal directly, before the separate
    user approval and verifier steps.
    """

    import os

    from apps.core.clarifications import resolve_clarifications
    from apps.core.consistent_reports import canonical_report_question, report_sql
    from apps.core.executor import QueryExecutionError
    from apps.core.guardrails import SQLGuardrailError, SQLParseError
    from apps.core.llm_client import (
        LocalMLXSQLClient,
        canonicalize_analytics_question,
        local_semantic_feedback,
        schema_guided_fallback_sql,
    )
    from apps.core.query_planning import (
        build_plan_sql_request,
        classify_complexity,
        plan_complex_query,
        plan_constraint_feedback,
        select_plan_schema,
    )
    from apps.core.question_scope import classify_question_scope
    from apps.core.semantic_layer import (
        build_query_plan,
        focus_schema_for_question,
        plan_semantic_feedback,
        render_planned_question,
        select_relevant_schema,
    )

    planning_question = canonicalize_analytics_question(question.strip())
    scope = classify_question_scope(schema, planning_question)
    if scope.blocking:
        return PipelineOutcome("unavailable", detail="off topic")
    planning_question, clarification = resolve_clarifications(schema, planning_question, [])
    if clarification and clarification["reason"] == "concept_not_in_data":
        return PipelineOutcome("unavailable", detail="concept not in data")
    if clarification:
        return PipelineOutcome("clarification", detail=str(clarification["reason"]))

    deterministic_sql = (
        report_sql(schema, planning_question, dialect="sqlite")
        if canonical_report_question(planning_question)
        else schema_guided_fallback_sql(schema, planning_question)
    )
    decision = classify_complexity(planning_question, schema)
    client = None if deterministic_sql else client_factory()
    structured_plan = None
    intent_plan = None
    focused_schema = schema
    planned_question = planning_question
    if deterministic_sql:
        intent_plan = build_query_plan(schema, planning_question)
    elif decision.route == "planned":
        if not hasattr(client, "generate_plan"):
            return PipelineOutcome("error", detail="planner not supported by provider")
        structured_plan = plan_complex_query(client, schema=schema, question=planning_question)
        if structured_plan.answer_status == "unavailable":
            return PipelineOutcome("unavailable", detail="planner: unavailable")
        if structured_plan.needs_clarification:
            return PipelineOutcome("clarification", detail="planner clarification")
        focused_schema, _ = select_plan_schema(schema, structured_plan)
        planned_question = build_plan_sql_request(planning_question, structured_plan)
    else:
        intent_plan = build_query_plan(schema, planning_question)
        focused_schema = select_relevant_schema(schema, intent_plan)
        planned_question = render_planned_question(intent_plan)
        if not intent_plan.tables:
            narrowed, narrowed_tables = focus_schema_for_question(schema, planning_question)
            if narrowed_tables:
                focused_schema = narrowed

    def semantic_feedback(sql: str) -> list[str]:
        feedback = local_semantic_feedback(planning_question, sql, schema)
        if structured_plan is not None:
            feedback.extend(plan_constraint_feedback(structured_plan, sql))
        elif intent_plan is not None:
            feedback.extend(plan_semantic_feedback(intent_plan, sql))
        return feedback

    if deterministic_sql:
        generated_sql = deterministic_sql
        guarded = executor.validate_query_plan(generated_sql)
        if semantic_feedback(generated_sql):
            return PipelineOutcome("error", sql=generated_sql, detail="deterministic SQL failed semantic checks")
    elif isinstance(client, LocalMLXSQLClient):
        try:
            max_attempts = max(1, min(int(os.getenv("LOCAL_SQL_MAX_ATTEMPTS", "2")), 3))
        except ValueError:
            max_attempts = 2
        feedback: list[str] = []
        previous_sql = None
        guarded = None
        generated_sql = ""
        for _ in range(1, max_attempts + 1):
            generated_sql = client.generate_sql(
                schema=focused_schema,
                question=planned_question,
                feedback=feedback if feedback else None,
                previous_sql=previous_sql,
            )
            feedback = semantic_feedback(generated_sql)
            try:
                guarded = executor.validate_query_plan(generated_sql)
            except SQLParseError as exc:
                feedback.insert(0, str(exc) + " Return one complete, concise SQLite SELECT statement only.")
            except SQLGuardrailError:
                raise
            except QueryExecutionError as exc:
                feedback.insert(0, f"Exact database error: {exc.database_error}")
            if not feedback:
                break
            previous_sql = generated_sql
        if guarded is None or feedback:
            fallback_sql = schema_guided_fallback_sql(schema, planning_question)
            if fallback_sql:
                generated_sql = fallback_sql
                guarded = executor.validate_query_plan(generated_sql)
                feedback = semantic_feedback(generated_sql)
            if guarded is None or feedback:
                return PipelineOutcome("error", sql=generated_sql, detail="no safe executable query")
    else:
        generated_sql = client.generate_sql(schema=focused_schema, question=planned_question)
        guarded = executor.validate_query_plan(generated_sql)
        if semantic_feedback(generated_sql):
            return PipelineOutcome("error", sql=generated_sql, detail="generated SQL failed semantic checks")

    executed = executor.execute(guarded.sql, exact=True, limit_clamped=guarded.limit_clamped)
    return PipelineOutcome("answer", sql=guarded.sql, rows=executed.rows, columns=list(executed.columns))


def score_live_case(case: dict[str, Any], outcome: PipelineOutcome) -> tuple[bool, str]:
    expected = case["expected_behavior"]
    if expected == "answer":
        if outcome.behavior != "answer":
            return False, f"expected an answer, got {outcome.behavior} ({outcome.detail})"
        if expected_values_present(
            case["expected_rows"], outcome.rows, outcome.columns,
            order_sensitive=bool(case.get("order_sensitive")),
        ):
            return True, f"{len(outcome.rows)} row(s) matched"
        preview = outcome.rows[:5]
        return False, f"result differs: columns={outcome.columns} rows={preview!r}"
    if outcome.behavior == expected:
        return True, f"{outcome.behavior} ({outcome.detail})"
    if outcome.behavior == "answer":
        return False, f"expected {expected}, but a query was proposed ({len(outcome.rows)} row(s))"
    return False, f"expected {expected}, got {outcome.behavior} ({outcome.detail})"


def run_live(cases: list[dict[str, Any]] | None = None, client_factory: Any = None) -> BenchmarkReport:
    """Score the configured SQL model against the benchmark."""

    from apps.core.executor import ReadOnlyExecutor
    from apps.core.llm_client import get_sql_client
    from apps.core.workspaces import get_schema_catalog, get_schema_snapshot, sqlite_uri

    cases = load_cases() if cases is None else cases
    client_factory = client_factory or get_sql_client
    report = BenchmarkReport(mode="live")
    with tempfile.TemporaryDirectory(prefix="puchoo_benchmark_") as tmp:
        databases = build_all(Path(tmp))
        uris = {name: sqlite_uri(str(path)) for name, path in databases.items()}
        schemas = {name: get_schema_snapshot(uri) for name, uri in uris.items()}
        catalogs = {name: get_schema_catalog(uri) for name, uri in uris.items()}
        for case in cases:
            started = time.perf_counter()
            dataset = case["dataset"]
            executor = ReadOnlyExecutor(uris[dataset], catalog=catalogs[dataset])
            try:
                outcome = answer_with_pipeline(schemas[dataset], case["question"], executor, client_factory)
            except Exception as exc:  # noqa: BLE001 - provider and validation errors count as failures
                outcome = PipelineOutcome("error", detail=f"{type(exc).__name__}: {exc}")
            passed, detail = score_live_case(case, outcome)
            report.results.append(CaseResult(
                str(case["id"]), str(case["category"]), dataset, passed, detail,
                (time.perf_counter() - started) * 1000, outcome.behavior, outcome.sql,
            ))
    return report


def format_report(report: BenchmarkReport, *, show_sql: bool = False) -> str:
    lines = [f"Puchoo.si accuracy benchmark ({report.mode} mode)", ""]
    for item in report.results:
        mark = "PASS" if item.passed else "FAIL"
        lines.append(f"[{mark}] {item.case_id:<10} {item.category:<14} {item.latency_ms:8.1f} ms  {item.detail}")
        if show_sql and item.sql:
            lines.append(f"         SQL: {item.sql}")
    by_category: dict[str, list[CaseResult]] = defaultdict(list)
    for item in report.results:
        by_category[item.category].append(item)
    lines += ["", "By category:"]
    for category in list(CATEGORIES) + sorted(set(by_category) - set(CATEGORIES)):
        items = by_category.get(category)
        if items:
            passed = sum(1 for item in items if item.passed)
            lines.append(f"  {category:<14} {passed}/{len(items)} passed")
    latencies = sorted(item.latency_ms for item in report.results)
    if latencies:
        middle = latencies[len(latencies) // 2]
        lines += [
            "",
            f"Latency: total {sum(latencies) / 1000:.2f} s, median {middle:.1f} ms, max {latencies[-1]:.1f} ms",
        ]
    lines += ["", f"Result: {report.passed}/{report.total} passed ({report.accuracy:.1f}%)"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Puchoo.si known-answer accuracy benchmark.")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--cases", type=Path, default=CASES_PATH, help="path to the benchmark cases JSON")
    parser.add_argument("--show-sql", action="store_true", help="print the SQL used for each case")
    parser.add_argument("--json-out", type=Path, help="write the per-case results to a JSON file")
    parser.add_argument(
        "--min-accuracy", type=float, default=None,
        help="live mode: exit with 1 when accuracy is below this percentage (default: live mode always exits 0)",
    )
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    report = run_offline(cases) if args.mode == "offline" else run_live(cases)
    print(format_report(report, show_sql=args.show_sql))
    if args.json_out:
        args.json_out.write_text(json.dumps({
            "mode": report.mode,
            "passed": report.passed,
            "total": report.total,
            "accuracy": round(report.accuracy, 2),
            "results": [item.__dict__ for item in report.results],
        }, indent=2, default=str), encoding="utf-8")
    if args.mode == "offline":
        return 0 if report.ok else 1
    if args.min_accuracy is not None:
        return 0 if report.accuracy >= args.min_accuracy else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
