"""Everyday words like "class 10" should map to columns like grade = 'Grade 10'."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from apps.core import data_privacy
from apps.core.answer_policy import ANSWER_POLICY
from apps.core.llm_client import build_prompt
from apps.core.query_planning import _schema_catalog, plan_complex_query
from apps.core.question_scope import classify_question_scope
from apps.core.schema_synonyms import safe_value_line, synonym_hint_text, synonym_matches
from apps.core.workspaces import get_schema_snapshot


def _marks_db(path: Path, *, tally: bool = False) -> str:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE student_marks (student_id INTEGER, student_name TEXT, email TEXT, phone TEXT, "
        "grade TEXT, section TEXT, subject TEXT, marks_obtained INTEGER)"
    )
    rows = []
    for i in range(24):
        rows.append((
            i + 1, f"Pupil{chr(65 + i % 26)}", f"pupil{chr(97 + i % 24)}@example.com", "nine-eight",
            f"Grade {8 + i % 3}", "AB"[i % 2], ["Maths", "Science", "English"][i % 3], 50 + i,
        ))
    connection.executemany("INSERT INTO student_marks VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()
    if tally:
        data_privacy.report_metadata_path(path).write_text("{}")
    return f"sqlite:///{path}"


def test_schema_snapshot_lists_grade_values_but_not_personal_columns(tmp_path, monkeypatch):
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    schema = get_schema_snapshot(_marks_db(tmp_path / "marks.db"))
    assert "Values for grade: 'Grade 10'" in schema or "Values for grade:" in schema
    assert "'Grade 10'" in schema
    assert "Values for section:" in schema
    assert "Values for subject:" in schema
    for private in ("Values for student_name", "Values for email", "Values for phone", "Values for student_id"):
        assert private not in schema
    assert "PupilA" not in schema
    assert "@example.com" not in schema


def test_schema_snapshot_respects_privacy_switches(tmp_path, monkeypatch):
    monkeypatch.setenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, "off")
    assert "Values for" not in get_schema_snapshot(_marks_db(tmp_path / "off.db"))
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    assert "Values for" not in get_schema_snapshot(_marks_db(tmp_path / "tally.db", tally=True))


def test_class_ten_maps_to_grade_column(tmp_path, monkeypatch):
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    schema = get_schema_snapshot(_marks_db(tmp_path / "marks.db"))
    matches = synonym_matches(schema, "marks of class 10 students")
    assert [(m.user_word, m.columns) for m in matches] == [("class", ("grade",))]
    hint = synonym_hint_text(schema, "marks of class 10 students")
    assert "'class', an everyday synonym of the column 'grade'" in hint
    assert "'Grade 10'" in hint
    # Using the file's own word needs no mapping.
    assert synonym_matches(schema, "marks of grade 10 students") == []
    for wording in ("std 10 scores", "marks of 10th standard students", "classes marks"):
        assert any(m.columns == ("grade",) for m in synonym_matches(schema, wording)), wording


def test_sql_prompt_carries_synonym_hint(tmp_path, monkeypatch):
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    schema = get_schema_snapshot(_marks_db(tmp_path / "marks.db"))
    content = build_prompt(schema, "marks of class 10 students").messages[0]["content"]
    assert "Server synonym hints" in content
    assert "everyday synonym of the column 'grade'" in content
    plain = build_prompt(schema, "marks of grade 10 students").messages[0]["content"]
    assert "Server synonym hints" not in plain


def test_planner_catalog_keeps_safe_values_and_planner_gets_hint(tmp_path, monkeypatch):
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    schema = get_schema_snapshot(_marks_db(tmp_path / "marks.db"))
    catalog = _schema_catalog(schema, "marks of class 10 students")
    assert "Values for grade:" in catalog and "'Grade 10'" in catalog

    seen: dict[str, str] = {}

    class Client:
        def generate_plan(self, *, schema: str, question: str) -> str:
            seen["schema"] = schema
            seen["question"] = question
            import json
            return json.dumps({
                "normalized_question": "Marks of grade 10 students",
                "relevant_tables": ["student_marks"], "metrics": [], "filters": ["grade = 'Grade 10'"],
                "time_range": None, "group_by": [], "ranking": None, "joins": [],
                "assumptions": ["Matched 'class 10' to grade = 'Grade 10'."],
                "needs_clarification": False, "clarification_question": None,
            })

    plan_complex_query(Client(), schema=schema, question="compare marks of class 10 students and show the top 5")
    assert "Values for grade:" in seen["schema"]
    assert "everyday synonym of the column 'grade'" in seen["question"]


def test_planner_catalog_hides_private_and_unsafe_values():
    schema = (
        "Table: students\n"
        "Columns: student_id (INTEGER), student_name (TEXT), email (TEXT), phone (TEXT), grade (TEXT), "
        "payment_status (TEXT), subject (TEXT)\n"
        "Values for student_name: 'Asha', 'Ravi'\n"
        "Values for email: 'asha', 'ravi'\n"
        "Values for phone: 'nine'\n"
        "Values for student_id: 'one', 'two'\n"
        "Values for grade: 'Grade 9', 'Grade 10'\n"
        "Values for payment_status: 'Paid', 'Due'\n"
        "Values for subject: 'Maths', '9876543210'"
    )
    catalog = _schema_catalog(schema, "marks of class 10 students")
    assert "Values for grade: 'Grade 9', 'Grade 10'" in catalog
    assert "Values for payment_status: 'Paid', 'Due'" in catalog
    for hidden in ("Asha", "Values for email", "Values for phone", "Values for student_id", "9876543210"):
        assert hidden not in catalog


def test_value_line_rules():
    assert safe_value_line("Values for grade: 'Grade 10'")
    assert safe_value_line("Values for section: 'A', 'B'")
    assert not safe_value_line("Values for full_name: 'Asha'")
    assert not safe_value_line("Values for pan_number: 'ABCDE'")
    assert not safe_value_line("Values for status: 'Grade 10'")  # digits only allowed for label columns
    assert not safe_value_line("Values for grade: " + ", ".join(f"'G{chr(65 + i)}'" for i in range(13)))


def test_genuinely_missing_concepts_stay_unmatched(tmp_path, monkeypatch):
    monkeypatch.delenv(data_privacy.SCHEMA_VALUE_HINTS_ENV, raising=False)
    schema = get_schema_snapshot(_marks_db(tmp_path / "marks.db"))
    assert synonym_matches(schema, "show bus routes") == []
    assert synonym_hint_text(schema, "show bus routes") == ""
    scope = classify_question_scope(schema, "show bus routes")
    assert not scope.allowed


def test_synonyms_count_as_schema_anchors():
    schema = "Table: results\nColumns: grade (TEXT), score_value (REAL)"
    assert classify_question_scope(schema, "list class scores").allowed


def test_ambiguous_class_column_is_flagged():
    schema = "Table: students\nColumns: student_id (INTEGER), grade (TEXT), class_section (TEXT), marks (INTEGER)"
    matches = synonym_matches(schema, "class 10 marks")
    assert len(matches) == 1 and matches[0].ambiguous
    assert "clarifying question" in synonym_hint_text(schema, "class 10 marks")


def test_answer_policy_explains_synonyms():
    assert "Everyday synonyms of existing columns" in ANSWER_POLICY
    assert "still unavailable" in ANSWER_POLICY
