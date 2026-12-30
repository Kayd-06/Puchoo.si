"""Tests for per-organization AES-256-GCM envelope encryption."""

from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker

from apps.core import workspaces as workspace_store
from apps.core.data_privacy import report_metadata_path
from backend import database
from backend.encryption import (
    ENVELOPE_MAGIC,
    MASTER_KEY_ENV,
    DecryptionError,
    EncryptionConfigError,
    EnvKeyProvider,
    KeyProvider,
    decrypt_bytes,
    decrypt_for_tenant,
    encrypt_bytes,
    encrypt_existing_records,
    encrypt_for_tenant,
    generate_master_key,
    get_or_create_tenant_dek,
    is_encrypted,
    reset_missing_key_warning,
    rotate_master_key,
)
from backend.models import Tenant, TenantEncryptionKey, User, WorkspaceCredential, WorkspaceRecord, WorkspaceSourceBlob
from backend.source_blobs import restore_source, store_source
from backend.workspace_repository import WorkspaceRepository


@pytest.fixture(autouse=True)
def isolate_db_and_env(tmp_path, monkeypatch):
    original_url = database.engine.url.render_as_string(hide_password=False)
    monkeypatch.delenv(MASTER_KEY_ENV, raising=False)
    monkeypatch.setattr(workspace_store, "LOCAL_WORKSPACE_DIRECTORY", str(tmp_path / "uploads"))
    reset_missing_key_warning()
    database.configure_database("sqlite:///" + (tmp_path / "enc_test.db").as_posix())
    database.init_db()
    try:
        yield tmp_path
    finally:
        database.configure_database(original_url)
        reset_missing_key_warning()


def _make_user_and_tenant(db, tenant_id: str, name: str = "Acme") -> Tenant:
    user = User(
        id=tenant_id,
        email=f"{tenant_id}@example.test",
        password_hash="not-a-real-hash",
        full_name=name,
        workspace_name=name,
        workspace_type="business",
        workspace_role="owner",
        workspace_owner_id=tenant_id,
    )
    db.add(user)
    db.flush()
    tenant = Tenant(id=tenant_id, owner_user_id=tenant_id, name=name, workspace_type="business")
    db.add(tenant)
    db.flush()
    return tenant


def _make_sqlite_source(path: Path, label: str = "sales") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, amount INTEGER)")
        conn.execute("INSERT INTO items (name, amount) VALUES (?, ?)", (label, 4200))
        conn.commit()
    return path


def test_low_level_roundtrip_and_tamper_detection():
    dek = os.urandom(32)
    plaintext = b"synthetic-ledger-payload-12345"
    ciphertext = encrypt_bytes(
        plaintext, dek=dek, tenant_id="org-a", workspace_id="ws-1", purpose="source_blob"
    )
    assert is_encrypted(ciphertext)
    assert plaintext not in ciphertext
    assert decrypt_bytes(
        ciphertext, dek=dek, tenant_id="org-a", workspace_id="ws-1", purpose="source_blob"
    ) == plaintext

    # Flip a bit in the ciphertext body / GCM tag -> authentication must fail.
    tampered = bytearray(ciphertext)
    tampered[-1] ^= 0x01
    with pytest.raises(DecryptionError):
        decrypt_bytes(
            bytes(tampered), dek=dek, tenant_id="org-a", workspace_id="ws-1", purpose="source_blob"
        )

    # Flip a bit in the nonce -> authentication must fail.
    tampered_nonce = bytearray(ciphertext)
    tampered_nonce[len(ENVELOPE_MAGIC) + 1] ^= 0x80
    with pytest.raises(DecryptionError):
        decrypt_bytes(
            bytes(tampered_nonce), dek=dek, tenant_id="org-a", workspace_id="ws-1", purpose="source_blob"
        )

    # Wrong AAD (tenant, workspace, or purpose) -> authentication must fail.
    with pytest.raises(DecryptionError):
        decrypt_bytes(ciphertext, dek=dek, tenant_id="org-b", workspace_id="ws-1", purpose="source_blob")
    with pytest.raises(DecryptionError):
        decrypt_bytes(ciphertext, dek=dek, tenant_id="org-a", workspace_id="ws-2", purpose="source_blob")
    with pytest.raises(DecryptionError):
        decrypt_bytes(ciphertext, dek=dek, tenant_id="org-a", workspace_id="ws-1", purpose="db_credentials")

    # Wrong DEK -> authentication must fail.
    with pytest.raises(DecryptionError):
        decrypt_bytes(ciphertext, dek=os.urandom(32), tenant_id="org-a", workspace_id="ws-1", purpose="source_blob")


