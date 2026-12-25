"""API routes for previewing, sending, logging, and opting out of reminder email batches."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from backend.authorization import require_capability, tenant_id_for
from backend.database import get_db
from backend.models import User
from backend.rate_limit import reminder_limiter
from backend.reminders import (
    MAX_BODY_LENGTH,
    MAX_INPUT_ROWS,
    MAX_RECIPIENTS_PER_BATCH,
    MAX_SUBJECT_LENGTH,
    add_opt_out,
    evaluate_batch,
    execute_reminder_batch,
    get_opted_out_emails,
    is_valid_email,
    list_opt_outs,
    list_send_logs,
    normalize_email,
    remove_opt_out,
)

router = APIRouter(prefix="/reminders", tags=["reminders"])


class ReminderPreviewRequest(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=100)
    email_column: str = Field(..., min_length=1, max_length=120)
    subject_template: str = Field(..., min_length=1, max_length=MAX_SUBJECT_LENGTH)
    body_template: str = Field(..., min_length=1, max_length=MAX_BODY_LENGTH)
    rows: list[dict[str, Any]] = Field(..., min_length=1, max_length=MAX_INPUT_ROWS)
    selected_indices: list[int] | None = None

    @field_validator("workspace_id", "email_column", "subject_template", "body_template")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        return stripped


class ReminderSendRequest(ReminderPreviewRequest):
    confirmed: bool = False


class ReminderOptOutCreateRequest(BaseModel):
    workspace_id: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., min_length=3, max_length=255)

    @field_validator("workspace_id")
    @classmethod
    def _workspace_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("workspace_id must not be blank.")
        return stripped

    @field_validator("email")
    @classmethod
    def _email_valid(cls, value: str) -> str:
        normalized = normalize_email(value)
        if not is_valid_email(normalized):
            raise ValueError("Please enter a valid email address.")
        return normalized


@router.post("/preview")
def preview_reminders(
    payload: ReminderPreviewRequest,
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    tenant_id = tenant_id_for(user)
    opted_out = get_opted_out_emails(db, tenant_id, payload.workspace_id)
    selected = set(payload.selected_indices) if payload.selected_indices is not None else None

    evaluation = evaluate_batch(
        rows=payload.rows,
        email_column=payload.email_column,
        subject_template=payload.subject_template,
        body_template=payload.body_template,
        opted_out_emails=opted_out,
        selected_indices=selected,
    )

    return {
        "total_rows": evaluation.total_rows,
        "valid_count": evaluation.valid_count,
        "invalid_count": evaluation.invalid_count,
        "opted_out_count": evaluation.opted_out_count,
        "duplicate_count": evaluation.duplicate_count,
        "unchecked_count": evaluation.unchecked_count,
        "max_batch_size": MAX_RECIPIENTS_PER_BATCH,
        "exceeds_batch_limit": evaluation.exceeds_batch_limit,
        "samples": evaluation.samples,
        "recipients": [
            {
                "row_index": r.row_index,
                "raw_email": r.raw_email,
                "normalized_email": r.normalized_email,
                "masked_recipient": r.masked_recipient,
                "status": r.status,
                "reason": r.reason,
            }
            for r in evaluation.recipients
        ],
    }


@router.post("/send")
def send_reminders(
    payload: ReminderSendRequest,
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    if not payload.confirmed:
        raise HTTPException(
            status_code=400,
            detail="Please confirm before sending reminder emails.",
        )

    tenant_id = tenant_id_for(user)
    opted_out = get_opted_out_emails(db, tenant_id, payload.workspace_id)
    selected = set(payload.selected_indices) if payload.selected_indices is not None else None

    evaluation = evaluate_batch(
        rows=payload.rows,
        email_column=payload.email_column,
        subject_template=payload.subject_template,
        body_template=payload.body_template,
        opted_out_emails=opted_out,
        selected_indices=selected,
    )

    if evaluation.exceeds_batch_limit:
        raise HTTPException(
            status_code=400,
            detail=f"You can send at most {MAX_RECIPIENTS_PER_BATCH} reminders per batch. Untick some recipients and try again.",
        )

    if evaluation.valid_count == 0:
        raise HTTPException(
            status_code=400,
            detail="No valid, opted-in recipients selected to send.",
        )

    rate_keys = [f"reminder-tenant:{tenant_id}", f"reminder-workspace:{tenant_id}:{payload.workspace_id}"]
    if not reminder_limiter.allow(rate_keys):
        raise HTTPException(
            status_code=429,
            detail="Too many reminder batches sent recently for this workspace. Please wait a few minutes and try again.",
        )

    return execute_reminder_batch(
        db=db,
        tenant_id=tenant_id,
        workspace_id=payload.workspace_id,
        sent_by_user_id=user.id,
        evaluation=evaluation,
        fallback_subject=payload.subject_template,
    )


@router.get("/logs")
def get_reminder_logs(
    workspace_id: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    tenant_id = tenant_id_for(user)
    logs = list_send_logs(db, tenant_id=tenant_id, workspace_id=workspace_id, limit=limit)
    return {
        "logs": [
            {
                "id": row.id,
                "workspace_id": row.workspace_id,
                "sent_by_user_id": row.sent_by_user_id,
                "recipient_email_hash": row.recipient_email_hash,
                "recipient_masked": row.recipient_masked,
                "subject": row.subject,
                "status": row.status,
                "error_summary": row.error_summary,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in logs
        ]
    }


@router.get("/opt-outs")
def get_reminder_opt_outs(
    workspace_id: str = Query(..., min_length=1, max_length=100),
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    tenant_id = tenant_id_for(user)
    entries = list_opt_outs(db, tenant_id=tenant_id, workspace_id=workspace_id.strip())
    return {
        "opt_outs": [
            {
                "id": item.id,
                "workspace_id": item.workspace_id,
                "email_normalized": item.email_normalized,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in entries
        ]
    }


@router.post("/opt-outs", status_code=201)
def create_reminder_opt_out(
    payload: ReminderOptOutCreateRequest,
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    tenant_id = tenant_id_for(user)
    entry = add_opt_out(
        db,
        tenant_id=tenant_id,
        workspace_id=payload.workspace_id,
        email=payload.email,
    )
    return {
        "id": entry.id,
        "workspace_id": entry.workspace_id,
        "email_normalized": entry.email_normalized,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


@router.delete("/opt-outs/{opt_out_id}", status_code=204)
def delete_reminder_opt_out(
    opt_out_id: str,
    user: User = Depends(require_capability("query_workspace")),
    db: Session = Depends(get_db),
):
    tenant_id = tenant_id_for(user)
    removed = remove_opt_out(db, tenant_id=tenant_id, opt_out_id=opt_out_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Opt-out entry not found.")
    return None
