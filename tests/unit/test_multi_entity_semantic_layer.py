"""Unit and API tests for the multi-entity workspace semantic layer."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.api.session import session_manager
from apps.core.clarifications import resolve_clarifications
from apps.core.query_planning import plan_complex_query
from apps.core.question_scope import classify_question_scope
from apps.core.semantic_layer import (
    CustomMetricDefinition,
    DisambiguationRule,
    EntityDefinition,
    EntityRelationship,
    WorkspaceSemanticConfig,
    build_query_plan,
    focus_schema_for_question,
    format_semantic_context,
    plan_semantic_feedback,
    resolve_entities,
    select_relevant_schema,
)
from backend import database
from backend.database import configure_database, init_db
from backend.main import create_app
from backend.models import User
from backend.rate_limit import authenticated_limiter, connection_limiter, limiter, public_limiter
from backend.tests.conftest import csrf_headers, finish_signup, signup_payload


SCHOOL_SCHEMA = """Table: students
Columns: student_id (TEXT), full_name (TEXT), grade (TEXT), section (TEXT)

Table: vendors
Columns: vendor_id (TEXT), vendor_name (TEXT), service_type (TEXT), contact_email (TEXT)

Table: summer_camp_students
Columns: camp_student_id (TEXT), full_name (TEXT), camp_batch (TEXT), fee_amount (REAL)

Table: fee_payments
Columns: payment_id (INTEGER), student_id (TEXT), amount_paid (REAL), status (TEXT)

Table: vendor_invoices
Columns: invoice_id (INTEGER), vendor_id (TEXT), amount_due (REAL), status (TEXT)

Table: library_books
Columns: book_id (INTEGER), title (TEXT), author (TEXT)"""


def school_semantic_config() -> WorkspaceSemanticConfig:
    return WorkspaceSemanticConfig(
        entities=(
            EntityDefinition(
                name="student",
                table="students",
                id_column="student_id",
                id_prefix="STU",
                synonyms=("pupil", "enrolled student", "regular student"),
                description="Full-time enrolled school students with STU IDs.",
                relationships=(
                    EntityRelationship(
                        target_entity="fee_payments",
                        source_column="student_id",
                        target_column="student_id",
                        description="Tuition fee payments made by regular students.",
                    ),
                ),
            ),
            EntityDefinition(
                name="vendor",
                table="vendors",
                id_column="vendor_id",
                id_prefix="VEN",
                synonyms=("supplier", "contractor"),
                description="External school suppliers and service vendors with VEN IDs.",
                relationships=(
                    EntityRelationship(
                        target_entity="vendor_invoices",
                        source_column="vendor_id",
                        target_column="vendor_id",
                        description="Invoices billed by school vendors.",
                    ),
                ),
            ),
            EntityDefinition(
                name="camp_student",
                table="summer_camp_students",
                id_column="camp_student_id",
                id_prefix="CMP",
                synonyms=("summer camp student", "camp attendee", "camper"),
                description="Short-term summer camp participants with CMP IDs.",
            ),
        ),
        metrics=(
            CustomMetricDefinition(
                name="camp_fee_collection",
                phrases=("camp fee collection", "summer camp fees"),
                required_columns=("camp_student_id", "fee_amount"),
                formula="SUM(summer_camp_students.fee_amount)",
                grain="camp_student",
                output_alias="total_camp_fees",
            ),
        ),
        disambiguation_rules=(
            DisambiguationRule(
                term="participant",
                candidate_entities=("student", "camp_student"),
                clarification_question="Do you mean regular enrolled students (STU) or summer camp students (CMP)?",
            ),
        ),
    )


def _create_school_sqlite(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE students (student_id TEXT PRIMARY KEY, full_name TEXT, grade TEXT, section TEXT);
            CREATE TABLE vendors (vendor_id TEXT PRIMARY KEY, vendor_name TEXT, service_type TEXT, contact_email TEXT);
            CREATE TABLE summer_camp_students (camp_student_id TEXT PRIMARY KEY, full_name TEXT, camp_batch TEXT, fee_amount REAL);
            INSERT INTO students VALUES ('STU-101', 'Aarav Sharma', 'Grade 10', 'A');
            INSERT INTO vendors VALUES ('VEN-12', 'Apex Books', 'Stationery', 'billing@apex.example');
            INSERT INTO summer_camp_students VALUES ('CMP-05', 'Diya Nair', 'Robotics', 3500.0);
            """
        )
        conn.commit()
    finally:
        conn.close()
    return f"sqlite:///{db_path.as_posix()}"


