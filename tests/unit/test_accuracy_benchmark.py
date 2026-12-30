"""Keep the known-answer accuracy benchmark valid: offline checks only, no model calls."""

from __future__ import annotations

import copy
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

from benchmarks.build_fixtures import DATASETS, build_all
from benchmarks.run_benchmark import (
    CATEGORIES,
    expected_values_present,
    load_cases,
    main,
    run_offline,
    score_live_case,
    validate_case_definitions,
    PipelineOutcome,
)

ROOT = Path(__file__).resolve().parents[2]


def test_benchmark_has_40_cases_across_all_categories_and_datasets() -> None:
    cases = load_cases()
    assert validate_case_definitions(cases) == []
    assert len(cases) == 40
    categories = Counter(case["category"] for case in cases)
    assert set(categories) == set(CATEGORIES)
    assert {case["dataset"] for case in cases} == {"shop", "school"}
    behaviors = Counter(case["expected_behavior"] for case in cases)
    assert behaviors["clarification"] >= 3
    assert behaviors["unavailable"] >= 3


def test_offline_benchmark_passes_for_every_case() -> None:
    report = run_offline()
    failures = [f"{item.case_id}: {item.detail}" for item in report.results if not item.passed]
    assert failures == []
    assert report.total == 40
    assert report.ok


def test_offline_benchmark_detects_a_wrong_expected_result() -> None:
    cases = copy.deepcopy(load_cases())
    target = next(case for case in cases if case["expected_behavior"] == "answer")
    target["expected_rows"] = [["definitely not the answer"]]
    report = run_offline(cases)
    failed = [item.case_id for item in report.results if not item.passed]
    assert failed == [target["id"]]


def test_offline_benchmark_rejects_unsafe_reference_sql() -> None:
    cases = copy.deepcopy(load_cases())
    target = next(case for case in cases if case["expected_behavior"] == "answer")
    target["reference_sql"] = "DELETE FROM customers"
    report = run_offline(cases)
    failed = [item.case_id for item in report.results if not item.passed]
    assert failed == [target["id"]]


def test_fixture_builder_creates_typed_synthetic_tables(tmp_path: Path) -> None:
    databases = build_all(tmp_path)
    assert set(databases) == set(DATASETS)
    for dataset, path in databases.items():
        connection = sqlite3.connect(path)
        try:
            tables = {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            assert tables == set(DATASETS[dataset])
            for table in tables:
                count = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                assert count > 0
        finally:
            connection.close()
    shop = sqlite3.connect(databases["shop"])
    try:
        kinds = {type(row[0]) for row in shop.execute("SELECT total_amount FROM sales_invoices")}
        assert kinds == {int}
    finally:
        shop.close()


def test_live_scoring_compares_values_regardless_of_column_names() -> None:
    case = {
        "expected_behavior": "answer",
        "expected_rows": [["Asha Traders", "Bengaluru"], ["Farhan Mart", "Bengaluru"]],
        "order_sensitive": False,
    }
    outcome = PipelineOutcome(
        "answer",
        rows=[
            {"name": "Farhan Mart", "customer_city": "Bengaluru", "customer_id": 6},
            {"name": "Asha Traders", "customer_city": "Bengaluru", "customer_id": 1},
        ],
        columns=["name", "customer_city", "customer_id"],
    )
    assert score_live_case(case, outcome)[0]
    wrong = PipelineOutcome("clarification", detail="ambiguous_metric")
    assert not score_live_case(case, wrong)[0]
    assert not expected_values_present([[1]], [{"n": 2}], ["n"], order_sensitive=False)
    refusal = {"expected_behavior": "unavailable"}
    assert score_live_case(refusal, PipelineOutcome("unavailable"))[0]
    assert not score_live_case(refusal, PipelineOutcome("answer", rows=[]))[0]


def test_cli_offline_mode_exits_zero() -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_accuracy_benchmark.py"), "--mode", "offline"],
        cwd=ROOT, capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "40/40 passed" in completed.stdout
    assert main(["--mode", "offline"]) == 0
