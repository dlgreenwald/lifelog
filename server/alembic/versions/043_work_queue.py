"""Durable work queue (#210): pending/assigned rows the worker claims with a
lease (stale assigned rows are re-claimed), one row per (user, kind, target)
while pending — partial unique indexes make enqueue dedup automatic.

Revision ID: 043
Revises: 042
Create Date: 2026-12-09
"""

import logging

from alembic import op

revision = "043"
down_revision = "042"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE work_queue (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            kind TEXT NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'assigned')),
            assigned_at TIMESTAMP WITHOUT TIME ZONE,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_work_queue_daily
        ON work_queue (user_id, kind, (payload->>'date'))
        WHERE kind = 'daily_regen' AND status = 'pending'
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_work_queue_recording
        ON work_queue (user_id, kind, (payload->>'recording_id'))
        WHERE kind = 'summary_regen' AND status = 'pending'
        """
    )
    op.execute(
        """
        CREATE INDEX idx_work_queue_status_assigned
        ON work_queue (status, assigned_at)
        """
    )
    logger.info("work_queue table and indexes created")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_work_queue_status_assigned")
    op.execute("DROP INDEX IF EXISTS uq_work_queue_recording")
    op.execute("DROP INDEX IF EXISTS uq_work_queue_daily")
    op.execute("DROP TABLE IF EXISTS work_queue")
