"""recording_embeddings: persist per-recording-label speaker embeddings (#159).

The voiceprint store keeps ONE centroid per speaker; the per-recording
embeddings computed during resolve were transient. Persisting them keyed by
(recording_id, label_group) lets retroactive speaker sweeps match stored
vectors without re-decoding audio — the enabling store for any future audio
retention policy (issue #174) and for the on-demand re-scan feature.

Revision ID: 037
Revises: 036
Create Date: 2026-12-07
"""

import logging

from alembic import op

revision = "037"
down_revision = "036"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE recording_embeddings (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            label_key TEXT NOT NULL,
            embedding vector(192) NOT NULL,
            duration DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (recording_id, label_key)
        )
        """
    )
    op.execute(
        "CREATE INDEX recording_embeddings_user_idx ON recording_embeddings (user_id)"
    )
    logger.info("recording_embeddings table created")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS recording_embeddings")
