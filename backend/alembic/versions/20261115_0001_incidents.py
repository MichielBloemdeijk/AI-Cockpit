"""Incidents: failures that leave no other trace, which the healer turns into fixes."""
from alembic import op
import sqlalchemy as sa

revision = "20261115_0001"
down_revision = "20261108_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("component", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("evidence_json", sa.JSON(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("classification", sa.String(16), nullable=True),
        sa.Column("task_id", sa.String(36), nullable=True),
        sa.Column("fix_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("owner_facing", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("mentioned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_incidents_status_last_seen", "incidents", ["status", "last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_incidents_status_last_seen", table_name="incidents")
    op.drop_table("incidents")
