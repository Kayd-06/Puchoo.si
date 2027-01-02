import pytest

from apps.core.spreadsheet_grounding import spreadsheet_feedback


@pytest.mark.parametrize("sql", [
    "SELECT 42 AS total_sales",
    "SELECT 42 AS total_sales FROM sales",
    "WITH answer AS (SELECT 42 AS total_sales FROM sales) SELECT total_sales FROM answer",
    "SELECT COUNT(*) AS total_sales FROM sales",
    "WITH other AS (SELECT SUM(sales) AS amount FROM sales) SELECT COUNT(*) AS total_sales FROM sales",
])
def test_catches_plausible_bad_sales_answers(sql):
    assert spreadsheet_feedback("Show total sales", sql, "sqlite")


def test_requires_requested_group_for_simple_total():
    schema = "Table: sales\nColumns: product (TEXT), region (TEXT), sales (INTEGER)"
    assert spreadsheet_feedback(
        "Show total sales by product", "SELECT region, SUM(sales) FROM sales GROUP BY region", "sqlite", schema=schema
    )
    assert not spreadsheet_feedback(
        "Show total sales by product", "SELECT product, SUM(sales) FROM sales GROUP BY product", "sqlite"
    )


@pytest.mark.parametrize("question,sql", [
    ("How many sales records?", "SELECT COUNT(*) FROM sales"),
    ("Show total sales", "WITH t AS (SELECT SUM(sales) AS total FROM sales) SELECT total FROM t"),
    ("Does a receipt exist?", "SELECT EXISTS (SELECT 1 FROM receipts)"),
    ("List sales that have a receipt", "SELECT sale_id FROM sales WHERE EXISTS (SELECT 1 FROM receipts WHERE receipts.sale_id = sales.sale_id)"),
])
def test_accepts_data_backed_answers(question, sql):
    assert not spreadsheet_feedback(question, sql, "sqlite")


def test_summing_units_does_not_answer_total_sales():
    assert spreadsheet_feedback(
        "Show total sales", "SELECT SUM(quantity) AS total_sales FROM sales", "sqlite",
        schema="Table: sales\nColumns: sales (INTEGER), quantity (INTEGER)",
    )
