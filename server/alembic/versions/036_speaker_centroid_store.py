"""Speaker voiceprint store: one centroid row per speaker (pgvector).

#162 implementation. The voiceprints table was append-per-encounter (3187
rows for 545 speakers, ~13.7 MB shipped to speaker-id per resolve request,
growing linearly with speaker *encounters*). The new store is one row per
speaker holding a rolling centroid:

- ``embedding`` becomes pgvector ``vector(192)``; speaker-id matches and
  absorbs in-place (duration-weighted incremental mean, high-confidence
  matches only — absorb threshold configurable, default 0.85).
- ``sample_count`` is the duration-weighted effective sample count
  (dashboard "Prints" becomes "samples seen").
- Backfill collapses every existing print per speaker into its centroid
  (L2-normalize each, mean, renormalize — same math as speaker-id's
  ``compute_centroid``); per-print rows are dropped (lossy downgrade).

Requires the pgvector extension (postgres image swap to
pgvector/pgvector:pg16).

Revision ID: 036
Revises: 035
Create Date: 2026-12-06
"""

import json
import math

from alembic import op
from sqlalchemy import text

revision = "036"
down_revision = "035"
branch_labels = None
depends_on = None


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _centroid(vectors: list[list[float]]) -> list[float]:
    """Mean of L2-normalized vectors, renormalized (compute_centroid semantics)."""
    normalized = [_l2_normalize(v) for v in vectors]
    dim = len(normalized[0])
    mean = [sum(v[i] for v in normalized) / len(normalized) for i in range(dim)]
    return _l2_normalize(mean)


def _decode_embedding(raw) -> list[float] | None:
    """Prints were stored as JSON float lists inside a LargeBinary column."""
    if raw is None:
        return None
    try:
        data = json.loads(bytes(raw).decode("utf-8"))
        vec = [float(v) for v in data]
        return vec if len(vec) == 192 else None
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    old = op.get_bind().execute(
        text(
            """
            SELECT vp.speaker_id, s.user_id, vp.embedding
            FROM voiceprints vp JOIN speakers s ON s.id = vp.speaker_id
            """
        )
    )
    by_speaker: dict[int, dict] = {}
    undecodable = 0
    for speaker_id, user_id, raw in old:
        vec = _decode_embedding(raw)
        if vec is None:
            undecodable += 1
            continue
        entry = by_speaker.setdefault(
            speaker_id, {"user_id": user_id, "vectors": []}
        )
        entry["vectors"].append(vec)
    if undecodable:
        print(f"WARNING: 036 backfill skipped {undecodable} undecodable prints")

    op.execute("ALTER TABLE voiceprints RENAME TO voiceprints_legacy")

    op.execute(
        """
        CREATE TABLE voiceprints (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            speaker_id INTEGER NOT NULL UNIQUE REFERENCES speakers(id),
            embedding vector(192) NOT NULL,
            sample_count INTEGER NOT NULL DEFAULT 1,
            weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
        """
    )

    for speaker_id, entry in by_speaker.items():
        centroid = _centroid(entry["vectors"])
        vec_literal = "[" + ",".join(f"{v:.10f}" for v in centroid) + "]"
        op.execute(
            "INSERT INTO voiceprints (user_id, speaker_id, embedding, sample_count, weight) "
            "VALUES ("
            + str(int(entry["user_id"]))
            + ", "
            + str(int(speaker_id))
            + ", '"
            + vec_literal
            + "'::vector, "
            + str(len(entry["vectors"]))
            + ", "
            + str(float(len(entry["vectors"])))
            + ")"
        )

    op.execute("DROP TABLE voiceprints_legacy")
    op.execute("DROP INDEX IF EXISTS idx_voiceprints_speaker")
    op.execute("DROP INDEX IF EXISTS idx_voiceprints_user")


def downgrade() -> None:
    # Lossy: per-print rows are gone; restore one JSON row per speaker from
    # the stored centroid. vector::text is '[v1,v2,...]' — a valid JSON array,
    # matching the old LargeBinary JSON-float-list storage.
    op.execute("ALTER TABLE voiceprints RENAME TO voiceprints_vector")

    op.execute(
        """
        CREATE TABLE voiceprints (
            id SERIAL PRIMARY KEY,
            speaker_id INTEGER NOT NULL REFERENCES speakers(id),
            embedding BYTEA NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        INSERT INTO voiceprints (speaker_id, embedding)
        SELECT speaker_id, decode(embedding::text, 'escape')
        FROM voiceprints_vector
        """
    )
    op.execute("CREATE INDEX idx_voiceprints_speaker ON voiceprints (speaker_id)")
    op.execute("DROP TABLE voiceprints_vector")
