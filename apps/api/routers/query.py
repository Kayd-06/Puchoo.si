"""Query generation, validation, and execution router."""

import json
import logging
import os
import re
from time import perf_counter
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from apps.core.cache import cache_enabled, query_schema_cache
from apps.core.executor import QueryExecutionError, QueryTimeoutError, ReadOnlyExecutor
from apps.core.consistent_reports import canonical_report_question, report_assumptions, report_sql
from apps.core.token_usage import client_calls, previous_calls, summarize_calls, usage_offset
from apps.core.guardrails import SQLGuardrailError, SQLParseError
from apps.core.llm_client import (
    AnthropicConfigurationError,
    DeepSeekSQLClient,
    LocalMLXConfigurationError,
    LocalMLXSQLClient,
    SQLGenerationError,
    get_sql_client,
    local_semantic_feedback,
    compact_plan_feedback,
    canonicalize_analytics_question,
    schema_guided_fallback_sql,
)
from apps.core.spreadsheet_grounding import spreadsheet_feedback
from apps.core.repair_semantics import repair_preserves_query, RepairMeaningError
from apps.core.verification import get_verifier, verification_unavailable
from apps.core.question_scope import REFUSAL_MESSAGE, classify_question_scope, is_unfiltered_table_listing, question_has_data_terms, refusal_for_question
from apps.core.workspaces import get_schema_catalog, get_schema_snapshot
from apps.core.sarvam_client import SarvamClient, SarvamConfigurationError, MAX_TRANSLATION_CHARS
from apps.core.indian_languages import SARVAM_TRANSLATION_LANGUAGE_CODES, normalize_language_code
from apps.core.semantic_layer import (
    build_query_plan,
    focus_schema_for_question,
    parse_schema,
    plan_semantic_feedback,
    render_planned_question,
    select_relevant_schema,
)
from apps.core.query_planning import (
    QueryPlanError,
    build_plan_sql_request,
    classify_complexity,
    plan_complex_query,
    parse_plan_json,
    plan_constraint_feedback,
    select_plan_schema,
)
from apps.api.pending_queries import (
    PENDING_ID_PATTERN,
    SQL_HASH_PATTERN,
    cancel_pending,
    claim_pending,
    create_pending,
    finish_pending,
    pending_context,
    public_pending,
)
from apps.api.session import session_manager
from apps.api.security import get_workspace_guard, require_workspace_editor, tenant_owner_id, workspace_role
from apps.core.chat_memory import ChatMemoryError, get_chat_memory
from apps.core.rag import retrieve_context
from apps.core.clarifications import resolve_clarifications
from backend.routers.auth import current_user
from backend.database import get_db
from backend.query_plans import QueryPlan, account_query_plan, charge_free_query
from backend.notifications import create_notification
from apps.core.data_privacy import translate_result_values

router = APIRouter(prefix="/query", tags=["query"])
logger = logging.getLogger(__name__)
_translation_cache: dict[tuple[str, str], str] = {}

class ClarificationAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=80, strict=True)
    choice: str = Field(min_length=1, max_length=500, strict=True)


SQLModel = Literal["qwen", "deepseek"]


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=4_000, strict=True)
    language_code: str | None = Field(default=None, max_length=16, strict=True)
    model: SQLModel | None = None
    clarifications: list[ClarificationAnswer] = Field(default_factory=list, max_length=8)

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact_sql(sql: str) -> str:
    return re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"", "?", sql)


def clear_translation_cache() -> None:
    """Drop cached translations, which can hold text derived from deleted data."""

    _translation_cache.clear()


def _log_trace(trace: dict[str, Any]) -> None:
    logger.info("query_pipeline %s", json.dumps(trace, sort_keys=True, default=str))


def _plan_trace(plan: dict[str, Any]) -> dict[str, Any]:
    """Retain plan structure without logging question text or literal filter values."""

    return {
        "relevant_tables": plan.get("relevant_tables", plan.get("tables", [])),
        "metrics": plan.get("metrics", []),
        "group_by": plan.get("group_by", plan.get("dimensions", [])),
        "ranking": plan.get("ranking") or plan.get("order_by"),
        "needs_clarification": bool(plan.get("needs_clarification", False)),
        "filter_count": len(plan.get("filters", [])),
        "assumption_count": len(plan.get("assumptions", [])),
        "has_time_range": bool(plan.get("time_range")),
    }


def _schema_for_tables(schema: str, selected_tables: list[str]) -> str:
    selected = set(selected_tables)
    blocks = [table.block for table in parse_schema(schema) if table.name in selected]
    return "\n\n".join(blocks) if blocks else schema



def to_sarvam_language(language_code: str | None) -> str | None:
    """Map a Gnani/browser language code to the code Sarvam translation expects.

    Returns None for English, anything that is not a usable language code, or a
    language Sarvam Translate does not support, so callers skip translation
    instead of sending Sarvam a code it rejects. All 22 scheduled Indian
    languages are accepted, including text-only ones such as Odia and Urdu.
    """

    normalized = normalize_language_code(language_code)
    if normalized is None or normalized not in SARVAM_TRANSLATION_LANGUAGE_CODES:
        return None
    if normalized.startswith("en-"):
        return None
    return normalized


def _spoken_language(language_code: str | None) -> str | None:
    """Only pass a detected, non-English BCP-47 code to the language adapter."""

    return to_sarvam_language(language_code)


def _infer_indic_language(question: str) -> str | None:
    """Best-effort script detection for typed questions without a voice language code."""

    script_languages = (
        (r"[\u09f0\u09f1]", "as-IN"),  # Assamese letters ra (ৰ) and wa (ৱ)
        (r"[\u0980-\u09ff]", "bn-IN"),  # Bengali
        (r"[\u0a00-\u0a7f]", "pa-IN"),  # Gurmukhi / Punjabi
        (r"[\u0a80-\u0aff]", "gu-IN"),  # Gujarati
        (r"[\u0b00-\u0b7f]", "od-IN"),  # Odia
        (r"[\u0b80-\u0bff]", "ta-IN"),  # Tamil
        (r"[\u0c00-\u0c7f]", "te-IN"),  # Telugu
        (r"[\u0c80-\u0cff]", "kn-IN"),  # Kannada
        (r"[\u0d00-\u0d7f]", "ml-IN"),  # Malayalam
        (r"[\u0600-\u06ff]", "ur-IN"),  # Urdu
        (r"[\u0900-\u097f]", "hi-IN"),  # Devanagari / Hindi default
        (r"[\u1c50-\u1c7f]", "sat-IN"),  # Ol Chiki / Santali
        (r"[\uabc0-\uabff]", "mni-IN"),  # Meitei Mayek / Manipuri
    )
    return next((language for pattern, language in script_languages if re.search(pattern, question)), None)


