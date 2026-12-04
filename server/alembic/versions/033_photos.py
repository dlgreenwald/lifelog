"""Add photos table for device photo uploads."""

from alembic import op

revision = "033"
down_revision = "032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS photos (
            id BIGSERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            captured_at TIMESTAMP NOT NULL,
            photo_filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_photos_user_captured "
        "ON photos (user_id, captured_at)"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_user_sha256 "
        "ON photos (user_id, sha256)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS photos")
