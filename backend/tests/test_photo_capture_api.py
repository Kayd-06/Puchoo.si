"""API tests for notebook and register photo capture endpoints."""

from __future__ import annotations

import sqlite3
from uuid import uuid4

from fastapi.testclient import TestClient

from apps.api.session import session_manager
from apps.core import photo_capture, workspaces as workspace_core
from apps.core.photo_capture import PhotoExtractionResult
from backend.database import configure_database, init_db
from backend.main import create_app
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload

TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class _FakeVisionProvider:
    provider_name = "gemini"
    model_name = "gemini-2.5-flash"

    def extract_table(self, image_bytes: bytes, mime_type: str, *, hint: str = "") -> PhotoExtractionResult:
        return PhotoExtractionResult(
            suggested_table_name="daily_register",
            columns=["Date", "Item", "Amount"],
            rows=[
                ["12/03/2026", "चाय / Chai", "₹250"],
                ["13/03/2026", "Sugar 2kg", "Rs. 1,100"],
            ],
            low_confidence=[{"row": 1, "col": 2, "reason": "Unclear digit"}],
            notes=["Synthetic test extraction"],
            provider=self.provider_name,
            model=self.model_name,
        )


def _setup_isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_core, "LOCAL_WORKSPACE_DIRECTORY", tmp_path)
    configure_database(f"sqlite:///{tmp_path / 'accounts.db'}")
    init_db()
    monkeypatch.setattr("apps.api.session.save_local_state", lambda **kwargs: None)


def _cleanup_workspace(ws_id: str):
    session_manager.workspaces.pop(ws_id, None)
    session_manager.workspace_guardrails.pop(ws_id, None)
    session_manager.query_history.pop(ws_id, None)
    session_manager.active_proposals.pop(ws_id, None)
    session_manager.schema_snapshots.pop(f"schema_{ws_id}", None)


def test_photo_extract_returns_table_without_saving_and_confirm_creates_workspace(
    tmp_path, monkeypatch, otp_codes
):
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(photo_capture, "get_vision_provider", lambda: _FakeVisionProvider())

    with TestClient(create_app(include_product=True)) as client:
        email = f"owner-{uuid4().hex}@phototest.com"
        assert (
            client.post(
                "/api/v1/auth/signup",
                json=signup_payload(email=email),
                headers=csrf_headers(client),
            ).status_code
            == 202
        )
        finish_signup(client, email, otp_codes)

        # 1. Extract step must not create any workspace or write DB files.
        before_workspaces = client.get("/api/workspaces/").json()
        extract_resp = client.post(
            "/api/workspaces/photo/extract",
            files={"file": ("register.png", TINY_PNG, "image/png")},
            data={"hint": "Daily shop register"},
            headers=csrf_headers(client),
        )
        assert extract_resp.status_code == 200
        extracted = extract_resp.json()
        assert extracted["suggested_table_name"] == "daily_register"
        assert extracted["columns"] == ["Date", "Item", "Amount"]
        assert extracted["low_confidence"] == [{"row": 1, "col": 2, "reason": "Unclear digit"}]
        assert client.get("/api/workspaces/").json() == before_workspaces
        assert list(tmp_path.glob("pucho_*.db")) == []

        # 2. Confirm step creates a real workspace through the standard upload pipeline.
        confirm_resp = client.post(
            "/api/workspaces/photo/confirm",
            json={
                "name": "Sharma Kirana",
                "table_name": "daily_register",
                "columns": ["Date", "Item", "Amount"],
                "rows": [
                    ["12/03/2026", "चाय / Chai", "₹250"],
                    ["13/03/2026", "Sugar 2kg", "Rs. 1,200"],
                ],
            },
            headers=csrf_headers(client),
        )
        assert confirm_resp.status_code == 200
        ws = confirm_resp.json()
        assert ws["name"] == "Sharma Kirana"
        assert ws["source_type"] == "spreadsheet"
        assert "database_uri" not in ws

        schema_resp = client.get(f"/api/workspaces/{ws['id']}/schema")
        assert schema_resp.status_code == 200
        assert "Table: daily_register" in schema_resp.json()["schema"]

        # Verify SQLite stored numeric Indian currency amounts and preserved Hindi text & dd/mm/yyyy date.
        db_uri = session_manager.workspaces[ws["id"]]["database_uri"]
        db_path = db_uri.replace("sqlite:///", "", 1)
        conn = sqlite3.connect(db_path)
        try:
            total = conn.execute("SELECT SUM(amount) FROM daily_register").fetchone()[0]
            first_row = conn.execute("SELECT date, item FROM daily_register LIMIT 1").fetchone()
        finally:
            conn.close()
        assert total == 1450
        assert first_row == ("12/03/2026", "चाय / Chai")

        # 3. Confirm into an existing company adds a second table.
        add_resp = client.post(
            "/api/workspaces/photo/confirm",
            json={
                "target_workspace_id": ws["id"],
                "table_name": "evening_register",
                "columns": ["Date", "Amount"],
                "rows": [["14/03/2026", "₹500"]],
            },
            headers=csrf_headers(client),
        )
        assert add_resp.status_code == 200
        assert "evening_register" in add_resp.json().get("tables_added", [])

    _cleanup_workspace(ws["id"])


