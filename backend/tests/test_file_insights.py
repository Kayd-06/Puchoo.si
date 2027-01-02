import sqlite3

import pandas as pd
import pytest

from apps.core.file_insights import questions_for, review_frames
from backend.tests.test_company_files import _source_file
from backend.tests.test_tally_upload import client, _preview, _confirm  # noqa: F401


def test_review_import_and_workspace_questions(client):
    contents = b"city,product,sales,date\nDelhi,pen,100,2026-01-01\ndelhi,book,80,2026-02-31\ndelhi,book,80,2026-02-31\nDelhi,,50,2026-02-01\n"
    preview = _preview(client, "sales.csv", contents).json()
    report = preview["insights"][0]
    assert "4 records" in report["summary"]
    assert "2026-02-01" in report["summary"]
    assert any("missing" in item for item in report["issues"])
    assert any("unrecognised" in item for item in report["issues"])
    assert len(report["fixes"]) == 2
    fix = report["fixes"][1]["id"]
    assert _confirm(client, "sales.csv", contents + b"Delhi,bag,20,2026-01-02\n", corrections=fix).status_code == 400
    assert client.get("/api/workspaces/").json() == []
    response = _confirm(client, "sales.csv", contents, corrections=fix)
    workspace = response.json()["workspace"]["id"]
    with sqlite3.connect(_source_file(workspace)) as db:
        assert db.execute("SELECT city,count(*) FROM sales GROUP BY city").fetchall() == [("Delhi", 4)]
    questions = client.get(f"/api/workspaces/{workspace}/questions").json()
    assert "Show total sales by product." in questions
    assert not any("Delhi" in q for q in questions)
    added = _confirm(client, "sales.csv", contents, target_workspace_id=workspace,
                     corrections=report["fixes"][0]["id"], table_name="second")
    assert added.json()["import"]["rows"] == 3
    with sqlite3.connect(_source_file(workspace)) as db:
        assert db.execute("SELECT DISTINCT city FROM second ORDER BY city").fetchall() == [("Delhi",), ("delhi",)]


def test_alerts_are_bounded_and_explain_the_baseline(monkeypatch):
    data = pd.DataFrame(dict(date=pd.date_range("2026-01-01", periods=8),
                             sales=[100]*7+[55], attendance=[80]*7+[59]))
    report = review_frames({"sample": data}, b"data")[0]
    assert "45% below" in report["alerts"][0]
    assert "1 record below" in report["alerts"][1]
    monkeypatch.setattr("apps.core.file_insights.MAX_CHECKED_CELLS", 6)
    partial = review_frames({"sample": data}, b"data")[0]
    assert partial["checked"] == 2
    assert not partial["alerts"] and not partial["fixes"]
    with pytest.raises(ValueError):
        review_frames({"sample": data}, b"data", "unknown")


def test_questions_do_not_assume_joins():
    questions = questions_for({"orders": ["sales"], "catalog": ["product"]})
    assert not any("by product" in q for q in questions)


@pytest.mark.parametrize("fields, expected", [
    (["student_id", "attendance_pct"], "Which students have attendance below 60%?"),
    (["patient_id", "department"], "How many distinct patients are there by department?"),
    (["beneficiary_id", "program"], "How many distinct beneficiaries are there by program?"),
    (["invoice_id", "payment_status"], "How many distinct invoices are there by payment status?"),
])
def test_industry_prompts_require_matching_fields(fields, expected):
    assert expected in questions_for({"records": fields})


def test_workbook_corrections_stay_on_the_selected_sheet(client):
    from io import BytesIO

    buffer = BytesIO()
    rows = pd.DataFrame({"city": ["Delhi", "delhi"], "sales": [10, 20]})
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        rows.to_excel(writer, sheet_name="North", index=False)
        rows.to_excel(writer, sheet_name="South", index=False)
    contents = buffer.getvalue()
    reports = _preview(client, "sales.xlsx", contents).json()["insights"]
    fix = reports[0]["fixes"][0]["id"]
    assert fix != reports[1]["fixes"][0]["id"]
    result = _confirm(client, "sales.xlsx", contents, corrections=fix).json()
    with sqlite3.connect(_source_file(result["workspace"]["id"])) as db:
        assert db.execute("SELECT count(DISTINCT city) FROM north").fetchone() == (1,)
        assert db.execute("SELECT count(DISTINCT city) FROM south").fetchone() == (2,)


def test_date_review_rejects_trailing_text_and_invalid_times():
    data = pd.DataFrame({"date": ["2026-01-01T10:30", "2026-01-02 typo", "2026-01-03T99:00"]})
    report = review_frames({"sales": data}, b"date test")[0]
    assert any("2 unrecognised dates" in issue for issue in report["issues"])
    assert "2026-01-01 to 2026-01-01" in report["summary"]
