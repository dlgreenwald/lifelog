"""Add start_of_week to user_settings — per-user week start day ('sunday'|'saturday')
honored by the dashboard calendar and week-view presets."""

from alembic import op

revision = "041"
down_revision = "038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_settings ADD COLUMN start_of_week TEXT NOT NULL DEFAULT 'sunday'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE user_settings DROP COLUMN start_of_week")
