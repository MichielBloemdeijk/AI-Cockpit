"""Sites where a worker's browser may submit without asking (plan 18, workstream 5)."""
from alembic import op
import sqlalchemy as sa

revision = "20261116_0001"
down_revision = "20261115_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "browser_sites",
        sa.Column("site", sa.String(255), primary_key=True),
        sa.Column("allowed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("browser_sites")
