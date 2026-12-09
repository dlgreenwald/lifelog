"""Re-identify historical recordings against named enrolled speakers (CLI).

Targeted, manual version of the retroactive sweep (#185 discussion): for each
speaker NAME given, match the store's unclaimed per-recording embeddings
against that speaker's centroid and hook the matched recordings' speaker
labels to them. Never enrolls — if the name doesn't resolve to an enrolled
speaker, the tool errors out.

**No database changes until confirmed**: the default flow computes a read-only
preview (store dry-run: no absorb, no claim), prints it per speaker, and asks
for confirmation before writing anything. ``--dry-run`` stops there and never
writes; ``--yes`` skips the prompt for scripted runs.

When confirmed, per named speaker, reusing the live pipeline's machinery:
  1. ``match_stored_speaker(dry_run=False)`` — claims the unclaimed
     recording_embeddings rows and absorbs them into the centroid, exactly
     like the finalize-path sweep.
  2. ``_apply_stored_labels`` — rewrites the recordings' speaker_segments to
     the matched identity.
  3. Re-upserts the touched recordings into Meilisearch (the gap the
     finalize-path sweep still has).
  4. ``schedule_relabel_regen`` — queues recording + daily summary regen on
     the durable work queue.

Run inside the server container (needs SPEAKER_ID_URL + DB reachability):

    python -m lifelog.reidentify "Summer Greenwald" "Jennifer Greenwald"
    python -m lifelog.reidentify --dry-run "Felix Freeman"
    python -m lifelog.reidentify --yes --user-id 2 "Felix Freeman"

Re-running (after a confirmed apply) is safe: claimed embeddings are skipped
by the store, so a second pass only picks up rows that went unclaimed since.
"""

import argparse
import asyncio

from lifelog.database import get_speakers, init_pool
from lifelog.ingest import ingest_recording
from lifelog.pipeline.speaker_client import match_stored_speaker
from lifelog.worker import _apply_stored_labels, schedule_relabel_regen


def _resolve_speaker_ids(
    speakers: list[dict], names: list[str]
) -> tuple[dict[str, int], list[str]]:
    """Exact (case-insensitive) name -> id resolution; returns misses too."""
    by_name: dict[str, int] = {s["name"].strip().lower(): s["id"] for s in speakers}
    resolved: dict[str, int] = {}
    misses: list[str] = []
    for name in names:
        key = name.strip().lower()
        if key in by_name:
            resolved[name] = by_name[key]
        else:
            misses.append(name)
    return resolved, misses


def _preview_line(name: str, speaker_id: int, matches: list[dict]) -> str:
    if not matches:
        return (
            f"'{name}' (#{speaker_id}): 0 unclaimed embeddings match — nothing to do."
        )
    sims = [m["similarity"] for m in matches]
    recordings = {int(m["recording_id"]) for m in matches}
    return (
        f"'{name}' (#{speaker_id}): {len(matches)} unclaimed embedding(s) in "
        f"{len(recordings)} recording(s) would be claimed "
        f"(similarity {min(sims):.3f}..{max(sims):.3f})"
    )


def _confirm(prompt: str, assume_yes: bool) -> bool:
    """Interactive confirmation; --yes short-circuits (scripted runs)."""
    if assume_yes:
        return True
    answer = input(f"{prompt} [y/N] ")
    return answer.strip().lower() in ("y", "yes")


async def reidentify_speakers(
    user_id: int, names: list[str], assume_yes: bool = False, dry_run: bool = False
) -> str:
    """Run the targeted re-ID; returns a text report. Read-only when dry_run."""
    if not names:
        return "No speaker names given — nothing to do."

    speakers = await get_speakers(user_id)
    resolved, misses = _resolve_speaker_ids(speakers, names)

    lines: list[str] = []
    if misses:
        lines.append(f"SKIP (no enrolled speaker with that name): {', '.join(misses)}")

    user = {"id": user_id}
    # Phase 1 — read-only preview for every named speaker (no writes: the
    # store dry-run skips absorb/claim; nothing is relabeled/queued yet).
    previews = {
        name: await match_stored_speaker(user_id, speaker_id, dry_run=True)
        for name, speaker_id in resolved.items()
    }
    for name, speaker_id in resolved.items():
        lines.append(_preview_line(name, speaker_id, previews[name].get("matches", [])))

    write_pending = any(p.get("matches") for p in previews.values())
    if dry_run:
        lines.append("(dry run — no database changes were made)")
        return "\n".join(lines)
    if not write_pending:
        lines.append("Nothing to apply.")
        return "\n".join(lines)

    # Phase 2 — explicit confirmation before any write.
    total_matches = sum(len(p.get("matches", [])) for p in previews.values())
    if not _confirm(
        f"Claim {total_matches} embedding(s), relabel their recordings, and "
        "queue summary regeneration?",
        assume_yes,
    ):
        lines.append("Aborted — no database changes were made.")
        return "\n".join(lines)

    # Phase 3 — apply: claim + absorb, relabel, reindex, queue regen.
    for name, speaker_id in resolved.items():
        matches = previews[name].get("matches", [])
        if not matches:
            continue
        # Re-run WITHOUT dry_run: claims + absorbs. The candidate set is
        # recomputed server-side; in a single-user system the drift between
        # preview and apply is nil.
        result = await match_stored_speaker(user_id, speaker_id, dry_run=False)
        matches = result.get("matches", [])
        relabeled = await _apply_stored_labels(user, speaker_id, matches)
        # Distinct recordings that now carry this identity — reindex them so
        # search facets/text follow (the finalize-path sweep skips this; the
        # CLI closes that gap for the history it relabels).
        touched = sorted({int(m["recording_id"]) for m in matches})
        for recording_id in touched:
            await ingest_recording(user_id, recording_id)
        await schedule_relabel_regen(user, touched)
        lines.append(
            f"'{name}' (#{speaker_id}): {len(matches)} embedding(s) claimed, "
            f"{relabeled} recording(s) relabeled, reindexed + regen queued"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "names", nargs="+", help="enrolled speaker names to re-identify against"
    )
    parser.add_argument(
        "--user-id",
        type=int,
        default=None,
        help="owner of the speakers/embeddings (defaults to the only user)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview only — no database changes (no claim, relabel, reindex, or regen)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip the confirmation prompt (scripted runs); implies apply",
    )
    args = parser.parse_args()

    async def _run() -> str:
        await init_pool()
        try:
            user_id = args.user_id
            if user_id is None:
                from lifelog.database import pool

                async with pool.acquire() as conn:
                    rows = await conn.fetch("SELECT id FROM users")
                if len(rows) != 1:
                    parser.error(f"users table has {len(rows)} rows; pass --user-id")
                user_id = rows[0]["id"]
            return await reidentify_speakers(
                user_id, args.names, assume_yes=args.yes, dry_run=args.dry_run
            )
        finally:
            from lifelog.database import pool

            if pool is not None:
                await pool.close()

    print(asyncio.run(_run()))


if __name__ == "__main__":
    main()
