"""Core logic for "Remind all" email batches: validation, templating, opt-outs, and audit logging."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from backend import emailer
from backend.emailer import EmailDeliveryError
from backend.models import ReminderOptOut, ReminderSendLog

MAX_RECIPIENTS_PER_BATCH = 50
MAX_INPUT_ROWS = 500
MAX_PREVIEW_SAMPLES = 3
MAX_SUBJECT_LENGTH = 200
MAX_BODY_LENGTH = 4000

_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def normalize_email(raw: Any) -> str:
    if raw is None:
        return ""
    return str(raw).strip().lower()


def is_valid_email(value: str) -> bool:
    if not value or len(value) > 254:
        return False
    if any(ch in value for ch in ("\r", "\n", " ", "\t")):
        return False
    _display_name, mailbox = parseaddr(value)
    if mailbox.lower() != value:
        return False
    return bool(_EMAIL_RE.match(value))


def hash_email(normalized_email: str) -> str:
    return hashlib.sha256(normalized_email.encode("utf-8")).hexdigest()


def mask_email(raw_or_normalized: str) -> str:
    value = raw_or_normalized.strip().lower()
    if "@" not in value:
        if not value:
            return "(missing)"
        return value[0] + "***"
    local, domain = value.split("@", 1)
    if not local:
        return f"***@{domain}"
    prefix = local[0] if len(local) <= 2 else local[:2]
    return f"{prefix}***@{domain}"


def sanitize_subject(subject: str) -> str:
    return " ".join(subject.replace("\r", " ").replace("\n", " ").split()).strip()[:MAX_SUBJECT_LENGTH]


def render_template(template: str, row: dict[str, Any]) -> str:
    """Safely substitute {column} placeholders without Python format-string evaluation."""

    lowered_map: dict[str, Any] = {str(k).lower(): v for k, v in row.items()}

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if not key:
            return match.group(0)
        if key in row:
            val = row[key]
            return "" if val is None else str(val)
        lower_key = key.lower()
        if lower_key in lowered_map:
            val = lowered_map[lower_key]
            return "" if val is None else str(val)
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


@dataclass
class EvaluatedRecipient:
    row_index: int
    raw_email: str
    normalized_email: str
    masked_recipient: str
    status: str  # "valid" | "invalid" | "opted_out" | "duplicate" | "unchecked"
    reason: str | None = None
    subject: str | None = None
    body: str | None = None


@dataclass
class BatchEvaluation:
    total_rows: int
    valid_count: int
    invalid_count: int
    opted_out_count: int
    duplicate_count: int
    unchecked_count: int
    exceeds_batch_limit: bool
    recipients: list[EvaluatedRecipient]
    samples: list[dict[str, Any]]


def get_opted_out_emails(db: Session, tenant_id: str, workspace_id: str) -> set[str]:
    rows = db.scalars(
        select(ReminderOptOut.email_normalized).where(
            ReminderOptOut.tenant_id == tenant_id,
            ReminderOptOut.workspace_id == workspace_id,
        )
    ).all()
    return {email.strip().lower() for email in rows if email}


def evaluate_batch(
    *,
    rows: list[dict[str, Any]],
    email_column: str,
    subject_template: str,
    body_template: str,
    opted_out_emails: set[str],
    selected_indices: set[int] | None = None,
) -> BatchEvaluation:
    recipients: list[EvaluatedRecipient] = []
    samples: list[dict[str, Any]] = []
    seen_valid: set[str] = set()

    valid_count = 0
    invalid_count = 0
    opted_out_count = 0
    duplicate_count = 0
    unchecked_count = 0

    for idx, row in enumerate(rows):
        raw_val = row.get(email_column)
        raw_email = "" if raw_val is None else str(raw_val).strip()
        normalized = normalize_email(raw_email)
        masked = mask_email(normalized or raw_email)

        if selected_indices is not None and idx not in selected_indices:
            unchecked_count += 1
            recipients.append(
                EvaluatedRecipient(
                    row_index=idx,
                    raw_email=raw_email,
                    normalized_email=normalized,
                    masked_recipient=masked,
                    status="unchecked",
                    reason="Excluded by sender",
                )
            )
            continue

        if not normalized or not is_valid_email(normalized):
            invalid_count += 1
            recipients.append(
                EvaluatedRecipient(
                    row_index=idx,
                    raw_email=raw_email,
                    normalized_email=normalized,
                    masked_recipient=masked,
                    status="invalid",
                    reason="Missing or invalid email address",
                )
            )
            continue

        if normalized in opted_out_emails:
            opted_out_count += 1
            recipients.append(
                EvaluatedRecipient(
                    row_index=idx,
                    raw_email=raw_email,
                    normalized_email=normalized,
                    masked_recipient=masked,
                    status="opted_out",
                    reason="Recipient has opted out",
                )
            )
            continue

        if normalized in seen_valid:
            duplicate_count += 1
            recipients.append(
                EvaluatedRecipient(
                    row_index=idx,
                    raw_email=raw_email,
                    normalized_email=normalized,
                    masked_recipient=masked,
                    status="duplicate",
                    reason="Duplicate recipient in this batch",
                )
            )
            continue

        seen_valid.add(normalized)
        rendered_subject = sanitize_subject(render_template(subject_template, row))
        rendered_body = render_template(body_template, row).strip()
        valid_count += 1

        item = EvaluatedRecipient(
            row_index=idx,
            raw_email=raw_email,
            normalized_email=normalized,
            masked_recipient=masked,
            status="valid",
            subject=rendered_subject,
            body=rendered_body,
        )
        recipients.append(item)

        if len(samples) < MAX_PREVIEW_SAMPLES:
            samples.append(
                {
                    "row_index": idx,
                    "recipient": normalized,
                    "masked_recipient": masked,
                    "subject": rendered_subject,
                    "body": rendered_body,
                }
            )

    return BatchEvaluation(
        total_rows=len(rows),
        valid_count=valid_count,
        invalid_count=invalid_count,
        opted_out_count=opted_out_count,
        duplicate_count=duplicate_count,
        unchecked_count=unchecked_count,
        exceeds_batch_limit=valid_count > MAX_RECIPIENTS_PER_BATCH,
        recipients=recipients,
        samples=samples,
    )


def deliver_reminder_email(to_email: str, subject: str, body: str) -> None:
    """Thin seam over backend.emailer.send_reminder_email so tests can mock delivery cleanly."""

    emailer.send_reminder_email(to_email, subject, body)


def execute_reminder_batch(
    *,
    db: Session,
    tenant_id: str,
    workspace_id: str,
    sent_by_user_id: str,
    evaluation: BatchEvaluation,
    fallback_subject: str,
) -> dict[str, Any]:
    sent_count = 0
    failed_count = 0
    results: list[dict[str, Any]] = []
    safe_fallback_subject = sanitize_subject(fallback_subject) or "(no subject)"

    for item in evaluation.recipients:
        if item.status == "unchecked":
            results.append(
                {
                    "row_index": item.row_index,
                    "masked_recipient": item.masked_recipient,
                    "status": "skipped_unchecked",
                    "error": item.reason,
                }
            )
            continue

        if item.status in {"invalid", "opted_out", "duplicate"}:
            log_status = f"skipped_{item.status}"
            email_hash = hash_email(item.normalized_email or f"invalid-row-{item.row_index}")
            db.add(
                ReminderSendLog(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    sent_by_user_id=sent_by_user_id,
                    recipient_email_hash=email_hash,
                    recipient_masked=item.masked_recipient,
                    subject=safe_fallback_subject,
                    status=log_status,
                    error_summary=item.reason,
                )
            )
            results.append(
                {
                    "row_index": item.row_index,
                    "masked_recipient": item.masked_recipient,
                    "status": log_status,
                    "error": item.reason,
                }
            )
            continue

        # Valid recipient: attempt delivery
        subject = item.subject or safe_fallback_subject
        body = item.body or ""
        email_hash = hash_email(item.normalized_email)
        try:
            deliver_reminder_email(item.normalized_email, subject, body)
            sent_count += 1
            db.add(
                ReminderSendLog(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    sent_by_user_id=sent_by_user_id,
                    recipient_email_hash=email_hash,
                    recipient_masked=item.masked_recipient,
                    subject=subject,
                    status="sent",
                    error_summary=None,
                )
            )
            results.append(
                {
                    "row_index": item.row_index,
                    "masked_recipient": item.masked_recipient,
                    "status": "sent",
                    "error": None,
                }
            )
        except EmailDeliveryError as exc:
            failed_count += 1
            err_text = str(exc)[:250] or "Email delivery failed"
            db.add(
                ReminderSendLog(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    sent_by_user_id=sent_by_user_id,
                    recipient_email_hash=email_hash,
                    recipient_masked=item.masked_recipient,
                    subject=subject,
                    status="failed",
                    error_summary=err_text,
                )
            )
            results.append(
                {
                    "row_index": item.row_index,
                    "masked_recipient": item.masked_recipient,
                    "status": "failed",
                    "error": err_text,
                }
            )

    db.commit()
    return {
        "sent_count": sent_count,
        "failed_count": failed_count,
        "skipped_invalid_count": evaluation.invalid_count,
        "skipped_opted_out_count": evaluation.opted_out_count,
        "skipped_duplicate_count": evaluation.duplicate_count,
        "skipped_unchecked_count": evaluation.unchecked_count,
        "results": results,
    }


def list_send_logs(
    db: Session,
    *,
    tenant_id: str,
    workspace_id: str | None = None,
    limit: int = 50,
) -> list[ReminderSendLog]:
    bounded = max(1, min(limit, 200))
    stmt = select(ReminderSendLog).where(ReminderSendLog.tenant_id == tenant_id)
    if workspace_id:
        stmt = stmt.where(ReminderSendLog.workspace_id == workspace_id)
    stmt = stmt.order_by(desc(ReminderSendLog.created_at)).limit(bounded)
    return list(db.scalars(stmt).all())


def list_opt_outs(
    db: Session,
    *,
    tenant_id: str,
    workspace_id: str,
) -> list[ReminderOptOut]:
    stmt = (
        select(ReminderOptOut)
        .where(
            ReminderOptOut.tenant_id == tenant_id,
            ReminderOptOut.workspace_id == workspace_id,
        )
        .order_by(desc(ReminderOptOut.created_at))
    )
    return list(db.scalars(stmt).all())


def add_opt_out(
    db: Session,
    *,
    tenant_id: str,
    workspace_id: str,
    email: str,
) -> ReminderOptOut:
    normalized = normalize_email(email)
    existing = db.scalar(
        select(ReminderOptOut).where(
            ReminderOptOut.tenant_id == tenant_id,
            ReminderOptOut.workspace_id == workspace_id,
            ReminderOptOut.email_normalized == normalized,
        )
    )
    if existing is not None:
        return existing
    entry = ReminderOptOut(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        email_normalized=normalized,
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


def remove_opt_out(
    db: Session,
    *,
    tenant_id: str,
    opt_out_id: str,
) -> bool:
    entry = db.scalar(
        select(ReminderOptOut).where(
            ReminderOptOut.id == opt_out_id,
            ReminderOptOut.tenant_id == tenant_id,
        )
    )
    if entry is None:
        return False
    db.delete(entry)
    db.commit()
    return True
