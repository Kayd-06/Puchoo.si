"""Store one daily query counter per account."""

from alembic import op
import sqlalchemy as sa

revision = "20270102_query_plan_usage"
down_revision = "20261230_0022"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("daily_query_usage"):
        return
    op.create_table(
        "daily_query_usage",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("daily_query_usage")