def test_invalid_master_key_config_raises(monkeypatch):
    monkeypatch.setenv(MASTER_KEY_ENV, "not-valid-base64!!!")
    with pytest.raises(EncryptionConfigError):
        EnvKeyProvider.from_env()

    # Valid base64 but wrong length (16 bytes instead of 32).
    monkeypatch.setenv(MASTER_KEY_ENV, base64.b64encode(os.urandom(16)).decode("ascii"))
    with pytest.raises(EncryptionConfigError):
        EnvKeyProvider.from_env()


def test_unset_master_key_warns_and_keeps_plaintext_behavior(tmp_path, caplog):
    source = _make_sqlite_source(tmp_path / "uploads" / "plain.db", "unencrypted_item")
    with caplog.at_level(logging.WARNING, logger="backend.encryption"):
        with database.SessionLocal() as db:
            _make_user_and_tenant(db, "org-plain")
            repo = WorkspaceRepository(db)
            repo.save_workspace({"id": "ws-plain", "name": "Plain", "source_type": "file", "source_ref": str(source)}, "org-plain")
            result = store_source(db, workspace_id="ws-plain", tenant_id="org-plain", database_file=source)
            db.commit()
            assert result.stored is True
            blob = db.get(WorkspaceSourceBlob, "ws-plain")
            assert blob.encryption_version == 0
            assert not is_encrypted(blob.content)
            assert db.get(TenantEncryptionKey, "org-plain") is None
    assert any("encryption_disabled_missing_master_key" in rec.message for rec in caplog.records)


def test_workspace_blob_and_metadata_encrypt_and_restore(tmp_path, monkeypatch):
    monkeypatch.setenv(MASTER_KEY_ENV, generate_master_key())
    source = _make_sqlite_source(tmp_path / "uploads" / "company.db", "secret_party_alpha")
    meta_file = report_metadata_path(source)
    meta_payload = json.dumps({"company": "Northstar Synthetic Co", "files": ["sales.xml"]}).encode("utf-8")
    meta_file.write_bytes(meta_payload)

    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-a")
        repo = WorkspaceRepository(db)
        repo.save_workspace({"id": "ws-a", "name": "Northstar", "source_type": "file", "source_ref": str(source)}, "org-a")
        res = store_source(db, workspace_id="ws-a", tenant_id="org-a", database_file=source)
        db.commit()
        assert res.stored is True
        blob = db.get(WorkspaceSourceBlob, "ws-a")
        assert blob.encryption_version == 1
        assert is_encrypted(blob.content)
        assert is_encrypted(blob.report_metadata)
        assert b"secret_party_alpha" not in blob.content
        assert b"Northstar" not in blob.report_metadata

    # Wipe disk and restore from encrypted copy.
    source.unlink()
    meta_file.unlink()
    with database.SessionLocal() as db:
        record = db.get(WorkspaceRecord, "ws-a")
        restored_path = restore_source(db, record)
        assert restored_path == source
        assert restored_path.is_file()
        assert meta_file.read_bytes() == meta_payload
        with sqlite3.connect(restored_path) as conn:
            row = conn.execute("SELECT name, amount FROM items").fetchone()
        assert row == ("secret_party_alpha", 4200)


