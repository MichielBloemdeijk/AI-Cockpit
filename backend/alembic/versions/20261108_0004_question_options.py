"""Worker questions come in groups with options; some are for the owner only.

Existing questions stay free text: no options, not owner-only.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261108_0004"
down_revision = "20261108_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("task_questions") as batch:
        batch.add_column(sa.Column("questions_json", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("answer_json", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("owner_only", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("task_questions") as batch:
        batch.drop_column("owner_only")
        batch.drop_column("answer_json")
        batch.drop_column("questions_json")
