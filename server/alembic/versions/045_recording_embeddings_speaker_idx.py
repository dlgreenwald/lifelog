"""Index recording_embeddings.speaker_id for per-speaker lookups (#210).

Serves three hot paths: the speakers-page preview pick (DISTINCT ON
speaker_id), get_speakers' recording_count join, and the speaker-id store's
merge/delete re-point scans. Partial: NULL (sweepable) rows can't join.
"""

import logging

from alembic import op

logger = logging.getLogger(__name__)

revision = "045"
down_revision = "044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Table is small (~6k rows); a plain index build takes milliseconds and
    # avoids the transactional restrictions of CONCURRENTLY.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_recording_embeddings_speaker
        ON recording_embeddings (speaker_id)
        WHERE speaker_id IS NOT NULL
        """
    )
    logger.info("045: created idx_recording_embeddings_speaker (partial)")


def downgrade() -> None:
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_recording_embeddings_speaker")