def test_tampered_blob_and_wrong_master_key_fail_restore(tmp_path, monkeypatch):
    key1 = generate_master_key()
    key2 = generate_master_key()
    monkeypatch.setenv(MASTER_KEY_ENV, key1)
    source = _make_sqlite_source(tmp_path / "uploads" / "tamper.db", "integrity_check")

    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-t")
        WorkspaceRepository(db).save_workspace(
            {"id": "ws-t", "name": "Tamper", "source_type": "file", "source_ref": str(source)}, "org-t"
        )
        store_source(db, workspace_id="ws-t", tenant_id="org-t", database_file=source)
        db.commit()

    source.unlink()
    # Wrong master key cannot restore.
    monkeypatch.setenv(MASTER_KEY_ENV, key2)
    with database.SessionLocal() as db:
        assert restore_source(db, db.get(WorkspaceRecord, "ws-t")) is None
        assert not source.exists()

    # Missing master key cannot restore encrypted blob.
    monkeypatch.delenv(MASTER_KEY_ENV)
    with database.SessionLocal() as db:
        assert restore_source(db, db.get(WorkspaceRecord, "ws-t")) is None
        assert not source.exists()

    # Right master key, but tampered ciphertext fails GCM auth.
    monkeypatch.setenv(MASTER_KEY_ENV, key1)
    with database.SessionLocal() as db:
        blob = db.get(WorkspaceSourceBlob, "ws-t")
        corrupted = bytearray(blob.content)
        corrupted[-5] ^= 0xFF
        blob.content = bytes(corrupted)
        db.commit()
        assert restore_source(db, db.get(WorkspaceRecord, "ws-t")) is None
        assert not source.exists()


def test_tenant_isolation_between_organizations(monkeypatch):
    monkeypatch.setenv(MASTER_KEY_ENV, generate_master_key())
    provider = EnvKeyProvider.from_env()
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-alpha", "Alpha")
        _make_user_and_tenant(db, "org-beta", "Beta")
        dek_alpha = get_or_create_tenant_dek(db, "org-alpha", provider)
        dek_beta = get_or_create_tenant_dek(db, "org-beta", provider)
        assert dek_alpha != dek_beta

        ct_beta, enc = encrypt_for_tenant(
            db, b"beta-confidential", tenant_id="org-beta", workspace_id="ws-b", purpose="source_blob"
        )
        assert enc is True

        # Org alpha DEK cannot decrypt Org beta ciphertext (even with beta AAD).
        with pytest.raises(DecryptionError):
            decrypt_bytes(ct_beta, dek=dek_alpha, tenant_id="org-beta", workspace_id="ws-b", purpose="source_blob")

        # Decrypting Org beta ciphertext under Org alpha tenant fails.
        with pytest.raises(DecryptionError):
            decrypt_for_tenant(db, ct_beta, tenant_id="org-alpha", workspace_id="ws-b", purpose="source_blob")

        # Wrapped DEK for Org beta cannot be unwrapped as Org alpha.
        beta_key_row = db.get(TenantEncryptionKey, "org-beta")
        with pytest.raises(DecryptionError):
            provider.unwrap_key(beta_key_row.wrapped_key, tenant_id="org-alpha", key_version=beta_key_row.key_version)


def test_saved_server_credentials_encrypt_and_resolve(monkeypatch):
    monkeypatch.setenv(MASTER_KEY_ENV, generate_master_key())
    uri = "postgresql+psycopg://readonly:synthetic-pass-99@db.example.test:5432/reporting"
    connect_args = {"sslmode": "require"}
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-srv")
        repo = WorkspaceRepository(db)
        repo.save_workspace(
            {
                "id": "ws-srv",
                "name": "Warehouse",
                "source_type": "server",
                "database_uri": uri,
                "connect_args": connect_args,
            },
            "org-srv",
        )
        db.commit()

        record = db.get(WorkspaceRecord, "ws-srv")
        assert record.source_ref is None
        cred = db.get(WorkspaceCredential, "ws-srv")
        assert cred is not None
        assert is_encrypted(cred.encrypted_payload)
        assert b"synthetic-pass-99" not in cred.encrypted_payload

        resolved = repo.get_for_tenant("ws-srv", "org-srv")
        assert resolved["availability"] == "available"
        assert resolved["database_uri"] == uri
        assert resolved["connect_args"] == connect_args

    # Without the master key, server workspace stays unavailable instead of crashing.
    monkeypatch.delenv(MASTER_KEY_ENV)
    with database.SessionLocal() as db:
        resolved = WorkspaceRepository(db).get_for_tenant("ws-srv", "org-srv")
        assert resolved["availability"] == "unavailable"
        assert "database_uri" not in resolved


