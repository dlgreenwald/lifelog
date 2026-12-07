"""recording_embeddings attribution columns (#159).

Attribution marks which speaker (if any) has claimed a stored embedding:
NULL = unresolved (sweepable); set = claimed by that speaker's centroid.
Sweeps absorb only NULL-attributed rows — claiming sets attribution — so
repeated sweeps never re-absorb the same history into a centroid.

Revision ID: 038
Revises: 037
Create Date: 2026-12-07
"""

import logging

from alembic import op

revision = "038"
down_revision = "037"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE recording_embeddings
            ADD COLUMN speaker_id INTEGER REFERENCES speakers(id),
            ADD COLUMN similarity DOUBLE PRECISION,
            ADD COLUMN matched_at TIMESTAMP
        """
    )
    op.execute(
        """
        CREATE INDEX recording_embeddings_unclaimed_idx
        ON recording_embeddings (user_id)
        WHERE speaker_id IS NULL
        """
    )
    logger.info("recording_embeddings attribution columns added")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS recording_embeddings_unclaimed_idx")
    op.execute(
        """
        ALTER TABLE recording_embeddings
            DROP COLUMN IF EXISTS matched_at,
            DROP COLUMN IF EXISTS similarity,
            DROP COLUMN IF EXISTS speaker_id
        """
    )
