"""A worker question either stops its run until answered, or lets the worker continue.

Existing questions stopped their run.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261108_0005"
down_revision = "20261108_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("task_questions") as batch:
        batch.add_column(sa.Column("blocking", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    with op.batch_alter_table("task_questions") as batch:
        batch.drop_column("blocking")