def _translate_for_sql(question: str, language_code: str | None) -> str:
    if not language_code:
        return question
    if len(question) > MAX_TRANSLATION_CHARS:
        raise HTTPException(status_code=422, detail=
            f"Translation supports up to {MAX_TRANSLATION_CHARS} characters. Shorten the complete question without losing filters. No query was run.")
    try:
        return SarvamClient().translate(question, "en-IN", source_language=language_code)
    except (SarvamConfigurationError, RuntimeError, ValueError) as exc:
        raise ValueError("Could not translate the spoken question for SQL generation. Please try again.") from exc


def _translate_for_display(text: str, language_code: str | None, *, failures: list[str] | None = None) -> str:
    """Translate display text. On failure keep English and record it in ``failures``."""

    if not language_code or not text:
        return text
    cache_key = (language_code, text)
    if cache_key in _translation_cache:
        return _translation_cache[cache_key]
    try:
        translated = SarvamClient().translate(text, language_code, source_language="en-IN")
        _translation_cache[cache_key] = translated
        return translated
    except (SarvamConfigurationError, RuntimeError, ValueError) as exc:
        logger.warning("result_translation_unavailable language=%s error=%s", language_code, type(exc).__name__)
        if failures is not None:
            failures.append(text)
        return text


def _localize_rows(
    rows: list[dict[str, Any]], language_code: str | None, *, failures: list[str] | None = None
) -> list[dict[str, Any]]:
    """Translate visible text values, but preserve numeric facts and untranslatable data exactly.

    Values the first batch misses are retried once in a single batch call (never
    one call per value); anything still missing stays in English and is recorded.
    """

    if not language_code or not translate_result_values():
        # Cell text (party names, item names) stays on the server unless the
        # operator opts in with PUCHOO_TRANSLATE_RESULT_VALUES=1.
        return rows
    texts = list(dict.fromkeys(
        value.strip()
        for row in rows
        for value in row.values()
        if isinstance(value, str) and value.strip() and any(character.isalpha() for character in value)
    ))
    if not texts:
        return rows
    try:
        client = SarvamClient()
    except (SarvamConfigurationError, RuntimeError, ValueError) as exc:
        logger.warning("table_translation_unavailable language=%s error=%s", language_code, type(exc).__name__)
        if failures is not None:
            failures.extend(texts)
        return rows
    translations: dict[str, str] = {}
    pending = texts
    for _attempt in range(2):
        try:
            batch = client.translate_many(pending, language_code, source_language="en-IN")
        except (SarvamConfigurationError, RuntimeError, ValueError) as exc:
            logger.warning("table_translation_unavailable language=%s error=%s", language_code, type(exc).__name__)
            break
        translations.update({key: value for key, value in batch.items() if value})
        pending = [text for text in pending if not translations.get(text)]
        if not pending:
            break
    if pending and failures is not None:
        failures.extend(pending)
    return [
        {
            key: translations.get(value.strip(), value) if isinstance(value, str) else value
            for key, value in row.items()
        }
        for row in rows
    ]

def _blocked_detail(exc: SQLGuardrailError) -> str:
    return f"The query was blocked by the safety policy: {exc}"


def _schema_for_query(workspace_id: str, workspace: Dict[str, Any]) -> str:
    """Workspace schema text, read from the database only when not cached."""

    schema = session_manager.get_schema(workspace_id)
    if schema is not None:
        return schema
    schema = get_schema_snapshot(
        workspace["database_uri"], connect_args=workspace.get("connect_args")
    )
    if cache_enabled():
        # Remember it so the next question does not inspect the database again.
        session_manager.set_schema(workspace_id, schema)
    return schema


def _cache_scope(
    workspace_id: str,
    workspace: Dict[str, Any],
    user: Any,
    *,
    question: str,
    language_code: str | None,
    clarifications: list[Any],
    sql_model: SQLModel | None = None,
) -> dict[str, Any]:
    """Everything a cached proposal or answer is bound to (never shared across these)."""

    tenant_id = str(workspace.get("owner_user_id") or tenant_owner_id(user))
    controls = session_manager.get_guardrails(workspace_id)
    return {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "role": workspace_role(user),
        "question": question,
        "language": language_code,
        "clarifications": [
            item.model_dump() if hasattr(item, "model_dump") else item for item in clarifications
        ],
        "guardrails": controls,
        "extra": {
            "database_uri": workspace.get("database_uri"),
            "dialect": workspace.get("dialect", "sqlite"),
            "translate_result_values": translate_result_values(),
            "sql_model": sql_model,
        },
    }


def _cached_proposal_response(
    scope: dict[str, Any], *, db: Session, user: Any, workspace_id: str, question: str, started: float
) -> Dict[str, Any] | None:
    """Reuse an earlier proposal for the same question as a NEW approval request.

    The user still approves the SQL before anything runs, exactly as for a
    freshly generated proposal.
    """

    key = query_schema_cache.query_key("proposal", **scope)
    cached = query_schema_cache.get_query(key)
    if not isinstance(cached, dict) or not isinstance(cached.get("proposal"), dict):
        return None
    proposal = deepcopy(cached["proposal"])
    sql = proposal.get("sql")
    if not isinstance(sql, str) or not sql:
        return None
    proposal.update({
        "id": f"qry_{uuid4().hex[:12]}",
        "workspace_id": workspace_id,
        "question": question,
        "created_at": utc_now(),
        "status": "pending_approval",
        "cache_hit": True,
    })
    for transient in ("pending_id", "sql_hash", "expires_at", "repair_of"):
        proposal.pop(transient, None)
    pending = create_pending(
        db,
        user=user,
        workspace_id=workspace_id,
        sql=sql,
        limit_clamped=bool(cached.get("limit_clamped")),
        context=proposal,
    )
    trace = dict(proposal.get("pipeline_trace") or {})
    trace.update({"cache_hit": True, "latency_ms": round((perf_counter() - started) * 1000)})
    _log_trace(trace)
    return {**proposal, **public_pending(pending)}


