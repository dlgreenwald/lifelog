"""queue_stats counters for the dashboard queue-status tab + restore
utterance_queue.recorded_at (#216): the recorded_at column's original
migration was deleted, so live databases lost it — re-add it idempotently.

Revision ID: 046
Revises: 045
Create Date: 2026-12-09
"""

import logging

from alembic import op

revision = "046"
down_revision = "045"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS queue_stats (
            kind TEXT PRIMARY KEY,
            completed_count BIGINT NOT NULL DEFAULT 0,
            last_completed_at TIMESTAMP WITHOUT TIME ZONE
        )
        """
    )
    op.execute(
        """
        ALTER TABLE utterance_queue
        ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMP WITHOUT TIME ZONE
        """
    )
    logger.info("queue_stats table created; utterance_queue.recorded_at restored")


def downgrade() -> None:
    op.execute("ALTER TABLE utterance_queue DROP COLUMN IF EXISTS recorded_at")
    op.execute("DROP TABLE IF EXISTS queue_stats")
