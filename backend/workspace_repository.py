"""Tenant-scoped persistence for workspace metadata, controls, and history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import logging

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from apps.core.local_state import load_local_state
from backend.encryption import (
    ENVELOPE_VERSION,
    EncryptionError,
    decrypt_for_tenant,
    encrypt_for_tenant,
    get_key_provider,
)
from backend.source_blobs import restore_source
from backend.models import (
    Tenant,
    TenantMembership,
    User,
    WorkspaceCredential,
    WorkspaceGuardrail,
    WorkspaceHistoryRecord,
    WorkspaceRecord,
)

logger = logging.getLogger(__name__)


SAFE_METADATA_KEYS = {"dialect", "tables", "row_count", "columns", "description", "semantic_config"}


def _local_source_ref(workspace: dict[str, Any]) -> str | None:
    """Return a durable local path without persisting any server credentials."""

    if workspace.get("source_type") == "server":
        return None
    source_ref = workspace.get("source_ref")
    if source_ref:
        return str(Path(str(source_ref)).expanduser().resolve())
    database_uri = str(workspace.get("database_uri") or "")
    if database_uri.startswith("sqlite:///"):
        return str(Path(database_uri.removeprefix("sqlite:///")).expanduser().resolve())
    return None


def _source_is_on_disk(source_ref: str | None) -> bool:
    if not source_ref:
        return False
    try:
        return Path(source_ref).expanduser().resolve().is_file()
    except (OSError, RuntimeError):
        return False


def _history_entry_id(payload: dict[str, Any], seen: set[str]) -> str:
    """Stable per-workspace id for a history payload (its own id when present)."""

    base = str(payload.get("id") or "")[:80]
    if not base:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        base = f"h-{digest[:32]}"
    entry_id, suffix = base, 1
    while entry_id in seen:
        suffix += 1
        entry_id = f"{base}~{suffix}"
    return entry_id


@dataclass(frozen=True)
class LegacyImportResult:
    tenants_created: int = 0
    memberships_created: int = 0
    workspaces_imported: int = 0


class WorkspaceRepository:
    def __init__(self, db: Session):
        self.db = db

    def ensure_tenant(self, tenant_id: str, owner_user_id: str, *, name: str, workspace_type: str) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            tenant = Tenant(id=tenant_id, owner_user_id=owner_user_id, name=name, workspace_type=workspace_type)
            self.db.add(tenant)
            self.db.flush()
        return tenant

    def list_for_tenant(self, tenant_id: str) -> list[dict[str, Any]]:
        records = self.db.scalars(
            select(WorkspaceRecord).where(WorkspaceRecord.tenant_id == tenant_id).order_by(WorkspaceRecord.created_at)
        ).all()
        return [self.resolve(record) for record in records]

    def get_for_tenant(self, workspace_id: str, tenant_id: str) -> dict[str, Any] | None:
        record = self.db.scalar(
            select(WorkspaceRecord).where(
                WorkspaceRecord.id == workspace_id,
                WorkspaceRecord.tenant_id == tenant_id,
            )
        )
        return self.resolve(record) if record else None

    def resolve(self, record: WorkspaceRecord) -> dict[str, Any]:
        """Like _as_dict, but first restores a wiped upload or encrypted server credentials.

        The caller commits if it wants a moved source_ref or lazily encrypted
        payload saved.
        """

        if record.source_type != "server" and not _source_is_on_disk(record.source_ref):
            restore_source(self.db, record)
        workspace = self._as_dict(record)
        if record.source_type == "server":
            self._attach_saved_credentials(record, workspace)
        return workspace

    def _attach_saved_credentials(self, record: WorkspaceRecord, workspace: dict[str, Any]) -> None:
        cred = self.db.scalar(
            select(WorkspaceCredential).where(
                WorkspaceCredential.workspace_id == record.id,
                WorkspaceCredential.tenant_id == record.tenant_id,
            )
        )
        if cred is None:
            return
        try:
            plaintext, was_encrypted = decrypt_for_tenant(
                self.db,
                cred.encrypted_payload,
                tenant_id=record.tenant_id,
                workspace_id=record.id,
                purpose="db_credentials",
            )
            parsed = json.loads(plaintext.decode("utf-8"))
        except (EncryptionError, UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("workspace_credentials_decrypt_failed workspace=%s", record.id)
            return
        database_uri = parsed.get("database_uri")
        if not isinstance(database_uri, str) or not database_uri:
            return
        workspace["database_uri"] = database_uri
        if isinstance(parsed.get("connect_args"), dict):
            workspace["connect_args"] = parsed["connect_args"]
        workspace["availability"] = "available"
        # Lazy migration: encrypt legacy plaintext credentials on read once a master key is set.
        if not was_encrypted:
            provider = get_key_provider()
            if provider is not None:
                cred.encrypted_payload, _ = encrypt_for_tenant(
                    self.db,
                    plaintext,
                    tenant_id=record.tenant_id,
                    workspace_id=record.id,
                    purpose="db_credentials",
                    provider=provider,
                )
                cred.encryption_version = ENVELOPE_VERSION
                self.db.flush()

    def save_credentials(
        self,
        workspace_id: str,
        tenant_id: str,
        *,
        database_uri: str,
        connect_args: dict[str, Any] | None = None,
    ) -> bool:
        """Encrypt and save external DB credentials when a master key is configured."""

        provider = get_key_provider()
        if provider is None:
            return False
        payload = json.dumps(
            {"database_uri": database_uri, "connect_args": connect_args},
            sort_keys=True,
        ).encode("utf-8")
        ciphertext, _ = encrypt_for_tenant(
            self.db,
            payload,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            purpose="db_credentials",
            provider=provider,
        )
        cred = self.db.get(WorkspaceCredential, workspace_id)
        if cred is not None and cred.tenant_id != tenant_id:
            raise ValueError("Workspace credentials belong to another tenant")
        if cred is None:
            cred = WorkspaceCredential(workspace_id=workspace_id, tenant_id=tenant_id)
            self.db.add(cred)
        cred.encrypted_payload = ciphertext
        cred.encryption_version = ENVELOPE_VERSION
        self.db.flush()
        return True

    def delete_credentials(self, workspace_id: str) -> None:
        self.db.execute(delete(WorkspaceCredential).where(WorkspaceCredential.workspace_id == workspace_id))

    def save_workspace(
        self,
        workspace: dict[str, Any],
        tenant_id: str,
        *,
        persist_credentials: bool = True,
    ) -> dict[str, Any]:
        record = self.db.get(WorkspaceRecord, str(workspace["id"]))
        if record is not None and record.tenant_id != tenant_id:
            raise ValueError("Workspace ID already belongs to another tenant")
        source_type = str(workspace.get("source_type", "file"))
        source_ref = _local_source_ref(workspace)
        availability = str(workspace.get("availability", "available"))
        if source_type == "server":
            source_ref = None
            availability = "unavailable"
        metadata = {key: workspace[key] for key in SAFE_METADATA_KEYS if key in workspace}
        if record is None:
            record = WorkspaceRecord(
                id=str(workspace["id"]), tenant_id=tenant_id, name=str(workspace.get("name") or "Workspace")
            )
            self.db.add(record)
        record.name = str(workspace.get("name") or record.name)
        record.source_type = source_type
        record.source_ref = str(source_ref) if source_ref is not None else None
        record.availability = availability
        record.metadata_json = json.dumps(metadata, default=str)
        self.db.flush()
        if source_type == "server" and persist_credentials and workspace.get("database_uri"):
            self.save_credentials(
                record.id,
                tenant_id,
                database_uri=str(workspace["database_uri"]),
                connect_args=workspace.get("connect_args") if isinstance(workspace.get("connect_args"), dict) else None,
            )
        return self._as_dict(record)

    def save_guardrails(self, workspace_id: str, settings: dict[str, Any]) -> None:
        record = self.db.get(WorkspaceGuardrail, workspace_id)
        if record is None:
            record = WorkspaceGuardrail(workspace_id=workspace_id)
            self.db.add(record)
        record.settings_json = json.dumps(settings)
        self.db.flush()

    def get_guardrails(self, workspace_id: str) -> dict[str, Any]:
        record = self.db.get(WorkspaceGuardrail, workspace_id)
        return json.loads(record.settings_json) if record else {}

    def save_history(self, workspace_id: str, records: list[dict[str, Any]]) -> None:
        """Sync history incrementally: insert new entries, drop removed ones.

        The common case (one new approved query) is a single INSERT plus
        position updates, instead of deleting and re-inserting every row.
        """

        existing = {
            record.entry_id: record
            for record in self.db.scalars(
                select(WorkspaceHistoryRecord).where(WorkspaceHistoryRecord.workspace_id == workspace_id)
            ).all()
        }
        seen: set[str] = set()
        for position, payload in enumerate(records):
            entry_id = _history_entry_id(payload, seen)
            seen.add(entry_id)
            record = existing.get(entry_id)
            if record is None:
                self.db.add(WorkspaceHistoryRecord(
                    workspace_id=workspace_id,
                    entry_id=entry_id,
                    position=position,
                    payload_json=json.dumps(payload, default=str),
                ))
            else:
                if record.position != position:
                    record.position = position
                encoded = json.dumps(payload, default=str)
                if record.payload_json != encoded:
                    record.payload_json = encoded
        for entry_id, record in existing.items():
            if entry_id not in seen:
                self.db.delete(record)
        self.db.flush()

    def get_history(self, workspace_id: str) -> list[dict[str, Any]]:
        records = self.db.scalars(
            select(WorkspaceHistoryRecord)
            .where(WorkspaceHistoryRecord.workspace_id == workspace_id)
            .order_by(WorkspaceHistoryRecord.position)
        ).all()
        return [json.loads(record.payload_json) for record in records]

    @staticmethod
    def _as_dict(record: WorkspaceRecord) -> dict[str, Any]:
        workspace = {
            "id": record.id,
            "name": record.name,
            "owner_user_id": record.tenant_id,
            "tenant_id": record.tenant_id,
            "source_type": record.source_type,
            "source_ref": record.source_ref,
            "availability": record.availability,
            **json.loads(record.metadata_json or "{}"),
        }
        if record.source_type != "server" and record.source_ref:
            source_path = Path(record.source_ref).expanduser().resolve()
            if source_path.is_file():
                workspace["source_ref"] = str(source_path)
                workspace["database_uri"] = f"sqlite:///{source_path}"
                workspace["availability"] = "available"
            else:
                workspace["availability"] = "unavailable"
        return workspace


def import_legacy_local_state(db: Session, state: dict[str, Any] | None = None) -> LegacyImportResult:
    state = state or load_local_state()
    tenants_created = memberships_created = workspaces_imported = 0
    repository = WorkspaceRepository(db)
    users = db.scalars(select(User)).all()
    for user in users:
        tenant_id = user.workspace_owner_id or user.institute_owner_id or user.id
        owner = db.get(User, tenant_id) or user
        if db.get(Tenant, tenant_id) is None:
            repository.ensure_tenant(
                tenant_id,
                owner.id,
                name=owner.workspace_name or owner.institute_name or "Workspace",
                workspace_type=owner.workspace_type,
            )
            tenants_created += 1
        membership = db.scalar(select(TenantMembership).where(TenantMembership.user_id == user.id))
        if membership is None:
            role = "owner" if user.id == tenant_id else (user.workspace_role or "viewer")
            db.add(TenantMembership(tenant_id=tenant_id, user_id=user.id, role=role))
            memberships_created += 1
    db.flush()
    for workspace in state.get("workspaces", {}).values():
        workspace_id = str(workspace.get("id") or "")
        tenant_id = str(workspace.get("owner_user_id") or "")
        if not workspace_id or not tenant_id or db.get(Tenant, tenant_id) is None:
            continue
        if db.get(WorkspaceRecord, workspace_id) is None:
            repository.save_workspace(workspace, tenant_id, persist_credentials=False)
            repository.save_guardrails(workspace_id, state.get("workspace_guardrails", {}).get(workspace_id, {}))
            repository.save_history(workspace_id, state.get("query_history", {}).get(workspace_id, []))
            workspaces_imported += 1
    return LegacyImportResult(tenants_created, memberships_created, workspaces_imported)
