"""Centroid-collision report (#185): which enrolled speakers would merge or match?

Read-only diagnostic CLI over the voiceprint store. Prints, per user:

1. WOULD-MERGE pairs — centroids at/above the absorb threshold (0.85): the
   two identities are the same voice as far as the store is concerned.
2. WOULD-MATCH pairs — at/above the sweep-match threshold (0.75) but below
   absorb: same person by the sweep's rules, drifting apart.
3. MISATTRIBUTED EMBEDDINGS — recording embeddings claimed by speaker A but
   closer to speaker B's centroid than to A's own (or above the match
   threshold of B): the fold candidates a real sweep would reassign.

No writes — the tool never mutates the store. Run inside the speaker-id
container (or anywhere with the SPEAKER_ID_DATABASE_URL configured):

    python -m speaker_id.collision_report
    python -m speaker_id.collision_report --merge-threshold 0.85 --match-threshold 0.75
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass

import asyncpg
import numpy as np

from speaker_id.config import settings
from speaker_id.store import _parse_vector

# Store thresholds by convention (speaker_id/config.py: similarity_threshold
# is the sweep-match floor; 0.85 is the rolling-absorb floor).
DEFAULT_MERGE_THRESHOLD = 0.85
DEFAULT_MATCH_THRESHOLD = 0.75


@dataclass
class Centroid:
    speaker_id: int
    user_id: int
    name: str
    sample_count: int
    recording_count: int
    vec: np.ndarray


@dataclass
class PairFinding:
    user_id: int
    a: Centroid
    b: Centroid
    similarity: float


@dataclass
class CrossClaim:
    user_id: int
    owner: Centroid
    other: Centroid
    recording_id: int
    label_key: str
    similarity: float


async def load_centroids(dsn: str) -> list[Centroid]:
    """All voiceprint centroids with their speakers rows + attribution counts."""
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            """
            SELECT v.speaker_id, v.user_id, s.name, v.sample_count,
                   v.embedding::text AS embedding,
                   (SELECT COUNT(DISTINCT re.recording_id) FROM recording_embeddings re
                     WHERE re.speaker_id = v.speaker_id) AS recording_count
            FROM voiceprints v
            JOIN speakers s ON s.id = v.speaker_id AND s.user_id = v.user_id
            """
        )
        return [
            Centroid(
                speaker_id=row["speaker_id"],
                user_id=row["user_id"],
                name=row["name"],
                sample_count=row["sample_count"],
                recording_count=row["recording_count"],
                vec=np.asarray(_parse_vector(row["embedding"]), dtype=np.float32),
            )
            for row in rows
        ]
    finally:
        await conn.close()


async def load_claimed_embeddings(dsn: str) -> list[tuple[int, int, str, np.ndarray]]:
    """(user_id, speaker_id, label_key, recording_id implied by caller) vectors."""
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            """
            SELECT user_id, speaker_id, label_key, recording_id,
                   embedding::text AS embedding
            FROM recording_embeddings
            WHERE speaker_id IS NOT NULL
            """
        )
        return [
            (
                row["user_id"],
                row["speaker_id"],
                f"{row['recording_id']}:{row['label_key']}",
                np.asarray(_parse_vector(row["embedding"]), dtype=np.float32),
            )
            for row in rows
        ]
    finally:
        await conn.close()


def _normalized_matrix(centroids: list[Centroid]) -> np.ndarray:
    mat = np.stack([c.vec for c in centroids])
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return mat / norms


def find_collision_pairs(
    centroids: list[Centroid], merge_threshold: float, match_threshold: float
) -> list[PairFinding]:
    """All same-user centroid pairs at/above match_threshold, sorted desc.

    Pairs at/above merge_threshold are "would merge"; the rest are
    "would match" (sweep-band).
    """
    if len(centroids) < 2:
        return []
    mat = _normalized_matrix(centroids)
    sims = mat @ mat.T
    np.fill_diagonal(sims, -1.0)

    findings: list[PairFinding] = []
    n = len(centroids)
    for i in range(n):
        for j in range(i + 1, n):
            if centroids[i].user_id != centroids[j].user_id:
                continue
            sim = float(sims[i, j])
            if sim >= match_threshold:
                findings.append(
                    PairFinding(
                        user_id=centroids[i].user_id,
                        a=centroids[i],
                        b=centroids[j],
                        similarity=sim,
                    )
                )
    findings.sort(key=lambda f: -f.similarity)
    return findings


def find_cross_claims(
    centroids: list[Centroid],
    embeddings: list[tuple[int, int, str, np.ndarray]],
    match_threshold: float,
) -> list[CrossClaim]:
    """Claimed embeddings closer to a DIFFERENT speaker's centroid.

    Only embeddings whose own centroid similarity is not clearly dominant:
    reported when similarity to another same-user centroid is at/above
    match_threshold and at least as high as the similarity to the owner.
    """
    by_user: dict[int, list[Centroid]] = {}
    for c in centroids:
        by_user.setdefault(c.user_id, []).append(c)
    by_id = {c.speaker_id: c for c in centroids}

    findings: list[CrossClaim] = []
    for user_id, speaker_id, key, vec in embeddings:
        owner = by_id.get(speaker_id)
        pool = by_user.get(user_id)
        if owner is None or not pool:
            continue
        norm = np.linalg.norm(vec) or 1.0
        v = vec / norm
        sims = np.asarray(
            [float(v @ (c.vec / (np.linalg.norm(c.vec) or 1.0))) for c in pool]
        )
        best_idx = int(np.argmax(sims))
        best = pool[best_idx]
        if best.speaker_id == speaker_id:
            continue
        if sims[best_idx] >= match_threshold:
            findings.append(
                CrossClaim(
                    user_id=user_id,
                    owner=owner,
                    other=best,
                    recording_id=int(key.split(":", 1)[0]),
                    label_key=key.split(":", 1)[1],
                    similarity=float(sims[best_idx]),
                )
            )
    findings.sort(key=lambda f: -f.similarity)
    return findings


def format_report(
    pair_findings: list[PairFinding],
    cross_claims: list[CrossClaim],
    merge_threshold: float,
    match_threshold: float,
) -> str:
    lines: list[str] = []
    merges = [f for f in pair_findings if f.similarity >= merge_threshold]
    matches = [f for f in pair_findings if f.similarity < merge_threshold]

    lines.append("== Centroid collision report ==")
    lines.append(
        f"merge band: >={merge_threshold:.2f} (absorb threshold) — "
        f"{len(merges)} pair(s); "
        f"match band: >={match_threshold:.2f} — {len(matches)} pair(s)"
    )

    lines.append("")
    lines.append(f"-- WOULD MERGE ({len(merges)}) --")
    for f in merges:
        lines.append(
            f"  user {f.user_id}: '{f.a.name}' (#{f.a.speaker_id}, {f.a.recording_count} recs) "
            f"<-> '{f.b.name}' (#{f.b.speaker_id}, {f.b.recording_count} recs) "
            f"sim={f.similarity:.4f}"
        )
    if not merges:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"-- WOULD MATCH, drift-band ({len(matches)}) --")
    for f in matches:
        lines.append(
            f"  user {f.user_id}: '{f.a.name}' (#{f.a.speaker_id}) "
            f"<-> '{f.b.name}' (#{f.b.speaker_id}) sim={f.similarity:.4f}"
        )
    if not matches:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"-- MISATTRIBUTED EMBEDDINGS ({len(cross_claims)}) --")
    for c in cross_claims[:50]:
        lines.append(
            f"  user {c.user_id}: recording {c.recording_id} ({c.label_key}) claimed by "
            f"'{c.owner.name}' (#{c.owner.speaker_id}) but sim {c.similarity:.4f} to "
            f"'{c.other.name}' (#{c.other.speaker_id})"
        )
    if len(cross_claims) > 50:
        lines.append(f"  ... and {len(cross_claims) - 50} more")
    if not cross_claims:
        lines.append("  (none)")
    return "\n".join(lines)


async def run(dsn: str, merge_threshold: float, match_threshold: float) -> str:
    centroids = await load_centroids(dsn)
    embeddings = await load_claimed_embeddings(dsn)
    pairs = find_collision_pairs(centroids, merge_threshold, match_threshold)
    claims = find_cross_claims(centroids, embeddings, match_threshold)
    return format_report(pairs, claims, merge_threshold, match_threshold)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--merge-threshold",
        type=float,
        default=DEFAULT_MERGE_THRESHOLD,
        help="centroid similarity at/above which a pair would merge (default 0.85)",
    )
    parser.add_argument(
        "--match-threshold",
        type=float,
        default=DEFAULT_MATCH_THRESHOLD,
        help="centroid similarity at/above which a pair would sweep-match (default 0.75)",
    )
    parser.add_argument(
        "--dsn",
        default=settings.database_url,
        help="postgres DSN (defaults to SPEAKER_ID_DATABASE_URL)",
    )
    args = parser.parse_args()
    if not args.dsn:
        parser.error("no DSN: pass --dsn or set SPEAKER_ID_DATABASE_URL")
    print(asyncio.run(run(args.dsn, args.merge_threshold, args.match_threshold)))


if __name__ == "__main__":
    main()