class _FakePlannerClient:
    def __init__(self) -> None:
        self.last_schema = ""
        self.last_question = ""

    def generate_plan(self, *, schema: str, question: str) -> str:
        self.last_schema = schema
        self.last_question = question
        return json.dumps(
            {
                "normalized_question": "Show details for STU-101",
                "relevant_tables": ["students"],
                "metrics": [],
                "filters": ["students.student_id = 'STU-101'"],
                "time_range": None,
                "group_by": [],
                "ranking": None,
                "joins": [],
                "assumptions": ["Matched STU-101 to student (students.student_id)."],
                "needs_clarification": False,
                "clarification_question": None,
                "answer_status": "complete",
                "limitations": [],
                "unavailable_reason": None,
            }
        )


# --- Deterministic resolution & planning tests ---


@pytest.mark.parametrize(
    ("question", "expected_entity", "expected_table", "expected_column", "expected_token"),
    [
        ("Show details for STU-101", "student", "students", "student_id", "STU-101"),
        ("Get invoice history for VEN-12", "vendor", "vendors", "vendor_id", "VEN-12"),
        ("Show fee status of CMP-05", "camp_student", "summer_camp_students", "camp_student_id", "CMP-05"),
        ("Look up stu101 please", "student", "students", "student_id", "stu101"),
        ("Check student STU-101 grade", "student", "students", "student_id", "STU-101"),
    ],
)
def test_prefixed_id_routes_deterministically(
    question: str,
    expected_entity: str,
    expected_table: str,
    expected_column: str,
    expected_token: str,
) -> None:
    cfg = school_semantic_config()
    result = resolve_entities(question, cfg, schema=SCHOOL_SCHEMA)
    assert not result.ambiguous
    assert result.clarification is None
    assert len(result.matched_entities) == 1
    match = result.matched_entities[0]
    assert match.entity_name == expected_entity
    assert match.table == expected_table
    assert match.id_column == expected_column
    assert match.matched_by == "prefixed_id"
    assert match.matched_value == expected_token
    assert match.filter_hint == f"{expected_table}.{expected_column} = '{expected_token}'"

    plan = build_query_plan(SCHOOL_SCHEMA, question, semantic_config=cfg)
    assert expected_entity in plan.entities
    assert expected_table in plan.tables
    assert any(expected_token in item for item in plan.filters)


def test_multiple_prefixed_ids_resolve_both_entities_without_ambiguity() -> None:
    cfg = school_semantic_config()
    result = resolve_entities("Compare records for STU-101 and VEN-12", cfg, schema=SCHOOL_SCHEMA)
    assert not result.ambiguous
    assert [m.entity_name for m in result.matched_entities] == ["student", "vendor"]
    plan = build_query_plan(SCHOOL_SCHEMA, "Compare records for STU-101 and VEN-12", semantic_config=cfg)
    assert "students" in plan.tables
    assert "vendors" in plan.tables


@pytest.mark.parametrize(
    ("question", "expected_entity", "expected_table"),
    [
        ("List all suppliers", "vendor", "vendors"),
        ("Show contractor contact emails", "vendor", "vendors"),
        ("Count all pupils in Grade 10", "student", "students"),
        ("Show all enrolled students", "student", "students"),
        ("List all summer camp students", "camp_student", "summer_camp_students"),
        ("Show camp attendees by batch", "camp_student", "summer_camp_students"),
    ],
)
def test_synonym_and_specific_name_matching(question: str, expected_entity: str, expected_table: str) -> None:
    cfg = school_semantic_config()
    result = resolve_entities(question, cfg, schema=SCHOOL_SCHEMA)
    assert not result.ambiguous
    assert [m.entity_name for m in result.matched_entities] == [expected_entity]
    plan = build_query_plan(SCHOOL_SCHEMA, question, semantic_config=cfg)
    assert expected_table in plan.tables
    assert expected_entity in plan.entities


def test_unprefixed_id_triggers_clarification_across_entities() -> None:
    cfg = school_semantic_config()
    result = resolve_entities("Look up ID 102", cfg, schema=SCHOOL_SCHEMA)
    assert result.ambiguous
    assert result.clarification is not None
    assert result.clarification["reason"] == "ambiguous_entity"
    assert "102" in result.clarification["message"]
    assert result.candidate_entities == ["student", "vendor", "camp_student"]
    suggestions = result.clarification["suggestions"]
    assert any("student" in s and "STU" in s for s in suggestions)
    assert any("vendor" in s and "VEN" in s for s in suggestions)
    assert any("camp_student" in s and "CMP" in s for s in suggestions)


