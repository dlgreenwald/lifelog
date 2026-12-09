"""Voiceprint store: speaker data reads/writes in postgres (pgvector).

#162: the service owns speaker *data* — voiceprint centroids (one row per
speaker, duration-weighted rolling mean, high-confidence absorbs only) and
the speakers table (create/rename/merge/delete/mark-self). The server keeps
its domain tables and proxies user actions here.

Cross-user isolation: every query is scoped by the explicit ``user_id``
request field (interim model — zero-trust tokens are deferred; see #162).
"""

import json
import logging
import math
from typing import Any

import asyncpg

from speaker_id.config import settings
from speaker_id.speaker_names import generate_speaker_name

logger = logging.getLogger(__name__)


def _parse_vector(text: str) -> list[float]:
    """pgvector text form: '[0.1,0.2,...]'."""
    return [float(v) for v in text.strip("[]").split(",") if v != ""]


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.10f}" for v in vec) + "]"


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class VoiceprintStore:
    """Asyncpg-backed store; one voiceprint row per speaker."""

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    async def init(self, dsn: str | None = None) -> None:
        if self._pool is not None:
            return
        dsn = dsn or settings.database_url
        if not dsn:
            raise RuntimeError("SPEAKER_ID_DATABASE_URL is not configured")
        self._pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("VoiceprintStore pool not initialized")
        return self._pool

    # ── Read ────────────────────────────────────────────────────────────────

    async def fetch_user_speakers(self, user_id: int) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT vp.speaker_id, s.name, s.is_self, vp.embedding::text AS embedding,
                   vp.sample_count, vp.weight
            FROM voiceprints vp JOIN speakers s ON s.id = vp.speaker_id
            WHERE vp.user_id = $1
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    # ── Resolve hot path ────────────────────────────────────────────────────

    async def match_and_absorb(
        self, user_id: int, embedding: list[float], weight: float | None = None
    ) -> dict | None:
        """Match against the user's prints; absorb enrollment-quality matches.

        Matching runs in Postgres via pgvector's cosine-distance operator
        (``<=>``) as an EXACT scan (no ANN index) — deterministic and
        identical to brute-force cosine, with the math in C. Only
        candidates at or above ``similarity_threshold`` are returned, best
        first.

        Returns {speaker_id, name, similarity} for a match (absorbed or not),
        or None. The centroid only absorbs **enrollment-quality samples**: the
        caller passes ``weight`` only when the group meets the enrollment
        minimums (#162 maintainer policy — clips below the minimums may match
        but never enter the VP). Absorption is a duration-weighted incremental
        mean guarded by SELECT FOR UPDATE so concurrent resolves don't lose
        updates; weight units are seconds of non-overlap audio (capped) for
        service-written rows, legacy print counts for backfilled rows.
        """
        vec_literal = _vector_literal(embedding)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT vp.speaker_id, s.name, s.is_self,
                       1 - (vp.embedding <=> $1::vector) AS similarity
                FROM voiceprints vp JOIN speakers s ON s.id = vp.speaker_id
                WHERE vp.user_id = $2
                  AND 1 - (vp.embedding <=> $1::vector) >= $3
                ORDER BY vp.embedding <=> $1::vector
                LIMIT 1
                """,
                vec_literal,
                user_id,
                settings.similarity_threshold,
            )
        if row is None:
            return None
        best = dict(row)
        best_score = float(best["similarity"])

        if weight is not None and best_score >= settings.absorb_threshold:
            async with self.pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT embedding::text AS embedding, sample_count, weight
                    FROM voiceprints
                    WHERE speaker_id = $1 AND user_id = $2
                    FOR UPDATE
                    """,
                    best["speaker_id"],
                    user_id,
                )
                if row is not None:
                    old_vec = _parse_vector(row["embedding"])
                    w_old = float(row["weight"])
                    blended = _l2_normalize(
                        [
                            (old_vec[i] * w_old + embedding[i] * weight)
                            / (w_old + weight)
                            for i in range(len(old_vec))
                        ]
                    )
                    await conn.execute(
                        """
                        UPDATE voiceprints
                        SET embedding = $1::vector,
                            weight = weight + $4,
                            sample_count = sample_count + 1,
                            updated_at = NOW()
                        WHERE speaker_id = $2 AND user_id = $3
                        """,
                        _vector_literal(blended),
                        best["speaker_id"],
                        user_id,
                        float(weight),
                    )

        return {
            "speaker_id": best["speaker_id"],
            "name": best["name"],
            "similarity": round(best_score, 4),
        }

    async def enroll(self, user_id: int, embedding: list[float], weight: float) -> dict:
        """Create a speaker + its first centroid atomically; return the speaker.

        Name generation is raced-protected: a concurrent enroll for the same
        user can pick the same name (TOCTOU on the taken-set), so the insert
        retries with a fresh name on the unique violation.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            existing = await conn.fetch(
                "SELECT name FROM speakers WHERE user_id = $1", user_id
            )
            taken = {r["name"] for r in existing}
            row = None
            for _ in range(3):
                name = generate_speaker_name(taken)
                try:
                    row = await conn.fetchrow(
                        """
                        INSERT INTO speakers (user_id, name)
                        VALUES ($1, $2)
                        RETURNING id, name
                        """,
                        user_id,
                        name,
                    )
                    break
                except asyncpg.UniqueViolationError:
                    taken.add(name)
                    continue
            if row is None:
                raise RuntimeError("could not generate a unique speaker name")
            await conn.execute(
                """
                INSERT INTO voiceprints (user_id, speaker_id, embedding, sample_count, weight)
                VALUES ($1, $2, $3::vector, 1, $4)
                """,
                user_id,
                row["id"],
                _vector_literal(_l2_normalize(embedding)),
                float(weight),
            )
        return dict(row)

    # ── Admin (proxied by the server's user-facing routes) ──────────────────

    async def rename_speaker(
        self, user_id: int, speaker_id: int, new_name: str
    ) -> bool:
        result = await self.pool.execute(
            "UPDATE speakers SET name = $3 WHERE id = $2 AND user_id = $1",
            user_id,
            speaker_id,
            new_name,
        )
        return result.endswith("1")

    async def merge_speakers(
        self, user_id: int, source_id: int, target_id: int
    ) -> bool:
        """Fold source's centroid into target (duration-weighted mean), remove source."""
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """
                SELECT vp.speaker_id, vp.embedding::text AS embedding,
                       vp.sample_count, vp.weight
                FROM voiceprints vp JOIN speakers s ON s.id = vp.speaker_id
                WHERE vp.user_id = $1 AND vp.speaker_id = ANY($2)
                """,
                user_id,
                [source_id, target_id],
            )
            if len(rows) != 2:
                return False
            by_id = {r["speaker_id"]: r for r in rows}
            src, tgt = by_id[source_id], by_id[target_id]
            w_src, w_tgt = float(src["weight"]), float(tgt["weight"])
            v_src = _parse_vector(src["embedding"])
            v_tgt = _parse_vector(tgt["embedding"])
            total = w_src + w_tgt
            blended = _l2_normalize(
                [
                    (v_tgt[i] * w_tgt + v_src[i] * w_src) / total
                    for i in range(len(v_tgt))
                ]
            )
            await conn.execute(
                """
                UPDATE voiceprints
                SET embedding = $1::vector, weight = $2,
                    sample_count = sample_count + $3, updated_at = NOW()
                WHERE speaker_id = $4 AND user_id = $5
                """,
                _vector_literal(blended),
                total,
                int(src["sample_count"]),
                target_id,
                user_id,
            )
            await conn.execute(
                "DELETE FROM voiceprints WHERE speaker_id = $1 AND user_id = $2",
                source_id,
                user_id,
            )
            # Re-point the source's attributed per-recording embeddings to the
            # target before removing the source row (FK constraint) — the
            # attribution is real speech by the merged identity.
            await conn.execute(
                """
                UPDATE recording_embeddings
                SET speaker_id = $1
                WHERE speaker_id = $2 AND user_id = $3
                """,
                target_id,
                source_id,
                user_id,
            )
            await conn.execute(
                "DELETE FROM speakers WHERE id = $1 AND user_id = $2",
                source_id,
                user_id,
            )
        return True

    async def delete_speaker(self, user_id: int, speaker_id: int) -> bool:
        """Unenroll a speaker: their attributed per-recording embeddings keep
        their vectors but lose attribution (back to the sweepable unknown
        pool), the voiceprint is removed, and the speaker row is deleted."""
        async with self.pool.acquire() as conn, conn.transaction():
            # Clear attribution first — the embeddings keep their vectors but
            # become sweepable again; the FK would otherwise block the delete.
            await conn.execute(
                """
                UPDATE recording_embeddings
                SET speaker_id = NULL
                WHERE speaker_id = $1 AND user_id = $2
                """,
                speaker_id,
                user_id,
            )
            deleted = await conn.execute(
                "DELETE FROM voiceprints WHERE speaker_id = $1 AND user_id = $2",
                speaker_id,
                user_id,
            )
            removed = await conn.execute(
                "DELETE FROM speakers WHERE id = $1 AND user_id = $2",
                speaker_id,
                user_id,
            )
        return deleted.endswith("1") or removed.endswith("1")

    async def set_mark_self(self, user_id: int, speaker_id: int, is_self: bool) -> bool:
        result = await self.pool.execute(
            "UPDATE speakers SET is_self = $3 WHERE id = $2 AND user_id = $1",
            user_id,
            speaker_id,
            is_self,
        )
        return result.endswith("1")

    # ── Per-recording embeddings (persist once, match forever — #159) ──────

    async def save_recording_embedding(
        self,
        user_id: int,
        recording_id: int,
        label_key: str,
        embedding: list[float],
        duration: float,
        matched_speaker_id: int | None = None,
        similarity: float | None = None,
    ) -> None:
        """Upsert the pooled embedding for one (recording, label group).

        Called on every keyed resolve — matched, enrolled, or unmatched — so
        the store is the permanent copy and retro matching never needs audio.
        Attribution always reflects the LATEST resolve outcome: a match/enroll
        claims the row for that speaker; an unmatched re-resolve clears it.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO recording_embeddings
                    (user_id, recording_id, label_key, embedding, duration,
                     speaker_id, similarity, matched_at)
                VALUES ($1, $2, $3, $4::vector, $5, $6, $7,
                        CASE WHEN $6::integer IS NULL THEN NULL ELSE NOW() END)
                ON CONFLICT (recording_id, label_key) DO UPDATE SET
                    embedding = EXCLUDED.embedding,
                    duration = EXCLUDED.duration,
                    speaker_id = EXCLUDED.speaker_id,
                    similarity = EXCLUDED.similarity,
                    matched_at = EXCLUDED.matched_at,
                    updated_at = NOW()
                """,
                user_id,
                recording_id,
                label_key,
                _vector_literal(_l2_normalize(embedding)),
                duration,
                matched_speaker_id,
                similarity,
            )

    async def match_stored(
        self, user_id: int, speaker_id: int, dry_run: bool = False
    ) -> list[dict[str, Any]]:
        """Match a speaker's centroid against all stored recording embeddings.

        Pure vector math — no audio, no re-embedding. Matched embeddings are
        duration-weighted absorbed into the centroid (same policy as resolve),
        and returned so the caller can relabel the recordings.

        With ``dry_run`` the store is read but left untouched: no absorb, no
        claim — the caller gets the candidate matches only (#185 CLI).
        Returns ``[{recording_id, label_key, similarity, speaker_id, name}]``.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                centroid_row = await conn.fetchrow(
                    """
                    SELECT vp.embedding::text AS embedding, vp.weight,
                           sp.name
                    FROM voiceprints vp JOIN speakers sp ON sp.id = vp.speaker_id
                    WHERE vp.user_id = $1 AND vp.speaker_id = $2
                    """
                    + ("" if dry_run else " FOR UPDATE"),
                    user_id,
                    speaker_id,
                )
                if centroid_row is None:
                    return []
                centroid = _parse_vector(centroid_row["embedding"])
                weight = float(centroid_row["weight"] or 1.0)
                name = centroid_row["name"]
                stored = await conn.fetch(
                    """
                    SELECT re.recording_id, re.label_key,
                           re.embedding::text AS embedding, re.duration,
                           1 - (re.embedding <=> $2::vector) AS similarity
                    FROM recording_embeddings re
                    WHERE re.user_id = $1 AND re.speaker_id IS NULL
                      AND 1 - (embedding <=> $2::vector) >= $3
                      -- Best-match guard (#185): the target centroid must be
                      -- the closest enrolled centroid, not merely past the
                      -- threshold — a threshold-only claim misattributes
                      -- embeddings to the named speaker when a better
                      -- enrolled match exists.
                      AND NOT EXISTS (
                        SELECT 1 FROM voiceprints v2
                        WHERE v2.user_id = re.user_id
                          AND v2.speaker_id != $4
                          AND 1 - (re.embedding <=> v2.embedding)
                              > 1 - (re.embedding <=> $2::vector)
                      )
                    """,
                    user_id,
                    _vector_literal(centroid),
                    settings.similarity_threshold,
                    speaker_id,
                )
            matches: list[dict[str, Any]] = []
            absorbed_weight = 0.0
            absorbed_sum = [0.0] * len(centroid)
            for row in stored:
                vec = _parse_vector(row["embedding"])
                matches.append(
                    {
                        "recording_id": row["recording_id"],
                        "label_key": row["label_key"],
                        "similarity": round(float(row["similarity"]), 4),
                        "speaker_id": speaker_id,
                        "name": name,
                    }
                )
                absorbed_weight += float(row["duration"])
                for i, v in enumerate(vec):
                    absorbed_sum[i] += v * float(row["duration"])
        if not dry_run and matches and absorbed_weight > 0:
            # Absorb the matched history into the centroid (duration-weighted
            # pooled mean), mirroring resolve-time absorb semantics.
            merged = [
                (c * weight + s) / (weight + absorbed_weight)
                for c, s in zip(centroid, absorbed_sum)
            ]
            merged = _l2_normalize(merged)
            new_weight = weight + absorbed_weight
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE voiceprints
                        SET embedding = $1::vector, weight = $2,
                            sample_count = sample_count + $3, updated_at = NOW()
                        WHERE user_id = $4 AND speaker_id = $5
                        """,
                        _vector_literal(merged),
                        new_weight,
                        len(matches),
                        user_id,
                        speaker_id,
                    )
                    # Claim the absorbed rows so future sweeps never
                    # re-absorb the same history into the centroid.
                    await conn.execute(
                        """
                        UPDATE recording_embeddings
                        SET speaker_id = $1, similarity = NULL, matched_at = NOW()
                        WHERE user_id = $2 AND speaker_id IS NULL
                          AND (recording_id, label_key) IN (
                              SELECT (m->>'recording_id')::integer,
                                     m->>'label_key'
                              FROM jsonb_array_elements($3::jsonb) m
                          )
                        """,
                        speaker_id,
                        user_id,
                        json.dumps(
                            [
                                {
                                    "recording_id": m["recording_id"],
                                    "label_key": m["label_key"],
                                }
                                for m in matches
                            ]
                        ),
                    )
        return matches


store = VoiceprintStore()


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return float(dot / (na * nb))
