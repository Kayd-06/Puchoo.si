"""Add temporary JIT role access grants and audit log tables.

Revision ID: 20261225_0019
Revises: 20261121_0018
"""

from alembic import op
import sqlalchemy as sa


revision = "20261225_0019"
down_revision = "20261121_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "temporary_role_grants" not in tables:
        op.create_table(
            "temporary_role_grants",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("tenant_id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("base_role", sa.String(length=20), nullable=False),
            sa.Column("requested_role", sa.String(length=20), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("duration_minutes", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(length=300), nullable=False),
            sa.Column("decision_note", sa.String(length=300), nullable=True),
            sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("decided_by_user_id", sa.String(length=36), nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_by_user_id", sa.String(length=36), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["decided_by_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["revoked_by_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        grant_indexes: set[str] = set()
    else:
        grant_indexes = {idx["name"] for idx in inspector.get_indexes("temporary_role_grants")}

    for name, columns in (
        ("ix_temporary_role_grants_tenant_id", ["tenant_id"]),
        ("ix_temporary_role_grants_user_id", ["user_id"]),
        ("ix_temporary_role_grants_status", ["status"]),
        ("ix_temporary_role_grants_expires_at", ["expires_at"]),
        ("ix_temporary_role_grants_user_status_expires", ["user_id", "status", "expires_at"]),
    ):
        if name not in grant_indexes:
            op.create_index(name, "temporary_role_grants", columns)

    if "temporary_role_audit_logs" not in tables:
        op.create_table(
            "temporary_role_audit_logs",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("grant_id", sa.String(length=36), nullable=False),
            sa.Column("tenant_id", sa.String(length=36), nullable=False),
            sa.Column("target_user_id", sa.String(length=36), nullable=False),
            sa.Column("actor_user_id", sa.String(length=36), nullable=True),
            sa.Column("event", sa.String(length=30), nullable=False),
            sa.Column("from_role", sa.String(length=20), nullable=False),
            sa.Column("to_role", sa.String(length=20), nullable=False),
            sa.Column("duration_minutes", sa.Integer(), nullable=False),
            sa.Column("note", sa.String(length=300), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["grant_id"], ["temporary_role_grants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["target_user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        audit_indexes: set[str] = set()
    else:
        audit_indexes = {idx["name"] for idx in inspector.get_indexes("temporary_role_audit_logs")}

    for name, columns in (
        ("ix_temporary_role_audit_logs_grant_id", ["grant_id"]),
        ("ix_temporary_role_audit_logs_tenant_id", ["tenant_id"]),
        ("ix_temporary_role_audit_logs_target_user_id", ["target_user_id"]),
        ("ix_temporary_role_audit_logs_created_at", ["created_at"]),
    ):
        if name not in audit_indexes:
            op.create_index(name, "temporary_role_audit_logs", columns)


def downgrade() -> None:
    op.drop_index("ix_temporary_role_audit_logs_created_at", table_name="temporary_role_audit_logs")
    op.drop_index("ix_temporary_role_audit_logs_target_user_id", table_name="temporary_role_audit_logs")
    op.drop_index("ix_temporary_role_audit_logs_tenant_id", table_name="temporary_role_audit_logs")
    op.drop_index("ix_temporary_role_audit_logs_grant_id", table_name="temporary_role_audit_logs")
    op.drop_table("temporary_role_audit_logs")

    op.drop_index("ix_temporary_role_grants_user_status_expires", table_name="temporary_role_grants")
    op.drop_index("ix_temporary_role_grants_expires_at", table_name="temporary_role_grants")
    op.drop_index("ix_temporary_role_grants_status", table_name="temporary_role_grants")
    op.drop_index("ix_temporary_role_grants_user_id", table_name="temporary_role_grants")
    op.drop_index("ix_temporary_role_grants_tenant_id", table_name="temporary_role_grants")
    op.drop_table("temporary_role_grants")
