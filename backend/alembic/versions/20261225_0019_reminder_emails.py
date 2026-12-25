"""Add reminder send logs and opt-out tables for Remind all email batches."""

from alembic import op
import sqlalchemy as sa

revision = "20261225_0019"
down_revision = "20261121_0018"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())

    if "reminder_send_logs" not in existing:
        op.create_table(
            "reminder_send_logs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.String(36), nullable=False),
            sa.Column("workspace_id", sa.String(100), nullable=False),
            sa.Column(
                "sent_by_user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("recipient_email_hash", sa.String(64), nullable=False),
            sa.Column("recipient_masked", sa.String(255), nullable=False),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("status", sa.String(30), nullable=False),
            sa.Column("error_summary", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_reminder_send_logs_tenant_id", "reminder_send_logs", ["tenant_id"])
        op.create_index("ix_reminder_send_logs_workspace_id", "reminder_send_logs", ["workspace_id"])
        op.create_index("ix_reminder_send_logs_sent_by_user_id", "reminder_send_logs", ["sent_by_user_id"])
        op.create_index("ix_reminder_send_logs_recipient_email_hash", "reminder_send_logs", ["recipient_email_hash"])
        op.create_index("ix_reminder_send_logs_created_at", "reminder_send_logs", ["created_at"])
        op.create_index(
            "ix_reminder_send_logs_scope",
            "reminder_send_logs",
            ["tenant_id", "workspace_id", "created_at"],
        )

    if "reminder_opt_outs" not in existing:
        op.create_table(
            "reminder_opt_outs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.String(36), nullable=False),
            sa.Column("workspace_id", sa.String(100), nullable=False),
            sa.Column("email_normalized", sa.String(255), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("tenant_id", "workspace_id", "email_normalized", name="uq_reminder_opt_out_scope"),
        )
        op.create_index("ix_reminder_opt_outs_tenant_id", "reminder_opt_outs", ["tenant_id"])
        op.create_index("ix_reminder_opt_outs_workspace_id", "reminder_opt_outs", ["workspace_id"])


def downgrade():
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())

    if "reminder_opt_outs" in existing:
        op.drop_index("ix_reminder_opt_outs_workspace_id", table_name="reminder_opt_outs")
        op.drop_index("ix_reminder_opt_outs_tenant_id", table_name="reminder_opt_outs")
        op.drop_table("reminder_opt_outs")

    if "reminder_send_logs" in existing:
        op.drop_index("ix_reminder_send_logs_scope", table_name="reminder_send_logs")
        op.drop_index("ix_reminder_send_logs_created_at", table_name="reminder_send_logs")
        op.drop_index("ix_reminder_send_logs_recipient_email_hash", table_name="reminder_send_logs")
        op.drop_index("ix_reminder_send_logs_sent_by_user_id", table_name="reminder_send_logs")
        op.drop_index("ix_reminder_send_logs_workspace_id", table_name="reminder_send_logs")
        op.drop_index("ix_reminder_send_logs_tenant_id", table_name="reminder_send_logs")
        op.drop_table("reminder_send_logs")
