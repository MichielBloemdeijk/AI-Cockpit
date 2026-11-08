"""A build task can wait in `briefing` while the owner and Jarvis settle what to build."""
from alembic import op
import sqlalchemy as sa

revision = "20261108_0006"
down_revision = "20261108_0005"
branch_labels = None
depends_on = None

STATUSES = ("'queued', 'waiting_for_worker', 'running', 'waiting_for_input', 'waiting_until', 'completed', "
            "'paused', 'failed', 'interrupted', 'cancelled'")


def _rebuild_constraint(statuses: str) -> None:
    # Triggers that name `tasks` would break SQLite's table rebuild; keep them as they are.
    bind = op.get_bind()
    triggers = bind.execute(sa.text(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND sql LIKE '%tasks%'")).all()
    for name, _ in triggers:
        op.execute(f'DROP TRIGGER "{name}"')
    with op.batch_alter_table("tasks") as batch:
        batch.drop_constraint("ck_tasks_status", type_="check")
        batch.create_check_constraint("ck_tasks_status", f"status IN ({statuses})")
    for _, sql in triggers:
        op.execute(sql)


def upgrade() -> None:
    _rebuild_constraint(f"'briefing', {STATUSES}")


def downgrade() -> None:
    op.execute("UPDATE tasks SET status = 'cancelled' WHERE status = 'briefing'")
    _rebuild_constraint(STATUSES)
