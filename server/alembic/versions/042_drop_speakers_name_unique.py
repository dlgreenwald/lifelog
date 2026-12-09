"""Allow duplicate speaker names per user (#210): id-first speaker targeting
means the name is only a display label, so two speakers may share a name.

Drops the UNIQUE constraint on speakers(user_id, name) and replaces it with
a plain (non-unique) index to keep per-user name lookups fast.

Revision ID: 042
Revises: 041
Create Date: 2026-12-09
"""

import logging

from alembic import op

revision = "042"
down_revision = "041"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute("ALTER TABLE speakers DROP CONSTRAINT IF EXISTS uq_speakers_user_name")
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_speakers_user_name
        ON speakers (user_id, name)
        """
    )
    logger.info("speakers(user_id, name) uniqueness dropped, plain index added")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_speakers_user_name")
    op.execute(
        "ALTER TABLE speakers ADD CONSTRAINT uq_speakers_user_name "
        "UNIQUE (user_id, name)"
    )
