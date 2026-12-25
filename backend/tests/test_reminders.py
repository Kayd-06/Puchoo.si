"""Unit, API, role-access, cross-tenant, and migration tests for Remind all email batches."""

from __future__ import annotations

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from backend import database, emailer
from backend.emailer import EmailDeliveryError
from backend.main import create_app
from backend.rate_limit import reminder_limiter
from backend.reminders import (
    MAX_RECIPIENTS_PER_BATCH,
    hash_email,
    is_valid_email,
    mask_email,
    render_template,
)
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload


def _signup_and_verify(client: TestClient, otp_codes: dict[str, str], *, email: str, name: str, workspace_name: str, invite_code: str | None = None):
    payload = signup_payload(
        full_name=name,
        email=email,
        workspace_type="personal" if invite_code else "business",
        workspace_name=None if invite_code else workspace_name,
        invite_code=invite_code,
    )
    resp = client.post("/api/v1/auth/signup", json=payload, headers=csrf_headers(client))
    assert resp.status_code == 202, resp.text
    finish_signup(client, email, otp_codes)


def _invite_member(owner_client: TestClient, role: str) -> str:
    resp = owner_client.post(
        "/api/v1/auth/workspace/invite",
        json={"role": role},
        headers=csrf_headers(owner_client),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["code"]


# --- Unit tests ---

def test_email_validation_and_masking():
    assert is_valid_email("alice@example.com") is True
    assert is_valid_email("first.last+tag@school.edu.in") is True
    assert is_valid_email("not-an-email") is False
    assert is_valid_email("bad@domain") is False
    assert is_valid_email("line\nbreak@example.com") is False
    assert is_valid_email("") is False

    assert mask_email("alice@example.com") == "al***@example.com"
    assert mask_email("a@example.com") == "a***@example.com"
    assert mask_email("") == "(missing)"


def test_render_template_substitutes_safely_without_format_injection():
    row = {"name": "Aarav", "amount": 1500, "due_date": "10 Jan"}
    rendered = render_template("Hi {name}, Rs {amount} is due on {DUE_DATE}. Keep {unknown} and {name.__class__}.", row)
    assert rendered == "Hi Aarav, Rs 1500 is due on 10 Jan. Keep {unknown} and {name.__class__}."


def test_send_reminder_email_builds_clean_mime_without_header_injection(monkeypatch):
    captured = []

    def fake_deliver(msg):
        captured.append(msg)

    monkeypatch.setattr(emailer, "_deliver", fake_deliver)
    monkeypatch.setattr(emailer.settings, "smtp_from", "noreply@puchoo.si")
    emailer.send_reminder_email("student@example.com", "Fee\r\nReminder", "Hi <Aarav>,\nRs 500 is due.")

    assert len(captured) == 1
    msg = captured[0]
    assert msg["To"] == "student@example.com"
    assert msg["Subject"] == "Fee Reminder"
    payloads = [part.get_payload(decode=True).decode("utf-8") for part in msg.get_payload()]
    assert any("Hi <Aarav>," in p for p in payloads)
    assert any("&lt;Aarav&gt;" in p and "<br />" in p for p in payloads)


# --- API tests ---

def test_preview_flags_invalid_opted_out_duplicates_and_limits_samples(client, otp_codes):
    _signup_and_verify(client, otp_codes, email="owner@school.org", name="Principal", workspace_name="Greenwood")
    ws_id = "ws-fees"

    # Opt out one student
    opt_resp = client.post(
        "/api/v1/reminders/opt-outs",
        json={"workspace_id": ws_id, "email": "OptOut@School.org"},
        headers=csrf_headers(client),
    )
    assert opt_resp.status_code == 201
    assert opt_resp.json()["email_normalized"] == "optout@school.org"

    rows = [
        {"name": "Riya", "email": "riya@school.org", "amount": 2000},
        {"name": "Kabir", "email": "kabir@school.org", "amount": 1500},
        {"name": "Meera", "email": "meera@school.org", "amount": 1800},
        {"name": "Dev", "email": "dev@school.org", "amount": 900},
        {"name": "Dup", "email": "RIYA@school.org", "amount": 2000},
        {"name": "BadEmail", "email": "not-an-email", "amount": 1200},
        {"name": "Missing", "email": "", "amount": 700},
        {"name": "Opted", "email": "optout@school.org", "amount": 3000},
    ]

    resp = client.post(
        "/api/v1/reminders/preview",
        json={
            "workspace_id": ws_id,
            "email_column": "email",
            "subject_template": "Fee reminder for {name}",
            "body_template": "Hi {name}, Rs {amount} is due.",
            "rows": rows,
        },
        headers=csrf_headers(client),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total_rows"] == 8
    assert data["valid_count"] == 4
    assert data["invalid_count"] == 2
    assert data["opted_out_count"] == 1
    assert data["duplicate_count"] == 1
    assert data["unchecked_count"] == 0
    assert data["exceeds_batch_limit"] is False
    assert data["max_batch_size"] == MAX_RECIPIENTS_PER_BATCH
    assert len(data["samples"]) == 3
    assert data["samples"][0]["recipient"] == "riya@school.org"
    assert data["samples"][0]["subject"] == "Fee reminder for Riya"
    assert data["samples"][0]["body"] == "Hi Riya, Rs 2000 is due."


def test_send_requires_confirmation_sends_mocked_and_logs_without_raw_pii(client, otp_codes, monkeypatch):
    _signup_and_verify(client, otp_codes, email="owner@acme.com", name="Owner", workspace_name="Acme")
    ws_id = "ws-invoices"

    client.post(
        "/api/v1/reminders/opt-outs",
        json={"workspace_id": ws_id, "email": "muted@acme.com"},
        headers=csrf_headers(client),
    )

    sent_messages: list[tuple[str, str, str]] = []

    def fake_send(to_email: str, subject: str, body: str) -> None:
        if to_email == "bounce@acme.com":
            raise EmailDeliveryError("mailbox unavailable")
        sent_messages.append((to_email, subject, body))

    monkeypatch.setattr(emailer, "send_reminder_email", fake_send)

    rows = [
        {"name": "Ananya", "email": "ananya@acme.com", "amount": 5000},
        {"name": "SkippedUser", "email": "unchecked@acme.com", "amount": 1000},
        {"name": "Bouncer", "email": "bounce@acme.com", "amount": 2500},
        {"name": "Muted", "email": "muted@acme.com", "amount": 3200},
        {"name": "Invalid", "email": "bad@@email", "amount": 400},
    ]

    # Unconfirmed send is rejected
    unconfirmed = client.post(
        "/api/v1/reminders/send",
        json={
            "workspace_id": ws_id,
            "email_column": "email",
            "subject_template": "Invoice due",
            "body_template": "Hi {name}, Rs {amount} is due.",
            "rows": rows,
            "selected_indices": [0, 2, 3, 4],
            "confirmed": False,
        },
        headers=csrf_headers(client),
    )
    assert unconfirmed.status_code == 400
    assert sent_messages == []

    # Confirmed send executes only for valid checked opted-in rows
    confirmed = client.post(
        "/api/v1/reminders/send",
        json={
            "workspace_id": ws_id,
            "email_column": "email",
            "subject_template": "Invoice due for {name}",
            "body_template": "Hi {name}, Rs {amount} is due.",
            "rows": rows,
            "selected_indices": [0, 2, 3, 4],
            "confirmed": True,
        },
        headers=csrf_headers(client),
    )
    assert confirmed.status_code == 200, confirmed.text
    summary = confirmed.json()
    assert summary["sent_count"] == 1
    assert summary["failed_count"] == 1
    assert summary["skipped_invalid_count"] == 1
    assert summary["skipped_opted_out_count"] == 1
    assert summary["skipped_unchecked_count"] == 1
    assert sent_messages == [("ananya@acme.com", "Invoice due for Ananya", "Hi Ananya, Rs 5000 is due.")]

    # Check send logs contain hashed + masked emails, never raw email
    logs_resp = client.get(f"/api/v1/reminders/logs?workspace_id={ws_id}")
    assert logs_resp.status_code == 200
    logs = logs_resp.json()["logs"]
    assert len(logs) == 4  # sent, failed, skipped_opted_out, skipped_invalid
    statuses = {entry["status"] for entry in logs}
    assert statuses == {"sent", "failed", "skipped_opted_out", "skipped_invalid"}
    for entry in logs:
        assert "ananya@acme.com" not in str(entry)
        assert "bounce@acme.com" not in str(entry)
    sent_log = next(entry for entry in logs if entry["status"] == "sent")
    assert sent_log["recipient_email_hash"] == hash_email("ananya@acme.com")
    assert sent_log["recipient_masked"] == "an***@acme.com"


def test_batch_limit_and_rate_limit_enforced(client, otp_codes, monkeypatch):
    _signup_and_verify(client, otp_codes, email="owner@limits.com", name="Owner", workspace_name="Limits")
    monkeypatch.setattr(emailer, "send_reminder_email", lambda *args, **kwargs: None)

    # 51 valid recipients exceeds MAX_RECIPIENTS_PER_BATCH (50)
    too_many_rows = [{"name": f"User {i}", "email": f"u{i}@limits.com"} for i in range(MAX_RECIPIENTS_PER_BATCH + 1)]
    preview_resp = client.post(
        "/api/v1/reminders/preview",
        json={
            "workspace_id": "ws-1",
            "email_column": "email",
            "subject_template": "Reminder",
            "body_template": "Hi {name}",
            "rows": too_many_rows,
        },
        headers=csrf_headers(client),
    )
    assert preview_resp.status_code == 200
    assert preview_resp.json()["exceeds_batch_limit"] is True

    send_too_many = client.post(
        "/api/v1/reminders/send",
        json={
            "workspace_id": "ws-1",
            "email_column": "email",
            "subject_template": "Reminder",
            "body_template": "Hi {name}",
            "rows": too_many_rows,
            "confirmed": True,
        },
        headers=csrf_headers(client),
    )
    assert send_too_many.status_code == 400

    # Rate limit enforcement
    small_payload = {
        "workspace_id": "ws-1",
        "email_column": "email",
        "subject_template": "Reminder",
        "body_template": "Hi {name}",
        "rows": [{"name": "A", "email": "a@limits.com"}],
        "confirmed": True,
    }
    for _ in range(reminder_limiter.limit):
        ok = client.post("/api/v1/reminders/send", json=small_payload, headers=csrf_headers(client))
        assert ok.status_code == 200

    limited = client.post("/api/v1/reminders/send", json=small_payload, headers=csrf_headers(client))
    assert limited.status_code == 429


def test_role_gating_viewer_forbidden_editor_allowed(app, client, otp_codes, monkeypatch):
    _signup_and_verify(client, otp_codes, email="owner@roles.com", name="Owner", workspace_name="Roles Co")
    viewer_code = _invite_member(client, "viewer")
    editor_code = _invite_member(client, "editor")
    monkeypatch.setattr(emailer, "send_reminder_email", lambda *args, **kwargs: None)

    sample_body = {
        "workspace_id": "ws-r",
        "email_column": "email",
        "subject_template": "Reminder",
        "body_template": "Hi {name}",
        "rows": [{"name": "Sam", "email": "sam@roles.com"}],
        "confirmed": True,
    }

    with TestClient(app) as viewer_client:
        _signup_and_verify(viewer_client, otp_codes, email="viewer@roles.com", name="Viewer", workspace_name="", invite_code=viewer_code)
        assert viewer_client.post("/api/v1/reminders/preview", json=sample_body, headers=csrf_headers(viewer_client)).status_code == 403
        assert viewer_client.post("/api/v1/reminders/send", json=sample_body, headers=csrf_headers(viewer_client)).status_code == 403
        assert viewer_client.get("/api/v1/reminders/logs?workspace_id=ws-r").status_code == 403
        assert viewer_client.get("/api/v1/reminders/opt-outs?workspace_id=ws-r").status_code == 403
        assert (
            viewer_client.post(
                "/api/v1/reminders/opt-outs",
                json={"workspace_id": "ws-r", "email": "x@roles.com"},
                headers=csrf_headers(viewer_client),
            ).status_code
            == 403
        )

    with TestClient(app) as editor_client:
        _signup_and_verify(editor_client, otp_codes, email="editor@roles.com", name="Editor", workspace_name="", invite_code=editor_code)
        assert editor_client.post("/api/v1/reminders/preview", json=sample_body, headers=csrf_headers(editor_client)).status_code == 200
        assert editor_client.post("/api/v1/reminders/send", json=sample_body, headers=csrf_headers(editor_client)).status_code == 200
        assert editor_client.get("/api/v1/reminders/logs?workspace_id=ws-r").status_code == 200


def test_cross_tenant_isolation_for_logs_and_opt_outs(app, client, otp_codes, monkeypatch):
    _signup_and_verify(client, otp_codes, email="owner-a@tenant-a.com", name="Owner A", workspace_name="Tenant A")
    monkeypatch.setattr(emailer, "send_reminder_email", lambda *args, **kwargs: None)

    opt_a = client.post(
        "/api/v1/reminders/opt-outs",
        json={"workspace_id": "shared-ws-name", "email": "secret@tenant-a.com"},
        headers=csrf_headers(client),
    )
    assert opt_a.status_code == 201
    opt_a_id = opt_a.json()["id"]

    client.post(
        "/api/v1/reminders/send",
        json={
            "workspace_id": "shared-ws-name",
            "email_column": "email",
            "subject_template": "Private A",
            "body_template": "Hi {name}",
            "rows": [{"name": "A", "email": "a@tenant-a.com"}],
            "confirmed": True,
        },
        headers=csrf_headers(client),
    )

    with TestClient(app) as tenant_b:
        _signup_and_verify(tenant_b, otp_codes, email="owner-b@tenant-b.com", name="Owner B", workspace_name="Tenant B")
        # Tenant B sees zero logs and zero opt-outs for the same workspace_id
        assert tenant_b.get("/api/v1/reminders/logs?workspace_id=shared-ws-name").json()["logs"] == []
        assert tenant_b.get("/api/v1/reminders/opt-outs?workspace_id=shared-ws-name").json()["opt_outs"] == []
        # Tenant B cannot delete Tenant A's opt-out
        del_resp = tenant_b.delete(f"/api/v1/reminders/opt-outs/{opt_a_id}", headers=csrf_headers(tenant_b))
        assert del_resp.status_code == 404

    # Tenant A can delete its own opt-out
    del_own = client.delete(f"/api/v1/reminders/opt-outs/{opt_a_id}", headers=csrf_headers(client))
    assert del_own.status_code == 204
    assert client.get("/api/v1/reminders/opt-outs?workspace_id=shared-ws-name").json()["opt_outs"] == []


def test_migration_0019_is_reversible(tmp_path):
    original_url = database.engine.url.render_as_string(hide_password=False)
    try:
        database.configure_database("sqlite:///" + (tmp_path / "reminders_mig.db").as_posix())
        database.init_db()
        tables = set(inspect(database.engine).get_table_names())
        assert {"reminder_send_logs", "reminder_opt_outs"} <= tables

        config = database._alembic_config()
        command.downgrade(config, "20261121_0018")
        tables_after_down = set(inspect(database.engine).get_table_names())
        assert "reminder_send_logs" not in tables_after_down
        assert "reminder_opt_outs" not in tables_after_down

        command.upgrade(config, "20261225_0019")
        tables_after_up = set(inspect(database.engine).get_table_names())
        assert {"reminder_send_logs", "reminder_opt_outs"} <= tables_after_up
    finally:
        database.configure_database(original_url)
