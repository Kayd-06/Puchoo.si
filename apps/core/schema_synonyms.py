"""Everyday words people use for the same column, and safe category value hints.

Users ask questions in their own words ("class 10", "std 10", "scores").
The uploaded file may use a different word ("grade", "marks_obtained").
This module maps those everyday words to schema columns and decides which
``Values for <column>`` lines are safe to show to the planning model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from apps.core.data_privacy import safe_value_hint
from apps.core.semantic_layer import parse_schema

# Each group lists words that usually mean the same thing in school and
# business files. Words are lowercase and singular.
SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"grade", "class", "std", "standard", "gradelevel"}),
    frozenset({"mark", "score", "point"}),
    frozenset({"student", "pupil", "learner", "kid"}),
    frozenset({"teacher", "faculty", "instructor"}),
    frozenset({"section", "division", "sec"}),
    frozenset({"customer", "client", "buyer"}),
    frozenset({"vendor", "supplier"}),
    frozenset({"employee", "staff", "worker"}),
    frozenset({"revenue", "turnover", "sale"}),
    frozenset({"department", "dept"}),
)

_GROUPS_BY_WORD: dict[str, list[int]] = {}
for _index, _group in enumerate(SYNONYM_GROUPS):
    for _word in _group:
        _GROUPS_BY_WORD.setdefault(_word, []).append(_index)

# Columns whose values must never be shown to a model, even with few values.
_PRIVATE_COLUMN_WORDS = frozenset({
    "name", "fullname", "firstname", "lastname", "surname", "email", "mail",
    "phone", "mobile", "contact", "telephone", "tel", "address", "addr", "aadhaar", "aadhar",
    "pan", "ssn", "passport", "password", "passwd", "pwd", "token", "secret", "key", "otp",
    "id", "uuid", "dob", "birth", "birthdate", "salary", "account", "ifsc",
    "gstin", "upi", "card", "roll", "rollno", "admission", "registration", "party",
    "remark", "note", "comment", "description",
})

# School/business category columns that may carry short labels with a small
# number, such as "Grade 10" or "10th". Other columns keep the strict rule
# that a hint value cannot contain a digit.
LABEL_CATEGORY_COLUMNS = frozenset({
    "grade", "grades", "grade_level", "class", "class_name", "standard", "std",
    "section", "sections", "division", "subject", "subjects", "department",
    "departments", "dept", "stream", "batch", "semester", "term", "branch",
})

# "Grade 10", "Class 9", "10th", "XII A", "Sem 2": a short word plus at most
# two digits, or a small number plus a short word. Never long digit runs.
_LABEL_WITH_NUMBER = re.compile(
    r"^(?:[A-Za-z][A-Za-z .\-]{0,20}[\s\-]?)?\d{1,2}(?:st|nd|rd|th)?(?:[\s\-]?[A-Za-z]{1,3})?$"
    r"|^\d{1,2}(?:st|nd|rd|th)?[\s\-]?[A-Za-z][A-Za-z .\-]{0,20}$",
    re.IGNORECASE,
)
_MAX_HINT_VALUES = 12
_MAX_HINT_LINE_CHARS = 400


def singular(word: str) -> str:
    word = word.lower()
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us")):
        return word[:-1]
    return word


def identifier_words(identifier: str) -> set[str]:
    """Words inside a table or column name: 'marks_obtained' -> {mark, obtained}."""

    words: set[str] = set()
    for part in re.split(r"[^A-Za-z0-9]+", identifier):
        if not part:
            continue
        for piece in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", part) or [part]:
            if piece.isalpha():
                words.add(singular(piece))
    return words


def column_is_private(column: str) -> bool:
    lowered = column.lower().strip()
    if lowered == "id" or lowered.endswith("_id") or lowered.endswith("id") and "_" in lowered:
        return True
    words = identifier_words(column)
    compact = re.sub(r"[^a-z]", "", lowered)
    return bool(words & _PRIVATE_COLUMN_WORDS) or compact in _PRIVATE_COLUMN_WORDS or compact in {"fullname", "firstname", "lastname", "rollno"}


def is_label_category_column(column: str) -> bool:
    return column.strip().lower() in LABEL_CATEGORY_COLUMNS and not column_is_private(column)


def safe_label_value(value: object) -> bool:
    """Allow short labels that carry a small number, like 'Grade 10' or '10th'."""

    if safe_value_hint(value):
        return True
    text = str(value).strip()
    if not text or len(text) > 20:
        return False
    return bool(_LABEL_WITH_NUMBER.match(text))


def _split_hint_values(text: str) -> list[str]:
    values: list[str] = []
    for match in re.finditer(r"'((?:''|[^'])*)'|\"((?:\\\"|[^\"])*)\"", text):
        values.append(match.group(1) if match.group(1) is not None else match.group(2))
    return values


def safe_value_line(line: str) -> bool:
    """Decide whether a ``Values for <column>: ...`` line may reach the planner."""

    match = re.match(r"Values for ([^:]+):\s*(.*)$", line)
    if not match:
        return False
    column, rest = match.group(1).strip(), match.group(2)
    if column_is_private(column) or len(line) > _MAX_HINT_LINE_CHARS:
        return False
    values = _split_hint_values(rest)
    if not values or len(values) > _MAX_HINT_VALUES:
        return False
    check = safe_label_value if is_label_category_column(column) else safe_value_hint
    return all(check(value) for value in values)


@dataclass(frozen=True)
class SynonymMatch:
    user_word: str
    columns: tuple[str, ...]

    ambiguous: bool = False


def _question_words(question: str) -> list[str]:
    return [singular(token) for token in re.findall(r"[A-Za-z]+", question.lower())]


def synonym_matches(schema: str, question: str) -> list[SynonymMatch]:
    """Find question words that are everyday synonyms of schema columns."""

    tables = parse_schema(schema)
    if not tables:
        return []
    schema_words: set[str] = set()
    columns: list[str] = []
    for table in tables:
        schema_words |= identifier_words(table.name)
        for column in table.columns:
            schema_words |= identifier_words(column)
            if column not in columns:
                columns.append(column)
    matches: list[SynonymMatch] = []
    seen: set[str] = set()
    for word in _question_words(question):
        if word in seen:
            continue
        found: list[str] = []
        direct = word in schema_words
        if direct:
            # The file uses this word itself. Only speak up when another
            # column could mean the same thing (grade and class_section).
            for group_index in _GROUPS_BY_WORD.get(word, []):
                for column in columns:
                    words = identifier_words(column)
                    if word in words and column not in found:
                        found.append(column)
        group_words = set().union(*(SYNONYM_GROUPS[g] for g in _GROUPS_BY_WORD.get(word, [])), set())
        if not direct:
            for column in columns:
                if identifier_words(column) & group_words and column not in found:
                    found.append(column)
        if direct:
            others = [
                c for c in columns
                if c not in found and (identifier_words(c) & group_words) - {word}
            ]
            if found and others:
                seen.add(word)
                matches.append(SynonymMatch(word, tuple(found + others), ambiguous=True))
            continue
        if found:
            seen.add(word)
            # Columns about the same thing (student_id, student_name) are one
            # concept. Different concepts (grade vs class_section) are ambiguous.
            concepts = [frozenset(identifier_words(column) & set().union(*(SYNONYM_GROUPS[g] for g in _GROUPS_BY_WORD[word]))) for column in found]
            shared = set(concepts[0]).intersection(*concepts[1:]) if concepts else set()
            matches.append(SynonymMatch(word, tuple(found), ambiguous=len(found) > 1 and not shared))
    return matches


def synonym_expanded_words(schema: str, question: str) -> set[str]:
    """Schema words that the question reaches through a synonym."""

    expanded: set[str] = set()
    for match in synonym_matches(schema, question):
        for column in match.columns:
            expanded |= identifier_words(column)
    return expanded


def _values_for_column(schema: str, column: str) -> str | None:
    for line in schema.splitlines():
        if line.startswith(f"Values for {column}: ") and safe_value_line(line):
            return line.split(": ", 1)[1]
    return None


def synonym_hint_text(schema: str, question: str) -> str:
    """Short, server-written hints that map everyday words to schema columns."""

    lines: list[str] = []
    for match in synonym_matches(schema, question):
        if match.ambiguous:
            lines.append(
                f"The question uses '{match.user_word}', which could match more than one column: "
                + ", ".join(match.columns)
                + ". If the question does not make the meaning clear, ask a short clarifying question."
            )
            continue
        column = match.columns[0]
        line = f"The question uses '{match.user_word}', an everyday synonym of the column '{column}'."
        values = _values_for_column(schema, column)
        if values:
            line += f" Stored values for {column}: {values}. Filter with the stored value, not the user's wording."
        line += " Map it and mention the mapping in assumptions instead of treating it as missing data."
        lines.append(line)
    if not lines:
        return ""
    return "Server synonym hints (trusted schema mapping):\n" + "\n".join(lines)


__all__ = [
    "LABEL_CATEGORY_COLUMNS", "SYNONYM_GROUPS", "SynonymMatch", "column_is_private",
    "identifier_words", "is_label_category_column", "safe_label_value", "safe_value_line",
    "singular", "synonym_expanded_words", "synonym_hint_text", "synonym_matches",
]
