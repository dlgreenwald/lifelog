"""One-off Pass-2 rerun (classification, summary, todos, decisions) for #159.

Re-runs `summarize_partition` for every recording of every session since a
cutoff date, reusing the EXISTING partitions (Pass 1 / SPLIT_PROMPT is
unchanged, so boundaries stay stable), then updates recordings, todos,
decisions in place and re-ingests into meilisearch. Recording ids are
preserved (both save functions upsert).

Usage (inside the server container, which has DB + Ollama access):
    docker cp scripts/rerun_pass2.py lifelog-server-1:/tmp/
    docker compose exec server python /tmp/rerun_pass2.py 2026-12-04 [--dry-run]

temperature 0 throughout for a reproducible backfill.
"""

import asyncio
import sys
from datetime import datetime
from types import SimpleNamespace

from openai import OpenAI

from lifelog import database as db
from lifelog import ingest
from lifelog.pipeline import llm as llm_mod

CUTOFF = sys.argv[1] if len(sys.argv) > 1 else "2026-12-04"
DRY_RUN = "--dry-run" in sys.argv
ONLY_IDS: set[int] = set()
if "--ids" in sys.argv:
    ONLY_IDS = {int(x) for x in sys.argv[sys.argv.index("--ids") + 1].split(",")}

FETCH_SQL = """
    SELECT r.id, r.user_id, r.session_id, r.partition_index, r.category,
           r.title, r.transcript, r.speaker_segments, r.audio_filename,
           r.audio_range_start, r.audio_range_end, r.created_at, r.timestamp
    FROM recordings r
    JOIN sessions s ON s.id = r.session_id
    WHERE s.started_at >= $1
    ORDER BY r.session_id, r.partition_index, r.id
"""


def temp_zero_client(inner):
    def create(**kwargs):
        kwargs["temperature"] = 0
        return inner.chat.completions.create(**kwargs)

    completions = SimpleNamespace(create=create)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def build_segments(stored):
    """Shape stored speaker_segments for the LLM (resolved names preferred)."""
    segs = []
    for seg in stored or []:
        name = seg.get("speaker") or seg.get("raw_speaker") or "Unknown"
        segs.append(
            {
                "name": name,
                "start": float(seg.get("start", 0.0)),
                "end": float(seg.get("end", 0.0)),
                "text": seg.get("text", ""),
            }
        )
    return segs


UPDATE_SQL = """
    UPDATE recordings
    SET category = $1, title = $2, summary = $3, long_summary = $4,
        todos = $5::json, calendar = $6::json, notes = $7,
        conversation_changes = $8::json
    WHERE id = $9
"""


async def update_recording_row(row, result):
    """Direct, correctly-ordered update of only the LLM-derived fields.

    Bypasses save_session_recording's existing-row UPDATE, whose positional
    args bind to the wrong $N placeholders (pre-existing bug — see the
    split-hygiene PR fix). Recording ids and all other columns are preserved.
    """
    import json

    async with db.pool.acquire() as conn:
        await conn.execute(
            UPDATE_SQL,
            result.get("category"),
            result.get("title"),
            result.get("summary", ""),
            result.get("long_summary"),
            json.dumps(result.get("todos", [])),
            json.dumps(result.get("calendar", [])),
            result.get("notes", ""),
            json.dumps(result.get("conversation_changes", [])),
            row["id"],
        )
    return row["id"]


async def rerun_one(row, llm_context):
    stored_segments = row["speaker_segments"]
    if isinstance(stored_segments, str):
        import json

        stored_segments = json.loads(stored_segments)
    segs = build_segments(stored_segments)
    result = llm_mod.summarize_partition(segs, llm_context=llm_context)
    if DRY_RUN:
        return {
            "recording": row["id"],
            "partition": row["partition_index"],
            "old_category": row["category"],
            "new_category": result.get("category"),
            "old_title": row["title"],
            "new_title": result.get("title"),
            "todos": len(result.get("todos", [])),
            "decisions": len(result.get("decisions", [])),
            "summary": (result.get("summary") or "")[:140],
        }

    transcript = row["transcript"] or {"segments": []}
    rid = await update_recording_row(row, result)

    # save_todos is a plain INSERT loop — clear first to avoid duplicates
    async with db.pool.acquire() as conn:
        await conn.execute("DELETE FROM todos WHERE recording_id = $1", rid)
    valid_todos = [t for t in result.get("todos", []) if isinstance(t, dict) and t.get("task")]
    valid_decisions = [
        d for d in result.get("decisions", []) if isinstance(d, dict) and d.get("decision")
    ]
    if valid_todos:
        await db.save_todos(rid, row["user_id"], valid_todos)
    if valid_decisions:
        await db.save_decisions(rid, row["user_id"], valid_decisions)

    await ingest.ingest_recording(row["user_id"], rid)
    return {
        "recording": rid,
        "partition": row["partition_index"],
        "old_category": row["category"],
        "new_category": result.get("category"),
        "old_title": row["title"],
        "new_title": result.get("title"),
        "todos": len(valid_todos),
        "decisions": len(valid_decisions),
        "summary": (result.get("summary") or "")[:140],
    }


