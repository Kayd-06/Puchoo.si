"""Temporary / Just-in-Time (JIT) role elevation policy, lifecycle, and audit helpers."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from fastapi import HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import Session, object_session

from backend.models import TemporaryRoleAuditLog, TemporaryRoleGrant, User
from backend.notifications import create_notification
from backend.security import as_utc, utcnow

logger = logging.getLogger(__name__)

MIN_TEMPORARY_DURATION_MINUTES = 5
MAX_TEMPORARY_DURATION_MINUTES = 24 * 60  # 24 hours

# Strictly one-step elevations only; never viewer -> admin and never -> owner.
ALLOWED_TEMPORARY_ELEVATIONS: dict[str, str] = {
    "viewer": "editor",
    "editor": "admin",
}

ACTIVE_OR_PENDING_STATUSES = ("pending", "active")


def _base_role(user: User) -> str:
    tenant_id = user.workspace_owner_id or user.institute_owner_id or user.id
    if tenant_id == user.id:
        return "owner"
    candidate = user.workspace_role or "viewer"
    return candidate if candidate in {"owner", "admin", "editor", "viewer"} else "viewer"


def _tenant_id(user: User) -> str:
    return user.workspace_owner_id or user.institute_owner_id or user.id


def is_shared_workspace_member(user: User) -> bool:
    return user.workspace_owner_id is not None and _tenant_id(user) != user.id


def eligible_target_role(user: User) -> str | None:
    if not is_shared_workspace_member(user):
        return None
    return ALLOWED_TEMPORARY_ELEVATIONS.get(_base_role(user))


def can_manage_temporary_elevation(
    actor: User,
    *,
    target_user_id: str,
    requested_role: str,
) -> bool:
    """Return True if actor may approve, reject, grant, or revoke this elevation.

    Rules:
    - Self-approval / self-grant is never permitted.
    - Workspace owner may manage viewer->editor and editor->admin.
    - Permanent admin (base_role == "admin") may manage viewer->editor only.
    - Temporarily elevated admins (base_role == "editor") may NOT manage temporary
      role grants for others, preventing privilege escalation chains.
    """
    if actor.id == target_user_id:
        return False
    actor_base = _base_role(actor)
    if actor_base == "owner":
        return requested_role in {"editor", "admin"}
    if actor_base == "admin":
        return requested_role == "editor"
    return False


def record_temporary_role_audit(
    db: Session,
    grant: TemporaryRoleGrant,
    event: str,
    *,
    actor_user_id: str | None = None,
    note: str | None = None,
    created_at: datetime | None = None,
) -> TemporaryRoleAuditLog:
    entry = TemporaryRoleAuditLog(
        grant_id=grant.id,
        tenant_id=grant.tenant_id,
        target_user_id=grant.user_id,
        actor_user_id=actor_user_id,
        event=event,
        from_role=grant.base_role,
        to_role=grant.requested_role,
        duration_minutes=grant.duration_minutes,
        note=note,
        created_at=created_at or utcnow(),
    )
    db.add(entry)
    # Privacy-safe audit log: identifiers, roles, and event only, never names or emails.
    logger.info(
        "temporary_role_%s grant_id=%s tenant_id=%s target_user_id=%s actor_user_id=%s from_role=%s to_role=%s duration_minutes=%d",
        event,
        grant.id,
        grant.tenant_id,
        grant.user_id,
        actor_user_id or "system",
        grant.base_role,
        grant.requested_role,
        grant.duration_minutes,
    )
    return entry


def expire_stale_grants(
    db: Session,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    now: datetime | None = None,
) -> list[TemporaryRoleGrant]:
    """Transition any active temporary grants past expires_at to expired and audit them."""
    current = now or utcnow()
    stmt = select(TemporaryRoleGrant).where(TemporaryRoleGrant.status == "active")
    if tenant_id is not None:
        stmt = stmt.where(TemporaryRoleGrant.tenant_id == tenant_id)
    if user_id is not None:
        stmt = stmt.where(TemporaryRoleGrant.user_id == user_id)

    expired: list[TemporaryRoleGrant] = []
    for grant in db.scalars(stmt).all():
        if grant.expires_at is None or as_utc(grant.expires_at) <= current:
            grant.status = "expired"
            record_temporary_role_audit(
                db,
                grant,
                "expired",
                actor_user_id=None,
                note="Temporary access expired automatically.",
                created_at=current,
            )
            expired.append(grant)
    return expired


def active_temporary_grant(
    user: User,
    db: Session | None = None,
    *,
    now: datetime | None = None,
) -> TemporaryRoleGrant | None:
    """Return the user active, non-expired temporary role grant, if any.

    Always checks expires_at > now so expired grants stop applying immediately
    even if no cleanup job has run.
    """
    if not getattr(user, "id", None) or not is_shared_workspace_member(user):
        return None
    current_base = _base_role(user)
    expected_target = ALLOWED_TEMPORARY_ELEVATIONS.get(current_base)
    if not expected_target:
        return None

    session = db
    if session is None:
        try:
            session = object_session(user)
        except Exception:
            session = None
    if session is None:
        return None

    current = now or utcnow()
    tenant_id = _tenant_id(user)
    grants = session.scalars(
        select(TemporaryRoleGrant)
        .where(
            TemporaryRoleGrant.tenant_id == tenant_id,
            TemporaryRoleGrant.user_id == user.id,
            TemporaryRoleGrant.status == "active",
            TemporaryRoleGrant.base_role == current_base,
            TemporaryRoleGrant.requested_role == expected_target,
        )
        .order_by(desc(TemporaryRoleGrant.expires_at))
    ).all()
    for grant in grants:
        if grant.expires_at is not None and as_utc(grant.expires_at) > current:
            return grant
    return None


def revoke_member_temporary_grants(
    db: Session,
    tenant_id: str,
    member_id: str,
    *,
    actor_user_id: str | None = None,
    note: str = "Workspace role or membership changed.",
) -> int:
    """Revoke any pending or active temporary grants for a member when their role/membership changes."""
    now = utcnow()
    grants = db.scalars(
        select(TemporaryRoleGrant).where(
            TemporaryRoleGrant.tenant_id == tenant_id,
            TemporaryRoleGrant.user_id == member_id,
            TemporaryRoleGrant.status.in_(ACTIVE_OR_PENDING_STATUSES),
        )
    ).all()
    count = 0
    for grant in grants:
        if grant.status == "active" and (grant.expires_at is None or as_utc(grant.expires_at) <= now):
            grant.status = "expired"
            record_temporary_role_audit(
                db,
                grant,
                "expired",
                actor_user_id=None,
                note="Temporary access expired automatically.",
                created_at=now,
            )
            continue
        grant.status = "revoked"
        grant.revoked_by_user_id = actor_user_id
        grant.revoked_at = now
        grant.decision_note = note
        record_temporary_role_audit(db, grant, "revoked", actor_user_id=actor_user_id, note=note, created_at=now)
        count += 1
    return count


def _format_duration(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"{hours} hour" + ("" if hours == 1 else "s")
    return f"{hours}h {rem}m"


def create_temporary_access_request(
    db: Session,
    user: User,
    *,
    requested_role: str,
    duration_minutes: int,
    reason: str,
) -> TemporaryRoleGrant:
    if not is_shared_workspace_member(user):
        raise HTTPException(
            status_code=403,
            detail="Temporary access requests are only available to members of a shared workspace.",
        )

    current_base = _base_role(user)
    allowed_next = ALLOWED_TEMPORARY_ELEVATIONS.get(current_base)
    if not allowed_next:
        raise HTTPException(
            status_code=400,
            detail="Your current role cannot request a temporary elevation.",
        )
    if requested_role == "owner":
        raise HTTPException(
            status_code=403,
            detail="Temporary elevation to owner is not allowed.",
        )
    if requested_role != allowed_next:
        raise HTTPException(
            status_code=400,
            detail=f"As a {current_base}, you can only request temporary {allowed_next} access.",
        )
    if not (MIN_TEMPORARY_DURATION_MINUTES <= duration_minutes <= MAX_TEMPORARY_DURATION_MINUTES):
        raise HTTPException(
            status_code=422,
            detail=f"Duration must be between {MIN_TEMPORARY_DURATION_MINUTES} minutes and 24 hours.",
        )

    tenant_id = _tenant_id(user)
    now = utcnow()
    expire_stale_grants(db, tenant_id=tenant_id, user_id=user.id, now=now)

    existing = db.scalar(
        select(TemporaryRoleGrant).where(
            TemporaryRoleGrant.tenant_id == tenant_id,
            TemporaryRoleGrant.user_id == user.id,
            TemporaryRoleGrant.status.in_(ACTIVE_OR_PENDING_STATUSES),
        )
    )
    if existing is not None:
        if existing.status == "active":
            raise HTTPException(status_code=409, detail="You already have active temporary access.")
        raise HTTPException(status_code=409, detail="You already have a pending temporary access request.")

    grant = TemporaryRoleGrant(
        tenant_id=tenant_id,
        user_id=user.id,
        base_role=current_base,
        requested_role=requested_role,
        status="pending",
        duration_minutes=duration_minutes,
        reason=reason,
        requested_at=now,
    )
    db.add(grant)
    db.flush()
    record_temporary_role_audit(
        db,
        grant,
        "requested",
        actor_user_id=user.id,
        note=reason,
        created_at=now,
    )

    approvers: list[User] = []
    owner = db.get(User, tenant_id)
    if owner is not None and owner.id != user.id:
        approvers.append(owner)
    if requested_role == "editor":
        admins = db.scalars(
            select(User).where(
                User.workspace_owner_id == tenant_id,
                User.workspace_role == "admin",
                User.id != user.id,
            )
        ).all()
        approvers.extend(admins)

    duration_label = _format_duration(duration_minutes)
    for approver in approvers:
        create_notification(
            db,
            user_id=approver.id,
            kind="temporary_access_requested",
            title=f"Temporary {requested_role} request",
            body=f"{user.full_name} requested temporary {requested_role} access for {duration_label}.",
            resource_id=grant.id,
        )

    db.commit()
    db.refresh(grant)
    return grant


def _load_grant_in_tenant(db: Session, tenant_id: str, grant_id: str) -> TemporaryRoleGrant:
    grant = db.get(TemporaryRoleGrant, grant_id)
    if grant is None or grant.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Temporary access request not found.")
    return grant


def approve_temporary_access(
    db: Session,
    actor: User,
    grant_id: str,
    *,
    note: str | None = None,
) -> TemporaryRoleGrant:
    tenant_id = _tenant_id(actor)
    now = utcnow()
    expire_stale_grants(db, tenant_id=tenant_id, now=now)
    grant = _load_grant_in_tenant(db, tenant_id, grant_id)

    if actor.id == grant.user_id:
        raise HTTPException(status_code=403, detail="You cannot approve your own temporary access request.")
    if not can_manage_temporary_elevation(actor, target_user_id=grant.user_id, requested_role=grant.requested_role):
        raise HTTPException(
            status_code=403,
            detail="Your workspace role cannot approve this temporary access request.",
        )
    if grant.status != "pending":
        raise HTTPException(status_code=409, detail=f"This request is already {grant.status}.")

    target = db.get(User, grant.user_id)
    if target is None or not is_shared_workspace_member(target) or _tenant_id(target) != tenant_id:
        raise HTTPException(status_code=404, detail="Workspace member not found.")
    if _base_role(target) != grant.base_role:
        raise HTTPException(
            status_code=409,
            detail="This member base role changed since the request was submitted.",
        )

    grant.status = "active"
    grant.decided_by_user_id = actor.id
    grant.decided_at = now
    grant.expires_at = now + timedelta(minutes=grant.duration_minutes)
    grant.decision_note = note
    record_temporary_role_audit(
        db,
        grant,
        "approved",
        actor_user_id=actor.id,
        note=note,
        created_at=now,
    )
    create_notification(
        db,
        user_id=target.id,
        kind="temporary_access_approved",
        title=f"Temporary {grant.requested_role} access approved",
        body=f"{actor.full_name} approved your temporary {grant.requested_role} access for {_format_duration(grant.duration_minutes)}.",
        resource_id=grant.id,
    )
    db.commit()
    db.refresh(grant)
    return grant


def reject_temporary_access(
    db: Session,
    actor: User,
    grant_id: str,
    *,
    note: str | None = None,
) -> TemporaryRoleGrant:
    tenant_id = _tenant_id(actor)
    now = utcnow()
    expire_stale_grants(db, tenant_id=tenant_id, now=now)
    grant = _load_grant_in_tenant(db, tenant_id, grant_id)

    if actor.id == grant.user_id:
        raise HTTPException(status_code=403, detail="You cannot decide your own temporary access request.")
    if not can_manage_temporary_elevation(actor, target_user_id=grant.user_id, requested_role=grant.requested_role):
        raise HTTPException(
            status_code=403,
            detail="Your workspace role cannot reject this temporary access request.",
        )
    if grant.status != "pending":
        raise HTTPException(status_code=409, detail=f"This request is already {grant.status}.")

    grant.status = "rejected"
    grant.decided_by_user_id = actor.id
    grant.decided_at = now
    grant.decision_note = note
    record_temporary_role_audit(
        db,
        grant,
        "rejected",
        actor_user_id=actor.id,
        note=note,
        created_at=now,
    )
    create_notification(
        db,
        user_id=grant.user_id,
        kind="temporary_access_rejected",
        title=f"Temporary {grant.requested_role} request declined",
        body=note or f"{actor.full_name} declined your temporary {grant.requested_role} access request.",
        resource_id=grant.id,
    )
    db.commit()
    db.refresh(grant)
    return grant


def revoke_temporary_access(
    db: Session,
    actor: User,
    grant_id: str,
    *,
    note: str | None = None,
) -> TemporaryRoleGrant:
    tenant_id = _tenant_id(actor)
    now = utcnow()
    expired = expire_stale_grants(db, tenant_id=tenant_id, now=now)
    if expired:
        db.commit()
    grant = _load_grant_in_tenant(db, tenant_id, grant_id)

    if not can_manage_temporary_elevation(actor, target_user_id=grant.user_id, requested_role=grant.requested_role):
        raise HTTPException(
            status_code=403,
            detail="Your workspace role cannot revoke this temporary access grant.",
        )
    if grant.status != "active":
        raise HTTPException(status_code=409, detail=f"This temporary access grant is already {grant.status}.")

    grant.status = "revoked"
    grant.revoked_by_user_id = actor.id
    grant.revoked_at = now
    if note:
        grant.decision_note = note
    record_temporary_role_audit(
        db,
        grant,
        "revoked",
        actor_user_id=actor.id,
        note=note,
        created_at=now,
    )
    create_notification(
        db,
        user_id=grant.user_id,
        kind="temporary_access_revoked",
        title=f"Temporary {grant.requested_role} access ended",
        body=note or f"{actor.full_name} revoked your temporary {grant.requested_role} access early.",
        resource_id=grant.id,
    )
    db.commit()
    db.refresh(grant)
    return grant


def direct_grant_temporary_access(
    db: Session,
    actor: User,
    *,
    member_id: str,
    requested_role: str,
    duration_minutes: int,
    reason: str,
) -> TemporaryRoleGrant:
    tenant_id = _tenant_id(actor)
    if actor.id == member_id:
        raise HTTPException(status_code=403, detail="You cannot grant temporary access to yourself.")
    if requested_role == "owner":
        raise HTTPException(status_code=403, detail="Temporary elevation to owner is not allowed.")
    if not can_manage_temporary_elevation(actor, target_user_id=member_id, requested_role=requested_role):
        raise HTTPException(
            status_code=403,
            detail="Your workspace role cannot grant this temporary access.",
        )
    if not (MIN_TEMPORARY_DURATION_MINUTES <= duration_minutes <= MAX_TEMPORARY_DURATION_MINUTES):
        raise HTTPException(
            status_code=422,
            detail=f"Duration must be between {MIN_TEMPORARY_DURATION_MINUTES} minutes and 24 hours.",
        )

    member = db.get(User, member_id)
    if member is None or member.id == tenant_id or member.workspace_owner_id != tenant_id:
        raise HTTPException(status_code=404, detail="Workspace member not found")

    member_base = _base_role(member)
    allowed_next = ALLOWED_TEMPORARY_ELEVATIONS.get(member_base)
    if requested_role != allowed_next:
        detail = (
            f"A {member_base} can only be temporarily elevated to {allowed_next}."
            if allowed_next
            else "This member role cannot be temporarily elevated."
        )
        raise HTTPException(status_code=400, detail=detail)

    now = utcnow()
    expire_stale_grants(db, tenant_id=tenant_id, user_id=member.id, now=now)
    existing = db.scalar(
        select(TemporaryRoleGrant).where(
            TemporaryRoleGrant.tenant_id == tenant_id,
            TemporaryRoleGrant.user_id == member.id,
            TemporaryRoleGrant.status == "active",
        )
    )
    if existing is not None:
        raise HTTPException(status_code=409, detail="This member already has active temporary access.")

    for pending in db.scalars(
        select(TemporaryRoleGrant).where(
            TemporaryRoleGrant.tenant_id == tenant_id,
            TemporaryRoleGrant.user_id == member.id,
            TemporaryRoleGrant.status == "pending",
        )
    ).all():
        pending.status = "revoked"
        pending.revoked_by_user_id = actor.id
        pending.revoked_at = now
        pending.decision_note = "Superseded by direct temporary grant."

    grant = TemporaryRoleGrant(
        tenant_id=tenant_id,
        user_id=member.id,
        base_role=member_base,
        requested_role=requested_role,
        status="active",
        duration_minutes=duration_minutes,
        reason=reason,
        requested_at=now,
        decided_by_user_id=actor.id,
        decided_at=now,
        expires_at=now + timedelta(minutes=duration_minutes),
    )
    db.add(grant)
    db.flush()
    record_temporary_role_audit(
        db,
        grant,
        "approved",
        actor_user_id=actor.id,
        note=reason,
        created_at=now,
    )
    create_notification(
        db,
        user_id=member.id,
        kind="temporary_access_approved",
        title=f"Temporary {requested_role} access granted",
        body=f"{actor.full_name} granted you temporary {requested_role} access for {_format_duration(duration_minutes)}.",
        resource_id=grant.id,
    )
    db.commit()
    db.refresh(grant)
    return grant
