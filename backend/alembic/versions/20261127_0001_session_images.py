"""Session images: the app in front at capture, and each conversation's image album (plan 22)."""
from alembic import op
import sqlalchemy as sa

revision = "20261127_0001"
down_revision = "20261125_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("task_capture_reports") as batch:
        batch.add_column(sa.Column("foreground_app", sa.String(255), nullable=True))
    op.create_table(
        "conversation_images",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("blob_id", sa.String(36), sa.ForeignKey("task_context_blobs.id"), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=True),
        sa.Column("capture_id", sa.String(64), nullable=True),
        sa.Column("turn_key", sa.String(128), nullable=True),
        sa.Column("foreground_app", sa.String(255), nullable=True),
        sa.Column("said", sa.Text(), nullable=True),
        sa.Column("seen", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("conversation_id", "number", name="uq_conversation_images_number"),
        sa.UniqueConstraint("capture_id", name="uq_conversation_images_capture"),
    )


def downgrade() -> None:
    op.drop_table("conversation_images")
    with op.batch_alter_table("task_capture_reports") as batch:
        batch.drop_column("foreground_app")
