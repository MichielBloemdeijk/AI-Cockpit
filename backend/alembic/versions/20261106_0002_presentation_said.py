"""Record what Jarvis said and what the user acknowledged, per presentation.

A result already prompted counts as said and re-offered, so old rows stay quiet.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261106_0002"
down_revision = "20261102_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("task_presentations") as batch:
        batch.add_column(sa.Column("said_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("reoffered_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE task_presentations SET said_at = commentary_attempted_at, reoffered_at = commentary_attempted_at "
        "WHERE state = 'pending' AND commentary_attempted_at IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("task_presentations") as batch:
        batch.drop_column("reoffered_at")
        batch.drop_column("acknowledged_at")
        batch.drop_column("said_at")
