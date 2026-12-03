"""The voice model Jarvis talks with: GPT-Live or the Gemini Live trial (plan 24)."""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0001"
down_revision = "20261127_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jarvis_preferences") as batch:
        batch.add_column(sa.Column("voice_model", sa.String(32), nullable=False, server_default="gemini_live"))


def downgrade() -> None:
    with op.batch_alter_table("jarvis_preferences") as batch:
        batch.drop_column("voice_model")
