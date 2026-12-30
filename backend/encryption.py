"""Per-organization AES-256-GCM envelope encryption for data at rest.

Each organization (tenant) gets its own random 256-bit data encryption key
(DEK). Workspace file blobs and saved external database credentials are
encrypted with that DEK using AES-256-GCM and Associated Authenticated Data
(AAD) bound to the tenant id, workspace id, and payload purpose.

The DEK itself is wrapped by a KeyProvider (master key-encryption key, or KEK)
before being stored in tenant_encryption_keys. This module ships with
EnvKeyProvider reading PUCHOO_MASTER_KEY (32 random bytes, base64 encoded).
A cloud KMS or customer-managed key (BYOK) can implement KeyProvider later
without changing callers.

When PUCHOO_MASTER_KEY is unset, encryption stays off so local development
and existing tests keep working unchanged, and a single warning is logged.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

MASTER_KEY_ENV = "PUCHOO_MASTER_KEY"
ENVELOPE_MAGIC = b"PUCHOO_ENC_V1\x00"
DEK_WRAP_MAGIC = b"PUCHOO_DEK_V1\x00"
ENVELOPE_VERSION = 1
NONCE_BYTES = 12
KEY_BYTES = 32
MIN_CIPHERTEXT_BYTES = len(ENVELOPE_MAGIC) + 1 + NONCE_BYTES + 16
MIN_WRAPPED_KEY_BYTES = len(DEK_WRAP_MAGIC) + NONCE_BYTES + KEY_BYTES + 16

_warned_missing_key = False


class EncryptionError(Exception):
    """Base error for envelope encryption failures."""


class EncryptionConfigError(EncryptionError):
    """Raised when encryption key configuration is invalid or missing for ciphertext."""


class DecryptionError(EncryptionError):
    """Raised when ciphertext fails authentication, is truncated, or uses the wrong key."""


@dataclass(frozen=True)
class RotationResult:
    rotated: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class MigrationResult:
    blobs_encrypted: int = 0
    blobs_skipped: int = 0
    credentials_encrypted: int = 0
    credentials_skipped: int = 0


def generate_master_key() -> str:
    """Return a fresh 256-bit master key encoded as standard base64."""

    return base64.b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def decode_master_key(raw: str) -> bytes:
    """Decode a base64-encoded 32-byte master key without ever logging its value."""

    cleaned = raw.strip()
    if not cleaned:
        raise EncryptionConfigError(f"{MASTER_KEY_ENV} is empty")
    try:
        # Support both standard (+/) and URL-safe (-_) base64 alphabets.
        padded = cleaned + ("=" * (-len(cleaned) % 4))
        if "-" in padded or "_" in padded:
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        else:
            decoded = base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise EncryptionConfigError(
            f"{MASTER_KEY_ENV} must be valid base64 encoding of 32 random bytes"
        ) from exc
    if len(decoded) != KEY_BYTES:
        raise EncryptionConfigError(
            f"{MASTER_KEY_ENV} must decode to {KEY_BYTES} bytes (got {len(decoded)})"
        )
    return decoded


def _dek_aad(tenant_id: str, key_version: int) -> bytes:
    return f"puchoo:dek:v1:{tenant_id}:{key_version}".encode("utf-8")


def _payload_aad(tenant_id: str, workspace_id: str, purpose: str) -> bytes:
    return f"puchoo:v1:{tenant_id}:{workspace_id}:{purpose}".encode("utf-8")


class KeyProvider(ABC):
    """Interface for wrapping and unwrapping per-organization data keys (DEKs).

    Implement this interface to plug in a cloud KMS (AWS KMS, GCP KMS, Azure
    Key Vault) or a customer-supplied BYOK key service.
    """

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Short stable identifier for the provider (for example env or aws-kms)."""

    @property
    @abstractmethod
    def key_id(self) -> str:
        """Identifier of the master key / KEK used for wrapping."""

    @abstractmethod
    def wrap_key(self, data_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
        """Encrypt a 32-byte organization data key for storage."""

    @abstractmethod
    def unwrap_key(self, wrapped_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
        """Decrypt a stored organization data key back to 32 raw bytes."""


class EnvKeyProvider(KeyProvider):
    """Wraps per-organization DEKs with a 256-bit AES-GCM key from an env var."""

    def __init__(self, master_key: bytes, *, key_id: str = "env:default") -> None:
        if not isinstance(master_key, (bytes, bytearray)) or len(master_key) != KEY_BYTES:
            raise EncryptionConfigError(f"Master key must be exactly {KEY_BYTES} bytes")
        self._aesgcm = AESGCM(bytes(master_key))
        self._key_id = key_id

    @property
    def provider_name(self) -> str:
        return "env"

    @property
    def key_id(self) -> str:
        return self._key_id

    @classmethod
    def from_base64(cls, encoded: str, *, key_id: str = "env:default") -> "EnvKeyProvider":
        return cls(decode_master_key(encoded), key_id=key_id)

    @classmethod
    def from_env(cls, env_var: str = MASTER_KEY_ENV) -> "EnvKeyProvider | None":
        global _warned_missing_key
        raw = os.getenv(env_var, "").strip()
        if not raw:
            if not _warned_missing_key:
                logger.warning(
                    "encryption_disabled_missing_master_key env=%s "
                    "Set %s to a base64-encoded 32-byte key to enable AES-256-GCM "
                    "envelope encryption for workspace blobs and saved DB credentials.",
                    env_var,
                    env_var,
                )
                _warned_missing_key = True
            return None
        return cls(decode_master_key(raw))

    def wrap_key(self, data_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
        if len(data_key) != KEY_BYTES:
            raise EncryptionError(f"Data key must be {KEY_BYTES} bytes")
        nonce = os.urandom(NONCE_BYTES)
        wrapped = self._aesgcm.encrypt(nonce, data_key, _dek_aad(tenant_id, key_version))
        return DEK_WRAP_MAGIC + nonce + wrapped

    def unwrap_key(self, wrapped_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
        if not isinstance(wrapped_key, (bytes, bytearray)) or len(wrapped_key) < MIN_WRAPPED_KEY_BYTES:
            raise DecryptionError("Wrapped data key is truncated or malformed")
        raw = bytes(wrapped_key)
        if not raw.startswith(DEK_WRAP_MAGIC):
            raise DecryptionError("Wrapped data key has unknown format")
        nonce_start = len(DEK_WRAP_MAGIC)
        nonce = raw[nonce_start : nonce_start + NONCE_BYTES]
        ciphertext = raw[nonce_start + NONCE_BYTES :]
        try:
            dek = self._aesgcm.decrypt(nonce, ciphertext, _dek_aad(tenant_id, key_version))
        except InvalidTag as exc:
            raise DecryptionError("Failed to unwrap organization data key") from exc
        if len(dek) != KEY_BYTES:
            raise DecryptionError("Unwrapped data key has invalid length")
        return dek


def reset_missing_key_warning() -> None:
    """Reset the one-time missing-key warning flag (useful in tests)."""

    global _warned_missing_key
    _warned_missing_key = False


def get_key_provider() -> KeyProvider | None:
    """Return the active KeyProvider from environment, or None if unconfigured."""

    return EnvKeyProvider.from_env()


def is_encrypted(data: bytes | bytearray | None) -> bool:
    """Return True if data carries the Puchoo envelope encryption header."""

    if not data:
        return False
    return bytes(data).startswith(ENVELOPE_MAGIC)


def encrypt_bytes(
    plaintext: bytes,
    *,
    dek: bytes,
    tenant_id: str,
    workspace_id: str,
    purpose: str,
) -> bytes:
    """Encrypt bytes with AES-256-GCM bound to tenant, workspace, and purpose."""

    if len(dek) != KEY_BYTES:
        raise EncryptionError(f"Data key must be {KEY_BYTES} bytes")
    nonce = os.urandom(NONCE_BYTES)
    aad = _payload_aad(tenant_id, workspace_id, purpose)
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
    return ENVELOPE_MAGIC + bytes([ENVELOPE_VERSION]) + nonce + ciphertext


def decrypt_bytes(
    payload: bytes,
    *,
    dek: bytes,
    tenant_id: str,
    workspace_id: str,
    purpose: str,
) -> bytes:
    """Decrypt and authenticate an envelope-encrypted payload."""

    if len(dek) != KEY_BYTES:
        raise DecryptionError(f"Data key must be {KEY_BYTES} bytes")
    raw = bytes(payload)
    if len(raw) < MIN_CIPHERTEXT_BYTES or not raw.startswith(ENVELOPE_MAGIC):
        raise DecryptionError("Encrypted payload is malformed or truncated")
    version_offset = len(ENVELOPE_MAGIC)
    version = raw[version_offset]
    if version != ENVELOPE_VERSION:
        raise DecryptionError(f"Unsupported encryption version: {version}")
    nonce_start = version_offset + 1
    nonce = raw[nonce_start : nonce_start + NONCE_BYTES]
    ciphertext = raw[nonce_start + NONCE_BYTES :]
    aad = _payload_aad(tenant_id, workspace_id, purpose)
    try:
        return AESGCM(dek).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise DecryptionError("Ciphertext authentication failed") from exc


def get_or_create_tenant_dek(db: Session, tenant_id: str, provider: KeyProvider) -> bytes:
    """Return the 32-byte DEK for tenant_id, creating and wrapping one if absent."""

    from backend.models import TenantEncryptionKey

    record = db.get(TenantEncryptionKey, tenant_id)
    if record is not None:
        return provider.unwrap_key(record.wrapped_key, tenant_id=tenant_id, key_version=record.key_version)
    dek = os.urandom(KEY_BYTES)
    wrapped = provider.wrap_key(dek, tenant_id=tenant_id, key_version=1)
    db.add(
        TenantEncryptionKey(
            tenant_id=tenant_id,
            wrapped_key=wrapped,
            key_provider=provider.provider_name,
            key_id=provider.key_id,
            key_version=1,
        )
    )
    db.flush()
    return dek


def get_tenant_dek(db: Session, tenant_id: str, provider: KeyProvider) -> bytes:
    """Return the 32-byte DEK for tenant_id; raise DecryptionError if absent."""

    from backend.models import TenantEncryptionKey

    record = db.get(TenantEncryptionKey, tenant_id)
    if record is None:
        raise DecryptionError("No encryption key found for organization")
    return provider.unwrap_key(record.wrapped_key, tenant_id=tenant_id, key_version=record.key_version)


def delete_tenant_key(db: Session, tenant_id: str) -> None:
    """Remove an organization wrapped DEK."""

    from backend.models import TenantEncryptionKey

    db.execute(delete(TenantEncryptionKey).where(TenantEncryptionKey.tenant_id == tenant_id))


def encrypt_for_tenant(
    db: Session,
    plaintext: bytes,
    *,
    tenant_id: str,
    workspace_id: str,
    purpose: str,
    provider: KeyProvider | None = None,
) -> tuple[bytes, bool]:
    """Encrypt plaintext for tenant_id when a key provider is configured.

    Returns (output_bytes, encrypted). When no provider is configured,
    returns (plaintext, False) unchanged.
    """

    active = provider if provider is not None else get_key_provider()
    if active is None:
        return plaintext, False
    dek = get_or_create_tenant_dek(db, tenant_id, active)
    return (
        encrypt_bytes(
            plaintext,
            dek=dek,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            purpose=purpose,
        ),
        True,
    )


def decrypt_for_tenant(
    db: Session,
    payload: bytes,
    *,
    tenant_id: str,
    workspace_id: str,
    purpose: str,
    provider: KeyProvider | None = None,
) -> tuple[bytes, bool]:
    """Decrypt payload if encrypted, or pass through legacy plaintext bytes.

    Returns (plaintext_bytes, was_encrypted).
    """

    if not is_encrypted(payload):
        return bytes(payload), False
    active = provider if provider is not None else get_key_provider()
    if active is None:
        raise EncryptionConfigError(
            f"Encrypted data cannot be decrypted because {MASTER_KEY_ENV} is not set"
        )
    dek = get_tenant_dek(db, tenant_id, active)
    return (
        decrypt_bytes(
            payload,
            dek=dek,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            purpose=purpose,
        ),
        True,
    )


def rotate_master_key(
    db: Session,
    *,
    old_provider: KeyProvider,
    new_provider: KeyProvider,
    tenant_id: str | None = None,
) -> RotationResult:
    """Re-wrap stored organization DEKs from old_provider to new_provider.

    Because payload blobs are encrypted with the per-organization DEK, rotating
    the master key only re-wraps the DEK rows and does not rewrite blob data.
    Caller commits.
    """

    from backend.models import TenantEncryptionKey

    query = select(TenantEncryptionKey)
    if tenant_id is not None:
        query = query.where(TenantEncryptionKey.tenant_id == tenant_id)
    records = db.scalars(query).all()
    rotated = 0
    now = datetime.now(timezone.utc)
    for record in records:
        dek = old_provider.unwrap_key(
            record.wrapped_key,
            tenant_id=record.tenant_id,
            key_version=record.key_version,
        )
        next_version = record.key_version + 1
        record.wrapped_key = new_provider.wrap_key(
            dek,
            tenant_id=record.tenant_id,
            key_version=next_version,
        )
        record.key_provider = new_provider.provider_name
        record.key_id = new_provider.key_id
        record.key_version = next_version
        record.rotated_at = now
        rotated += 1
    db.flush()
    return RotationResult(rotated=rotated, skipped=0)


def encrypt_existing_records(
    db: Session,
    *,
    provider: KeyProvider | None = None,
    tenant_id: str | None = None,
) -> MigrationResult:
    """Encrypt any legacy plaintext workspace blobs and saved DB credentials.

    Safe to run multiple times: already-encrypted rows are skipped. Caller commits.
    """

    from backend.models import WorkspaceCredential, WorkspaceSourceBlob

    active = provider if provider is not None else get_key_provider()
    if active is None:
        raise EncryptionConfigError(
            f"Cannot encrypt existing records without {MASTER_KEY_ENV} configured"
        )

    blobs_encrypted = blobs_skipped = 0
    blob_query = select(WorkspaceSourceBlob)
    if tenant_id is not None:
        blob_query = blob_query.where(WorkspaceSourceBlob.tenant_id == tenant_id)
    for blob in db.scalars(blob_query).all():
        changed = False
        if not is_encrypted(blob.content):
            blob.content, _ = encrypt_for_tenant(
                db,
                bytes(blob.content),
                tenant_id=blob.tenant_id,
                workspace_id=blob.workspace_id,
                purpose="source_blob",
                provider=active,
            )
            changed = True
        if blob.report_metadata is not None and not is_encrypted(blob.report_metadata):
            blob.report_metadata, _ = encrypt_for_tenant(
                db,
                bytes(blob.report_metadata),
                tenant_id=blob.tenant_id,
                workspace_id=blob.workspace_id,
                purpose="report_metadata",
                provider=active,
            )
            changed = True
        if changed:
            blob.encryption_version = ENVELOPE_VERSION
            blobs_encrypted += 1
        else:
            blobs_skipped += 1

    creds_encrypted = creds_skipped = 0
    cred_query = select(WorkspaceCredential)
    if tenant_id is not None:
        cred_query = cred_query.where(WorkspaceCredential.tenant_id == tenant_id)
    for cred in db.scalars(cred_query).all():
        if not is_encrypted(cred.encrypted_payload):
            cred.encrypted_payload, _ = encrypt_for_tenant(
                db,
                bytes(cred.encrypted_payload),
                tenant_id=cred.tenant_id,
                workspace_id=cred.workspace_id,
                purpose="db_credentials",
                provider=active,
            )
            cred.encryption_version = ENVELOPE_VERSION
            creds_encrypted += 1
        else:
            creds_skipped += 1

    db.flush()
    return MigrationResult(
        blobs_encrypted=blobs_encrypted,
        blobs_skipped=blobs_skipped,
        credentials_encrypted=creds_encrypted,
        credentials_skipped=creds_skipped,
    )