def test_legacy_plaintext_blob_and_credentials_lazy_migrate_on_read(tmp_path, monkeypatch):
    source = _make_sqlite_source(tmp_path / "uploads" / "legacy.db", "legacy_row")
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-leg")
        repo = WorkspaceRepository(db)
        repo.save_workspace({"id": "ws-leg-file", "name": "LegacyFile", "source_type": "file", "source_ref": str(source)}, "org-leg")
        store_source(db, workspace_id="ws-leg-file", tenant_id="org-leg", database_file=source)
        # Also create a legacy plaintext credential row directly.
        repo.save_workspace({"id": "ws-leg-srv", "name": "LegacySrv", "source_type": "server"}, "org-leg")
        db.add(
            WorkspaceCredential(
                workspace_id="ws-leg-srv",
                tenant_id="org-leg",
                encrypted_payload=json.dumps({"database_uri": "postgresql://u:p@db.test/app"}).encode("utf-8"),
                encryption_version=0,
            )
        )
        db.commit()
        assert not is_encrypted(db.get(WorkspaceSourceBlob, "ws-leg-file").content)
        assert not is_encrypted(db.get(WorkspaceCredential, "ws-leg-srv").encrypted_payload)

    # Enable master key, wipe file, read both -> both work and lazily migrate to encrypted.
    monkeypatch.setenv(MASTER_KEY_ENV, generate_master_key())
    source.unlink()
    with database.SessionLocal() as db:
        repo = WorkspaceRepository(db)
        restored_file = repo.get_for_tenant("ws-leg-file", "org-leg")
        restored_srv = repo.get_for_tenant("ws-leg-srv", "org-leg")
        db.commit()
        assert restored_file["availability"] == "available"
        assert restored_srv["database_uri"] == "postgresql://u:p@db.test/app"
        blob = db.get(WorkspaceSourceBlob, "ws-leg-file")
        cred = db.get(WorkspaceCredential, "ws-leg-srv")
        assert is_encrypted(blob.content) and blob.encryption_version == 1
        assert is_encrypted(cred.encrypted_payload) and cred.encryption_version == 1


def test_one_off_encrypt_existing_records_is_idempotent(tmp_path, monkeypatch):
    source = _make_sqlite_source(tmp_path / "uploads" / "batch.db", "batch_row")
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-mig")
        repo = WorkspaceRepository(db)
        repo.save_workspace({"id": "ws-mig-1", "name": "Mig1", "source_type": "file", "source_ref": str(source)}, "org-mig")
        store_source(db, workspace_id="ws-mig-1", tenant_id="org-mig", database_file=source)
        db.commit()

    monkeypatch.setenv(MASTER_KEY_ENV, generate_master_key())
    with database.SessionLocal() as db:
        first = encrypt_existing_records(db)
        db.commit()
        assert first.blobs_encrypted == 1
        assert first.blobs_skipped == 0
        second = encrypt_existing_records(db)
        assert second.blobs_encrypted == 0
        assert second.blobs_skipped == 1


def test_master_key_rotation_rewraps_deks_without_reencrypting_blobs(tmp_path, monkeypatch):
    old_key = generate_master_key()
    new_key = generate_master_key()
    monkeypatch.setenv(MASTER_KEY_ENV, old_key)
    source = _make_sqlite_source(tmp_path / "uploads" / "rotate.db", "rotated_ok")

    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-rot")
        repo = WorkspaceRepository(db)
        repo.save_workspace({"id": "ws-rot", "name": "Rot", "source_type": "file", "source_ref": str(source)}, "org-rot")
        store_source(db, workspace_id="ws-rot", tenant_id="org-rot", database_file=source)
        repo.save_workspace(
            {"id": "ws-rot-srv", "name": "RotSrv", "source_type": "server", "database_uri": "postgresql://r:pw@db.test/d"},
            "org-rot",
        )
        db.commit()
        original_blob_bytes = db.get(WorkspaceSourceBlob, "ws-rot").content

    old_provider = EnvKeyProvider.from_base64(old_key, key_id="env:v1")
    new_provider = EnvKeyProvider.from_base64(new_key, key_id="env:v2")
    with database.SessionLocal() as db:
        res = rotate_master_key(db, old_provider=old_provider, new_provider=new_provider)
        db.commit()
        assert res.rotated == 1
        key_row = db.get(TenantEncryptionKey, "org-rot")
        assert key_row.key_version == 2
        assert key_row.key_id == "env:v2"
        assert key_row.rotated_at is not None
        # Blob ciphertext itself did not need rewriting.
        assert db.get(WorkspaceSourceBlob, "ws-rot").content == original_blob_bytes

    # Old key no longer works.
    source.unlink()
    monkeypatch.setenv(MASTER_KEY_ENV, old_key)
    with database.SessionLocal() as db:
        assert restore_source(db, db.get(WorkspaceRecord, "ws-rot")) is None

    # New key restores both blob and saved credentials.
    monkeypatch.setenv(MASTER_KEY_ENV, new_key)
    with database.SessionLocal() as db:
        repo = WorkspaceRepository(db)
        restored_file = repo.get_for_tenant("ws-rot", "org-rot")
        restored_srv = repo.get_for_tenant("ws-rot-srv", "org-rot")
        assert restored_file["availability"] == "available"
        assert restored_srv["database_uri"] == "postgresql://r:pw@db.test/d"