def test_overlapping_entity_noun_triggers_clarification() -> None:
    cfg = school_semantic_config()
    result = resolve_entities("List all students", cfg, schema=SCHOOL_SCHEMA)
    assert result.ambiguous
    assert result.clarification is not None
    assert result.clarification["reason"] == "ambiguous_entity"
    assert set(result.candidate_entities) == {"student", "camp_student"}
    suggestions = result.clarification["suggestions"]
    assert len(suggestions) == 2
    assert any("students" in s and "STU" in s for s in suggestions)
    assert any("summer_camp_students" in s and "CMP" in s for s in suggestions)


def test_explicit_disambiguation_rule_triggers_custom_question() -> None:
    cfg = school_semantic_config()
    result = resolve_entities("Count all participants this month", cfg, schema=SCHOOL_SCHEMA)
    assert result.ambiguous
    assert result.clarification is not None
    assert result.clarification["message"] == "Do you mean regular enrolled students (STU) or summer camp students (CMP)?"
    assert result.candidate_entities == ["student", "camp_student"]


def test_resolve_clarifications_replays_selected_entity_cleanly() -> None:
    cfg = school_semantic_config()
    _, clarification = resolve_clarifications(SCHOOL_SCHEMA, "List all students", [], semantic_config=cfg)
    assert clarification is not None
    assert clarification["reason"] == "ambiguous_entity"

    camp_choice = next(s for s in clarification["suggestions"] if "camp_student" in s)
    updated_question, next_clarification = resolve_clarifications(
        SCHOOL_SCHEMA,
        "List all students",
        [{"reason": "ambiguous_entity", "choice": camp_choice}],
        semantic_config=cfg,
    )
    assert next_clarification is None
    assert "Selected entity: camp_student" in updated_question

    plan = build_query_plan(SCHOOL_SCHEMA, updated_question, semantic_config=cfg)
    assert plan.entities == ["camp_student"]
    assert "summer_camp_students" in plan.tables


def test_schema_selection_focusing_planner_context_and_custom_metrics() -> None:
    cfg = school_semantic_config()
    plan = build_query_plan(
        SCHOOL_SCHEMA,
        "Show camp fee collection for CMP-05",
        semantic_config=cfg,
    )
    assert "camp_fee_collection" in plan.metrics
    assert "summer_camp_students" in plan.tables
    assert plan.entities == ["camp_student"]

    focused = select_relevant_schema(SCHOOL_SCHEMA, plan, semantic_config=cfg)
    assert "Table: summer_camp_students" in focused
    assert "Resolved workspace entities:" in focused
    assert "Table: library_books" not in focused

    # Focus schema retains entity tables even when many tables exist
    narrowed, narrowed_tables = focus_schema_for_question(
        SCHOOL_SCHEMA,
        "Check CMP-05",
        focus_after=3,
        max_tables=2,
        semantic_config=cfg,
    )
    assert "summer_camp_students" in narrowed_tables
    assert "Table: summer_camp_students" in narrowed

    # Planner prompt receives semantic context
    fake_client = _FakePlannerClient()
    structured = plan_complex_query(
        fake_client,
        schema=SCHOOL_SCHEMA,
        question="Show details for STU-101",
        semantic_config=cfg,
    )
    assert structured.relevant_tables == ["students"]
    assert "Workspace entity semantic layer" in fake_client.last_question
    assert "students.student_id = 'STU-101'" in fake_client.last_question

    # Question scope recognizes configured synonyms and prefixed IDs
    assert classify_question_scope(SCHOOL_SCHEMA, "List all suppliers", semantic_config=cfg).allowed
    assert classify_question_scope(SCHOOL_SCHEMA, "Show details for STU-101", semantic_config=cfg).allowed

    # Relationships appear in plan and formatted context
    stu_plan = build_query_plan(SCHOOL_SCHEMA, "Show details for STU-101", semantic_config=cfg)
    assert "students.student_id = fee_payments.student_id" in stu_plan.relationships
    context_text = format_semantic_context(cfg, resolve_entities("Show details for STU-101", cfg, schema=SCHOOL_SCHEMA))
    assert "students.student_id -> fee_payments.student_id" in context_text
    assert plan_semantic_feedback(stu_plan, "SELECT * FROM students WHERE student_id = 'STU-101'", semantic_config=cfg) == []


