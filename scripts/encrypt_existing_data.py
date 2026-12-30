"""One-off CLI to encrypt existing workspace data, rotate master keys, or generate a key.

Usage:
  python scripts/encrypt_existing_data.py --generate-key
  PUCHOO_MASTER_KEY=... python scripts/encrypt_existing_data.py [--tenant TENANT_ID]
  PUCHOO_OLD_MASTER_KEY=... PUCHOO_MASTER_KEY=... python scripts/encrypt_existing_data.py --rotate [--tenant TENANT_ID]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import database  # noqa: E402
from backend.encryption import (  # noqa: E402
    MASTER_KEY_ENV,
    EnvKeyProvider,
    EncryptionError,
    encrypt_existing_records,
    generate_master_key,
    rotate_master_key,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Encrypt legacy plaintext workspace blobs/credentials or rotate PUCHOO_MASTER_KEY."
    )
    parser.add_argument("--generate-key", action="store_true", help="Print a new base64 32-byte master key and exit.")
    parser.add_argument("--rotate", action="store_true", help="Re-wrap organization DEKs from old master key to PUCHOO_MASTER_KEY.")
    parser.add_argument("--old-key-env", default="PUCHOO_OLD_MASTER_KEY", help="Env var holding the previous master key for --rotate.")
    parser.add_argument("--tenant", default=None, help="Limit the operation to a single tenant id.")
    args = parser.parse_args(argv)

    if args.generate_key:
        print(generate_master_key())
        return 0

    try:
        new_provider = EnvKeyProvider.from_env(MASTER_KEY_ENV)
        if new_provider is None:
            print(f"Error: {MASTER_KEY_ENV} must be set.", file=sys.stderr)
            return 1
        database.init_db()
        with database.SessionLocal() as db:
            if args.rotate:
                old_raw = os.getenv(args.old_key_env, "").strip()
                if not old_raw:
                    print(f"Error: {args.old_key_env} must be set when using --rotate.", file=sys.stderr)
                    return 1
                old_provider = EnvKeyProvider.from_base64(old_raw)
                result = rotate_master_key(db, old_provider=old_provider, new_provider=new_provider, tenant_id=args.tenant)
                db.commit()
                print(f"Rotated master key for {result.rotated} organization(s).")
            else:
                result = encrypt_existing_records(db, provider=new_provider, tenant_id=args.tenant)
                db.commit()
                print(
                    f"Encrypted {result.blobs_encrypted} blob(s) (skipped {result.blobs_skipped}), "
                    f"{result.credentials_encrypted} credential record(s) (skipped {result.credentials_skipped})."
                )
    except EncryptionError as exc:
        print(f"Encryption error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
