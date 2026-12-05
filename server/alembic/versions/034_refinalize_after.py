"""Add refinalize_after to sessions for late-arrival containment.

When a late utterance is attached to an ended/processed session, the session
is scheduled for re-finalization at ``now + LATE_ARRIVAL_DEBOUNCE_MINUTES``;
the hourly reprocess loop re-queues its full jobs once the deadline passes.

Revision ID: 034
Revises: 033
Create Date: 2026-12-04
"""

from alembic import op

revision = "034"
down_revision = "033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE sessions ADD COLUMN refinalize_after TIMESTAMP")


def downgrade() -> None:
    op.execute("ALTER TABLE sessions DROP COLUMN refinalize_after")
