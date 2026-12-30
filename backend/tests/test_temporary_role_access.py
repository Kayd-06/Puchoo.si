"""Temporary / Just-in-Time (JIT) role elevation lifecycle, bounds, and safety tests."""

from datetime import timedelta
import logging

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.session import session_manager
from backend import database
from backend.models import Notification, TemporaryRoleAuditLog, TemporaryRoleGrant, User
from backend.security import utcnow
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload


def _setup_workspace_with_owner(client: TestClient, otp_codes, *, email="owner@acme.com", name="Acme Owner"):
    resp = client.post(
        "/api/v1/auth/signup",
        json=signup_payload(
            full_name=name,
            email=email,
            workspace_type="business",
            workspace_name="Acme Corp",
        ),
        headers=csrf_headers(client),
    )
    assert resp.status_code == 202
    finish_signup(client, email, otp_codes)
    with database.SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == email))


def _invite_and_join(owner_client: TestClient, otp_codes, *, role: str, email: str, full_name: str):
    invite = owner_client.post(
        "/api/v1/auth/workspace/invite",
        json={"role": role},
        headers=csrf_headers(owner_client),
    )
    assert invite.status_code == 200
    code = invite.json()["code"]

    member_client = TestClient(owner_client.app)
    joined = member_client.post(
        "/api/v1/auth/signup",
        json=signup_payload(full_name=full_name, email=email, invite_code=code),
        headers=csrf_headers(member_client),
    )
    assert joined.status_code == 202
    finish_signup(member_client, email, otp_codes)
    with database.SessionLocal() as db:
        member_id = db.scalar(select(User.id).where(User.email == email))
    return member_client, member_id


def test_viewer_to_editor_request_approve_use_and_auto_expire(client, otp_codes, caplog):
    caplog.set_level(logging.INFO)
    owner_id = _setup_workspace_with_owner(client, otp_codes)
    viewer_client, viewer_id = _invite_and_join(
        client, otp_codes, role="viewer", email="viewer@acme.com", full_name="Vera Viewer"
    )

    workspace_id = "jit-viewer-ws"
    session_manager.workspaces[workspace_id] = {
        "id": workspace_id,
        "name": "Acme Sales",
        "owner_user_id": owner_id,
        "database_uri": "sqlite:///:memory:",
        "dialect": "sqlite",
    }
    session_manager.workspace_guardrails[workspace_id] = session_manager.DEFAULT_GUARDRAILS.copy()
    session_manager.query_history[workspace_id] = []
    session_manager.save(active_workspace_id=workspace_id)

    try:
        with viewer_client:
            # Before elevation: viewer cannot access editor-gated company files endpoint (requires query_workspace)
            before_me = viewer_client.get("/api/v1/auth/me").json()
            assert before_me["role"] == "viewer"
            assert before_me["capabilities"]["query_workspace"] is False
            assert before_me["temporary_access"] is None

            # Invalid jumps and duration bounds rejected
            bad_jump = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "admin", "duration_minutes": 60, "reason": "Need admin jump"},
                headers=csrf_headers(viewer_client),
            )
            assert bad_jump.status_code == 400

            owner_jump = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "owner", "duration_minutes": 60, "reason": "Want owner"},
                headers=csrf_headers(viewer_client),
            )
            assert owner_jump.status_code == 403

            too_short = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "editor", "duration_minutes": 2, "reason": "Too short"},
                headers=csrf_headers(viewer_client),
            )
            assert too_short.status_code == 422

            too_long = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "editor", "duration_minutes": 2000, "reason": "Too long"},
                headers=csrf_headers(viewer_client),
            )
            assert too_long.status_code == 422

            # Valid request: viewer -> editor
            req = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "editor", "duration_minutes": 60, "reason": "Run monthly sales check"},
                headers=csrf_headers(viewer_client),
            )
            assert req.status_code == 201
            grant_id = req.json()["id"]
            assert req.json()["status"] == "pending"

            # Duplicate pending request rejected
            dup = viewer_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "editor", "duration_minutes": 30, "reason": "Second request"},
                headers=csrf_headers(viewer_client),
            )
            assert dup.status_code == 409

            # Self-approval rejected
            self_approve = viewer_client.post(
                f"/api/v1/auth/workspace/temporary-access/{grant_id}/approve",
                json={"note": "Approving myself"},
                headers=csrf_headers(viewer_client),
            )
            assert self_approve.status_code == 403

            # Owner receives notification and approves
            with database.SessionLocal() as db:
                owner_notifs = db.scalars(
                    select(Notification).where(
                        Notification.user_id == owner_id,
                        Notification.kind == "temporary_access_requested",
                    )
                ).all()
                assert len(owner_notifs) == 1

            approved = client.post(
                f"/api/v1/auth/workspace/temporary-access/{grant_id}/approve",
                json={"note": "Approved for monthly check"},
                headers=csrf_headers(client),
            )
            assert approved.status_code == 200
            assert approved.json()["status"] == "active"
            assert approved.json()["expires_at"] is not None

            # Viewer now has effective role editor + temporary_access in /me and /workspace/members
            active_me = viewer_client.get("/api/v1/auth/me").json()
            assert active_me["role"] == "editor"
            assert active_me["workspace_role"] == "viewer"
            assert active_me["capabilities"]["query_workspace"] is True
            assert active_me["capabilities"]["administer_workspace"] is False
            assert active_me["temporary_access"]["role"] == "editor"
            assert active_me["temporary_access"]["base_role"] == "viewer"

            members_list = client.get("/api/v1/auth/workspace/members").json()
            viewer_row = next(m for m in members_list if m["id"] == viewer_id)
            assert viewer_row["role"] == "viewer"
            assert viewer_row["temporary_access"]["role"] == "editor"

            # Zero-lag automatic expiry: set expires_at to the past
            with database.SessionLocal() as db:
                grant = db.get(TemporaryRoleGrant, grant_id)
                grant.expires_at = utcnow() - timedelta(seconds=5)
                db.commit()

            # Immediately on the next request, effective role drops back to viewer
            expired_me = viewer_client.get("/api/v1/auth/me").json()
            assert expired_me["role"] == "viewer"
            assert expired_me["capabilities"]["query_workspace"] is False
            assert expired_me["temporary_access"] is None

            # Audit log contains requested, approved, expired and never leaks names/emails in logger
            with database.SessionLocal() as db:
                events = [
                    row.event
                    for row in db.scalars(
                        select(TemporaryRoleAuditLog)
                        .where(TemporaryRoleAuditLog.grant_id == grant_id)
                        .order_by(TemporaryRoleAuditLog.created_at.asc())
                    ).all()
                ]
                assert events == ["requested", "approved", "expired"]
                assert db.get(TemporaryRoleGrant, grant_id).status == "expired"

            audit_lines = [r.getMessage() for r in caplog.records if "temporary_role_" in r.getMessage()]
            assert len(audit_lines) >= 3
            assert all("@" not in line and "Vera" not in line for line in audit_lines)
    finally:
        session_manager.workspaces.pop(workspace_id, None)
        session_manager.workspace_guardrails.pop(workspace_id, None)
        session_manager.query_history.pop(workspace_id, None)