def test_custom_key_provider_interface_extensibility():
    """Verify a custom KMS / BYOK KeyProvider can plug in cleanly."""

    class FakeKmsProvider(KeyProvider):
        def __init__(self):
            self._inner = EnvKeyProvider(os.urandom(32), key_id="kms:arn:synthetic")

        @property
        def provider_name(self) -> str:
            return "fake-kms"

        @property
        def key_id(self) -> str:
            return "kms:arn:synthetic"

        def wrap_key(self, data_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
            return self._inner.wrap_key(data_key, tenant_id=tenant_id, key_version=key_version)

        def unwrap_key(self, wrapped_key: bytes, *, tenant_id: str, key_version: int = 1) -> bytes:
            return self._inner.unwrap_key(wrapped_key, tenant_id=tenant_id, key_version=key_version)

    kms = FakeKmsProvider()
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-kms")
        ct, enc = encrypt_for_tenant(
            db, b"kms-protected", tenant_id="org-kms", workspace_id="ws-1", purpose="source_blob", provider=kms
        )
        assert enc is True
        pt, was_enc = decrypt_for_tenant(
            db, ct, tenant_id="org-kms", workspace_id="ws-1", purpose="source_blob", provider=kms
        )
        assert was_enc is True and pt == b"kms-protected"
        row = db.get(TenantEncryptionKey, "org-kms")
        assert row.key_provider == "fake-kms"
        assert row.key_id == "kms:arn:synthetic"


def test_migration_0019_upgrade_and_downgrade_roundtrip():
    from alembic import command

    config = database._alembic_config()
    command.downgrade(config, "20261225_0020")
    tables_down = set(inspect(database.engine).get_table_names())
    assert "tenant_encryption_keys" not in tables_down
    assert "workspace_credentials" not in tables_down
    blob_cols_down = {c["name"] for c in inspect(database.engine).get_columns("workspace_source_blobs")}
    assert "encryption_version" not in blob_cols_down

    command.upgrade(config, "20261230_0021")
    tables_up = set(inspect(database.engine).get_table_names())
    assert {"tenant_encryption_keys", "workspace_credentials"} <= tables_up
    blob_cols_up = {c["name"] for c in inspect(database.engine).get_columns("workspace_source_blobs")}
    assert "encryption_version" in blob_cols_up


def test_cli_script_generate_encrypt_and_rotate(tmp_path, monkeypatch, capsys):
    from scripts.encrypt_existing_data import main as cli_main

    assert cli_main(["--generate-key"]) == 0
    generated = capsys.readouterr().out.strip()
    assert len(base64.b64decode(generated)) == 32

    source = _make_sqlite_source(tmp_path / "uploads" / "cli.db", "cli_item")
    with database.SessionLocal() as db:
        _make_user_and_tenant(db, "org-cli")
        WorkspaceRepository(db).save_workspace(
            {"id": "ws-cli", "name": "Cli", "source_type": "file", "source_ref": str(source)}, "org-cli"
        )
        store_source(db, workspace_id="ws-cli", tenant_id="org-cli", database_file=source)
        db.commit()

    monkeypatch.setenv(MASTER_KEY_ENV, generated)
    assert cli_main([]) == 0
    out = capsys.readouterr().out
    assert "Encrypted 1 blob(s)" in out

    rotated_key = generate_master_key()
    monkeypatch.setenv("PUCHOO_OLD_MASTER_KEY", generated)
    monkeypatch.setenv(MASTER_KEY_ENV, rotated_key)
    assert cli_main(["--rotate"]) == 0
    rot_out = capsys.readouterr().out
    assert "Rotated master key for 1 organization(s)" in rot_out