def test_semantic_config_validation_rejects_invalid_configs() -> None:
    with pytest.raises(ValueError, match="Duplicate entity name"):
        WorkspaceSemanticConfig.from_dict(
            {
                "entities": [
                    {"name": "student", "table": "students", "id_column": "student_id"},
                    {"name": "student", "table": "students2", "id_column": "id"},
                ]
            }
        )

    with pytest.raises(ValueError, match="Duplicate id_prefix"):
        WorkspaceSemanticConfig.from_dict(
            {
                "entities": [
                    {"name": "student", "table": "students", "id_column": "student_id", "id_prefix": "STU"},
                    {"name": "camp_student", "table": "summer_camp_students", "id_column": "id", "id_prefix": "stu"},
                ]
            }
        )

    with pytest.raises(ValueError, match="Invalid entity table"):
        WorkspaceSemanticConfig.from_dict(
            {
                "entities": [
                    {"name": "student", "table": "students; DROP TABLE users", "id_column": "student_id"},
                ]
            }
        )

    with pytest.raises(ValueError, match="unknown entities"):
        WorkspaceSemanticConfig.from_dict(
            {
                "entities": [
                    {"name": "student", "table": "students", "id_column": "student_id"},
                ],
                "disambiguation_rules": [
                    {"term": "person", "candidate_entities": ["student", "ghost_entity"]},
                ],
            }
        )


# --- API persistence, permissions, tenant isolation, and query flow tests ---


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    configure_database("sqlite:///" + (tmp_path / "semantic_api.db").as_posix())
    init_db()
    limiter.reset()
    connection_limiter.reset()
    public_limiter.reset()
    authenticated_limiter.reset()

    sent_codes: dict[str, str] = {}

    def capture(to_email: str, otp_code: str) -> None:
        sent_codes[to_email] = otp_code

    monkeypatch.setattr("backend.emailer.send_otp_email", capture)
    monkeypatch.setattr("backend.emailer.send_email_changed_notice", lambda *_a, **_k: None)

    saved_workspaces = dict(session_manager.workspaces)
    saved_guardrails = dict(session_manager.workspace_guardrails)
    saved_history = dict(session_manager.query_history)
    saved_schemas = dict(session_manager.schema_snapshots)
    session_manager.workspaces.clear()
    session_manager.workspace_guardrails.clear()
    session_manager.query_history.clear()
    session_manager.schema_snapshots.clear()

    app = create_app(include_product=True)
    with TestClient(app) as client:
        yield client, sent_codes, tmp_path

    session_manager.workspaces.clear()
    session_manager.workspaces.update(saved_workspaces)
    session_manager.workspace_guardrails.clear()
    session_manager.workspace_guardrails.update(saved_guardrails)
    session_manager.query_history.clear()
    session_manager.query_history.update(saved_history)
    session_manager.schema_snapshots.clear()
    session_manager.schema_snapshots.update(saved_schemas)
    limiter.reset()
    connection_limiter.reset()
    public_limiter.reset()
    authenticated_limiter.reset()


def _signup_user(client: TestClient, sent_codes: dict[str, str], *, email: str, full_name: str, workspace_name: str, invite_code: str | None = None) -> str:
    payload = signup_payload(
        full_name=full_name,
        email=email,
        workspace_type="institute",
        workspace_name=workspace_name,
    )
    if invite_code:
        payload["invite_code"] = invite_code
        payload.pop("workspace_name", None)
    resp = client.post("/api/v1/auth/signup", json=payload, headers=csrf_headers(client))
    assert resp.status_code == 202, resp.text
    finish_signup(client, email, sent_codes)
    with database.SessionLocal() as db:
        return db.query(User).filter_by(email=email).one().id


