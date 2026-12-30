"""Add per-organization encryption keys, encrypted workspace credentials, and blob encryption version."""

from alembic import op
import sqlalchemy as sa

revision = "20261230_0021"
down_revision = "20261225_0020"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "tenant_encryption_keys" not in tables:
        op.create_table(
            "tenant_encryption_keys",
            sa.Column(
                "tenant_id",
                sa.String(36),
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
            sa.Column("key_provider", sa.String(40), nullable=False, server_default="env"),
            sa.Column("key_id", sa.String(120), nullable=False, server_default="env:default"),
            sa.Column("key_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        )

    if "workspace_credentials" not in tables:
        op.create_table(
            "workspace_credentials",
            sa.Column(
                "workspace_id",
                sa.String(100),
                sa.ForeignKey("workspace_records.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "tenant_id",
                sa.String(36),
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("encrypted_payload", sa.LargeBinary(), nullable=False),
            sa.Column("encryption_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_workspace_credentials_tenant_id", "workspace_credentials", ["tenant_id"])

    if "workspace_source_blobs" in tables:
        blob_cols = {col["name"] for col in inspector.get_columns("workspace_source_blobs")}
        if "encryption_version" not in blob_cols:
            op.add_column(
                "workspace_source_blobs",
                sa.Column("encryption_version", sa.Integer(), nullable=False, server_default="0"),
            )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "workspace_source_blobs" in tables:
        blob_cols = {col["name"] for col in inspector.get_columns("workspace_source_blobs")}
        if "encryption_version" in blob_cols:
            op.drop_column("workspace_source_blobs", "encryption_version")

    if "workspace_credentials" in tables:
        op.drop_index("ix_workspace_credentials_tenant_id", table_name="workspace_credentials")
        op.drop_table("workspace_credentials")

    if "tenant_encryption_keys" in tables:
        op.drop_table("tenant_encryption_keys")
