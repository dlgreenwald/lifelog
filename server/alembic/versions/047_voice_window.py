"""Explicit voice-window storage (#223): utterance_queue and
session_utterances gain nullable voice_start_epoch / voice_end_epoch
(device-reported VAD window in epoch seconds) so the full-job audio
assembly can place segments by their content start instead of the
end-anchored created_at fallback.

Revision ID: 047
Revises: 046
Create Date: 2026-12-10
"""

import logging

from alembic import op

revision = "047"
down_revision = "046"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE utterance_queue ADD COLUMN IF NOT EXISTS voice_start_epoch BIGINT"
    )
    op.execute(
        "ALTER TABLE utterance_queue ADD COLUMN IF NOT EXISTS voice_end_epoch BIGINT"
    )
    op.execute(
        "ALTER TABLE session_utterances ADD COLUMN IF NOT EXISTS voice_start_epoch BIGINT"
    )
    op.execute(
        "ALTER TABLE session_utterances ADD COLUMN IF NOT EXISTS voice_end_epoch BIGINT"
    )
    logger.info(
        "voice_start_epoch/voice_end_epoch added to utterance_queue "
        "and session_utterances"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE utterance_queue DROP COLUMN IF EXISTS voice_start_epoch")
    op.execute("ALTER TABLE utterance_queue DROP COLUMN IF EXISTS voice_end_epoch")
    op.execute("ALTER TABLE session_utterances DROP COLUMN IF EXISTS voice_start_epoch")
    op.execute("ALTER TABLE session_utterances DROP COLUMN IF EXISTS voice_end_epoch")
