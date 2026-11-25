"""What the owner changed about a model tier (plan 21, workstream 8)."""
from alembic import op
import sqlalchemy as sa

revision = "20261125_0001"
down_revision = "20261116_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_tiers",
        sa.Column("tier", sa.String(16), primary_key=True),
        sa.Column("effort", sa.String(16), nullable=True),
        sa.Column("models_json", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("model_tiers")
