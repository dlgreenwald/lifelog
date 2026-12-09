"""recordings.summary_edited (#210): set when a user hand-edits a summary, so
regeneration knows to back off and not clobber manual work.

Revision ID: 044
Revises: 043
Create Date: 2026-12-09
"""

import logging

from alembic import op

revision = "044"
down_revision = "043"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE recordings ADD COLUMN summary_edited BOOLEAN NOT NULL DEFAULT false"
    )
    logger.info("recordings.summary_edited added")


def downgrade() -> None:
    op.execute("ALTER TABLE recordings DROP COLUMN IF EXISTS summary_edited")