async def refresh_daily_summaries(rows):
    """Re-run the daily roll-up for every (user, date) touched by the rerun."""
    from datetime import timedelta

    from lifelog.pipeline.llm import summarize_day

    pairs = sorted({(r["user_id"], r["timestamp"].date()) for r in rows if r["timestamp"]})
    for uid, day in pairs:
        day_start = datetime.combine(day, datetime.min.time())
        day_end = day_start + timedelta(days=1)
        sessions = await db.get_sessions_by_date_range(uid, day_start, day_end)
        all_lines = []
        for s in sessions:
            for utt in await db.get_session_all_utterances(s["id"]):
                transcript = utt.get("transcript") or {}
                if isinstance(transcript, str):
                    import json

                    transcript = json.loads(transcript)
                for seg in transcript.get("segments", []):
                    text = (seg.get("text") or "").strip()
                    if text:
                        speaker = seg.get("speaker", "Unknown")
                        all_lines.append(f"[{s['started_at']}] {speaker}: {text}")
        if not all_lines:
            continue
        result = _chunked_daily(all_lines, llm_context="")
        await db.save_daily_summary(uid, day, result)
        print(f"daily summary refreshed: user {uid} {day} ({len(all_lines)} lines)")


DAILY_CHUNK_LINES = 350


def _chunked_daily(lines, llm_context):
    """Map-reduce daily summary: the deployed model truncates prompts at its
    context window (16384 tokens — verified), so a full busy day (~26k tokens)
    silently produces an empty/garbage daily_summary. Chunk, digest, combine."""
    from lifelog.pipeline.llm import summarize_day

    chunks = [lines[i:i + DAILY_CHUNK_LINES] for i in range(0, len(lines), DAILY_CHUNK_LINES)]
    if len(chunks) == 1:
        return summarize_day("\n".join(lines), llm_context=llm_context)
    digests = []
    for chunk in chunks:
        out = summarize_day("\n".join(chunk), llm_context=llm_context)
        digests.append(out.get("daily_summary") or "")
    combined = "\n\n---\n\n".join(f"Part {i+1}:\n{d}" for i, d in enumerate(digests) if d)
    final = summarize_day(combined, llm_context=llm_context)
    if not final.get("daily_summary"):
        final = {"daily_summary": combined}
    return final


async def main():
    llm_mod.client = temp_zero_client(
        OpenAI(
            base_url=llm_mod.settings.openai_base_url,
            api_key=llm_mod.settings.openai_api_key,
            timeout=300,
        )
    )
    await db.init_pool()
    cutoff = datetime.fromisoformat(CUTOFF)
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(FETCH_SQL, cutoff)
    if ONLY_IDS:
        rows = [r for r in rows if r["id"] in ONLY_IDS]
    print(f"{len(rows)} recordings since {CUTOFF}")

    contexts: dict[int, str] = {}
    changed = 0
    for row in rows:
        uid = row["user_id"]
        if uid not in contexts:
            s = await db.get_user_settings(uid)
            contexts[uid] = s.get("llm_context", "") if s else ""
        try:
            out = await rerun_one(row, contexts[uid])
        except Exception as exc:  # noqa: BLE001 - one-off script
            print(f"ERROR recording {row['id']}: {exc}")
            continue
        if out["old_category"] != out["new_category"]:
            changed += 1
            mark = "*"
        else:
            mark = " "
        print(
            f"{mark} r{out['recording']} p{out['partition']}: "
            f"{out['old_category']} -> {out['new_category']} | "
            f"todos={out['todos']} dec={out['decisions']} | {out['summary']!r}"
        )
    print(f"done; {changed}/{len(rows)} changed category")
    if not DRY_RUN:
        await refresh_daily_summaries(rows)


if __name__ == "__main__":
    asyncio.run(main())
