"""Review fixes for spreadsheet checks, starter questions and access logs."""

import io
import logging
import sqlite3
from uuid import uuid4

import pandas as pd
from fastapi.testclient import TestClient

from apps.core.file_insights import questions_for, review_frames
from apps.core.workspaces import tabular_frames
from backend.main import create_app
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload
from backend.tests.test_company_files import _source_file
from backend.tests.test_tally_upload import client, _confirm, _preview  # noqa: F401


def _report(contents, filename="sales.csv"):
    frames = tabular_frames(filename, contents)
    return review_frames(frames, contents)[0]


def _sales_csv(amounts, dates=None):
    dates = dates or [f"2026-01-{i:02d}" for i in range(1, 9)]
    lines = ["date,sales"] + [f"{d},{a}" for d, a in zip(dates, amounts)]
    return (chr(10).join(lines) + chr(10)).encode()


def test_duplicate_label_shows_the_row_and_its_spreadsheet_row():
    report = _report(b"city,sales\n\nDelhi,120\n\nDelhi,120\nMumbai,80\n")
    labels = [fix["label"] for fix in report["fixes"]]
    assert labels == [
        "Remove duplicate data row 2 (spreadsheet row 5): city: Delhi, sales: 120 (keep the first copy)"
    ]


def test_duplicate_label_uses_excel_row_numbers_after_a_blank_row():
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "North"
    sheet.append(["city", "sales"])
    sheet.append(["Delhi", 1])
    sheet.append([None, None])
    sheet.append(["Delhi", 1])
    buffer = io.BytesIO()
    workbook.save(buffer)
    report = _report(buffer.getvalue(), "sales.xlsx")
    assert report["fixes"][0]["label"] == (
        "Remove duplicate data row 3 (spreadsheet row 4): city: Delhi, sales: 1.0 (keep the first copy)"
    )


def test_duplicate_label_preview_is_short_and_marks_blank_cells():
    contents = b"city,product,sales,note,extra\nDelhi,pen,10,,a very long note that keeps going and going\nDelhi,pen,10,,a very long note that keeps going and going\n"
    label = _report(contents)["fixes"][0]["label"]
    assert "note: (blank)" in label
    assert "extra" not in label and label.endswith("… (keep the first copy)")


def test_sales_alert_uses_a_complete_date_column_when_an_earlier_one_has_gaps():
    rows = ["visit_date,date,sales"]
    for i in range(1, 9):
        visit = "" if i == 1 else "2025-01-01"
        rows.append(f"{visit},2026-01-{i:02d},{55 if i == 8 else 100}")
    report = _report((chr(10).join(rows) + chr(10)).encode())
    assert any("45% below" in alert for alert in report["alerts"])
    assert "Date ranges from 2026-01-01 to 2026-01-08" in report["summary"]


def test_sales_alert_reads_currency_symbols_and_thousands_separators():
    amounts = ['"$1,000"'] * 7 + ['"$550"']
    report = _report(_sales_csv(amounts))
    assert any("45% below" in alert for alert in report["alerts"])
    amounts = ['"Rs. 1,000"'] * 7 + ['"₹550"']
    report = _report(_sales_csv(amounts))
    assert any("45% below" in alert for alert in report["alerts"])


def test_skipped_sales_alert_says_why():
    report = _report(_sales_csv([100] * 7 + [""]))
    assert not report["alerts"]
    assert "Sales change was not checked because some sales values are missing or not numbers." in report["issues"]
    report = _report(_sales_csv([100] * 7 + ["n/a"]))
    assert "Sales change was not checked because some sales values are missing or not numbers." in report["issues"]


def test_skipped_sales_alert_when_no_date_column_is_complete():
    dates = [f"2026-01-{i:02d}" for i in range(1, 8)] + [""]
    report = _report(_sales_csv([100] * 7 + [55], dates))
    assert "Sales change was not checked because some dates are missing or unrecognised." in report["issues"]


def test_spacing_inside_a_name_is_offered_as_a_correction(client):
    contents = b'city,sales\n"New Delhi",1\n"New  Delhi",2\n" new delhi ",3\n'
    report = _preview(client, "sales.csv", contents).json()["insights"][0]
    labels = [fix["label"] for fix in report["fixes"]]
    assert any("New  Delhi" in label and "New Delhi" in label for label in labels)
    ids = ",".join(fix["id"] for fix in report["fixes"])
    workspace = _confirm(client, "sales.csv", contents, corrections=ids).json()["workspace"]["id"]
    with sqlite3.connect(_source_file(workspace)) as db:
        assert db.execute("SELECT DISTINCT city FROM sales").fetchall() == [("New Delhi",)]


def test_non_numeric_attendance_is_reported():
    report = review_frames(
        {"records": pd.DataFrame({"attendance_pct": ["Present", "80", "40", "Absent"]})}, b"attendance"
    )[0]
    assert "2 records in attendance pct are not a number, so the attendance check skips them." in report["issues"]
    assert "1 record below 60% attendance." in report["alerts"]


def test_questions_match_column_names_without_regard_to_case():
    questions = questions_for({"Sales Data": ["Sales", "Product", "Date"]})
    assert "Show total Sales by Product." in questions
    assert "Show monthly total Sales by Date." in questions


def test_other_tenant_cannot_read_starter_questions(client, otp_codes):
    workspace = _confirm(client, "sales.csv", b"product,sales\nPen,10\n").json()["workspace"]["id"]
    assert client.get(f"/api/workspaces/{workspace}/questions").status_code == 200
    with TestClient(create_app(include_product=True)) as other:
        email = f"other-{uuid4().hex}@elsewhere.com"
        payload = signup_payload(email=email, workspace_type="business", workspace_name="Elsewhere")
        assert other.post("/api/v1/auth/signup", json=payload, headers=csrf_headers(other)).status_code == 202
        finish_signup(other, email, otp_codes)
        assert other.get(f"/api/workspaces/{workspace}/questions").status_code == 404
    assert client.get("/api/workspaces/missing-workspace/questions").status_code == 404


def test_access_log_exception_text_is_scrubbed():
    from apps.core import data_privacy
    from uvicorn.logging import AccessFormatter

    data_privacy.install_log_redaction()
    try:
        raise ValueError("customer " + "secret" + "@example.com " + "98765" + "43210")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access", logging.ERROR, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:8001", "GET", "/api/health", "1.1", 500),
        exc_info,
    )
    message = AccessFormatter("%(request_line)s %(status_code)s").format(record)
    assert "GET /api/health HTTP/1.1 500" in message
    assert "secret@example.com" not in message
    assert "9876543210" not in message
    assert "<message redacted>" in message