def _remember_proposal(scope: dict[str, Any], generation: int, proposal: Dict[str, Any], limit_clamped: bool) -> None:
    stored = deepcopy(proposal)
    for transient in ("pending_id", "sql_hash", "expires_at", "repair_of", "cache_hit"):
        stored.pop(transient, None)
    query_schema_cache.set_query(
        query_schema_cache.query_key("proposal", **scope),
        {"proposal": stored, "limit_clamped": bool(limit_clamped)},
        tenant_id=scope["tenant_id"],
        workspace_id=scope["workspace_id"],
        generation=generation,
    )


def _pending_created_after(pending: Any, stored_at: object) -> bool:
    """True when the approval request was created after the cached answer was stored."""

    if not isinstance(stored_at, (int, float)):
        return False
    created = getattr(pending, "created_at", None)
    if not isinstance(created, datetime):
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created.timestamp() > float(stored_at)


def _workspace_executor(workspace: Dict[str, Any], controls: Dict[str, Any]) -> ReadOnlyExecutor:
    """Executor for one workspace, with the guardrail bound to its live schema."""

    catalog = get_schema_catalog(workspace["database_uri"], connect_args=workspace.get("connect_args"))
    return ReadOnlyExecutor(
        workspace["database_uri"],
        max_rows=controls["max_rows"],
        dialect=workspace.get("dialect", "sqlite"),
        timeout_seconds=controls["timeout_seconds"],
        connect_args=workspace.get("connect_args"),
        catalog=catalog,
    )


def _sql_client(model: SQLModel | None):
    if model == "qwen":
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        return LocalMLXSQLClient(
            endpoint=(
                os.getenv("PUCHOO_FREE_MODEL_URL")
                or os.getenv("LOCAL_SQL_MODEL_URL")
                or "http://127.0.0.1:11434/v1/chat/completions"
            ),
            model=(
                os.getenv("PUCHOO_FREE_MODEL_NAME")
                or os.getenv("LOCAL_SQL_MODEL_NAME")
                or "qwen2.5-coder:7b"
            ),
            request_style="chat",
        )
    if model == "deepseek":
        return DeepSeekSQLClient()
    return get_sql_client()


def _model_for_plan(plan: QueryPlan | None) -> SQLModel | None:
    if plan == "free":
        return "qwen"
    if plan == "paid":
        return "deepseek"
    return None


def _pending_sql_model(user: Any, proposal: dict) -> SQLModel | None:
    current_plan = account_query_plan(user)
    saved_model = proposal.get("sql_model")
    # A downgrade or an originally local proposal must prevent a hosted call.
    if current_plan == "free" or saved_model == "qwen" or proposal.get("query_plan") == "free":
        return "qwen"
    if saved_model == "deepseek":
        return "deepseek"
    return _model_for_plan(current_plan)


def _check_spreadsheet_evidence(workspace: dict) -> bool:
    return workspace.get("source_type") in {
        "spreadsheet", "spreadsheet_collection", "file", "tally_report",
    }