def test_photo_extract_returns_503_when_vision_not_configured(tmp_path, monkeypatch, otp_codes):
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("PUCHOO_VISION_PROVIDER", raising=False)

    with TestClient(create_app(include_product=True)) as client:
        email = f"owner-{uuid4().hex}@nokey.com"
        assert (
            client.post(
                "/api/v1/auth/signup",
                json=signup_payload(email=email),
                headers=csrf_headers(client),
            ).status_code
            == 202
        )
        finish_signup(client, email, otp_codes)

        resp = client.post(
            "/api/workspaces/photo/extract",
            files={"file": ("register.png", TINY_PNG, "image/png")},
            headers=csrf_headers(client),
        )
        assert resp.status_code == 503
        assert "not configured" in resp.json()["detail"].lower()


def test_photo_extract_rejects_bad_file_and_oversized_file(tmp_path, monkeypatch, otp_codes):
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(photo_capture, "get_vision_provider", lambda: _FakeVisionProvider())

    with TestClient(create_app(include_product=True)) as client:
        email = f"owner-{uuid4().hex}@badfile.com"
        assert (
            client.post(
                "/api/v1/auth/signup",
                json=signup_payload(email=email),
                headers=csrf_headers(client),
            ).status_code
            == 202
        )
        finish_signup(client, email, otp_codes)

        bad_type = client.post(
            "/api/workspaces/photo/extract",
            files={"file": ("notes.txt", b"hello world not an image", "text/plain")},
            headers=csrf_headers(client),
        )
        assert bad_type.status_code == 400

        monkeypatch.setenv("PUCHOO_PHOTO_MAX_BYTES", "1024")
        too_big = client.post(
            "/api/workspaces/photo/extract",
            files={"file": ("big.png", TINY_PNG + b"x" * 2048, "image/png")},
            headers=csrf_headers(client),
        )
        assert too_big.status_code == 413


def test_photo_capture_enforces_roles_and_tenant_isolation(tmp_path, monkeypatch, otp_codes):
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(photo_capture, "get_vision_provider", lambda: _FakeVisionProvider())

    app = create_app(include_product=True)
    with TestClient(app) as owner_a:
        email_a = f"owner-a-{uuid4().hex}@tenant.com"
        assert (
            owner_a.post(
                "/api/v1/auth/signup",
                json=signup_payload(email=email_a, workspace_type="business", workspace_name="Tenant A"),
                headers=csrf_headers(owner_a),
            ).status_code
            == 202
        )
        finish_signup(owner_a, email_a, otp_codes)

        # Create a workspace owned by Tenant A.
        ws_a = owner_a.post(
            "/api/workspaces/photo/confirm",
            json={
                "name": "Tenant A Shop",
                "table_name": "sales",
                "columns": ["Date", "Amount"],
                "rows": [["01/03/2026", "₹100"]],
            },
            headers=csrf_headers(owner_a),
        ).json()

        # Invite an editor in Tenant A and verify 403 on both endpoints.
        invite_code = owner_a.post(
            "/api/v1/auth/workspace/invite",
            json={"role": "editor"},
            headers=csrf_headers(owner_a),
        ).json()["code"]

        with TestClient(app) as editor_a:
            editor_email = f"editor-a-{uuid4().hex}@tenant.com"
            assert (
                editor_a.post(
                    "/api/v1/auth/signup",
                    json=signup_payload(email=editor_email, invite_code=invite_code),
                    headers=csrf_headers(editor_a),
                ).status_code
                == 202
            )
            finish_signup(editor_a, editor_email, otp_codes)

            assert (
                editor_a.post(
                    "/api/workspaces/photo/extract",
                    files={"file": ("register.png", TINY_PNG, "image/png")},
                    headers=csrf_headers(editor_a),
                ).status_code
                == 403
            )
            assert (
                editor_a.post(
                    "/api/workspaces/photo/confirm",
                    json={
                        "name": "Blocked",
                        "table_name": "sales",
                        "columns": ["Date", "Amount"],
                        "rows": [["01/03/2026", "₹100"]],
                    },
                    headers=csrf_headers(editor_a),
                ).status_code
                == 403
            )

        # Tenant B owner cannot save a photo table into Tenant A's workspace.
        with TestClient(app) as owner_b:
            email_b = f"owner-b-{uuid4().hex}@tenant.com"
            assert (
                owner_b.post(
                    "/api/v1/auth/signup",
                    json=signup_payload(email=email_b, workspace_type="business", workspace_name="Tenant B"),
                    headers=csrf_headers(owner_b),
                ).status_code
                == 202
            )
            finish_signup(owner_b, email_b, otp_codes)

            cross_tenant = owner_b.post(
                "/api/workspaces/photo/confirm",
                json={
                    "target_workspace_id": ws_a["id"],
                    "table_name": "intruder",
                    "columns": ["Date", "Amount"],
                    "rows": [["02/03/2026", "₹999"]],
                },
                headers=csrf_headers(owner_b),
            )
            assert cross_tenant.status_code == 404

    _cleanup_workspace(ws_a["id"])
