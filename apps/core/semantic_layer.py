"""Structured intent planning, multi-entity resolution, and schema focusing for text-to-SQL.

The planner is deliberately deterministic: models receive an explicit plan and
workspace entity definitions, and cannot redefine registered business metrics,
mix up entity IDs, or silently broaden the schema.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable


_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,15}$")
_MAX_ENTITIES = 50
_MAX_METRICS = 50
_MAX_RULES = 50
_MAX_SYNONYMS = 30
_MAX_RELATIONSHIPS = 30


@dataclass(frozen=True)
class TableDefinition:
    name: str
    columns: tuple[str, ...]
    block: str


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    phrases: tuple[str, ...]
    required_columns: tuple[str, ...]
    formula: str
    grain: str
    output_alias: str


@dataclass(frozen=True)
class EntityRelationship:
    target_entity: str
    source_column: str
    target_column: str
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_entity": self.target_entity,
            "source_column": self.source_column,
            "target_column": self.target_column,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EntityRelationship:
        if not isinstance(raw, dict):
            raise ValueError("Each entity relationship must be an object.")
        target_entity = _validate_identifier(raw.get("target_entity"), "relationship target_entity")
        source_column = _validate_identifier(raw.get("source_column"), "relationship source_column")
        target_column = _validate_identifier(raw.get("target_column"), "relationship target_column")
        description = str(raw.get("description") or "").strip()[:300]
        return cls(
            target_entity=target_entity,
            source_column=source_column,
            target_column=target_column,
            description=description,
        )


@dataclass(frozen=True)
class EntityDefinition:
    name: str
    table: str
    id_column: str
    id_prefix: str | None = None
    synonyms: tuple[str, ...] = ()
    description: str = ""
    relationships: tuple[EntityRelationship, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "table": self.table,
            "id_column": self.id_column,
            "id_prefix": self.id_prefix,
            "synonyms": list(self.synonyms),
            "description": self.description,
            "relationships": [rel.to_dict() for rel in self.relationships],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EntityDefinition:
        if not isinstance(raw, dict):
            raise ValueError("Each entity definition must be an object.")
        name = _validate_identifier(raw.get("name"), "entity name").lower()
        table = _validate_identifier(raw.get("table"), "entity table")
        id_column = _validate_identifier(raw.get("id_column"), "entity id_column")

        raw_prefix = raw.get("id_prefix")
        id_prefix: str | None = None
        if raw_prefix is not None and str(raw_prefix).strip():
            cleaned_prefix = str(raw_prefix).strip().upper()
            if not _PREFIX_RE.match(cleaned_prefix):
                raise ValueError(
                    f"Invalid id_prefix {raw_prefix!r} for entity {name!r}. "
                    "Use 1-16 letters/digits starting with a letter."
                )
            id_prefix = cleaned_prefix

        raw_synonyms = raw.get("synonyms") or ()
        if not isinstance(raw_synonyms, (list, tuple)):
            raise ValueError(f"Synonyms for entity {name!r} must be a list of strings.")
        synonyms_seen: dict[str, str] = {}
        for item in raw_synonyms:
            cleaned = re.sub(r"\s+", " ", str(item or "").strip())
            if cleaned:
                key = cleaned.lower()
                if key not in synonyms_seen:
                    synonyms_seen[key] = cleaned[:100]
            if len(synonyms_seen) >= _MAX_SYNONYMS:
                break

        description = str(raw.get("description") or "").strip()[:400]

        raw_relationships = raw.get("relationships") or ()
        if not isinstance(raw_relationships, (list, tuple)):
            raise ValueError(f"Relationships for entity {name!r} must be a list.")
        if len(raw_relationships) > _MAX_RELATIONSHIPS:
            raise ValueError(f"Entity {name!r} exceeds maximum of {_MAX_RELATIONSHIPS} relationships.")
        relationships = tuple(EntityRelationship.from_dict(item) for item in raw_relationships)

        return cls(
            name=name,
            table=table,
            id_column=id_column,
            id_prefix=id_prefix,
            synonyms=tuple(synonyms_seen.values()),
            description=description,
            relationships=relationships,
        )


@dataclass(frozen=True)
class CustomMetricDefinition:
    name: str
    phrases: tuple[str, ...] = ()
    required_columns: tuple[str, ...] = ()
    formula: str = ""
    grain: str = "group"
    output_alias: str = ""

    def to_metric_definition(self) -> MetricDefinition:
        return MetricDefinition(
            name=self.name,
            phrases=self.phrases or (self.name.replace("_", " "),),
            required_columns=self.required_columns,
            formula=self.formula,
            grain=self.grain or "group",
            output_alias=self.output_alias or self.name,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "phrases": list(self.phrases),
            "required_columns": list(self.required_columns),
            "formula": self.formula,
            "grain": self.grain,
            "output_alias": self.output_alias,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CustomMetricDefinition:
        if not isinstance(raw, dict):
            raise ValueError("Each custom metric must be an object.")
        name = _validate_identifier(raw.get("name"), "metric name").lower()
        raw_phrases = raw.get("phrases") or ()
        if not isinstance(raw_phrases, (list, tuple)):
            raise ValueError(f"Phrases for metric {name!r} must be a list of strings.")
        phrases = tuple(
            dict.fromkeys(
                re.sub(r"\s+", " ", str(item or "").strip().lower())
                for item in raw_phrases
                if str(item or "").strip()
            )
        )[:20]
        raw_cols = raw.get("required_columns") or ()
        if not isinstance(raw_cols, (list, tuple)):
            raise ValueError(f"required_columns for metric {name!r} must be a list.")
        required_columns = tuple(
            _validate_identifier(col, f"metric {name} required_column")
            for col in raw_cols
        )
        formula = str(raw.get("formula") or "").strip()[:500]
        if not formula:
            raise ValueError(f"Custom metric {name!r} must specify a formula.")
        grain = str(raw.get("grain") or "group").strip().lower()[:60] or "group"
        raw_alias = raw.get("output_alias")
        output_alias = (
            _validate_identifier(raw_alias, f"metric {name} output_alias").lower()
            if raw_alias is not None and str(raw_alias).strip()
            else name
        )
        return cls(
            name=name,
            phrases=phrases or (name.replace("_", " "),),
            required_columns=required_columns,
            formula=formula,
            grain=grain,
            output_alias=output_alias,
        )


@dataclass(frozen=True)
class DisambiguationRule:
    term: str
    candidate_entities: tuple[str, ...]
    clarification_question: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "term": self.term,
            "candidate_entities": list(self.candidate_entities),
            "clarification_question": self.clarification_question,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DisambiguationRule:
        if not isinstance(raw, dict):
            raise ValueError("Each disambiguation rule must be an object.")
        term = re.sub(r"\s+", " ", str(raw.get("term") or "").strip())
        if not term:
            raise ValueError("Disambiguation rule term cannot be empty.")
        raw_candidates = raw.get("candidate_entities") or ()
        if not isinstance(raw_candidates, (list, tuple)):
            raise ValueError("Disambiguation rule candidate_entities must be a list.")
        candidates = tuple(
            dict.fromkeys(
                _validate_identifier(item, "disambiguation candidate_entity").lower()
                for item in raw_candidates
            )
        )
        if len(candidates) < 2:
            raise ValueError(f"Disambiguation rule for {term!r} must reference at least 2 candidate entities.")
        clarification_question = str(raw.get("clarification_question") or "").strip()[:400]
        return cls(
            term=term[:100],
            candidate_entities=candidates,
            clarification_question=clarification_question,
        )


@dataclass(frozen=True)
class WorkspaceSemanticConfig:
    entities: tuple[EntityDefinition, ...] = ()
    metrics: tuple[CustomMetricDefinition, ...] = ()
    disambiguation_rules: tuple[DisambiguationRule, ...] = ()

    def is_empty(self) -> bool:
        return not (self.entities or self.metrics or self.disambiguation_rules)

    def entity_by_name(self, name: str) -> EntityDefinition | None:
        target = name.strip().lower()
        for entity in self.entities:
            if entity.name == target:
                return entity
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entities": [entity.to_dict() for entity in self.entities],
            "metrics": [metric.to_dict() for metric in self.metrics],
            "disambiguation_rules": [rule.to_dict() for rule in self.disambiguation_rules],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | WorkspaceSemanticConfig | None) -> WorkspaceSemanticConfig:
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("Workspace semantic config must be an object.")

        raw_entities = raw.get("entities") or ()
        if not isinstance(raw_entities, (list, tuple)):
            raise ValueError("entities must be a list.")
        if len(raw_entities) > _MAX_ENTITIES:
            raise ValueError(f"A workspace can define at most {_MAX_ENTITIES} entities.")
        entities = tuple(EntityDefinition.from_dict(item) for item in raw_entities)

        seen_names: set[str] = set()
        seen_prefixes: dict[str, str] = {}
        for entity in entities:
            if entity.name in seen_names:
                raise ValueError(f"Duplicate entity name: {entity.name!r}.")
            seen_names.add(entity.name)
            if entity.id_prefix:
                if entity.id_prefix in seen_prefixes:
                    raise ValueError(
                        f"Duplicate id_prefix {entity.id_prefix!r} used by both "
                        f"{seen_prefixes[entity.id_prefix]!r} and {entity.name!r}."
                    )
                seen_prefixes[entity.id_prefix] = entity.name

        raw_metrics = raw.get("metrics") or ()
        if not isinstance(raw_metrics, (list, tuple)):
            raise ValueError("metrics must be a list.")
        if len(raw_metrics) > _MAX_METRICS:
            raise ValueError(f"A workspace can define at most {_MAX_METRICS} custom metrics.")
        metrics = tuple(CustomMetricDefinition.from_dict(item) for item in raw_metrics)
        seen_metrics: set[str] = set()
        for metric in metrics:
            if metric.name in seen_metrics:
                raise ValueError(f"Duplicate custom metric name: {metric.name!r}.")
            seen_metrics.add(metric.name)

        raw_rules = raw.get("disambiguation_rules") or ()
        if not isinstance(raw_rules, (list, tuple)):
            raise ValueError("disambiguation_rules must be a list.")
        if len(raw_rules) > _MAX_RULES:
            raise ValueError(f"A workspace can define at most {_MAX_RULES} disambiguation rules.")
        rules = tuple(DisambiguationRule.from_dict(item) for item in raw_rules)
        for rule in rules:
            unknown = [name for name in rule.candidate_entities if name not in seen_names]
            if unknown:
                raise ValueError(
                    f"Disambiguation rule for {rule.term!r} references unknown entities: {', '.join(unknown)}."
                )

        return cls(entities=entities, metrics=metrics, disambiguation_rules=rules)


@dataclass(frozen=True)
class ResolvedEntityMatch:
    entity_name: str
    table: str
    id_column: str
    id_prefix: str | None = None
    matched_by: str = "entity_name"
    matched_value: str = ""
    filter_hint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EntityResolutionResult:
    matched_entities: list[ResolvedEntityMatch] = field(default_factory=list)
    ambiguous: bool = False
    ambiguous_term: str | None = None
    candidate_entities: list[str] = field(default_factory=list)
    clarification: dict[str, Any] | None = None


@dataclass
class QueryPlan:
    question: str
    tables: list[str] = field(default_factory=list)
    dimensions: list[str] = field(default_factory=list)
    metrics: list[str] = field(default_factory=list)
    metric_definitions: dict[str, str] = field(default_factory=dict)
    filters: list[str] = field(default_factory=list)
    time_range: str | None = None
    order_by: str | None = None
    limit: int | None = None
    grain: str | None = None
    entities: list[str] = field(default_factory=list)
    entity_context: list[dict[str, Any]] = field(default_factory=list)
    relationships: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _validate_identifier(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text or not _IDENTIFIER_RE.match(text):
        raise ValueError(
            f"Invalid {label}: {value!r}. Use letters, digits, and underscores starting with a letter or underscore."
        )
    return text


METRIC_REGISTRY: tuple[MetricDefinition, ...] = (
    MetricDefinition("unpaid_invoice_count", ("unpaid invoice count",), ("invoice_id", "payment_status"), "Conditional count of distinct invoices where LOWER(invoice payment_status) = 'unpaid'.", "customer", "unpaid_invoice_count"),
    MetricDefinition("partial_invoice_count", ("partial invoice count",), ("invoice_id", "payment_status"), "Conditional count of distinct invoices where LOWER(invoice payment_status) = 'partial'.", "customer", "partial_invoice_count"),
    MetricDefinition("total_billed_amount", ("total billed", "billed amount"), ("invoice_id", "total_amount"), "SUM invoice total_amount once at invoice grain.", "customer", "total_billed_amount"),
    MetricDefinition("total_paid_amount", ("total paid", "payments received", "collected payments"), ("invoice_id", "amount_paid"), "Pre-aggregate SUM(amount_paid) by invoice_id, then sum those invoice payment totals.", "customer", "total_paid_amount"),
    MetricDefinition("outstanding_balance", ("outstanding balance", "remaining balance", "total due"), ("invoice_id", "total_amount", "amount_paid"), "SUM(invoice total_amount - COALESCE(pre-aggregated invoice payments, 0)).", "customer", "remaining_balance"),
    MetricDefinition("invoice_count", ("invoice count", "number of invoices"), ("invoice_id",), "COUNT(DISTINCT invoice_id).", "group", "number_of_invoices"),
    MetricDefinition("sales_value", ("sales value", "net sales", "gross sales"), ("line_total",), "SUM(invoice_items.line_total).", "group", "total_sales_value"),
    MetricDefinition("quantity_sold", ("quantity sold", "best-selling", "most sold"), ("quantity", "invoice_id", "product_id"), "SUM(invoice_items.quantity), never inventory movement quantity.", "product", "total_quantity_sold"),
    MetricDefinition("average_discount", ("average discount",), ("discount_amount",), "AVG(invoice_items.discount_amount).", "group", "average_discount"),
    MetricDefinition("expense_total", ("total expenses", "amount spent", "spending"), ("expense_id", "amount"), "SUM(expenses.amount).", "department", "total_expenses"),
    MetricDefinition("budget", ("monthly budget", "budget"), ("monthly_budget",), "Use departments.monthly_budget without summing duplicated join rows.", "department", "monthly_budget"),
    MetricDefinition("attendance_average", ("overall attendance", "average attendance", "mean attendance"), ("attendance_percentage",), "AVG(attendance_percentage), filtered with HAVING when a threshold is requested.", "student", "overall_attendance_percentage"),
    MetricDefinition("revenue", ("revenue", "invoice value"), ("total_amount",), "SUM(invoice total_amount) unless the question explicitly asks for line-item sales value.", "group", "total_revenue"),
)


DIMENSION_HINTS = {
    "customer": ("customer_id", "customer_name"),
    "product": ("product_id", "product_name"),
    "category": ("category",),
    "department": ("department_id", "department_name"),
    "student": ("student_id", "full_name"),
    "vendor": ("vendor_id", "vendor_name"),
    "employee": ("employee_id", "full_name"),
}


def parse_schema(schema: str) -> list[TableDefinition]:
    tables: list[TableDefinition] = []
    for block in re.split(r"\n\s*\n", schema.strip()):
        match = re.match(r"Table:\s*([^\n]+)\nColumns:\s*([^\n]+)", block)
        if not match:
            continue
        columns = tuple(part.strip().split(" ", 1)[0] for part in match.group(2).split(","))
        tables.append(TableDefinition(match.group(1).strip(), columns, block.strip()))
    return tables


def _contains_phrase(question: str, phrases: Iterable[str]) -> bool:
    return any(phrase in question for phrase in phrases)


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    words = [part for part in re.split(r"[\s_]+", phrase.strip().lower()) if part]
    if not words:
        return re.compile(r"(?!)")
    escaped: list[str] = []
    for index, word in enumerate(words):
        if index == len(words) - 1:
            if len(word) > 3 and word.endswith("y") and word[-2] not in "aeiou":
                escaped.append(re.escape(word[:-1]) + r"(?:y|ies)")
            elif len(word) > 3 and word.endswith("ies"):
                escaped.append(re.escape(word[:-3]) + r"(?:y|ies)")
            elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
                escaped.append(re.escape(word[:-1]) + r"s?")
            else:
                escaped.append(re.escape(word) + r"(?:e?s)?")
        else:
            escaped.append(re.escape(word))
    joined = r"[\s_]+".join(escaped)
    return re.compile(rf"\b{joined}\b", re.IGNORECASE)


def _format_entity_suggestion(entity: EntityDefinition) -> str:
    details = [f"table: {entity.table}"]
    if entity.id_prefix:
        details.append(f"ID prefix: {entity.id_prefix}")
    return f"Use {entity.name} ({', '.join(details)})"


def _build_entity_clarification(
    candidates: list[EntityDefinition],
    *,
    term: str,
    custom_question: str = "",
) -> dict[str, Any]:
    labels = []
    for entity in candidates:
        prefix_part = f", prefix {entity.id_prefix}" if entity.id_prefix else ""
        labels.append(f"{entity.name} ({entity.table}{prefix_part})")
    message = custom_question.strip() if custom_question.strip() else (
        f"Multiple entities could match {term!r} in this workspace: {', '.join(labels)}. "
        "Which entity do you mean?"
    )
    return {
        "reason": "ambiguous_entity",
        "message": message,
        "suggestions": [_format_entity_suggestion(entity) for entity in candidates],
    }


def _entity_constituent_words(entity: EntityDefinition) -> set[str]:
    words: set[str] = set()
    sources = [entity.name, entity.table, *entity.synonyms]
    for source in sources:
        for token in re.findall(r"[a-z][a-z0-9]+", source.lower().replace("_", " ")):
            words.add(_stem(token))
    return words


def resolve_entities(
    question: str,
    semantic_config: WorkspaceSemanticConfig | None,
    *,
    schema: str | None = None,
) -> EntityResolutionResult:
    """Deterministically resolve workspace entities, prefixed IDs, and ambiguity."""

    if not semantic_config or not semantic_config.entities:
        return EntityResolutionResult()

    entities = semantic_config.entities
    by_name = {entity.name: entity for entity in entities}
    known_tables = {table.name for table in parse_schema(schema)} if schema else None

    # 1. Check explicit entity selection appended by clarification resolution.
    selected_match = re.search(
        r"(?:selected\s+entity:|user-selected\s+definition:\s*use)\s+([a-z][a-z0-9_]*)",
        question,
        re.IGNORECASE,
    )
    prefixed_matches: list[ResolvedEntityMatch] = []
    for entity in entities:
        if not entity.id_prefix:
            continue
        pattern = re.compile(
            rf"\b{re.escape(entity.id_prefix)}(?:[-_]|\s+)?\d+[a-z0-9]*\b",
            re.IGNORECASE,
        )
        for match in pattern.finditer(question):
            token = match.group(0).strip()
            prefixed_matches.append(
                ResolvedEntityMatch(
                    entity_name=entity.name,
                    table=entity.table,
                    id_column=entity.id_column,
                    id_prefix=entity.id_prefix,
                    matched_by="prefixed_id",
                    matched_value=token,
                    filter_hint=f"{entity.table}.{entity.id_column} = '{token}'",
                )
            )

    if selected_match:
        chosen_name = selected_match.group(1).lower()
        chosen = by_name.get(chosen_name)
        if chosen is not None:
            matches = list(prefixed_matches)
            if not any(m.entity_name == chosen.name for m in matches):
                matches.insert(
                    0,
                    ResolvedEntityMatch(
                        entity_name=chosen.name,
                        table=chosen.table,
                        id_column=chosen.id_column,
                        id_prefix=chosen.id_prefix,
                        matched_by="user_selection",
                        matched_value=chosen.name,
                    ),
                )
            return EntityResolutionResult(matched_entities=matches)

    # 2. Prefixed IDs deterministically route to the configured entity.
    if prefixed_matches:
        return EntityResolutionResult(matched_entities=prefixed_matches)

    # 3. Collect all name / table / synonym phrase matches in the question.
    raw_hits: list[tuple[int, int, str, EntityDefinition, str]] = []
    for entity in entities:
        if known_tables is not None and entity.table not in known_tables and not entity.synonyms:
            continue
        phrases: list[tuple[str, str]] = [
            (entity.name, "entity_name"),
            (entity.name.replace("_", " "), "entity_name"),
            (entity.table, "table_name"),
            (entity.table.replace("_", " "), "table_name"),
        ]
        for syn in entity.synonyms:
            phrases.append((syn, "synonym"))
        seen_phrase_keys: set[str] = set()
        for phrase, kind in phrases:
            key = phrase.strip().lower()
            if not key or key in seen_phrase_keys:
                continue
            seen_phrase_keys.add(key)
            for match in _phrase_pattern(phrase).finditer(question):
                raw_hits.append((match.start(), match.end(), match.group(0), entity, kind))

    # Prefer longer, more specific phrase matches over contained substrings
    # (e.g. "summer camp students" overrides contained "students").
    surviving_hits: list[tuple[int, int, str, EntityDefinition, str]] = []
    for idx, hit in enumerate(raw_hits):
        start, end, _, _, _ = hit
        contained = any(
            j != idx
            and other[0] <= start
            and other[1] >= end
            and (other[1] - other[0]) > (end - start)
            for j, other in enumerate(raw_hits)
        )
        if not contained:
            surviving_hits.append(hit)

    # 4. Check explicit disambiguation rules (only when not already disambiguated
    # by a longer specific hit covering the rule's term span).
    for rule in semantic_config.disambiguation_rules:
        rule_matches = list(_phrase_pattern(rule.term).finditer(question))
        if not rule_matches:
            continue
        candidates = [by_name[name] for name in rule.candidate_entities if name in by_name]
        if len(candidates) < 2:
            continue
        candidate_set = {entity.name for entity in candidates}
        for match in rule_matches:
            r_start, r_end = match.start(), match.end()
            covered_by_specific = any(
                hit[0] <= r_start
                and hit[1] >= r_end
                and (hit[1] - hit[0]) > (r_end - r_start)
                and hit[3].name in candidate_set
                for hit in surviving_hits
            )
            if not covered_by_specific:
                return EntityResolutionResult(
                    ambiguous=True,
                    ambiguous_term=rule.term,
                    candidate_entities=[entity.name for entity in candidates],
                    clarification=_build_entity_clarification(
                        candidates,
                        term=rule.term,
                        custom_question=rule.clarification_question,
                    ),
                )

    # 5. Check direct shared-span collisions (same phrase matches 2+ entities)
    # and overlapping single-word generic entity nouns (e.g., "students" when
    # both "student" and "camp_student" exist).
    span_groups: dict[tuple[int, int], list[tuple[str, EntityDefinition, str]]] = {}
    for start, end, matched_text, entity, kind in surviving_hits:
        span_groups.setdefault((start, end), []).append((matched_text, entity, kind))

    for (start, end), items in span_groups.items():
        distinct_entities = list(dict.fromkeys(entity for _, entity, _ in items))
        if len(distinct_entities) >= 2:
            matched_text = items[0][0]
            return EntityResolutionResult(
                ambiguous=True,
                ambiguous_term=matched_text,
                candidate_entities=[entity.name for entity in distinct_entities],
                clarification=_build_entity_clarification(distinct_entities, term=matched_text),
            )

    if surviving_hits:
        matched_entity_names = {hit[3].name for hit in surviving_hits}
        # Detect overlapping generic single-word noun when no multi-word specific phrase disambiguated it.
        has_specific_phrase = any(
            len(re.findall(r"[a-z0-9]+", hit[2].lower())) >= 2 or hit[4] == "synonym"
            for hit in surviving_hits
        )
        if not has_specific_phrase and len(matched_entity_names) == 1:
            for _, _, matched_text, matched_entity, _ in surviving_hits:
                tokens = re.findall(r"[a-z][a-z0-9]+", matched_text.lower())
                if len(tokens) == 1:
                    stemmed = _stem(tokens[0])
                    overlapping = [
                        entity for entity in entities
                        if stemmed in _entity_constituent_words(entity)
                    ]
                    if len(overlapping) >= 2:
                        return EntityResolutionResult(
                            ambiguous=True,
                            ambiguous_term=matched_text,
                            candidate_entities=[entity.name for entity in overlapping],
                            clarification=_build_entity_clarification(overlapping, term=matched_text),
                        )

        resolved: list[ResolvedEntityMatch] = []
        seen_resolved: set[str] = set()
        for _, _, matched_text, entity, kind in surviving_hits:
            if entity.name in seen_resolved:
                continue
            seen_resolved.add(entity.name)
            resolved.append(
                ResolvedEntityMatch(
                    entity_name=entity.name,
                    table=entity.table,
                    id_column=entity.id_column,
                    id_prefix=entity.id_prefix,
                    matched_by=kind,
                    matched_value=matched_text,
                )
            )
        return EntityResolutionResult(matched_entities=resolved)

    # 6. Unprefixed ID lookup ambiguity when multiple entities exist.
    if len(entities) >= 2:
        unprefixed_id = re.search(
            r"(?:\b(?:id|record|code|number|no\.?)\s*[:#]?\s*(\d+[a-z0-9]*)\b|#(\d+[a-z0-9]*)\b)",
            question,
            re.IGNORECASE,
        )
        if unprefixed_id:
            id_value = unprefixed_id.group(1) or unprefixed_id.group(2)
            candidate_list = list(entities)
            return EntityResolutionResult(
                ambiguous=True,
                ambiguous_term=f"ID {id_value}",
                candidate_entities=[entity.name for entity in candidate_list],
                clarification=_build_entity_clarification(
                    candidate_list,
                    term=f"ID {id_value}",
                    custom_question=(
                        f"ID {id_value} does not include an entity prefix. Which entity does ID {id_value} belong to: "
                        + ", ".join(
                            f"{entity.name} ({entity.table}"
                            + (f", prefix {entity.id_prefix}" if entity.id_prefix else "")
                            + ")"
                            for entity in candidate_list
                        )
                        + "?"
                    ),
                ),
            )

    return EntityResolutionResult()


def format_semantic_context(
    semantic_config: WorkspaceSemanticConfig | None,
    resolution: EntityResolutionResult | None = None,
) -> str:
    """Render concise workspace entity definitions and resolved ID hints for LLM prompts."""

    if not semantic_config or semantic_config.is_empty():
        return ""

    lines: list[str] = ["Workspace entity semantic layer (authoritative; never mix up entity IDs):"]
    for entity in semantic_config.entities:
        parts = [f"- {entity.name}: table={entity.table}, id_column={entity.id_column}"]
        if entity.id_prefix:
            parts.append(f"id_prefix={entity.id_prefix}")
        if entity.synonyms:
            parts.append("synonyms=" + ", ".join(entity.synonyms))
        if entity.description:
            parts.append(f"description={entity.description}")
        lines.append("; ".join(parts))
        for rel in entity.relationships:
            rel_desc = f" ({rel.description})" if rel.description else ""
            lines.append(
                f"  relationship: {entity.table}.{rel.source_column} -> {rel.target_entity}.{rel.target_column}{rel_desc}"
            )

    if semantic_config.metrics:
        lines.append("Workspace custom metrics:")
        for metric in semantic_config.metrics:
            lines.append(f"- {metric.name} (alias {metric.output_alias or metric.name}): {metric.formula}")

    if resolution and resolution.matched_entities:
        lines.append("Deterministically resolved entities for this question:")
        for match in resolution.matched_entities:
            detail = f"- {match.entity_name} -> {match.table}.{match.id_column} (matched via {match.matched_by}: {match.matched_value})"
            if match.filter_hint:
                detail += f"; apply filter: {match.filter_hint}"
            lines.append(detail)

    return "\n".join(lines)


def _all_metrics(semantic_config: WorkspaceSemanticConfig | None) -> tuple[MetricDefinition, ...]:
    if not semantic_config or not semantic_config.metrics:
        return METRIC_REGISTRY
    custom = tuple(metric.to_metric_definition() for metric in semantic_config.metrics)
    custom_names = {metric.name for metric in custom}
    base = tuple(metric for metric in METRIC_REGISTRY if metric.name not in custom_names)
    return custom + base


def build_query_plan(
    schema: str,
    question: str,
    *,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> QueryPlan:
    q = question.lower().strip()
    tables = parse_schema(schema)
    table_names = {table.name for table in tables}
    plan = QueryPlan(question=question)

    all_metrics = _all_metrics(semantic_config)
    definitions = [metric for metric in all_metrics if _contains_phrase(q, metric.phrases)]
    # Prefer specific metrics over their generic substrings.
    if any(metric.name == "outstanding_balance" for metric in definitions):
        definitions = [metric for metric in definitions if metric.name != "revenue"]
    if any(metric.name in {"unpaid_invoice_count", "partial_invoice_count"} for metric in definitions):
        if "number of invoices" not in q and "total invoice count" not in q:
            definitions = [metric for metric in definitions if metric.name != "invoice_count"]
    plan.metrics = [metric.name for metric in definitions]
    plan.metric_definitions = {metric.name: metric.formula for metric in definitions}

    # Resolve workspace entities deterministically when configured.
    resolution = resolve_entities(question, semantic_config, schema=schema)
    if semantic_config and resolution.matched_entities:
        by_name = {entity.name: entity for entity in semantic_config.entities}
        for match in resolution.matched_entities:
            if match.entity_name not in plan.entities:
                plan.entities.append(match.entity_name)
            plan.entity_context.append(match.as_dict())
            if not table_names or match.table in table_names:
                plan.tables.append(match.table)
            if match.filter_hint:
                plan.filters.append(f"Filter {match.filter_hint} (entity: {match.entity_name}).")
            entity_def = by_name.get(match.entity_name)
            if entity_def:
                for rel in entity_def.relationships:
                    target_entity = by_name.get(rel.target_entity.lower())
                    target_table = target_entity.table if target_entity else rel.target_entity
                    rel_hint = f"{entity_def.table}.{rel.source_column} = {target_table}.{rel.target_column}"
                    if rel_hint not in plan.relationships:
                        plan.relationships.append(rel_hint)

    for dimension, columns in DIMENSION_HINTS.items():
        if re.search(rf"\b{re.escape(dimension)}s?\b", q):
            plan.dimensions.append(dimension)
            for table in tables:
                if set(columns) <= set(table.columns):
                    plan.tables.append(table.name)

    required_columns = {column for metric in definitions for column in metric.required_columns}
    for column in required_columns:
        candidates = [table for table in tables if column in table.columns]
        # Prefer canonical fact tables over broad tables that merely share a key.
        candidates.sort(key=lambda table: (len(required_columns & set(table.columns)), len(table.columns)), reverse=True)
        if candidates:
            plan.tables.append(candidates[0].name)

    question_tokens = set(re.findall(r"[a-z][a-z0-9_]+", q))
    for table in tables:
        identifier_tokens = set(table.name.lower().split("_")) | {column.lower() for column in table.columns}
        if len(question_tokens & identifier_tokens) >= 2:
            plan.tables.append(table.name)

    plan.tables = list(dict.fromkeys(plan.tables))

    if re.search(r"\b(unpaid|partial|outstanding|pending)\b", q):
        plan.filters.append("Use invoice payment_status values case-insensitively; outstanding invoices are unpaid or partial.")
    threshold = re.search(r"(?:greater than|above|over)\s+(\d+(?:\.\d+)?)\s*(?:percent|%)?", q)
    if threshold:
        plan.filters.append(f"Requested lower threshold: {threshold.group(1)}.")

    rolling = re.search(r"rolling\s+(\d+)\s+(day|week|month|year)s?", q)
    if rolling:
        plan.time_range = f"rolling {rolling.group(1)} {rolling.group(2)}s ending today"
    elif "last month" in q:
        plan.time_range = "previous complete calendar month"
    elif "this month" in q:
        plan.time_range = "current calendar month"

    top = re.search(r"\btop\s+(\d+)\b", q)
    if top:
        plan.limit = min(int(top.group(1)), 500)
    if re.search(r"\b(top|highest|best|rank)\b", q) and plan.metrics:
        ranked_metric = next(
            (
                metric.name
                for metric in definitions
                if re.search(rf"(?:rank(?:ed)?|top|highest|best)[\s\S]*\bby\s+{re.escape(metric.phrases[0])}\b", q)
            ),
            plan.metrics[-1],
        )
        plan.order_by = f"{ranked_metric} descending"
    grains = [metric.grain for metric in definitions if metric.grain not in {"group"}]
    plan.grain = (
        plan.entities[-1]
        if plan.entities
        else (plan.dimensions[-1] if plan.dimensions else (grains[0] if grains else None))
    )
    return plan


def select_relevant_schema(
    schema: str,
    plan: QueryPlan,
    *,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> str:
    tables = parse_schema(schema)
    selected = set(plan.tables)
    if not selected:
        return schema

    blocks = [table.block for table in tables if table.name in selected]
    selected_defs = [table for table in tables if table.name in selected]
    key_tables: dict[str, list[str]] = {}
    for table in selected_defs:
        for column in table.columns:
            if column.endswith("_id"):
                key_tables.setdefault(column, []).append(table.name)
    hints = [
        f"{column}: " + ", ".join(f"{table}.{column}" for table in names)
        for column, names in key_tables.items() if len(names) > 1
    ]
    if hints:
        blocks.append("Join candidates (same key name; use only when relevant):\n" + "\n".join(hints))
    if plan.relationships:
        blocks.append("Configured entity relationships:\n" + "\n".join(plan.relationships))
    if semantic_config and plan.entity_context:
        entity_lines = [
            f"{item['entity_name']}: {item['table']}.{item['id_column']}"
            + (f" (prefix {item['id_prefix']})" if item.get("id_prefix") else "")
            for item in plan.entity_context
        ]
        blocks.append("Resolved workspace entities:\n" + "\n".join(dict.fromkeys(entity_lines)))
    return "\n\n".join(blocks) if blocks else schema


_FOCUS_STOPWORDS = {
    "the", "and", "for", "with", "from", "what", "which", "show", "list", "give", "total", "all",
    "how", "many", "much", "per", "each", "this", "that", "was", "were", "are", "is", "of", "in",
    "on", "by", "to", "me", "my", "our", "a", "an", "vs", "versus", "compare", "between", "data",
}


def _focus_int(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(lower, min(value, upper))


def _stem(word: str) -> str:
    word = word.lower()
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ses", "xes", "ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _identifier_words(value: str) -> set[str]:
    return {_stem(part) for part in re.split(r"[^a-z0-9]+", value.lower()) if len(part) > 1}


def focus_schema_for_question(
    schema: str,
    question: str,
    *,
    focus_after: int | None = None,
    max_tables: int | None = None,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> tuple[str, list[str]]:
    """Keep only the tables a question is about when a source has many tables.

    Deterministic and local: question words are matched against table names
    (strong signal) and column names that are not shared by most tables (weak
    signal). A source with few tables, or a question that matches nothing,
    keeps the whole schema. Returns the schema text and the chosen table
    names (empty when nothing was dropped).
    """

    tables = parse_schema(schema)
    focus_after = _focus_int("PUCHOO_SCHEMA_FOCUS_AFTER_TABLES", 5, 1, 200) if focus_after is None else focus_after
    max_tables = _focus_int("PUCHOO_SCHEMA_FOCUS_MAX_TABLES", 6, 1, 50) if max_tables is None else max_tables
    if len(tables) <= focus_after:
        return schema, []
    resolution = resolve_entities(question, semantic_config, schema=schema)
    entity_tables = {match.table for match in resolution.matched_entities}

    words = {_stem(word) for word in re.findall(r"[a-z][a-z0-9]+", question.lower())} - _FOCUS_STOPWORDS
    if not words and not entity_tables:
        return schema, []
    from apps.core.schema_synonyms import synonym_expanded_words

    words |= synonym_expanded_words(schema, question)
    column_words = [set().union(*(_identifier_words(column) for column in table.columns)) for table in tables]
    shared = {
        word for word in set().union(*column_words)
        if sum(word in item for item in column_words) * 2 > len(tables)
    }
    scored: list[tuple[int, int, TableDefinition]] = []
    for position, (table, columns) in enumerate(zip(tables, column_words)):
        score = 3 * len(words & _identifier_words(table.name)) + len(words & (columns - shared))
        if table.name in entity_tables:
            score += 10
        if score:
            scored.append((score, -position, table))
    if not scored:
        return schema, []
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen = {table.name for _, _, table in scored[:max_tables]}
    if len(chosen) >= len(tables):
        return schema, []
    selected = [table for table in tables if table.name in chosen]
    blocks = [table.block for table in selected]
    key_tables: dict[str, list[str]] = {}
    for table in selected:
        for column in table.columns:
            if column.endswith("_id"):
                key_tables.setdefault(column, []).append(table.name)
    hints = [
        f"{column}: " + ", ".join(f"{name}.{column}" for name in names)
        for column, names in key_tables.items() if len(names) > 1
    ]
    if hints:
        blocks.append("Join candidates (same key name; use only when relevant):\n" + "\n".join(hints))
    return "\n\n".join(blocks), [table.name for table in selected]


def render_planned_question(plan: QueryPlan) -> str:
    payload = json.dumps(plan.as_dict(), ensure_ascii=False, separators=(",", ":"))
    return (
        f"{plan.question}\n\n"
        "Validated intent plan (authoritative; do not add metrics, filters, tables, or time ranges):\n"
        f"{payload}"
    )


def plan_semantic_feedback(
    plan: QueryPlan,
    sql: str,
    *,
    semantic_config: WorkspaceSemanticConfig | None = None,
) -> list[str]:
    sql_lower = sql.lower()
    feedback: list[str] = []
    referenced = set(re.findall(r"(?:from|join)\s+[\"`\[]?([a-z_][\w]*)", sql_lower))
    allowed = {table.lower() for table in plan.tables}
    unexpected = sorted(referenced - allowed) if allowed else []
    # CTE names are legal even though they are not schema tables.
    ctes = set(re.findall(r"(?:with|,)\s*([a-z_][\w]*)\s+as\s*\(", sql_lower))
    unexpected = [table for table in unexpected if table not in ctes]
    if unexpected:
        feedback.append(f"Remove tables outside the validated intent plan: {', '.join(unexpected)}.")

    if len(plan.metrics) >= 2:
        missing_aliases = []
        by_name = {metric.name: metric for metric in _all_metrics(semantic_config)}
        for metric_name in plan.metrics:
            metric_def = by_name.get(metric_name)
            if metric_def is None:
                continue
            alias = metric_def.output_alias
            if alias not in sql_lower:
                missing_aliases.append(alias)
        if missing_aliases:
            feedback.append("Return every requested metric with these output aliases: " + ", ".join(missing_aliases) + ".")
    return feedback


__all__ = [
    "CustomMetricDefinition",
    "DisambiguationRule",
    "EntityDefinition",
    "EntityRelationship",
    "EntityResolutionResult",
    "METRIC_REGISTRY",
    "MetricDefinition",
    "QueryPlan",
    "ResolvedEntityMatch",
    "TableDefinition",
    "WorkspaceSemanticConfig",
    "build_query_plan",
    "focus_schema_for_question",
    "format_semantic_context",
    "parse_schema",
    "plan_semantic_feedback",
    "render_planned_question",
    "resolve_entities",
    "select_relevant_schema",
]