def test_editor_to_admin_permissions_revocation_and_escalation_guard(client, otp_codes):
    _setup_workspace_with_owner(client, otp_codes)
    admin_client, _admin_id = _invite_and_join(
        client, otp_codes, role="admin", email="admin@acme.com", full_name="Alice Admin"
    )
    editor_client, _editor_id = _invite_and_join(
        client, otp_codes, role="editor", email="editor@acme.com", full_name="Eddie Editor"
    )
    viewer_client, _viewer_id = _invite_and_join(
        client, otp_codes, role="viewer", email="viewer2@acme.com", full_name="Vicky Viewer"
    )

    with admin_client, editor_client, viewer_client:
        # Editor cannot create invites before elevation
        pre_invite = editor_client.post(
            "/api/v1/auth/workspace/invite",
            json={"role": "viewer"},
            headers=csrf_headers(editor_client),
        )
        assert pre_invite.status_code == 403

        # Editor requests temporary admin access
        req = editor_client.post(
            "/api/v1/auth/workspace/temporary-access/requests",
            json={"requested_role": "admin", "duration_minutes": 30, "reason": "Add new database source"},
            headers=csrf_headers(editor_client),
        )
        assert req.status_code == 201
        editor_grant_id = req.json()["id"]

        # Permanent admin CANNOT approve editor -> admin (only owner can)
        admin_try = admin_client.post(
            f"/api/v1/auth/workspace/temporary-access/{editor_grant_id}/approve",
            headers=csrf_headers(admin_client),
        )
        assert admin_try.status_code == 403

        # Owner approves editor -> admin
        owner_ok = client.post(
            f"/api/v1/auth/workspace/temporary-access/{editor_grant_id}/approve",
            headers=csrf_headers(client),
        )
        assert owner_ok.status_code == 200

        # Editor now has admin capabilities (can create a viewer invite)
        elevated_invite = editor_client.post(
            "/api/v1/auth/workspace/invite",
            json={"role": "viewer"},
            headers=csrf_headers(editor_client),
        )
        assert elevated_invite.status_code == 200

        # Viewer submits viewer -> editor request
        v_req = viewer_client.post(
            "/api/v1/auth/workspace/temporary-access/requests",
            json={"requested_role": "editor", "duration_minutes": 15, "reason": "Check dashboard"},
            headers=csrf_headers(viewer_client),
        )
        assert v_req.status_code == 201
        viewer_grant_id = v_req.json()["id"]

        # Temporarily elevated admin CANNOT approve temporary access for others (no escalation chains!)
        temp_admin_try = editor_client.post(
            f"/api/v1/auth/workspace/temporary-access/{viewer_grant_id}/approve",
            headers=csrf_headers(editor_client),
        )
        assert temp_admin_try.status_code == 403

        # Permanent admin CAN approve viewer -> editor
        perm_admin_ok = admin_client.post(
            f"/api/v1/auth/workspace/temporary-access/{viewer_grant_id}/approve",
            headers=csrf_headers(admin_client),
        )
        assert perm_admin_ok.status_code == 200

        # Owner revokes editor's temporary admin access early -> immediately loses admin capability
        revoked = client.post(
            f"/api/v1/auth/workspace/temporary-access/{editor_grant_id}/revoke",
            json={"note": "Task finished early"},
            headers=csrf_headers(client),
        )
        assert revoked.status_code == 200
        assert revoked.json()["status"] == "revoked"

        post_revoke_invite = editor_client.post(
            "/api/v1/auth/workspace/invite",
            json={"role": "viewer"},
            headers=csrf_headers(editor_client),
        )
        assert post_revoke_invite.status_code == 403
        assert editor_client.get("/api/v1/auth/me").json()["role"] == "editor"