def test_semantic_config_api_persistence_permissions_tenant_isolation_and_clarification(api_env) -> None:
    client, sent_codes, tmp_path = api_env
    owner_id = _signup_user(
        client,
        sent_codes,
        email="owner@school.edu",
        full_name="School Owner",
        workspace_name="Greenfield School",
    )

    # Create invites for editor and viewer before switching users
    editor_invite = client.post("/api/v1/auth/workspace/invite", json={"role": "editor"}, headers=csrf_headers(client))
    assert editor_invite.status_code == 200
    editor_code = editor_invite.json()["code"]

    viewer_invite = client.post("/api/v1/auth/workspace/invite", json={"role": "viewer"}, headers=csrf_headers(client))
    assert viewer_invite.status_code == 200
    viewer_code = viewer_invite.json()["code"]

    workspace_id = "school-semantic-ws"
    db_uri = _create_school_sqlite(tmp_path / "school.db")
    session_manager.workspaces[workspace_id] = {
        "id": workspace_id,
        "name": "Greenfield School Data",
        "owner_user_id": owner_id,
        "database_uri": db_uri,
        "source_type": "file",
        "dialect": "sqlite",
    }
    session_manager.workspace_guardrails[workspace_id] = session_manager.DEFAULT_GUARDRAILS.copy()
    session_manager.query_history[workspace_id] = []
    session_manager.save(active_workspace_id=workspace_id)

    # Default empty config
    empty_resp = client.get(f"/api/workspaces/{workspace_id}/semantic-config")
    assert empty_resp.status_code == 200
    assert empty_resp.json() == {"entities": [], "metrics": [], "disambiguation_rules": []}

    # Save school semantic config as owner
    config_payload = school_semantic_config().to_dict()
    put_resp = client.put(
        f"/api/workspaces/{workspace_id}/semantic-config",
        json=config_payload,
        headers=csrf_headers(client),
    )
    assert put_resp.status_code == 200, put_resp.text
    assert [e["id_prefix"] for e in put_resp.json()["entities"]] == ["STU", "VEN", "CMP"]

    # Invalid config (duplicate prefix) rejected with 400
    bad_payload = {
        "entities": [
            {"name": "a", "table": "students", "id_column": "student_id", "id_prefix": "STU"},
            {"name": "b", "table": "vendors", "id_column": "vendor_id", "id_prefix": "STU"},
        ],
        "metrics": [],
        "disambiguation_rules": [],
    }
    bad_resp = client.put(
        f"/api/workspaces/{workspace_id}/semantic-config",
        json=bad_payload,
        headers=csrf_headers(client),
    )
    assert bad_resp.status_code == 400

    # Survives full database hydration (simulating process restart)
    session_manager.workspaces.clear()
    session_manager.hydrate_from_database()
    reloaded = client.get(f"/api/workspaces/{workspace_id}/semantic-config")
    assert reloaded.status_code == 200
    assert [e["name"] for e in reloaded.json()["entities"]] == ["student", "vendor", "camp_student"]

    # End-to-end /api/query/generate triggers ambiguous_entity clarification for unprefixed ID and overlapping noun
    q_id = client.post(
        f"/api/query/{workspace_id}/generate",
        json={"question": "Look up ID 102"},
        headers=csrf_headers(client),
    )
    assert q_id.status_code == 200, q_id.text
    assert q_id.json()["status"] == "clarification_required"
    assert q_id.json()["reason"] == "ambiguous_entity"
    assert len(q_id.json()["suggestions"]) == 3

    q_students = client.post(
        f"/api/query/{workspace_id}/generate",
        json={"question": "List all students"},
        headers=csrf_headers(client),
    )
    assert q_students.status_code == 200, q_students.text
    assert q_students.json()["status"] == "clarification_required"
    assert q_students.json()["reason"] == "ambiguous_entity"
    assert len(q_students.json()["suggestions"]) == 2

    # Editor can read and update semantic config
    with TestClient(client.app) as editor_client:
        _signup_user(
            editor_client,
            sent_codes,
            email="editor@school.edu",
            full_name="School Editor",
            workspace_name="Ignored",
            invite_code=editor_code,
        )
        assert editor_client.get(f"/api/workspaces/{workspace_id}/semantic-config").status_code == 200
        assert editor_client.put(
            f"/api/workspaces/{workspace_id}/semantic-config",
            json=config_payload,
            headers=csrf_headers(editor_client),
        ).status_code == 200

    # Viewer is blocked (403) on both GET and PUT
    with TestClient(client.app) as viewer_client:
        _signup_user(
            viewer_client,
            sent_codes,
            email="viewer@school.edu",
            full_name="School Viewer",
            workspace_name="Ignored",
            invite_code=viewer_code,
        )
        assert viewer_client.get(f"/api/workspaces/{workspace_id}/semantic-config").status_code == 403
        assert viewer_client.put(
            f"/api/workspaces/{workspace_id}/semantic-config",
            json=config_payload,
            headers=csrf_headers(viewer_client),
        ).status_code == 403

    # Different tenant is isolated (404) on both GET and PUT
    with TestClient(client.app) as other_client:
        _signup_user(
            other_client,
            sent_codes,
            email="owner@other-org.edu",
            full_name="Other Tenant",
            workspace_name="Other School",
        )
        assert other_client.get(f"/api/workspaces/{workspace_id}/semantic-config").status_code == 404
        assert other_client.put(
            f"/api/workspaces/{workspace_id}/semantic-config",
            json=config_payload,
            headers=csrf_headers(other_client),
        ).status_code == 404
