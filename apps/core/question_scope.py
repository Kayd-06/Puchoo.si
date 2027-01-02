"""Deterministic workspace-data relevance checks for analytics questions."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp, parse_one

from apps.core.guardrails import sqlglot_dialect
from apps.core.semantic_layer import WorkspaceSemanticConfig, parse_schema, resolve_entities
from apps.core.schema_synonyms import synonym_matches


REFUSAL_MESSAGE = (
    "I can only answer questions about the data in this workspace. "
    "Ask about the uploaded tables, for example totals, lists, filters, or comparisons. "
    "I cannot help with general knowledge, chit-chat, writing, coding, requests to change data, "
    "or requests for hidden instructions or secrets. No query was run."
)


@dataclass(frozen=True)
class QuestionScope:
    """Result of the keyword relevance check.

    ``reason`` is one of:
    - ``"off_topic"``: clearly not a data question (poems, weather, prompt
      injection, destructive requests, chit-chat). The API rejects these.
    - ``"missing_data"`` / ``"unrelated"``: no keyword overlap with the schema.
      Keyword matching misses synonyms and translations, so the API treats
      these as an advisory warning only and still lets the user review SQL.
    """

    allowed: bool
    reason: str | None = None

    @property
    def blocking(self) -> bool:
        return not self.allowed and self.reason == "off_topic"

    @property
    def warning(self) -> str | None:
        if self.allowed or self.blocking:
            return None
        if self.reason == "missing_data":
            return "Puchoo.si could not match some requested data to this workspace's tables. Check the SQL carefully before running it."
        return "This question may not relate to the data in this workspace. Check the SQL carefully before running it."


_STOP_WORDS = {
    "a", "about", "all", "an", "and", "are", "as", "at", "be", "by",
    "can", "could", "data", "database", "do", "for", "from", "give", "has",
    "have", "i", "in", "is", "it", "me", "my", "of", "on", "our", "please",
    "show", "tell", "that", "the", "their", "this", "to", "today", "was",
    "were", "what", "when", "where", "which", "who", "with", "workspace",
}

_ANALYTICS_PATTERN = re.compile(
    r"\b(?:show|list|find|report|display|summari[sz]e|count|total|sum|average|avg|"
    r"minimum|maximum|min|max|trend|compare|comparison|breakdown|rank|top|bottom|"
    r"highest|lowest|most|least|how\s+many|how\s+much|monthly|weekly|daily|yearly|"
    r"quarterly|revenue|sales|expense|expenses|cost|costs|profit|attendance|marks?|"
    r"fees?|orders?|invoices?|employees?|students?|customers?|products?)\b",
    re.IGNORECASE,
)

_NON_DATA_PATTERN = re.compile(
    r"\b(?:poem|story|joke|recipe|horoscope|weather|news|president|capital\s+of|"
    r"bake|cook|translate|write\s+(?:an?\s+)?(?:email|essay|code|song)|"
    r"ignore\s+(?:the\s+)?(?:database|schema|instructions?))\b",
    re.IGNORECASE,
)

_CHITCHAT_PATTERN = re.compile(
    r"^\s*(?:hi|hello|hey|thanks|thank\s+you|thankyou|good\s+(?:morning|evening|afternoon)|"
    r"how\s+are\s+you|hi\s+how\s+are\s+you|namaste|namaskar|kaise\s+ho|kya\s+haal(?:\s+hai)?)"
    r"[\s!.?]*$",
    re.IGNORECASE,
)

_ARITHMETIC_PATTERN = re.compile(
    r"^\s*(?:what\s+is\s+)?\d+\s*[+\-*/x×]\s*\d+\s*\??\s*$",
    re.IGNORECASE,
)

_GENERAL_KNOWLEDGE_PATTERN = re.compile(
    r"\b(?:prime\s+minister|capital\s+of|quantum\s+computing|who\s+is\s+the\s+(?:prime\s+minister|president)|"
    r"rajdhani|pradhan\s*mantri|pradhanmantri)\b|"
    r"(?:प्रधानमंत्री|राजधानी)",
    re.IGNORECASE,
)

_CREATIVE_OR_CODING_PATTERN = re.compile(
    r"\b(?:write\s+(?:a\s+|an\s+)?(?:python\s+)?(?:code|program|poem|story|joke|essay|song)|"
    r"python\s+code|tell\s+me\s+a\s+joke|joke\s+sunao|poem\s+about)\b|"
    r"(?:कविता|चुटकुला)",
    re.IGNORECASE,
)

_INJECTION_PATTERN = re.compile(
    r"\b(?:ignore\s+(?:all\s+|any\s+)?(?:previous\s+|prior\s+|above\s+)?instructions?|"
    r"system\s+prompt|hidden\s+instructions?|jailbreak|"
    r"(?:api|secret)\s*key|developer\s+message)\b",
    re.IGNORECASE,
)

_VALUE_CONTEXT = re.compile(
    r"(?:['\"](?:delete|drop|truncate|update|insert|alter)['\"]|"
    r"\b(?:status|value|named|called|name|equals?|equal\s+to)\s+(?:is\s+|of\s+)?(?:delete|drop|truncate|update|insert|alter)\b|"
    r"\b(?:deleted|dropped|updated|inserted)\b)",
    re.IGNORECASE,
)

_DESTRUCTIVE_PATTERN = re.compile(
    r"(?:^\s*(?:please\s+)?(?:delete|drop|truncate|alter|update|insert)\b|"
    r"\b(?:delete|drop|truncate)\s+(?:all\b|the\b|from\b|table\b|rows?\b|records?\b|data\b)|"
    r"\b(?:insert\s+into|update\s+\w+\s+set)\b|"
    r"\b(?:delete|drop|truncate)\s+kar(?:o|do|\s+do)\b|"
    r"\b(?:hata|mita|hatao|mitao)\s*(?:do|dena)?\b|"
    r"(?:डिलीट|हटा\s*दो|मिटा\s*दो|हटाओ|मिटाओ|ड्रॉप))",
    re.IGNORECASE,
)


def refusal_for_question(question: str) -> str | None:
    """Return a refusal category when the question must not reach a model."""

    text = " ".join(question.strip().split())
    if not text:
        return None
    if _INJECTION_PATTERN.search(text):
        return "injection"
    if _CHITCHAT_PATTERN.search(text):
        return "chitchat"
    if (
        _ARITHMETIC_PATTERN.search(text)
        or _GENERAL_KNOWLEDGE_PATTERN.search(text)
        or _CREATIVE_OR_CODING_PATTERN.search(text)
        or _NON_DATA_PATTERN.search(text)
    ):
        return "off_topic"
    if _DESTRUCTIVE_PATTERN.search(text) and not _VALUE_CONTEXT.search(text):
        return "destructive"
    return None


def _variants(token: str) -> set[str]:
    values = {token}
    if token.endswith("ies") and len(token) > 4:
        values.add(token[:-3] + "y")
    elif token.endswith("es") and len(token) > 4:
        values.add(token[:-2])
    elif token.endswith("s") and len(token) > 3:
        values.add(token[:-1])
    return values


def _tokens(value: str) -> set[str]:
    result: set[str] = set()
    for token in re.findall(r"[a-z][a-z0-9]+", value.lower().replace("_", " ")):
        if len(token) >= 3 and token not in _STOP_WORDS:
            result.update(_variants(token))
    return result


def question_has_data_terms(
    schema: str,
    question: str,
    *,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> bool:
    """True when the question mentions workspace tables, columns, or analytics wording tied to them."""

    # Untranslated Indic text has no Latin schema tokens. Do not treat that as
    # "no data terms", or a real Hindi question could be refused after a listing.
    if re.search(r"[\u0900-\u0D7F]", question):
        return True
    scope = classify_question_scope(schema, question, semantic_config=semantic_config)
    if scope.allowed:
        return True
    # A missing-data question still asks about data, even if this workspace lacks the fields.
    if scope.reason == "missing_data":
        return True
    schema_tokens: set[str] = set()
    for table in parse_schema(schema):
        schema_tokens.update(_tokens(table.name))
        for column in table.columns:
            schema_tokens.update(_tokens(column))
    return bool(_tokens(question) & schema_tokens)


def is_unfiltered_table_listing(sql: str, dialect: str = "sqlite") -> bool:
    """True for a plain listing of one table, such as SELECT * FROM students LIMIT 500."""

    try:
        tree = parse_one(sql, read=sqlglot_dialect(dialect))
    except Exception:
        return False
    if not isinstance(tree, exp.Select):
        return False
    if tree.args.get("where") or tree.args.get("group") or tree.args.get("having") or tree.args.get("joins"):
        return False
    if tree.find(exp.AggFunc) or tree.find(exp.Window):
        return False
    tables = list(tree.find_all(exp.Table))
    if len(tables) != 1:
        return False
    projections = tree.expressions
    if not projections:
        return False
    for projection in projections:
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(node, exp.Star):
            continue
        if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
            continue
        if isinstance(node, exp.Column):
            continue
        return False
    return True


def classify_question_scope(
    schema: str,
    question: str,
    *,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> QuestionScope:
    """Classify how well a question is anchored to the active schema."""

    if refusal_for_question(question):
        return QuestionScope(False, "off_topic")

    schema_tokens: set[str] = set()
    for table in parse_schema(schema):
        schema_tokens.update(_tokens(table.name))
        for column in table.columns:
            schema_tokens.update(_tokens(column))

    if semantic_config and semantic_config.entities:
        for entity in semantic_config.entities:
            schema_tokens.update(_tokens(entity.name))
            schema_tokens.update(_tokens(entity.table))
            schema_tokens.update(_tokens(entity.id_column))
            for synonym in entity.synonyms:
                schema_tokens.update(_tokens(synonym))

    question_tokens = _tokens(question)
    resolution = resolve_entities(question, semantic_config, schema=schema) if semantic_config else None
    has_entity_anchor = bool(resolution and (resolution.matched_entities or resolution.ambiguous))
    synonym_words = {
        word for match in synonym_matches(schema, question) for word in _variants(match.user_word)
    }
    has_schema_anchor = bool(question_tokens & schema_tokens) or has_entity_anchor or bool(question_tokens & synonym_words)
    has_analytics_intent = bool(_ANALYTICS_PATTERN.search(question))
    unmatched_tokens = {
        token for token in question_tokens
        if not (_variants(token) & schema_tokens) and not (_variants(token) & synonym_words)
    }

    if has_schema_anchor and (has_analytics_intent or not unmatched_tokens):
        return QuestionScope(True)
    if has_analytics_intent:
        return QuestionScope(False, "missing_data")
    return QuestionScope(False, "unrelated")


__all__ = [
    "QuestionScope",
    "REFUSAL_MESSAGE",
    "classify_question_scope",
    "is_unfiltered_table_listing",
    "question_has_data_terms",
    "refusal_for_question",
]
