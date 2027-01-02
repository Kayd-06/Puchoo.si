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


SCHEMA = "Table: sales\nColumns: product (TEXT), region (TEXT), sales (INTEGER), quantity (INTEGER)"


@pytest.mark.parametrize("sql", [
    "WITH t AS (SELECT * FROM sales) SELECT t.product FROM t",
    "SELECT t.product FROM (SELECT * FROM sales) t",
    "WITH t AS (SELECT s.* FROM sales s) SELECT product FROM t",
    "WITH t(p) AS (SELECT product FROM sales) SELECT p FROM t",
    "SELECT p FROM (SELECT product FROM sales) AS t(p)",
    "WITH t AS (SELECT * FROM sales) SELECT SUM(t.sales) FROM t",
])
def test_star_and_alias_lists_still_read_uploaded_columns(sql):
    question = "Show total sales" if "SUM" in sql else "List products"
    assert not spreadsheet_feedback(question, sql, "sqlite", schema=SCHEMA)


@pytest.mark.parametrize("sql", [
    "SELECT SUM(s) FROM (SELECT sales AS s FROM sales) t",
    "WITH t AS (SELECT sales AS s FROM sales) SELECT SUM(t.s) FROM t",
])
def test_renamed_sum_columns_are_traced_to_sales(sql):
    assert not spreadsheet_feedback("Show total sales", sql, "sqlite", schema=SCHEMA)


@pytest.mark.parametrize("sql", [
    "SELECT product AS p, SUM(sales) FROM sales GROUP BY p",
    "SELECT product, SUM(sales) FROM sales GROUP BY 1",
    "SELECT p, SUM(sales) FROM (SELECT product AS p, sales FROM sales) t GROUP BY p",
])
def test_group_by_alias_or_position_matches_the_requested_dimension(sql):
    assert not spreadsheet_feedback("Show total sales by product", sql, "sqlite", schema=SCHEMA)


def test_group_by_an_alias_that_renames_another_column_is_rejected():
    assert spreadsheet_feedback(
        "Show total sales by product",
        "SELECT region AS product, SUM(sales) FROM sales GROUP BY product",
        "sqlite",
        schema=SCHEMA,
    )