def test_reject_direct_grant_and_role_change_revokes_active_temp_grant(client, otp_codes):
    _setup_workspace_with_owner(client, otp_codes)
    viewer_client, viewer_id = _invite_and_join(
        client, otp_codes, role="viewer", email="viewer3@acme.com", full_name="Victor Viewer"
    )

    with viewer_client:
        # Request and reject
        req = viewer_client.post(
            "/api/v1/auth/workspace/temporary-access/requests",
            json={"requested_role": "editor", "duration_minutes": 30, "reason": "Need temp access"},
            headers=csrf_headers(viewer_client),
        )
        assert req.status_code == 201
        gid = req.json()["id"]

        rejected = client.post(
            f"/api/v1/auth/workspace/temporary-access/{gid}/reject",
            json={"note": "Not needed today"},
            headers=csrf_headers(client),
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"
        assert viewer_client.get("/api/v1/auth/me").json()["role"] == "viewer"

        # Owner directly grants temporary editor access
        direct = client.post(
            "/api/v1/auth/workspace/temporary-access/grant",
            json={
                "member_id": viewer_id,
                "requested_role": "editor",
                "duration_minutes": 60,
                "reason": "Covering reporting shift",
            },
            headers=csrf_headers(client),
        )
        assert direct.status_code == 201
        direct_id = direct.json()["id"]
        assert viewer_client.get("/api/v1/auth/me").json()["role"] == "editor"

        # Permanent role update automatically revokes the active temporary grant
        promoted = client.patch(
            f"/api/v1/auth/workspace/members/{viewer_id}",
            json={"role": "editor"},
            headers=csrf_headers(client),
        )
        assert promoted.status_code == 200
        with database.SessionLocal() as db:
            assert db.get(TemporaryRoleGrant, direct_id).status == "revoked"


def test_cross_tenant_and_personal_workspace_boundaries(client, otp_codes):
    _setup_workspace_with_owner(client, otp_codes, email="owner-a@acme.com", name="Owner A")
    viewer_client, _viewer_id = _invite_and_join(
        client, otp_codes, role="viewer", email="viewer-a@acme.com", full_name="Viewer A"
    )

    with viewer_client:
        req = viewer_client.post(
            "/api/v1/auth/workspace/temporary-access/requests",
            json={"requested_role": "editor", "duration_minutes": 15, "reason": "Check quarterly numbers"},
            headers=csrf_headers(viewer_client),
        )
        assert req.status_code == 201
        grant_id = req.json()["id"]

        # Owner of another tenant cannot approve or revoke this grant (404)
        with TestClient(client.app) as other_owner:
            _setup_workspace_with_owner(other_owner, otp_codes, email="owner-b@beta.com", name="Owner B")
            cross_approve = other_owner.post(
                f"/api/v1/auth/workspace/temporary-access/{grant_id}/approve",
                headers=csrf_headers(other_owner),
            )
            assert cross_approve.status_code == 404

        # Personal workspace user cannot request temporary elevation
        with TestClient(client.app) as personal_client:
            resp = personal_client.post(
                "/api/v1/auth/signup",
                json=signup_payload(
                    full_name="Solo User",
                    email="solo@personal.com",
                    workspace_type="personal",
                ),
                headers=csrf_headers(personal_client),
            )
            assert resp.status_code == 202
            finish_signup(personal_client, "solo@personal.com", otp_codes)
            personal_req = personal_client.post(
                "/api/v1/auth/workspace/temporary-access/requests",
                json={"requested_role": "editor", "duration_minutes": 15, "reason": "Personal check"},
                headers=csrf_headers(personal_client),
            )
            assert personal_req.status_code == 403
