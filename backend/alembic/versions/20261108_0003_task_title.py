"""A short, stable name for each task; the goal follows the latest request.

Existing tasks keep no title until one is generated; clients show the goal meanwhile.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261108_0003"
down_revision = "20261106_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("title", sa.String(length=120), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("title")
