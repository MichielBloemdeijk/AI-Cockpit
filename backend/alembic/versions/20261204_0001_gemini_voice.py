"""Which of Gemini Live's voices Jarvis speaks with (plan 24); GPT-Live keeps its own voice choice."""
from alembic import op
import sqlalchemy as sa

revision = "20261204_0001"
down_revision = "20261203_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jarvis_preferences") as batch:
        batch.add_column(sa.Column("gemini_voice", sa.String(32), nullable=False, server_default="Kore"))


def downgrade() -> None:
    with op.batch_alter_table("jarvis_preferences") as batch:
        batch.drop_column("gemini_voice")