@router.post("/{workspace_id}/generate")
def generate_query(
    workspace_id: str,
    request: GenerateRequest,
    workspace: Dict = Depends(require_workspace_editor),
    user=Depends(current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Generate and validate SQL, then store it for approval. Never runs it."""

    started = perf_counter()
    question = request.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty.")
    query_plan = account_query_plan(user)
    plan_model = _model_for_plan(query_plan)
    if plan_model and request.model and request.model != plan_model:
        raise HTTPException(status_code=403, detail="This model is unavailable on your account plan.")
    sql_model = plan_model or request.model
    language_code = _spoken_language(request.language_code) or _infer_indic_language(question)
    # Refuse chit-chat, general knowledge, destructive requests and secret/prompt
    # requests before a cached proposal or either model can answer them.
    if refusal_for_question(question):
        raise HTTPException(status_code=400, detail=REFUSAL_MESSAGE)
    cache_scope = None
    cache_generation = 0
    cached_response = None
    if cache_enabled():
        cache_scope = _cache_scope(
            workspace_id, workspace, user,
            question=question, language_code=language_code, clarifications=request.clarifications,
            sql_model=sql_model,
        )
        cache_generation = query_schema_cache.generation(cache_scope["tenant_id"], workspace_id)
    try:
        planning_question = canonicalize_analytics_question(
            _translate_for_sql(question, language_code)
        )
    except ValueError as exc:
        logger.info("query question rejected type=%s", type(exc).__name__)
        if cache_scope is not None:
            cached_response = _cached_proposal_response(
                cache_scope, db=db, user=user, workspace_id=workspace_id, question=question, started=started,
            )
            if cached_response is not None:
                if query_plan == "free":
                    charge_free_query(db, user.id)
                return cached_response
        raise HTTPException(status_code=400, detail="The question could not be processed.") from None

    controls = session_manager.get_guardrails(workspace_id)
    client = None
    generation_usage_start = 0

    try:
        schema = _schema_for_query(workspace_id, workspace)
        semantic_config = session_manager.get_semantic_config(workspace_id)
        scope = classify_question_scope(schema, planning_question, semantic_config=semantic_config)
        if scope.blocking or refusal_for_question(planning_question):
            raise HTTPException(status_code=400, detail=REFUSAL_MESSAGE)
        if cache_scope is not None:
            cached_response = _cached_proposal_response(
                cache_scope, db=db, user=user, workspace_id=workspace_id, question=question, started=started,
            )
        if cached_response is not None:
            cached_sql = cached_response.get("sql")
            if (
                isinstance(cached_sql, str)
                and is_unfiltered_table_listing(cached_sql, workspace.get("dialect", "sqlite"))
                and not question_has_data_terms(schema, planning_question, semantic_config=semantic_config)
                and not question_has_data_terms(schema, question, semantic_config=semantic_config)
            ):
                raise HTTPException(status_code=400, detail=REFUSAL_MESSAGE)
            # A cached proposal answers the submitted question, so it counts once.
            # Clarification prompts return before this point and are not cached.
            if query_plan == "free":
                charge_free_query(db, user.id)
            return cached_response
        # Keyword misses (synonyms, translated wording) are advisory only: the
        # guardrail and the user's approval still gate every query.
        scope_warning = scope.warning
        try:
            planning_question, clarification = resolve_clarifications(
                schema,
                planning_question,
                [item.model_dump() for item in request.clarifications],
                semantic_config=semantic_config,
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Clarification no longer matches this question. Please ask again.") from None
        # Vague rankings, performance wording and comparisons keep their
        # choice-button clarifications; the server never picks a default for them.
        if clarification and clarification["reason"] == "concept_not_in_data":
            # Missing inputs are a direct answer, with the same follow-up choices.
            return {
                "status": "answer_unavailable", "question": question,
                "reason": clarification["reason"],
                "clarifications": [item.model_dump() for item in request.clarifications],
                "message": _translate_for_display(clarification.get("answer", clarification["message"]), language_code),
                "limitations": [], "suggestions": clarification.get("suggestions", []),
            }
        if clarification:
            return {
                "status": "clarification_required",
                "question": question,
                "clarifications": [item.model_dump() for item in request.clarifications],
                "interpreted_request": planning_question,
                **({"scope_warning": scope_warning} if scope_warning else {}),
                **clarification,
            }
        # Charge only once the question will be answered or sent to a model.
        # Clarification prompts are not charged; the follow-up that produces SQL is.
        if query_plan == "free":
            charge_free_query(db, user.id)
        deterministic_sql = (
            report_sql(schema, planning_question, dialect=workspace.get("dialect", "sqlite"))
            if canonical_report_question(planning_question)
            else schema_guided_fallback_sql(schema, planning_question)
        )
        decision = classify_complexity(planning_question, schema)
        client = None if deterministic_sql else _sql_client(sql_model)
        generation_usage_start = usage_offset(client)
        retrieved_context = []
        if not deterministic_sql:
            try:
                retrieved_context = retrieve_context(
                    get_chat_memory(), tenant_id=tenant_owner_id(user),
                    workspace_id=workspace_id, question=planning_question,
                )
            except ChatMemoryError:
                logger.warning("rag_memory_initialization_unavailable")
        if client is not None:
            client.retrieved_context = retrieved_context
        if deterministic_sql:
            intent_plan = build_query_plan(schema, planning_question, semantic_config=semantic_config)
            focused_schema = select_relevant_schema(schema, intent_plan, semantic_config=semantic_config)
            planned_question = render_planned_question(intent_plan)
            selected_tables = sorted(set(re.findall(r'(?:from|join)\s+["`\[]?([a-z_][\w]*)', deterministic_sql.lower())))
            selected_tables = [name for name in selected_tables if name in {table.name for table in parse_schema(schema)}]
            intent_plan.tables = selected_tables
            public_plan = intent_plan.as_dict()
            public_plan["assumptions"] = report_assumptions(planning_question)
            if "outstanding_fee_amount" in deterministic_sql:
                public_plan["assumptions"] = [
                    "Unpaid fees means a positive outstanding balance, including partial payments, "
                    "across all recorded fees. Students without fee records are not classified as unpaid."
                ]
            elif "overall_attendance" in deterministic_sql and "overall attendance" in planning_question.lower():
                public_plan["assumptions"] = [
                    "Attendance means average attendance per student across all recorded entries."
                ]
            structured_plan = None
            decision = type(decision)("deterministic_complex", decision.score, decision.reasons)
        elif decision.route == "planned":
            if not hasattr(client, "generate_plan"):
                raise SQLGenerationError("Complex-query planning requires a planner-capable model provider.")
            structured_plan = plan_complex_query(
                client,
                schema=schema,
                question=planning_question,
                semantic_config=semantic_config,
            )
            if structured_plan.answer_status == "unavailable":
                return {
                    "status": "answer_unavailable", "question": question,
                    "message": _translate_for_display(structured_plan.unavailable_reason, language_code),
                    "limitations": [_translate_for_display(item, language_code) for item in structured_plan.limitations],
                    "assumptions": [_translate_for_display(item, language_code) for item in structured_plan.assumptions],
                    "suggestions": [],
                }
            if structured_plan.needs_clarification:
                _log_trace({
                    "route": decision.route, "plan_valid": True,
                    "plan": _plan_trace(structured_plan.as_dict()),
                    "selected_tables": structured_plan.relevant_tables, "validation_outcome": "clarification",
                    "retry_count": 0, "latency_ms": round((perf_counter() - started) * 1000),
                })
                return {
                    "status": "clarification_required",
                    "question": question,
                    "reason": "planner_clarification",
                    "message": _translate_for_display(structured_plan.clarification_question or "", language_code),
                    "suggestions": [],
                    "assumptions": [_translate_for_display(item, language_code) for item in structured_plan.assumptions],
                    "interpreted_request": _translate_for_display(structured_plan.normalized_question, language_code),
                }
            focused_schema, selected_tables = select_plan_schema(schema, structured_plan)
            planned_question = build_plan_sql_request(planning_question, structured_plan)
            public_plan = structured_plan.as_dict()
        else:
            intent_plan = build_query_plan(schema, planning_question, semantic_config=semantic_config)
            focused_schema = select_relevant_schema(schema, intent_plan, semantic_config=semantic_config)
            planned_question = render_planned_question(intent_plan)
            selected_tables = intent_plan.tables
            if not intent_plan.tables:
                # A company with many files: send only the tables the question names.
                narrowed, narrowed_tables = focus_schema_for_question(
                    schema,
                    planning_question,
                    semantic_config=semantic_config,
                )
                if narrowed_tables:
                    focused_schema, selected_tables = narrowed, narrowed_tables
            public_plan = intent_plan.as_dict()
            structured_plan = None
        executor = _workspace_executor(workspace, controls)
        check_spreadsheet_evidence = _check_spreadsheet_evidence(workspace)
        max_attempts = 1

        if deterministic_sql:
            generated_sql = deterministic_sql
            guarded = executor.validate_query_plan(generated_sql)
            feedback = local_semantic_feedback(planning_question, generated_sql, schema)
            feedback.extend(plan_semantic_feedback(intent_plan, generated_sql, semantic_config=semantic_config))
            if check_spreadsheet_evidence:
                feedback.extend(spreadsheet_feedback(
                    planning_question, guarded.sql, workspace.get("dialect", "sqlite"), schema=focused_schema
                ))
            if feedback:
                raise SQLGenerationError("The schema-based query does not preserve the requested meaning.")
            attempt = 0
        elif isinstance(client, LocalMLXSQLClient):
            try:
                max_attempts = max(1, min(int(os.getenv("LOCAL_SQL_MAX_ATTEMPTS", "2")), 3))
            except ValueError:
                max_attempts = 2

            feedback: List[str] = []
            previous_sql: Optional[str] = None
            guarded = None
            generated_sql = ""
            attempt = 1
            for attempt in range(1, max_attempts + 1):
                generated_sql = client.generate_sql(
                    schema=focused_schema,
                    question=planned_question,
                    feedback=feedback if feedback else None,
                    previous_sql=previous_sql,
                )
                feedback = local_semantic_feedback(planning_question, generated_sql, schema)
                if structured_plan is not None:
                    feedback.extend(plan_constraint_feedback(structured_plan, generated_sql))
                else:
                    feedback.extend(plan_semantic_feedback(intent_plan, generated_sql, semantic_config=semantic_config))
                try:
                    guarded = executor.validate_query_plan(generated_sql)
                    if check_spreadsheet_evidence:
                        feedback.extend(spreadsheet_feedback(
                            planning_question, guarded.sql, workspace.get("dialect", "sqlite"), schema=focused_schema
                        ))
                except SQLParseError as exc:
                    feedback.insert(0, str(exc) + " Return one complete, concise SQLite SELECT statement only.")
                except SQLGuardrailError:
                    # Never send unsafe SQL back through a repair loop.
                    raise
                except QueryExecutionError as exc:
                    feedback.insert(0, f"Exact database error: {exc.database_error}")
                    feedback.insert(0, compact_plan_feedback(Exception(exc.database_error), generated_sql))

                if not feedback:
                    break
                previous_sql = generated_sql

            if guarded is None or feedback:
                fallback_sql = schema_guided_fallback_sql(schema, planning_question)
                if fallback_sql:
                    generated_sql = fallback_sql
                    guarded = executor.validate_query_plan(generated_sql)
                    feedback = local_semantic_feedback(planning_question, generated_sql, schema)
                    if structured_plan is not None:
                        feedback.extend(plan_constraint_feedback(structured_plan, generated_sql))
                    else:
                        feedback.extend(plan_semantic_feedback(intent_plan, generated_sql))
                    if check_spreadsheet_evidence:
                        feedback.extend(spreadsheet_feedback(
                            planning_question, guarded.sql, workspace.get("dialect", "sqlite"), schema=focused_schema
                        ))
                    attempt = max_attempts + 1
                if guarded is None or feedback:
                    logger.warning(
                        "query_generation_rejected route=%s attempts=%s feedback_count=%s sql=%s",
                        decision.route,
                        attempt,
                        len(feedback),
                        _redact_sql(generated_sql),
                    )
                    raise SQLGenerationError(
                        "Puchoo.si could not produce a safe, executable query for this request."
                    )
        else:
            attempt = 1
            generated_sql = client.generate_sql(schema=focused_schema, question=planned_question)
            guarded = executor.validate_query_plan(generated_sql)
            feedback = local_semantic_feedback(planning_question, generated_sql, schema)
            if structured_plan is not None:
                feedback.extend(plan_constraint_feedback(structured_plan, generated_sql))
            if feedback:
                raise SQLGenerationError("The generated query does not preserve the requested meaning.")

        if (
            is_unfiltered_table_listing(guarded.sql, workspace.get("dialect", "sqlite"))
            and not question_has_data_terms(schema, planning_question, semantic_config=semantic_config)
            and not question_has_data_terms(schema, question, semantic_config=semantic_config)
        ):
            raise HTTPException(status_code=400, detail=REFUSAL_MESSAGE)

        proposal = {
            "id": f"qry_{uuid4().hex[:12]}",
            "workspace_id": workspace_id,
            "question": question,
            "processing_question": planning_question,
            "retrieval": {"source_ids": [item["id"] for item in retrieved_context]},
            "language_code": language_code,
            "sql": guarded.sql,
            "limit": guarded.limit,
            "created_at": utc_now(),
            "model_attempts": attempt,
            "token_usage": summarize_calls(client_calls(client, generation_usage_start, "generation")),
            "generation_method": "schema-guided fallback" if attempt == 0 or attempt > max_attempts else getattr(client, "provider_name", "local model"),
            "intent_plan": public_plan,
            "route": decision.route,
            "selected_tables": selected_tables,
            "assumptions": public_plan.get("assumptions", []),
            "answer_status": public_plan.get("answer_status", "complete"),
            "limitations": [_translate_for_display(item, language_code) for item in public_plan.get("limitations", [])],
            "interpreted_request": _translate_for_display(public_plan.get("normalized_question", planning_question), language_code),
            "status": "pending_approval",
        }
        if sql_model is not None:
            proposal["sql_model"] = sql_model
        if query_plan is not None:
            proposal["query_plan"] = query_plan
        if scope_warning:
            proposal["scope_warning"] = scope_warning
        trace = {
            "route": decision.route,
            "complexity_reasons": decision.reasons,
            "plan_valid": True,
            "plan": _plan_trace(public_plan),
            "selected_tables": selected_tables,
            "sql": _redact_sql(guarded.sql),
            "validation_outcome": "accepted",
            "retry_count": max(0, attempt - 1),
            "latency_ms": round((perf_counter() - started) * 1000),
        }
        proposal["pipeline_trace"] = trace
        _log_trace(trace)
        # Store the exact guarded SQL; it runs only after the user approves it.
        pending = create_pending(
            db,
            user=user,
            workspace_id=workspace_id,
            sql=guarded.sql,
            limit_clamped=guarded.limit_clamped,
            context=proposal,
        )
        if cache_scope is not None:
            _remember_proposal(cache_scope, cache_generation, proposal, pending.limit_clamped)
        return {**proposal, **public_pending(pending)}

    except SQLGuardrailError as exc:
        logger.warning("query blocked by safety policy: %s", type(exc).__name__, exc_info=True)
        blocked_record = {
            "id": f"qry_{uuid4().hex[:12]}", "workspace_id": workspace_id, "question": question,
            "language_code": language_code,
            "sql": "", "status": "blocked", "created_at": utc_now(), "row_count": 0, "rows": [], "elapsed_ms": 0,
            "token_usage": summarize_calls(client_calls(client, generation_usage_start, "generation")),
            "verification": {"status": "BLOCKED", "summary": "Blocked before execution.", "details": "The query did not pass the safety policy."},
        }
        session_manager.append_history(workspace_id, blocked_record)
        raise HTTPException(status_code=403, detail=_blocked_detail(exc)) from None

    except (AnthropicConfigurationError, LocalMLXConfigurationError) as exc:
        provider_status = getattr(exc.__cause__, "code", None)
        logger.warning("query provider unavailable: %s status=%s code=%s", type(exc).__name__, provider_status, getattr(exc, "provider_error_code", "unknown"))
        messages = {
            401: "The SQL model provider rejected its API credentials. Ask your administrator to update the configured key.",
            403: "The SQL model provider denied this request. Ask your administrator to check model and account access.",
            429: "The SQL model provider is temporarily rate limited. Please wait briefly and retry.",
            400: "The SQL model provider rejected the configured model request. Ask your administrator to check the SQL and planner model settings.",
        }
        detail = getattr(exc, "public_detail", None) or messages.get(provider_status, "The SQL model service is unavailable or not configured. Please retry later or ask your workspace administrator to check the model service.")
        raise HTTPException(status_code=503, detail=detail) from None
    except QueryPlanError:
        logger.warning("query plan could not be completed")
        raise HTTPException(status_code=422, detail="I could not build a complete, grounded plan for that question. Please specify the metric, filters and comparison period, or split it into smaller questions. No query was run.") from None
    except (QueryExecutionError, SQLGenerationError, ValueError) as exc:
        logger.exception("query generation failed: %s", type(exc).__name__)
        if question.count("?") >= 2:
            # One SQL statement cannot answer unrelated questions; say so plainly.
            raise HTTPException(status_code=400, detail="This message contains separate questions that one query cannot answer together. Ask them one at a time. No query was run.") from None
        raise HTTPException(status_code=400, detail="I could not produce a complete query grounded in this workspace. Please clarify the requested metric or filters. No query was run.") from None

class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sql_hash: str = Field(pattern=SQL_HASH_PATTERN, strict=True)


PendingId = Path(pattern=PENDING_ID_PATTERN, max_length=40)


@router.post("/{workspace_id}/pending/{pending_id}/cancel", status_code=204)
def cancel_pending_query(
    workspace_id: str,
    pending_id: str = PendingId,
    workspace: Dict = Depends(require_workspace_editor),
    user=Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    cancel_pending(db, pending_id=pending_id, user=user, workspace_id=workspace_id)
    return Response(status_code=204)


def _repair_proposal(
    *,
    db: Session,
    user: Any,
    workspace_id: str,
    workspace: Dict[str, Any],
    executor: ReadOnlyExecutor,
    pending: Any,
    context: Dict[str, Any],
    execution_error: QueryExecutionError,
) -> Dict[str, Any] | None:
    """Ask the model for a fix and store it as a NEW pending query.

    The frontend may automatically run the replacement once; meaning must remain fixed.
    """

    sql_model = _pending_sql_model(user, context)
    client = _sql_client(sql_model)
    repair_usage_start = usage_offset(client)
    if not isinstance(client, LocalMLXSQLClient):
        return None
    schema = _schema_for_query(workspace_id, workspace)
    selected_schema = _schema_for_tables(schema, context.get("selected_tables", []))
    repair_question = (
        "Original question:\n" + context.get("processing_question", context.get("question", ""))
        + "\n\nStructured plan:\n"
        + json.dumps(context.get("intent_plan", {}), ensure_ascii=False, separators=(",", ":"))
    )
    repaired_sql = client.generate_sql(
        schema=selected_schema,
        question=repair_question,
        previous_sql=pending.sql,
        feedback=[f"Exact database error: {execution_error.database_error}"],
    )
    # Guard and database-plan the replacement. It is only proposed, not run.
    guarded_repair = executor.validate_query_plan(repaired_sql)
    original_question = context.get("processing_question", context.get("question", ""))
    feedback = local_semantic_feedback(original_question, guarded_repair.sql, schema)
    saved_plan = context.get("intent_plan", {})
    if "relevant_tables" in saved_plan:
        plan = parse_plan_json(json.dumps(saved_plan), schema=schema, original_question=original_question)
        feedback.extend(plan_constraint_feedback(plan, guarded_repair.sql))
    else:
        repair_semantic_config = session_manager.get_semantic_config(workspace["id"])
        feedback.extend(
            plan_semantic_feedback(
                build_query_plan(schema, original_question, semantic_config=repair_semantic_config),
                guarded_repair.sql,
                semantic_config=repair_semantic_config,
            )
        )
    if _check_spreadsheet_evidence(workspace):
        feedback.extend(spreadsheet_feedback(
            original_question, guarded_repair.sql, workspace.get("dialect", "sqlite"), schema=selected_schema
        ))
    if feedback or not repair_preserves_query(pending.sql, guarded_repair.sql,
            dialect=workspace.get("dialect", "sqlite")):
        raise RepairMeaningError("Automatic repair could not preserve the original query meaning.")
    repaired_context = {
        **context,
        "sql": guarded_repair.sql,
        "limit": guarded_repair.limit,
        "model_attempts": int(context.get("model_attempts", 1)) + 1,
        "token_usage": summarize_calls(previous_calls(context.get("token_usage")) + client_calls(client, repair_usage_start, "repair")),
        "status": "repair_pending_approval",
    }
    if sql_model is not None:
        repaired_context["sql_model"] = sql_model
        repaired_context["generation_method"] = getattr(client, "provider_name", "local model")
    repair_trace = dict(context.get("pipeline_trace", {}))
    repair_trace["retry_count"] = int(repair_trace.get("retry_count", 0)) + 1
    repair_trace["sql"] = _redact_sql(guarded_repair.sql)
    repair_trace["validation_outcome"] = "repair_proposed_after_runtime_error"
    repaired_context["pipeline_trace"] = repair_trace
    _log_trace(repair_trace)
    new_pending = create_pending(
        db,
        user=user,
        workspace_id=workspace_id,
        sql=guarded_repair.sql,
        limit_clamped=guarded_repair.limit_clamped,
        context=repaired_context,
        parent_id=pending.id,
    )
    return {**repaired_context, **public_pending(new_pending)}


@router.post("/{workspace_id}/pending/{pending_id}/approve")
def approve_pending_query(
    workspace_id: str,
    request: ApproveRequest,
    pending_id: str = PendingId,
    workspace: Dict = Depends(require_workspace_editor),
    user=Depends(current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Run one approved query: same user and workspace, once, before expiry.

    The stored SQL is re-validated by the guardrail (against the live schema
    and current limits) and executed byte-for-byte. If the database rejects
    it, a repaired query is proposed for a fresh approval instead of running.
    """

    pending = claim_pending(
        db, pending_id=pending_id, user=user, workspace_id=workspace_id, expected_hash=request.sql_hash
    )
    proposal = pending_context(pending)
    proposal.update({"sql": pending.sql, "workspace_id": workspace_id})
    proposal.setdefault("id", f"qry_{uuid4().hex[:12]}")
    proposal.setdefault("question", "")
    controls = session_manager.get_guardrails(workspace_id)
    sql_model = _pending_sql_model(user, proposal)
    answer_scope = None
    answer_generation = 0
    answer_key = None
    cached_answer = None
    if cache_enabled() and not proposal.get("repair_of") and pending.parent_id is None:
        answer_scope = _cache_scope(
            workspace_id, workspace, user,
            question=proposal["question"],
            language_code=proposal.get("language_code"),
            clarifications=proposal.get("clarifications") or [],
            sql_model=sql_model,
        )
        answer_generation = query_schema_cache.generation(answer_scope["tenant_id"], workspace_id)
        # The approved SQL is part of the key, so a different statement never
        # reuses another statement's rows.
        answer_key = query_schema_cache.query_key("answer", **answer_scope) + "|" + pending.sql_hash
        candidate = query_schema_cache.get_query(answer_key)
        if isinstance(candidate, dict) and isinstance(candidate.get("record"), dict):
            # Only reuse an answer that already existed when this approval
            # request was created. Separate approvals that were all prepared
            # before the first run (for example approved at the same moment)
            # each run on the database, exactly as they did before caching.
            if _pending_created_after(pending, candidate.get("stored_at")):
                cached_answer = candidate


    try:
        if cached_answer is not None:
            # Same question, same approved SQL, same data version: reuse the rows
            # that were already computed, verified and approved earlier.
            stored = deepcopy(cached_answer["record"])
            result = SimpleNamespace(
                sql=stored["sql"],
                truncated=stored.get("truncated", False),
                row_cap=stored.get("row_cap"),
                row_count=stored.get("row_count", 0),
                rows=stored.get("rows", []),
                columns=stored.get("columns", []),
                elapsed_ms=stored.get("elapsed_ms", 0),
            )
            verification_dict = deepcopy(stored.get("verification") or verification_unavailable().as_dict())
            verifier = None
            verification_usage_start = 0
            finish_pending(db, pending, "executed")
        else:
            executor = _workspace_executor(workspace, controls)
            try:
                result = executor.execute(pending.sql, exact=True, limit_clamped=pending.limit_clamped)
            except QueryTimeoutError as timeout:
                finish_pending(db, pending, "timeout")
                raise HTTPException(
                    status_code=400,
                    detail=f"{timeout} Try a narrower question, for example a shorter date range.",
                ) from None
            except QueryExecutionError as execution_error:
                finish_pending(db, pending, "failed")
                logger.info("approved query failed on the database; proposing a repair")
                repaired = _repair_proposal(
                    db=db,
                    user=user,
                    workspace_id=workspace_id,
                    workspace=workspace,
                    executor=executor,
                    pending=pending,
                    context=proposal,
                    execution_error=execution_error,
                )
                if repaired is None:
                    raise
                return {
                    "status": "repair_pending_approval",
                    "message": "The database could not run that query. Puchoo.si prepared a meaning-preserving correction for automatic execution.",
                    "proposal": repaired,
                }
            # The SQL has already run, so the pending approval must be closed even
            # if verification fails unexpectedly; otherwise it could be replayed.
            try:
                verifier = None
                verification_usage_start = 0
                try:
                    if sql_model == "qwen":
                        verification = verification_unavailable()
                    else:
                        verifier = get_verifier()
                        verification_usage_start = usage_offset(verifier)
                        verification = verifier.verify(
                            question=proposal.get("processing_question", proposal["question"]),
                            sql=result.sql,
                            columns=result.columns,
                            rows=result.rows,
                            row_count=result.row_count,
                        )
                    verification_dict = verification.as_dict()
                except Exception as exc:
                    # This advisory boundary must not discard an already executed result.
                    logger.warning("query_verification_unavailable error=%s", type(exc).__name__)
                    verification_dict = verification_unavailable().as_dict()

                if verification_dict.get("status") == "VERIFICATION_MISMATCH":
                    # Non-blocking by design: the verifier is an independent trust
                    # signal. The guardrail and the user's approval already gate
                    # execution, so a mismatch is returned with the result and the
                    # UI shows a "Verification failed" badge instead of hiding data.
                    logger.warning("query verification mismatch workspace=%s pending=%s", workspace_id, pending.id)
            finally:
                finish_pending(db, pending, "executed")

        record = {
            **proposal,
            "status": "executed",
            "sql": result.sql,
            "approved_pending_id": pending.id,
            "truncated": result.truncated,
            "row_cap": result.row_cap,
            "row_count": result.row_count,
            "rows": result.rows,
            "columns": result.columns,
            "elapsed_ms": result.elapsed_ms,
            "verification": verification_dict,
            "token_usage": summarize_calls(previous_calls(proposal.get("token_usage")) + client_calls(verifier, verification_usage_start, "verification")),
            "executed_at": utc_now(),
        }
        if cached_answer is not None:
            record["token_usage"] = deepcopy(stored.get("token_usage"))
            record["cache_hit"] = True
        else:
            record.pop("cache_hit", None)

        for transient in ("pending_id", "sql_hash", "expires_at", "repair_of"):
            record.pop(transient, None)
        record = session_manager.append_history(workspace_id, record)
        create_notification(
            db,
            user_id=user.id,
            kind="query_completed",
            title="Query completed",
            body=f"{result.row_count} row{'s' if result.row_count != 1 else ''} returned from {workspace.get('name', 'your workspace')}.",
            resource_id=workspace_id,
        )
        db.commit()

        # Executing a proposal is the user's approval. Store only its safe
        # conversational context under the account/institute tenant; rows and
        # generated SQL deliberately stay out of vector memory.
        memory_saved = True
        try:
            memory_result = get_chat_memory().save_approved_conversation(
                tenant_id=tenant_owner_id(user),
                workspace_id=workspace_id,
                actor_user_id=user.id,
                record=record,
            )
            memory_saved = memory_result is not False
        except ChatMemoryError:
            memory_saved = False
            logger.exception("approved_conversation_memory_write_failed workspace=%s", workspace_id)

        if cached_answer is not None and isinstance(cached_answer.get("presentation"), dict):
            # Reuse the presentation built (and translated) for the first run.
            presentation_data = deepcopy(cached_answer["presentation"])
            presentation_saved = session_manager.set_history_presentation(
                tenant_owner_id(user), workspace_id, record, presentation_data
            )
            if presentation_saved:
                record["presentation"] = presentation_data
            return {
                "record": record,
                "approved_memory_saved": memory_saved,
                "presentation": presentation_data,
                "presentation_saved": presentation_saved,
            }

        # Build presentation data to match the UI behavior
        from apps.core.result_presentation import build_result_presentation, humanize_column
        presentation = build_result_presentation(
            record.get("processing_question", record["question"]), record["columns"], record["rows"]
        )
        output_language = _spoken_language(record.get("language_code"))
        translation_failures: list[str] = []

        def localize(text: str) -> str:
            # A translation outage must not hide a valid answer: fall back to English.
            return _translate_for_display(text, output_language, failures=translation_failures)

        if presentation.headline_label is not None and presentation.headline_value is not None:
            # Translate the label only; the result value never goes to the translator.
            headline = f"{localize(presentation.headline_label)}: {presentation.headline_value}"
        else:
            headline = localize(presentation.headline)
        detail = localize(presentation.detail)
        highlights = [
            (localize(label), value)
            for label, value in presentation.highlights
        ]
        labels = {
            "executive_summary": localize("Executive summary"),
            "validated_answer": localize("Validated against the returned data"),
            "detailed_results": localize("Detailed results"),
            "rows_returned": localize("rows returned"),
            "no_rows": localize("No rows returned."),
            "view_sql": localize("View generated SQL"),
            "read_only_query": localize("Read-only query"),
            "interpretation": localize("How Puchoo.si interpreted this request"),
            "view_details": localize("View details"),
            "verified_match": localize("Verified match"),
            "needs_review": localize("Needs review"),
        }
        column_labels = {
            column: localize(humanize_column(column))
            for column in record["columns"]
        }
        display_rows = _localize_rows(record["rows"], output_language, failures=translation_failures)

        presentation_data = {
            "headline": headline,
            "detail": detail,
            "highlights": highlights,
            "language_code": output_language,
            "labels": labels,
            "column_labels": column_labels,
            "display_rows": display_rows,
            "translation_unavailable": bool(translation_failures),
        }
        presentation_saved = session_manager.set_history_presentation(
            tenant_owner_id(user), workspace_id, record, presentation_data
        )
        if presentation_saved:
            record["presentation"] = presentation_data
        if answer_key is not None and cached_answer is None:
            cacheable = deepcopy(record)
            cacheable.pop("presentation", None)
            query_schema_cache.set_query(
                answer_key,
                {
                    "record": cacheable,
                    "presentation": deepcopy(presentation_data),
                    "stored_at": datetime.now(timezone.utc).timestamp(),
                },
                tenant_id=answer_scope["tenant_id"],
                workspace_id=workspace_id,
                generation=answer_generation,
            )
        return {
            "record": record,
            "approved_memory_saved": memory_saved,
            "presentation": presentation_data,
            "presentation_saved": presentation_saved,
        }

    except SQLGuardrailError as exc:
        finish_pending(db, pending, "blocked")
        logger.warning("approved query blocked on re-validation: %s", type(exc).__name__)
        raise HTTPException(status_code=403, detail=_blocked_detail(exc)) from None
    except RepairMeaningError:
        raise HTTPException(status_code=400, detail="The query failed and automatic repair could not preserve the original metric and filters. Please rephrase the question. No replacement query was run.") from None
    except (QueryExecutionError, SQLGenerationError, LocalMLXConfigurationError, ValueError) as exc:
        logger.exception("query execution failed: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="The query could not be executed.") from None
