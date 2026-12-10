"""Background worker for encrypted upload and asynchronous transcription jobs."""

import asyncio
import base64
import hashlib
import json
import os
import time
from datetime import UTC, date, datetime, timedelta

import structlog

import lifelog.database as db
from lifelog import ingest
from lifelog.config import settings
from lifelog.crypto import audio_crypto
from lifelog.database import delete_utterance_chunks, get_utterance_chunks
from lifelog.instant_client import (
    close_session as instant_close_session,
)
from lifelog.instant_client import (
    feed_audio as instant_feed_audio,
)
from lifelog.instant_client import (
    open_session as instant_open_session,
)
from lifelog.instant_client import (
    wait_for_event as instant_wait_for_event,
)
from lifelog.pipeline.llm import (
    _coerce_summary_text,
    _degenerate_summary,
    detect_splits,
    summarize_day_short,
    summarize_partition,
)
from lifelog.pipeline.meaningfulness import classify_meaningfulness
from lifelog.pipeline.media import attach_media_runs, classify_media_dialogue
from lifelog.pipeline.speaker_client import match_stored_speaker

# Fixed Pass-2 result for media partitions: no LLM extraction on
# entertainment/audiobook/YouTube content (#159).
_MEDIA_LLM_RESULT = {
    "category": "not_meaningful",
    "title": "",
    "summary": (
        "Audio from a media or entertainment source; no conversation detected."
    ),
    "long_summary": "",
    "decisions": [],
    "todos": [],
    "calendar": [],
    "notes": [],
    "conversation_changes": [],
}
_MEDIA_BOUNDARY_REASON = "media: classifier MEDIA stretch"

# Ambient-drift backstop (#159): a partition the LLM calls meaningful but whose
# speech is both tiny and scattered is drifting out-of-room pickup.
AMBIENT_MIN_SPEECH_SECONDS = 40.0
AMBIENT_MAX_DENSITY = 0.20
_AMBIENT_LLM_RESULT = {
    "category": "not_meaningful",
    "title": "",
    "summary": "Overheard or ambient audio fragments; no sustained conversation.",
    "long_summary": "",
    "decisions": [],
    "todos": [],
    "calendar": [],
    "notes": "",
    "conversation_changes": [],
}

logger = structlog.get_logger()
# Naive datetime minimum — all postgres TIMESTAMP columns are naive (no tzinfo).
# Used as sort fallback; comparisons between naive datetimes are well-defined.
_NAIVE_MIN = datetime(1900, 1, 1)
POLL_INTERVAL = 60.0
CLEANUP_INTERVAL = 3600.0
MAX_RETRY_COUNT = 3
# A session whose TOTAL speech is under this is garbage — stray VAD
# fragments, not conversations. Discarded at finalize before any LLM work
# (no recordings, no Stage M, no summary queue items).
TINY_SESSION_DISCARD_SECONDS = 30.0
# Cap on consecutive finalize-time failures per session (#64/#113 backstop):
# finalize exceptions leave the job status 'done', so the job retry machinery
# never engages and the session would otherwise re-fire its LLM calls every
# poll cycle forever.
MAX_FINALIZE_ERRORS = 5
# Cap on work-queue item attempts (#210): a persistently failing item is
# dropped (with an error log) instead of retrying forever.
MAX_WORK_ATTEMPTS = 3

# Interim guard (#180): a date's combined transcript above this size skips the
# daily-summary regen — the chunked LLM pass is garbage at this scale and
# blocks finalize inline. Durable #180 design must handle these, not skip.
DAILY_SUMMARY_MAX_CHARS = 400_000


async def mark_daily_date_dirty(user_id: int, target_date) -> None:
    """Queue a daily-summary regen for (user, date) on the durable work queue (#210).

    Called by finalize for every finalized session and by the dashboard when a
    recording's category is manually reclassified — the not_meaningful filter
    includes/excludes that recording's content by category, so a reclassification
    must regenerate the affected date's summary.

    ``target_date`` may be a ``datetime``, a ``date``, or an ISO ``YYYY-MM-DD``
    string (the manual regeneration endpoint passes strings) — all normalize
    to ``date``; the reprocessor combines it with ``datetime``, which rejects
    strings.
    """
    if isinstance(target_date, datetime):
        target_date = target_date.date()
    elif isinstance(target_date, str):
        target_date = date.fromisoformat(target_date)
    await db.enqueue_work(user_id, "daily_regen", {"date": target_date.isoformat()})


# Minimum speaker-segment duration worth persisting/resolving (#161). Matches
# the speaker-id service's MIN_EMBEDDING_SECONDS floor: anything shorter gets
# a guaranteed 400 "no valid audio" and can never resolve or enroll.
MIN_SEGMENT_DURATION_SECONDS = 0.5

# Out-of-order utterance tracking: session_id -> highest processed utterance_id
_session_high_water: dict[int, int] = {}

# Per-session ordered queue for instant transcription.
# One worker task per session drains its queue in order, feeding audio to the
# WebSocket and waiting for transcripts before processing the next utterance.
# Key: session_id
_session_queues: dict[int, asyncio.Queue] = {}
_session_workers: dict[int, asyncio.Task] = {}
# (session_id, utterance_id) -> asyncio.Event for signaling worker completion
_session_item_events: dict[tuple[int, int], asyncio.Event] = {}
_last_cleanup: float = 0.0


async def _replay_untranscribed_live(
    session_id: int, user_id: int, timeout: float
) -> None:
    """Backfill transcripts for rows stored while instant was down.

    The device uploads per-utterance delta chunks and the live service is
    stateless per chunk, so each replayed row's event is THAT row's own
    transcript — backfill each row in place. Fail-open per row: a row that
    can't be replayed stays NULL and finalize still transcribes it.
    """
    rows = await db.get_untranscribed_live_utterances(session_id)
    if not rows:
        return
    secrets = await get_user_secret(user_id)
    if not secrets:
        logger.warning("instant_replay_no_user_secret", user_id=user_id)
        return
    fed = 0
    backfilled = 0
    for row in rows:
        try:
            audio = audio_crypto.decrypt_audio(
                row["audio_filename"],
                secrets["encryption_secret"],
                bytes(secrets["key_salt"]),
            )
            await instant_feed_audio(session_id, audio)
            event = await instant_wait_for_event(session_id, timeout=timeout)
            fed += 1
            if event and not event.get("is_silent") and event.get("segments"):
                await db.update_live_utterance_transcript(
                    row["id"],
                    {"segments": event["segments"]},
                )
                backfilled += 1
        except Exception:
            logger.exception(
                "instant_replay_row_error",
                session_id=session_id,
                row_id=row["id"],
            )
    logger.info(
        "instant_replay_done",
        session_id=session_id,
        fed=fed,
        total=len(rows),
        backfilled=backfilled,
    )


async def _session_worker(session_id: int) -> None:
    """Process session utterances one at a time.

    Serialized design: dequeue one item → feed audio → wait for transcription
    result → create DB row → repeat.  This guarantees the utt_id at result time
    is always the correct one for that audio.

    Error handling:
    - Feed error: reconnect and retry once; if it fails again, stop instant
      transcription for this session and log.  No quick fallback — utterances
      stay untranscribed until the finalize (full) pass produces them.
    - Transcription timeout (settings.instant_transcribe_timeout_seconds):
      retry the wait once; if it still times out, stop instant for the
      session.  No quick fallback — utterances stay untranscribed until
      finalize.
    - Queue empty for 300s: close the WebSocket and exit.  A new worker starts
      when the next utterance arrives.
    """
    queue = _session_queues.get(session_id)
    if queue is None:
        logger.warning("session_worker_no_queue", session_id=session_id)
        return
    logger.info("session_worker_started", session_id=session_id)

    transcription_timeout = float(settings.instant_transcribe_timeout_seconds)
    idle_timeout = 300.0
    # Once True this worker never touches the WebSocket again: every remaining
    # item is stored untranscribed and picked up by the finalize pass.
    instant_stopped = False
    # No-progress streaks (#198 family): device never signals "done", so a
    # session must also end on 5 minutes of consecutive silence, or 5 minutes
    # of an unchanged running transcript despite uploads. Both are driven by
    # DEVICE recording time so a backlogged upload burst cannot false-trigger.
    silent_since: datetime | None = None
    last_key: str | None = None
    unchanged_since: datetime | None = None

    # Never had a successful WS open? A transient startup failure (deploy
    # race: the server resolves `transcription-live` DNS before the live
    # service registers on the docker network) must not poison the whole
    # session — retry the open whenever new audio arrives. A mid-session
    # FEED failure (live model crash) keeps the degrade-forever behavior:
    # reopen would succeed even with a broken model.
    instant_never_opened = False
    try:
        await instant_open_session(session_id)
        instant_never_opened = False
    except Exception:
        logger.exception("session_worker_ws_open_error", session_id=session_id)
        instant_never_opened = True
        # Degrade to transcript-at-finalize for now; retried below per item.
        instant_stopped = True

    while True:
        # 1. Wait for next item (with idle timeout so we don't block forever).
        try:
            item = await asyncio.wait_for(queue.get(), timeout=idle_timeout)
        except TimeoutError:
            # Queue empty for 300s — close and exit.
            logger.info("session_worker_idle_timeout", session_id=session_id)
            break

        utt_id = item["utterance_id"]
        audio_opus = item["audio_opus"]
        utterance_time = item["utterance_timestamp"]
        audio_fn = item.get("audio_filename", "")
        voice_start_epoch = item.get("voice_start_epoch")
        voice_end_epoch = item.get("voice_end_epoch")
        done_event = item["done_event"]

        logger.info(
            "session_worker_dequeue",
            session_id=session_id,
            utterance_id=utt_id,
            audio_bytes=len(audio_opus),
        )

        hwm = _session_high_water.get(session_id, 0)
        if utt_id <= hwm:
            logger.warning(
                "utterance_skipped_below_high_water",
                session_id=session_id,
                utterance_id=utt_id,
                high_water=hwm,
            )
            done_event.set()
            queue.task_done()
            continue

        # 4. Create DB row with the transcript (or empty if degraded/silent).
        segments: list[dict] = []

        if instant_stopped and instant_never_opened:
            # Retry a never-successful open on every new utterance — cheap
            # (10s connect timeout, items arrive ~15s apart) and recovers the
            # deploy DNS race within one item.
            try:
                await instant_open_session(session_id)
                instant_stopped = False
                instant_never_opened = False
                logger.info(
                    "session_worker_instant_recovered",
                    session_id=session_id,
                    utterance_id=utt_id,
                )
                # Catch-up replay: the live service is stateless per chunk, so
                # audio stored while instant was down has NULL transcripts and
                # the dashboard's live merge misses it until finalize. Re-feed
                # those rows through the reopened WS and backfill their rows
                # now. (Finalize still produces the authoritative transcript.)
                try:
                    await _replay_untranscribed_live(
                        session_id,
                        item["user_id"],
                        timeout=transcription_timeout,
                    )
                except Exception:
                    logger.exception(
                        "session_worker_instant_replay_error",
                        session_id=session_id,
                    )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "session_worker_instant_reopen_retry",
                    session_id=session_id,
                    utterance_id=utt_id,
                )

        if not instant_stopped:
            # 2. Feed audio.  On failure, reconnect and retry once.
            feed_error = False
            try:
                await instant_feed_audio(session_id, audio_opus)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "session_worker_feed_error_retry",
                    session_id=session_id,
                    utterance_id=utt_id,
                )
                feed_error = True

            if feed_error:
                # Reconnect and retry once.
                try:
                    await instant_close_session(session_id)
                    await instant_open_session(session_id)
                    await instant_feed_audio(session_id, audio_opus)
                    feed_error = False
                except Exception:
                    logger.exception(
                        "session_worker_feed_error_giving_up",
                        session_id=session_id,
                        utterance_id=utt_id,
                    )

            if feed_error:
                # Instant is unavailable — stop it for this session.  No quick
                # fallback: the utterance stays untranscribed until finalize.
                instant_stopped = True
                logger.warning(
                    "session_worker_instant_stopped",
                    session_id=session_id,
                    utterance_id=utt_id,
                    reason="feed_error",
                )
                await instant_close_session(session_id)
            else:
                # 3. Wait for transcription result (30s timeout, one retry).
                event = await instant_wait_for_event(
                    session_id, timeout=transcription_timeout
                )
                if event is None:
                    event = await instant_wait_for_event(
                        session_id, timeout=transcription_timeout
                    )

                if event is None:
                    # No transcript after the retry — stop instant for this
                    # session and let finalize produce the transcript.
                    instant_stopped = True
                    logger.warning(
                        "session_worker_transcribe_timeout",
                        session_id=session_id,
                        utterance_id=utt_id,
                    )
                    await instant_close_session(session_id)
                elif event.get("is_silent"):
                    # Short/rejected chunk — row gets empty segments.
                    pass
                elif event.get("type") == "segment":
                    segments = event.get("segments", [])

        # ── No-progress detection ────────────────────────────────────────
        # The device never signals "done": a session ends when the upload
        # gap exceeds session_gap_minutes (process_utterance), OR when the
        # device keeps uploading but nothing changes — 5 minutes of
        # consecutive silent chunks, or 5 minutes of an unchanged running
        # transcript (transcription-live re-returns the full buffer per
        # chunk, so "no new text despite uploads" is detectable here).
        # Streaks run on DEVICE recording time, not wall clock, so a
        # backlogged upload burst cannot false-trigger.
        streak_limit = timedelta(minutes=settings.session_gap_minutes)
        no_progress_reason = None
        if not instant_stopped and isinstance(utterance_time, datetime):
            if event.get("is_silent"):
                if silent_since is None:
                    silent_since = utterance_time
                if utterance_time - silent_since >= streak_limit:
                    no_progress_reason = "silence"
            elif segments:
                key = hashlib.md5(
                    json.dumps([s.get("text") for s in segments]).encode()
                ).hexdigest()
                if key == last_key:
                    if unchanged_since is None:
                        unchanged_since = utterance_time
                    if utterance_time - unchanged_since >= streak_limit:
                        no_progress_reason = "unchanged_transcript"
                else:
                    last_key = key
                    unchanged_since = None
                silent_since = None

        if no_progress_reason:
            logger.warning(
                "session_worker_no_progress_end",
                session_id=session_id,
                reason=no_progress_reason,
                minutes=settings.session_gap_minutes,
            )
            done_event.set()
            queue.task_done()
            # Mirror the upload-gap path: drain pending items, close the WS,
            # end the session, queue the finalize. Do NOT cancel this worker
            # task from inside itself.
            _drain_session_queue(session_id, cancel_worker=False)
            await instant_close_session(session_id)
            _session_high_water.pop(session_id, None)
            await db.end_session(session_id)
            try:
                await _reprocess_session({"id": session_id})
            except Exception:
                logger.exception("session_queue_error", session_id=session_id)
            break

        try:
            # Live path: one row per chunk as the audio manifest, with only
            # the newest row carrying the transcript JSON (transcription-live
            # returns the full session buffer per chunk — storing it per row
            # duplicated it 88× over, session 3936, #198). Older rows keep
            # their audio_filename for the full-job audio assembly.
            row_id = await db.insert_live_utterance(
                session_id,
                utt_id,
                audio_fn,
                {"segments": segments},
                utterance_timestamp=utterance_time,
                voice_start_epoch=voice_start_epoch,
                voice_end_epoch=voice_end_epoch,
            )
            logger.info(
                "session_worker_row_inserted",
                session_id=session_id,
                utterance_id=utt_id,
                row_id=row_id,
                segment_count=len(segments),
            )
        except Exception:
            logger.exception(
                "session_worker_insert_error",
                session_id=session_id,
                utterance_id=utt_id,
            )

        _session_high_water[session_id] = max(
            _session_high_water.get(session_id, 0), utt_id
        )
        logger.info(
            "utterance_transcribed_in_session",
            session_id=session_id,
            utterance_id=utt_id,
            high_water=_session_high_water[session_id],
        )

        done_event.set()
        queue.task_done()

    await instant_close_session(session_id)


def _submit_to_session_queue(
    session_id: int,
    user_id: int,
    utterance_id: int,
    audio_opus: bytes,
    utterance_timestamp: datetime,
    language: str | None = None,
    audio_filename: str = "",
    voice_start_epoch: int | None = None,
    voice_end_epoch: int | None = None,
) -> tuple[dict, asyncio.Event]:
    """Submit an utterance to the session's ordered queue.

    Returns (item, done_event).  The done_event is set immediately after the
    item is queued (fire-and-forget from the caller's perspective).  The session
    worker drains the queue and handles all DB operations asynchronously.
    """
    if session_id not in _session_queues:
        _session_queues[session_id] = asyncio.Queue()
    queue = _session_queues[session_id]

    done_event = asyncio.Event()
    item = {
        "user_id": user_id,
        "utterance_id": utterance_id,
        "audio_opus": audio_opus,
        "utterance_timestamp": utterance_timestamp,
        "language": language,
        "done_event": done_event,
        "audio_filename": audio_filename,
        "voice_start_epoch": voice_start_epoch,
        "voice_end_epoch": voice_end_epoch,
    }
    queue.put_nowait(item)

    # Mark done immediately — process_utterance is fire-and-forget.
    done_event.set()

    # Start session worker if not already running.
    if session_id not in _session_workers or _session_workers[session_id].done():
        _session_workers[session_id] = asyncio.create_task(_session_worker(session_id))

    return item, done_event


def _drain_session_queue(session_id: int, cancel_worker: bool = True) -> None:
    """Drain and cancel all pending items in the session queue.

    Called synchronously from the worker loop when a session closes, so it runs
    in the worker loop's thread — cancel must work on the session worker task.
    Pass ``cancel_worker=False`` when calling from INSIDE the session worker
    itself (no-progress end): cancelling self mid-loop is both unnecessary and
    disruptive.
    """
    queue = _session_queues.pop(session_id, None)
    worker = _session_workers.pop(session_id, None)

    if queue:
        # Cancel all pending done_events so callers waiting on them are unblocked.
        while not queue.empty():
            try:
                item = queue.get_nowait()
                item["done_event"].set()
            except asyncio.QueueEmpty:
                break

    if worker and cancel_worker and not worker.done():
        worker.cancel()

    # Clean up any lingering item events for this session.
    for key in list(_session_item_events):
        if key[0] == session_id:
            del _session_item_events[key]


async def claim_utterance(user_id: int, utterance_id: int) -> bool:
    """Try to claim an utterance for processing. Returns True if claimed."""
    async with db.pool.acquire() as conn:
        result = await conn.execute(
            """INSERT INTO utterance_queue (user_id, utterance_id, status, started_at)
               VALUES ($1, $2, 'processing', NOW())
               ON CONFLICT (user_id, utterance_id) DO UPDATE
               SET status = 'processing', started_at = NOW()
               WHERE utterance_queue.status = 'pending'""",
            user_id,
            utterance_id,
        )
        # ON CONFLICT returns INSERT 0 1 if no pending row existed
        return result.split()[-1] != "0"


async def complete_utterance(user_id: int, utterance_id: int, recording_id: int | None):
    async with db.pool.acquire() as conn:
        await conn.execute(
            """UPDATE utterance_queue
               SET status = 'done', completed_at = NOW()
               WHERE user_id = $1 AND utterance_id = $2""",
            user_id,
            utterance_id,
        )
    logger.info(
        "utterance_complete",
        user_id=user_id,
        utterance_id=utterance_id,
        recording_id=recording_id,
    )


async def fail_utterance(user_id: int, utterance_id: int, error: str):
    """Mark an utterance as failed."""
    async with db.pool.acquire() as conn:
        await conn.execute(
            """UPDATE utterance_queue
               SET status = 'failed', error = $3, completed_at = NOW()
               WHERE user_id = $1 AND utterance_id = $2""",
            user_id,
            utterance_id,
            error,
        )
    logger.error(
        "utterance_failed", user_id=user_id, utterance_id=utterance_id, error=error
    )


async def get_pending_utterances() -> list[dict]:
    """Find utterances ready to process: queue entry with status 'pending'."""
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT user_id, utterance_id
               FROM utterance_queue
               WHERE status = 'pending'
               ORDER BY user_id, utterance_id"""
        )
        return [dict(row) for row in rows]


async def get_user_secret(user_id: int) -> dict | None:
    """Get user's encryption_secret and key_salt for audio encryption."""
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, encryption_secret, key_salt FROM users WHERE id = $1",
            user_id,
        )
        return dict(row) if row else None


async def process_utterance(user_id: int, utterance_id: int):
    """Encrypt audio and assign to a session for live transcription.

    Late-arrival containment: when the utterance timestamp falls inside an
    already ended/processed session's window (device upload lag), it is
    attached to that session and the session is scheduled for re-finalization
    after a debounce instead of creating a backdated session.
    """
    start = time.monotonic()
    logger.info("processing_utterance", user_id=user_id, utterance_id=utterance_id)
    # Claim immediately so the worker loop's batch poller doesn't race to claim the same utterance
    if not await claim_utterance(user_id, utterance_id):
        logger.info(
            "utterance_already_claimed", user_id=user_id, utterance_id=utterance_id
        )
        return
    chunks = await get_utterance_chunks(user_id, utterance_id)
    if not chunks:
        logger.warning("no_chunks_found", user_id=user_id, utterance_id=utterance_id)
        await fail_utterance(user_id, utterance_id, "no chunks found")
        return

    user_secrets = await get_user_secret(user_id)
    if not user_secrets:
        await fail_utterance(user_id, utterance_id, "user not found")
        return
    encryption_secret = user_secrets["encryption_secret"]
    key_salt = bytes(user_secrets["key_salt"])

    # Preserve original compressed audio bytes before encryption for instant transcription
    decrypted_chunks = [chunk["audio_bytes"] for chunk in chunks]

    audio_filenames = []
    for index, chunk in enumerate(chunks):
        filename = audio_crypto.encrypt_audio(
            chunk["audio_bytes"], encryption_secret, key_salt
        )
        audio_filenames.append(filename)
        if settings.verify_audio_writes:
            audio_crypto.decrypt_audio(filename, encryption_secret, key_salt)
        logger.debug(
            "chunk_encrypted", user_id=user_id, utterance_id=utterance_id, index=index
        )
    await delete_utterance_chunks(user_id, utterance_id)

    queue_entry = await db.get_utterance_queue_entry(user_id, utterance_id)
    utterance_time = (
        queue_entry["recorded_at"]
        if queue_entry and queue_entry.get("recorded_at")
        else queue_entry["created_at"]
        if queue_entry
        else datetime.now(UTC).replace(tzinfo=None)
    )
    audio_filename = audio_filenames[0] if audio_filenames else ""
    voice_start_epoch = queue_entry.get("voice_start_epoch") if queue_entry else None
    voice_end_epoch = queue_entry.get("voice_end_epoch") if queue_entry else None
    active_session = await db.get_active_session(user_id)
    if active_session:
        last_time = await db.get_last_utterance_time(active_session["id"])
        ref_time = last_time or active_session["started_at"]
        gap_minutes = (
            utterance_time - ref_time.replace(tzinfo=None)
        ).total_seconds() / 60
        if gap_minutes <= settings.session_gap_minutes:
            session_id = active_session["id"]
        else:
            # The active session would be left behind — before closing it,
            # check whether this utterance belongs to an earlier session.
            if await _attach_late_utterance(
                user_id,
                utterance_id,
                utterance_time,
                audio_filename,
                voice_start_epoch=voice_start_epoch,
                voice_end_epoch=voice_end_epoch,
            ):
                await complete_utterance(user_id, utterance_id, None)
                return
            _drain_session_queue(active_session["id"])
            await instant_close_session(active_session["id"])
            _session_high_water.pop(active_session["id"], None)
            await db.end_session(active_session["id"])
            try:
                await _reprocess_session(active_session)
            except Exception:
                logger.exception("session_queue_error", session_id=active_session["id"])
            session_id = await db.create_session(user_id, utterance_time)
    else:
        if await _attach_late_utterance(
            user_id,
            utterance_id,
            utterance_time,
            audio_filename,
            voice_start_epoch=voice_start_epoch,
            voice_end_epoch=voice_end_epoch,
        ):
            await complete_utterance(user_id, utterance_id, None)
            return
        session_id = await db.create_session(user_id, utterance_time)

    # ── Instant transcription: submit to ordered session queue ────────
    # Per-session queue ensures utterances are fed to the WebSocket in order.
    # The session worker processes one utterance at a time, waiting for the
    # transcript before feeding the next. Out-of-order utterances are dropped.
    # Silent utterances are marked on the item dict; we wait for the result
    # before deciding whether to store the utterance in the session.
    user_settings = await db.get_user_settings(user_id)
    language = user_settings.get("language", "auto") if user_settings else "auto"
    audio_opus = b"".join(decrypted_chunks)
    _submit_to_session_queue(
        session_id=session_id,
        user_id=user_id,
        utterance_id=utterance_id,
        audio_opus=audio_opus,
        utterance_timestamp=utterance_time,
        language=language,
        audio_filename=audio_filename,
        voice_start_epoch=voice_start_epoch,
        voice_end_epoch=voice_end_epoch,
    )
    logger.info(
        "utterance_queued_for_instant",
        session_id=session_id,
        utterance_id=utterance_id,
    )
    # Fire-and-forget: the session worker owns audio feeding, event draining,
    # and DB appending.  We do NOT wait here — doing so would block the HTTP
    # response and hold up the next upload from the device.  The worker sets
    # done_event after feeding audio (not after transcription), so waiting would
    # either see is_silent=True before the transcript arrived or hang forever
    # if the worker exited before setting the event.
    # The worker handles append_session_utterance / skip-silent internally.
    await complete_utterance(user_id, utterance_id, None)
    logger.info(
        "utterance_assigned_to_session",
        user_id=user_id,
        utterance_id=utterance_id,
        session_id=session_id,
        duration_s=time.monotonic() - start,
    )


async def _attach_late_utterance(
    user_id: int,
    utterance_id: int,
    utterance_time: datetime,
    audio_filename: str,
    voice_start_epoch: int | None = None,
    voice_end_epoch: int | None = None,
) -> bool:
    """Attach a late utterance to an ended/processed session whose window contains it.

    The target session is scheduled for re-finalization after
    ``LATE_ARRIVAL_DEBOUNCE_MINUTES``; the hourly reprocess loop re-queues its
    full jobs via ``reset_session_for_reprocessing`` once the deadline passes.
    Returns True when the utterance was attached.
    """
    candidate = await db.get_session_containing_time(user_id, utterance_time)
    if candidate is None:
        return False
    await db.append_session_utterance(
        candidate["id"],
        utterance_id,
        audio_filename,
        {},
        [],
        utterance_timestamp=utterance_time,
        voice_start_epoch=voice_start_epoch,
        voice_end_epoch=voice_end_epoch,
    )
    due = datetime.now(UTC).replace(tzinfo=None) + timedelta(
        minutes=settings.late_arrival_debounce_minutes
    )
    await db.schedule_session_refinalize(candidate["id"], due)
    logger.info(
        "late_utterance_attached",
        session_id=candidate["id"],
        utterance_id=utterance_id,
        refinalize_after=due.isoformat(),
    )
    return True


def _window_ranges(utterances: list[dict]) -> list[tuple[datetime, datetime]]:
    if not utterances:
        return []

    first = utterances[0]["created_at"].replace(tzinfo=None)
    last = utterances[-1]["created_at"].replace(tzinfo=None)
    duration = timedelta(minutes=max(1, settings.reprocess_chunk_minutes))
    count = max(1, int((last - first) / duration) + 1)
    windows = [
        (
            first + index * duration,
            min(first + (index + 1) * duration, last + timedelta(seconds=1)),
        )
        for index in range(count)
    ]
    # Skip windows with no utterances inside them
    return [
        w
        for w in windows
        if any(w[0] <= u["created_at"].replace(tzinfo=None) < w[1] for u in utterances)
    ]


async def _reprocess_session(session: dict):
    """Queue missing full transcription jobs for an ended session."""
    session_id = session["id"]
    # Resolve user_id if the caller only passed {"id": ...}
    user_id = session.get("user_id")
    if user_id is None:
        row = await db.pool.fetchrow(
            "SELECT user_id FROM sessions WHERE id = $1", session_id
        )
        if row is None:
            logger.warning("session_not_found", session_id=session_id)
            return
        user_id = row["user_id"]
    utterances = await db.get_session_all_utterances(session_id)
    if not utterances:
        logger.warning("session_no_utterances", session_id=session_id)
        await db.mark_session_processed(session_id)
        return
    # Sort by created_at (device recording time, not upload order) so chunk_index
    # reflects true chronological order even when device sends out of order.
    utterances.sort(key=lambda u: u.get("created_at") or _NAIVE_MIN)
    existing = await db.get_transcription_jobs(session_id)
    existing_by_chunk = {
        job.get("chunk_index"): job
        for job in existing
        if (job.get("job_type") or "full") == "full"
    }
    for chunk_index, (window_start, window_end) in enumerate(
        _window_ranges(utterances)
    ):
        job = existing_by_chunk.get(chunk_index)
        if job is not None:
            continue
        settings = await db.get_user_settings(session["user_id"])
        language = settings.get("language", "auto")
        await db.create_transcription_job(
            session_id, window_start, window_end, chunk_index, language=language
        )
        logger.info(
            "session_full_transcription_queued",
            session_id=session_id,
            chunk_index=chunk_index,
        )


async def _process_offline_session(session: dict) -> None:
    """Queue full transcription jobs for an ended offline session."""
    try:
        await _reprocess_session(session)
    except Exception:
        logger.exception("offline_session_process_error", session_id=session["id"])


def _shifted_segments(segments: list[dict], offset: float) -> list[dict]:
    shifted = []
    for segment in segments:
        item = dict(segment)
        if isinstance(item.get("start"), (int, float)):
            item["start"] += offset
        if isinstance(item.get("end"), (int, float)):
            item["end"] += offset
        # Word timestamps are chunk-relative (WhisperX operates on the chunk audio
        # array) and are never shifted by the transcription worker.  Shift them here
        # so the dashboard's word-level speaker resolution can match them against the
        # absolute-timebase diarization segments.
        if isinstance(item.get("words"), list):
            shifted_words = []
            for w in item["words"]:
                new_w = dict(w)
                if isinstance(new_w.get("start"), (int, float)):
                    new_w["start"] += offset
                if isinstance(new_w.get("end"), (int, float)):
                    new_w["end"] += offset
                shifted_words.append(new_w)
            item["words"] = shifted_words
        shifted.append(item)
    return shifted


def _partition_segments(
    segments: list[dict],
    gap_threshold_seconds: float = 300.0,
) -> list[list[dict]]:
    """Partition speaker_segments into groups separated by gaps >= gap_threshold_seconds.

    Returns a list of partitions, each a list of segments. Partition[0] is the
    first group of segments before any large gap. Partition[1+] are segments
    after each >=5-minute gap.
    """
    if not segments:
        return []
    sorted_segs = sorted(segments, key=lambda s: s.get("start", 0))
    partitions: list[list[dict]] = []
    current: list[dict] = []
    for seg in sorted_segs:
        if current:
            prev_end = current[-1].get("end", 0)
            gap = seg.get("start", 0) - prev_end
            if gap >= gap_threshold_seconds:
                # Gap found — start a new partition
                partitions.append(current)
                current = []
        current.append(seg)
    if current:
        partitions.append(current)
    return partitions


def _persist_partition_segments(
    partition: list[dict],
    user: dict,
) -> list[dict]:
    """Encrypt audio payloads and build persisted segment list for one partition.

    Sub-0.5 s segments are dropped at the source (#161): they are shorter than
    the speaker-id service's embedding floor (``AudioTooShortError`` → 400),
    so they can never resolve, enroll, or contribute usable audio preview —
    persisting them only recreates the too-short groups the retro-ID pass
    then skips forever.
    """
    import base64

    persisted = []
    for segment in partition:
        duration = float(segment.get("end", 0)) - float(segment.get("start", 0))
        if duration < MIN_SEGMENT_DURATION_SECONDS:
            logger.debug(
                "persist_skipped_short_segment",
                speaker=segment.get("speaker"),
                duration=round(duration, 3),
            )
            continue
        audio_payload = segment.get("audio")
        if audio_payload:
            try:
                audio_filename = audio_crypto.encrypt_audio(
                    base64.b64decode(audio_payload),
                    user["encryption_secret"],
                    bytes(user["key_salt"]),
                )
            except Exception:
                logger.warning("skipping_invalid_speaker_segment_audio", exc_info=True)
                continue
        else:
            audio_filename = ""
        seg: dict[str, object] = {
            "speaker": segment.get("speaker", "Unknown"),
            "start": segment.get("start", 0),
            "end": segment.get("end", 0),
            "text": segment.get("text", ""),
            "audio_filename": audio_filename,
        }
        if "chunk_idx" in segment:
            seg["chunk_idx"] = segment["chunk_idx"]
        persisted.append(seg)
    return persisted


def _named_from_persisted(persisted: list[dict]) -> list[dict]:
    """Build named segment list (for LLM) from persisted segments."""
    return [
        {
            "name": seg["speaker"],
            "start": seg["start"],
            "end": seg["end"],
            "text": seg["text"],
        }
        for seg in persisted
    ]


def _named_from_segments(segments: list[dict]) -> list[dict]:
    """Build named segment list (for LLM) directly from raw speaker segments.

    Applies the same sub-0.5 s drop as ``_persist_partition_segments`` so the
    LLM sees the same input shape it did before the media pass existed.
    """
    return [
        {
            "name": seg.get("speaker", "Unknown"),
            "start": seg.get("start", 0),
            "end": seg.get("end", 0),
            "text": seg.get("text", ""),
        }
        for seg in segments
        if float(seg.get("end", 0)) - float(seg.get("start", 0))
        >= MIN_SEGMENT_DURATION_SECONDS
    ]


def _offset_to_datetime(offset_seconds: float, base: datetime) -> datetime:
    """Convert an audio offset (seconds from session start) to an absolute datetime."""
    from datetime import timedelta

    return base + timedelta(seconds=offset_seconds)


_CATEGORY_ENUM = frozenset(
    {"work", "personal", "not_meaningful", "transcription_failed"}
)


def _normalize_category(value: object) -> str:
    """Coerce an LLM-provided category to the canonical enum (#88).

    The LLM occasionally misspells the enum (58 rows of 'not_meanful' were
    stored verbatim before this existed). Coerce non-strings, lowercase,
    strip, and map anything unknown to 'not_meaningful'.
    """
    if value is None:
        return "not_meaningful"
    if not isinstance(value, str):
        value = (
            "\n".join(str(item) for item in value)
            if isinstance(value, list)
            else str(value)
        )
    category = value.strip().lower()
    return category if category in _CATEGORY_ENUM else "not_meaningful"


def _normalise_summary(result: dict) -> dict:
    result = dict(result)
    summary = result.get("summary", "")
    if isinstance(summary, dict):
        result["summary"] = summary.get("summary", str(summary))
    elif isinstance(summary, list):
        result["summary"] = "\n".join(str(item) for item in summary)
    else:
        result["summary"] = str(summary)
    result["category"] = _normalize_category(result.get("category"))
    for key in ("todos", "calendar", "notes", "conversation_changes"):
        result.setdefault(key, [])
    return result


def _apply_topic_splits(
    flat_segments: list[dict], topic_splits: list[dict]
) -> list[list[dict]]:
    """Split a flat ordered segment list at LLM-detected topic boundaries.

    ``topic_splits`` is a list of ``{"at_seconds": float, "reason": str}`` from
    ``detect_splits()``, sorted ascending by ``at_seconds``.
    """
    if not topic_splits:
        return [flat_segments]

    # Collect all unique boundary timestamps (segment starts)
    split_times = sorted({s["at_seconds"] for s in topic_splits})

    partitions: list[list[dict]] = []
    current: list[dict] = []
    next_split_idx = 0

    for seg in flat_segments:
        seg_start = seg.get("start", 0)
        # Advance past any split boundaries this segment is at or past
        while (
            next_split_idx < len(split_times)
            and seg_start >= split_times[next_split_idx]
        ):
            if current:
                partitions.append(current)
                current = []
            next_split_idx += 1
        current.append(seg)

    if current:
        partitions.append(current)

    return partitions if partitions else [flat_segments]


# Partitions shorter than this are fragments of a real conversation (a stray
# segment or two) rather than a distinct recording; they get merged away.
MIN_PARTITION_SPAN_SECONDS = 30.0

# Mechanical (>=300s gap) boundaries within this distance of an LLM boundary
# are dropped in favour of the LLM entry.
BOUNDARY_DEDUPE_SECONDS = 5.0

_MECHANICAL_GAP_REASON = "mechanical: >=300s gap"


def _merge_boundaries(
    topic_splits: list[dict], gap_partition_starts: list[float]
) -> list[dict]:
    """Union of LLM topic splits and mechanical >=300s gap boundaries.

    Mechanical boundary times within BOUNDARY_DEDUPE_SECONDS of an LLM
    boundary are dropped in favour of the LLM entry, whose reason carries
    more information. The result is sorted ascending by ``at_seconds``.
    """
    merged = [dict(s) for s in topic_splits]
    for start in sorted(gap_partition_starts):
        near_llm = any(
            abs(start - float(s["at_seconds"])) <= BOUNDARY_DEDUPE_SECONDS
            for s in merged
        )
        if not near_llm:
            merged.append({"at_seconds": start, "reason": _MECHANICAL_GAP_REASON})
    merged.sort(key=lambda s: float(s["at_seconds"]))
    return merged


def _partition_speech_seconds(partition: list[dict]) -> float:
    return sum(float(s.get("end", 0)) - float(s.get("start", 0)) for s in partition)


def _merge_fragment_partitions(
    partitions: list[list[dict]],
) -> list[list[dict]]:
    """Merge partitions whose speech span is under MIN_PARTITION_SPAN_SECONDS.

    A fragment merges into the adjacent partition with the larger total
    speech duration (ties merge into the previous). Partitions are already
    time-ordered and non-overlapping, so concatenation in that direction
    keeps time order. Repeats until stable.
    """
    parts = [list(p) for p in partitions]
    changed = True
    while changed and len(parts) >= 2:
        changed = False
        for i, part in enumerate(parts):
            span = float(part[-1].get("end", 0)) - float(part[0].get("start", 0))
            if span >= MIN_PARTITION_SPAN_SECONDS:
                continue
            prev = parts[i - 1] if i > 0 else None
            nxt = parts[i + 1] if i + 1 < len(parts) else None
            if prev is not None and (
                nxt is None
                or _partition_speech_seconds(prev) >= _partition_speech_seconds(nxt)
            ):
                parts[i - 1] = prev + part
            else:
                parts[i + 1] = part + nxt
            del parts[i]
            changed = True
            break
    return parts


def _split_reason_before_partition(
    splits: list[dict], partition: list[dict]
) -> str | None:
    """Reason of the merged split that opened ``partition``, or None.

    The boundary time is the partition's first segment start: an exact
    ``at_seconds`` match wins; otherwise the nearest preceding boundary is
    the split that actually created this partition.
    """
    boundary = float(partition[0].get("start", 0))
    exact = [s for s in splits if float(s["at_seconds"]) == boundary]
    candidates = exact or [s for s in splits if float(s["at_seconds"]) < boundary]
    if not candidates:
        return None
    return max(candidates, key=lambda s: float(s["at_seconds"])).get("reason")


# Minimum audio duration for a segment to be eligible for centroid enrollment.
# Segments shorter than this are skipped. Additionally, any segment flagged
# with ``overlap_with`` (indicating time overlap with a different speaker)
# is always excluded, regardless of duration.
MIN_ENROLLMENT_AUDIO_SECONDS = 30.0


async def _reidentify_recording(user: dict, recording: dict) -> bool:
    """Resolve raw speaker labels to speaker entities and persist the result.

    Returns the set of NEWLY created voiceprint ids (a speaker was created) —
    the trigger for the retroactive stored-embedding match (#159).

    Two-pass per-(chunk_idx, raw_label) resolution:
    - Pass 1: try to resolve or enroll all groups. Enrollment requires >= 30s of
      eligible audio (non-overlap, above minimum duration).
    - Pass 2: retry groups that had no eligible audio in pass 1 using ALL their
      audio (including short segments). This lets newly-enrolled speakers from
      pass 1 resolve short-segment labels that belong to the same real person.
    """
    from lifelog.pipeline.speaker_client import (  # noqa: F401 - re-export
        match_stored_speaker,
        resolve_speaker,
    )

    raw_segments = recording.get("speaker_segments") or []
    # get_recording() strips speaker_segments before returning; fetch directly if missing.
    if not raw_segments:
        async with db.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT speaker_segments FROM recordings WHERE id = $1",
                recording["id"],
            )
            if row:
                raw_segments = row["speaker_segments"] or []

    # asyncpg may return JSONB as a string (especially if double-encoded)
    segments: list = raw_segments
    if isinstance(raw_segments, str):
        import json

        try:
            parsed = json.loads(raw_segments)
            # May still be a string if double-encoded: try again
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            segments = parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, ValueError, TypeError):
            segments = []
    if not segments:
        logger.info("recording_no_speaker_segments", recording_id=recording.get("id"))
        return set()

    # Group segments by (chunk_idx, raw_label). Each group is independently
    # enrolled or resolved — pyannote may over-split within a chunk, so
    # SPEAKER_01 and SPEAKER_02 in the same chunk are separate groups.
    items: list[dict] = []
    groups: dict[tuple[int, str], list[dict]] = {}
    for segment in segments:
        if isinstance(segment, str):
            import json

            try:
                segment = json.loads(segment)
            except (json.JSONDecodeError, ValueError):
                continue
        item = (
            dict(segment)
            if isinstance(segment, dict)
            else (segment.model_dump() if hasattr(segment, "model_dump") else segment)
        )
        if not isinstance(item, dict):
            continue
        chunk_idx = int(item.get("chunk_idx", -1))
        # Grouping key: the segment's ORIGINAL raw label when preserved
        # (raw_speaker), else its current label. Re-identification RESETS the
        # whole conversation to raw labels and re-resolves every group
        # (maintainer directive 2026-12-08) — including named segments whose
        # speaker was deleted or merged.
        raw = (
            item.get("raw_speaker")
            or item.get("speaker")
            or item.get("name")
            or "Unknown"
        )
        item["_chunk_idx"] = chunk_idx
        item["_raw_label"] = raw
        groups.setdefault((chunk_idx, raw), []).append(item)
        items.append(item)

    def _decrypt_group(audio_items: list[dict], user: dict) -> list[bytes]:
        audios = []
        for item in audio_items:
            filename = item.get("audio_filename")
            if not filename:
                continue
            try:
                audios.append(
                    audio_crypto.decrypt_audio(
                        filename,
                        user["encryption_secret"],
                        bytes(user["key_salt"]),
                    )
                )
            except Exception:
                logger.warning(
                    "skipping_corrupt_audio",
                    chunk_idx=item.get("_chunk_idx"),
                    raw=item.get("_raw_label"),
                    exc_info=True,
                )
        return audios

    def _group_weight(audio_items: list[dict]) -> float:
        """Duration weight for the centroid absorb: non-overlap audio, capped."""
        non_overlap = sum(
            float(item.get("end", 0)) - float(item.get("start", 0))
            for item in audio_items
            if not item.get("overlap_with")
        )
        return min(non_overlap, MIN_ENROLLMENT_AUDIO_SECONDS)

    def _enroll_eligible(audio_items: list[dict]) -> bool:
        """Enrollment needs >=30s of pooled non-overlap speech per channel.

        Device VAD fragments speech into short utterances; the quality bar is
        the *pooled* non-overlap duration of the diarization channel across the
        conversation, not a single contiguous segment (maintainer decision,
        #166 follow-up: diarization channel identity is the accumulation key).
        """
        return (
            sum(
                float(item.get("end", 0)) - float(item.get("start", 0))
                for item in audio_items
                if not item.get("overlap_with")
            )
            >= MIN_ENROLLMENT_AUDIO_SECONDS
        )

    async def _resolve_group(
        key: tuple[int, str],
        audio_items: list[dict],
        user: dict,
        labels: dict,
        recording_id: int,
    ) -> tuple[bool, int | None]:
        """Resolve one group against the voiceprint store (#162 contract).

        Eligible groups (>=30s pooled non-overlap speech on the channel) send
        ALL their non-overlap audio with enroll_eligible=True — the service
        embeds each chunk and averages them, so the enrolled/absorbed centroid
        pools the whole conversation's clean speech for that diarization
        channel. Non-eligible groups send the full group (overlap included)
        with enroll_eligible=False: they can match, but never enter the VP
        (maintainer policy — clips below the minimums don't touch the
        centroid).

        Returns ``(resolved, created_speaker_id)`` — a non-None id flags a NEW
        voiceprint enrollment, which is what justifies the retroactive
        stored-embedding match (#159: the unconditional per-finalize sweep
        re-embedded the entire unmatched corpus on every session).
        """
        non_overlap = [item for item in audio_items if not item.get("overlap_with")]
        pooled = sum(
            float(item.get("end", 0)) - float(item.get("start", 0))
            for item in non_overlap
        )
        if pooled >= MIN_ENROLLMENT_AUDIO_SECONDS:
            send_items = non_overlap
            enroll_eligible = True
        else:
            send_items = audio_items
            enroll_eligible = False
        audios = _decrypt_group(send_items, user)
        if not audios:
            return False, None
        try:
            result = await resolve_speaker(
                user_id=user["id"],
                audio_b64=[base64.b64encode(a).decode("ascii") for a in audios],
                weight=_group_weight(send_items),
                enroll_eligible=enroll_eligible,
                recording_id=recording_id,
                label_key=f"{key[0]}:{key[1]}",
                duration=pooled,
            )
            if result.get("matched") or result.get("created"):
                labels[key] = {
                    "speaker_id": result["speaker_id"],
                    "name": result["name"],
                }
                logger.info(
                    "speaker_resolved",
                    chunk_idx=key[0],
                    raw=key[1],
                    audio_count=len(audios),
                    matched=result["matched"],
                    created=result["created"],
                    eligible=enroll_eligible,
                    speaker_id=result["speaker_id"],
                    speaker_name=result["name"],
                    similarity=result.get("similarity"),
                )
                return True, (result["speaker_id"] if result.get("created") else None)
            # No match and not eligible — pass 2 may pool more audio
            return False, None
        except Exception:
            logger.exception("speaker_resolve_error", chunk_idx=key[0], raw=key[1])
            return False, None

    labels: dict[tuple[int, str], dict] = {}
    created_speaker_ids: set[int] = set()

    # ── Pass 1: resolve or enroll all groups that have eligible audio ─────
    skipped: list[tuple[int, str]] = []
    for key, group in groups.items():
        resolved, created_id = await _resolve_group(
            key, group, user, labels, recording["id"]
        )
        if created_id is not None:
            created_speaker_ids.add(created_id)
        if not resolved:
            skipped.append(key)

    # ── Pass 2: retry skipped groups with ALL non-overlap audio (resolve only) ─
    for key in skipped:
        group = groups[key]
        # Get all non-overlap audio for this group (no duration filter);
        # pass 2 resolves only — enrollment requires a single ≥30s segment.
        all_audio_items = [item for item in group if not item.get("overlap_with")]
        if not all_audio_items:
            continue
        audios = _decrypt_group(all_audio_items, user)
        if not audios:
            continue
        try:
            pooled = sum(
                float(item.get("end", 0)) - float(item.get("start", 0))
                for item in all_audio_items
            )
            result = await resolve_speaker(
                user_id=user["id"],
                audio_b64=[base64.b64encode(a).decode("ascii") for a in audios],
                weight=_group_weight(all_audio_items),
                enroll_eligible=False,
                recording_id=recording["id"],
                label_key=f"{key[0]}:{key[1]}",
                duration=pooled,
            )
            if result.get("matched"):
                labels[key] = {
                    "speaker_id": result["speaker_id"],
                    "name": result["name"],
                }
                logger.info(
                    "speaker_resolved_pass2",
                    chunk_idx=key[0],
                    raw=key[1],
                    audio_count=len(audios),
                    speaker_id=result["speaker_id"],
                    speaker_name=result["name"],
                    similarity=result.get("similarity"),
                )
        except Exception:
            logger.exception(
                "speaker_resolve_pass2_error", chunk_idx=key[0], raw=key[1]
            )

    # ── Persist resolved labels onto segments ─────────────────────────────────
    # Drop sub-0.5 s items so a re-identification pass cannot resurrect the
    # too-short segments the migration stripped (#161): re-persisting them
    # re-armed the 400-skip loop on every pass.
    updated = []
    for item in items:
        chunk_idx = item.get("_chunk_idx", -1)
        raw = item.get("_raw_label") or "Unknown"
        resolved = labels.get((chunk_idx, raw))
        item["raw_speaker"] = raw
        if resolved:
            item["speaker"] = resolved["name"]
            item["speaker_id"] = resolved["speaker_id"]
        duration = float(item.get("end", 0)) - float(item.get("start", 0))
        if duration < MIN_SEGMENT_DURATION_SECONDS:
            continue
        updated.append(item)
    await db.update_recording_speaker_data(recording["id"], updated)
    return created_speaker_ids


async def _finalize_completed_sessions() -> None:
    """Persist sessions after every required full job is complete.

    Two-pass LLM pipeline:
    1. Pass 1 — detect topic splits in the full conversation via ``detect_splits()``.
    2. Pass 2 — per-partition analysis via ``summarize_partition()``.

    Pre-filter (Python): skip LLM for solo-speaker recordings shorter than ~2
    minutes and for single-utterance recordings.
    """
    sessions = await db.get_sessions_for_finalization()
    for session in sessions:
        # Finalize-error backstop (#64/#113): finalize-time exceptions leave the
        # job status 'done' (the job retry machinery never engages), so a
        # persistently failing session would re-fire its LLM calls every poll.
        # Cap the attempts; mark_session_processed resets the counter on success.
        if (session.get("finalize_error_count") or 0) >= MAX_FINALIZE_ERRORS:
            logger.error(
                "session_finalize_error_limit_reached",
                session_id=session["id"],
                finalize_error_count=session["finalize_error_count"],
                hint="Manual intervention or a refinalize reset required",
            )
            continue
        # Check 5-min inactivity timeout before finalizing
        ended = await db.check_and_end_inactive_session(session["id"])
        if ended:
            logger.info(
                "session_ended_on_inactivity_before_finalize", session_id=session["id"]
            )
            try:
                await _reprocess_session(session)
            except Exception:
                logger.exception(
                    "inactivity_finalize_session_queue_error", session_id=session["id"]
                )
        # Fall through to finalization block below — check_and_end_inactive_session
        # only marks a session ended when it has truly been idle for
        # session_gap_minutes, so it's safe to finalize here too.
        try:
            jobs = await db.get_transcription_jobs(session["id"])
            full_jobs = [
                job for job in jobs if (job.get("job_type") or "full") == "full"
            ]
            if not full_jobs:
                logger.info(
                    "finalize_no_full_jobs",
                    session_id=session["id"],
                    total_jobs=len(jobs),
                    job_types=[job.get("job_type") for job in jobs],
                )
                continue
            pending_or_processing = [
                job
                for job in full_jobs
                if job.get("status") in {"pending", "processing"}
            ]
            if pending_or_processing:
                logger.info(
                    "finalize_waiting_for_jobs",
                    session_id=session["id"],
                    waiting_count=len(pending_or_processing),
                    pending_ids=[j["id"] for j in pending_or_processing],
                )
                continue
            # Write the full-job transcripts back to session_utterances
            # (maintainer directive 2026-12-08): the instant-stream text is
            # replaced by the final diarized/speaker-labeled transcript, and
            # offline uploads get their empty utterance transcripts filled —
            # this is the daily summary's input source for ALL sessions.
            done_jobs = [job for job in full_jobs if job.get("status") == "done"]
            first = min((job["window_start"] for job in done_jobs), default=None)
            transcript_segments = []
            for job in sorted(
                full_jobs, key=lambda j: j.get("window_start") or _NAIVE_MIN
            ):
                if job.get("status") != "done" or not job.get("result"):
                    continue
                offset = (job["window_start"] - first).total_seconds()
                transcript_segments.extend(
                    _shifted_segments(job["result"].get("segments", []), offset)
                )
            if transcript_segments:
                await db.update_session_utterances_transcript_by_session(
                    session["id"], {"segments": transcript_segments}
                )
            failed_jobs = [job for job in full_jobs if job.get("status") == "failed"]
            if failed_jobs:
                retry_count = session.get("retry_count") or 0
                if retry_count < MAX_RETRY_COUNT:
                    await db.reset_session_for_reprocessing(session["id"])
                    session["retry_count"] = retry_count + 1
                    logger.info(
                        "session_transcription_failed_retry_scheduled",
                        session_id=session["id"],
                        retry_count=retry_count + 1,
                        max_retries=MAX_RETRY_COUNT,
                    )
                    try:
                        await _reprocess_session(session)
                    except Exception:
                        logger.exception(
                            "session_reprocess_on_retry_error", session_id=session["id"]
                        )
                    # The session stays 'ended': the finalize loop revisits it
                    # (waiting for the re-queued job), then finalizes when the
                    # retry succeeds. Marking processed here would dead-end
                    # the session — nothing would ever finalize it.
                    continue
                # Terminal failure — save an error recording with the failure reason
                error_messages = (
                    "; ".join(
                        f"chunk {job.get('chunk_index')}: {job.get('error', 'unknown')}"
                        for job in failed_jobs
                        if job.get("error")
                    )
                    or "Transcription failed after maximum retries."
                )
                logger.warning(
                    "session_transcription_terminal_failure",
                    session_id=session["id"],
                    error=error_messages,
                )
                user = await get_user_secret(session["user_id"])
                session_start = session["started_at"]
                if session_start is None:
                    session_start = datetime.now(tz=UTC)
                await db.save_session_recording(
                    session["user_id"],
                    session["id"],
                    {"segments": []},
                    {
                        "summary": "Transcription failed — see notes.",
                        "todos": [],
                        "decisions": [],
                        "title": "",
                        "long_summary": "",
                        "notes": error_messages,
                    },
                    "",
                    speaker_segments=[],
                    session_timestamp=session_start,
                    category="transcription_failed",
                    created_at=session_start,
                )
                await db.mark_session_processed(session["id"])
                continue
            first = min(job["window_start"] for job in full_jobs)
            transcript_segments = []
            speaker_segments = []
            speaker_map = {}
            seen_windows: set[tuple] = set()
            import json as json_mod

            sorted_jobs = sorted(
                full_jobs,
                key=lambda item: (item.get("window_start") or _NAIVE_MIN, item["id"]),
            )

            for job in sorted_jobs:
                # Skip duplicate windows (same start/end from reprocess rescheduling)
                window = (job["window_start"], job["window_end"])
                if window in seen_windows:
                    continue
                seen_windows.add(window)
                result = job.get("result") or {}
                if isinstance(result, str):
                    result = json_mod.loads(result)
                offset = (job["window_start"] - first).total_seconds()
                chunk_idx = job.get("chunk_index", 0)
                transcript_segments.extend(
                    _shifted_segments(result.get("segments", []), offset)
                )
                for segment in result.get("speaker_segments", []):
                    item = dict(segment)
                    item.pop("audio_filename", None)
                    item["start"] = float(item.get("start", 0)) + offset
                    item["end"] = float(item.get("end", 0)) + offset
                    item["chunk_idx"] = chunk_idx
                    speaker_segments.append(item)
                speaker_map.update(result.get("speaker_map", {}))
            speaker_segments.sort(key=lambda item: item.get("start", 0))

            if not speaker_segments:
                logger.warning(
                    "session_no_speaker_segments",
                    session_id=session["id"],
                )
                await db.mark_session_processed(session["id"])
                continue

            user = await get_user_secret(session["user_id"])
            settings_row = await db.get_user_settings(session["user_id"])
            llm_context = settings_row.get("llm_context", "")
            audio_files = await db.get_recording_audio_filenames(session["id"])
            session_start = session["started_at"]
            if session_start is None:
                session_start = datetime.now(tz=UTC)

            # ── Tiny-session discard: total speech under 30 s is garbage ──
            # A stray VAD fragment ("I need the ID bottom.", 1.9 s) is not
            # worth a recording, a Stage-M call, or a summary queue item —
            # discard before any of that work happens. The mechanical
            # density gates would reject it anyway, but this also skips the
            # GPU job's downstream cost and keeps the dashboard clean.
            speech_seconds = max(
                _partition_speech_seconds(transcript_segments),
                _partition_speech_seconds(speaker_segments),
            )
            if speech_seconds < TINY_SESSION_DISCARD_SECONDS:
                logger.info(
                    "session_discarded_tiny",
                    session_id=session["id"],
                    speech_seconds=round(speech_seconds, 1),
                    threshold=TINY_SESSION_DISCARD_SECONDS,
                )
                await db.mark_session_processed(session["id"])
                continue

            # ── Pre-filter: solo speaker + short OR single utterance → skip LLM ──
            unique_speakers = {seg.get("speaker") for seg in speaker_segments}
            duration = (
                speaker_segments[-1]["end"] - speaker_segments[0]["start"]
                if len(speaker_segments) >= 2
                else 0.0
            )
            is_solo = len(unique_speakers) <= 1
            is_short = duration < 120.0  # 2 minutes

            if is_solo and is_short:
                logger.info(
                    "session_skipped_solo_short",
                    session_id=session["id"],
                    speakers=len(unique_speakers),
                    duration_s=duration,
                )
                await db.mark_session_processed(session["id"])
                continue

            # ── Pass A: windowed MEDIA/DIALOGUE classification (#159 two-pass) ──
            # Never raises: classifier errors default the whole session to
            # DIALOGUE (today's behaviour) inside classify_media_dialogue.
            # NOSPLIT (uploaded conversations, sessions.offline=true): the
            # user chose the file — the whole thing becomes ONE recording
            # (no media pass, no topic splits, no media partitions).
            if session.get("offline"):
                logger.info(
                    "nosplit_session_single_partition", session_id=session["id"]
                )
                dialogue_named = _named_from_segments(speaker_segments)
                topic_splits = []
                merged_splits = []
                media_pass = None
                final_partitions = [speaker_segments]
                media_partition_indices = set()
                all_media = False
            else:
                media_pass = await asyncio.to_thread(
                    classify_media_dialogue,
                    speaker_segments,
                    llm_context=llm_context,
                )
                dialogue_segments = media_pass["dialogue_segments"]
                logger.info(
                    "media_stretch_map",
                    session_id=session["id"],
                    runs=media_pass["runs"],
                    seams=media_pass["seams"],
                )

                # ── Pass 1 (Pass B): topic splits on dialogue-only stretches ──
                # Media stretches are excluded so LLM splits and the mechanical
                # >=300s gap boundaries never fire inside audiobook/podcast/YouTube
                # content; media runs are merged back into adjacent partitions
                # afterwards.
                all_media = not dialogue_segments and bool(media_pass["media_runs"])
                if all_media:
                    # Entire session is media (audiobook/podcast/YouTube): skip the
                    # LLM entirely and record it as junk — Pass 2 otherwise misreads
                    # narration content as a work/personal conversation.
                    logger.info(
                        "all_media_session_skip_llm",
                        session_id=session["id"],
                        media_runs=len(media_pass["media_runs"]),
                    )
                    topic_splits = []
                    merged_splits = []
                    final_partitions, media_partition_indices = attach_media_runs(
                        [], media_pass["media_runs"]
                    )
                else:
                    dialogue_named = _named_from_segments(dialogue_segments)
                    splits_result = await asyncio.to_thread(
                        detect_splits, dialogue_named, llm_context=llm_context
                    )
                    topic_splits = splits_result.get("topic_splits", [])
                    logger.info(
                        "split_detection_complete",
                        session_id=session["id"],
                        splits=len(topic_splits),
                    )

                    # ── Build final partitions: union of LLM splits and >=300s gaps ──
                    gap_partitions = _partition_segments(dialogue_segments)
                    mechanical_starts = [p[0]["start"] for p in gap_partitions[1:]]
                    merged_splits = _merge_boundaries(topic_splits, mechanical_starts)
                    dialogue_partitions = _merge_fragment_partitions(
                        _apply_topic_splits(dialogue_segments, merged_splits)
                    )
                    # Media stretches become their OWN not_meaningful partitions at
                    # every media<->dialogue seam; short runs still merge into the
                    # neighbor (fragment-guard semantics).
                    final_partitions, media_partition_indices = attach_media_runs(
                        dialogue_partitions, media_pass["media_runs"]
                    )
            media_runs_count = (
                len(media_pass["media_runs"]) if media_pass is not None else 0
            )
            logger.info(
                "partitions_built",
                session_id=session["id"],
                llm_splits=len(topic_splits),
                mechanical_boundaries=len(merged_splits) - len(topic_splits),
                media_runs=media_runs_count,
                partition_count=len(final_partitions),
            )

            # ── Pass 2: per-partition summarization ──
            async def _save_todos(recording_id: int, uid: int, todos: list) -> None:
                valid = [t for t in todos if isinstance(t, dict) and t.get("task")]
                if valid:
                    try:
                        await db.save_todos(recording_id, uid, valid)
                    except Exception:  # noqa: BLE001
                        logger.warning("todos_save_failed", recording_id=recording_id)

            async def _save_decisions(
                recording_id: int, uid: int, decisions: list
            ) -> None:
                valid = [
                    d for d in decisions if isinstance(d, dict) and d.get("decision")
                ]
                if valid:
                    try:
                        await db.save_decisions(recording_id, uid, valid)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "decisions_save_failed", recording_id=recording_id
                        )

            # If we're splitting, delete any existing recordings for this session first.
            # This replaces the old session-level (partition_index=-1) recording with
            # fresh split recordings rather than leaving a stale partial record.
            # A single final partition keeps its stable recording id, but any
            # leftover partition rows from a previous split must go.
            if len(final_partitions) > 1:
                deleted = await db.delete_session_recordings(session["id"])
                logger.info(
                    "split_recordings_replaced",
                    session_id=session["id"],
                    deleted_count=deleted,
                    new_partition_count=len(final_partitions),
                )
            else:
                deleted = await db.delete_stale_partition_recordings(session["id"])
                if deleted:
                    logger.info(
                        "stale_partition_recordings_removed",
                        session_id=session["id"],
                        deleted_count=deleted,
                    )

            # Only non-junk partitions pay for speaker re-ID: a Stage-M,
            # ambient-backstop, or media-rejected `not_meaningful` partition
            # holds no user voice worth enrolling (ambient drift, podcast /
            # audiobook hosts), so embedding it burns ECAPA CPU for nothing
            # and risks enrolling non-user speakers into voiceprints.
            reid_recording_ids: list[int] = []
            for part_idx, partition in enumerate(final_partitions):
                persisted_part = _persist_partition_segments(partition, user)
                named_part = _named_from_persisted(persisted_part)

                is_media = part_idx in media_partition_indices
                prev_is_media = (
                    part_idx > 0 and (part_idx - 1) in media_partition_indices
                )
                next_is_media = (part_idx + 1) in media_partition_indices

                # Media seams carry their own audit reason; the split-reason
                # lookup only knows about LLM/mechanical boundaries, which can
                # be misleading on either side of a media partition.
                if is_media:
                    split_reason_before = (
                        _MEDIA_BOUNDARY_REASON if part_idx > 0 else None
                    )
                    split_reason_after = (
                        _MEDIA_BOUNDARY_REASON
                        if part_idx + 1 < len(final_partitions)
                        else None
                    )
                else:
                    if prev_is_media:
                        split_reason_before = _MEDIA_BOUNDARY_REASON
                    elif part_idx > 0:
                        split_reason_before = _split_reason_before_partition(
                            merged_splits, partition
                        )
                    else:
                        split_reason_before = None
                    if next_is_media:
                        split_reason_after = _MEDIA_BOUNDARY_REASON
                    elif part_idx + 1 < len(final_partitions):
                        split_reason_after = _split_reason_before_partition(
                            merged_splits, final_partitions[part_idx + 1]
                        )
                    else:
                        split_reason_after = None

                if is_media:
                    # Media partition: fixed not_meaningful result — no
                    # summary/todo/decision LLM extraction on media content.
                    llm_result = _MEDIA_LLM_RESULT
                elif not all_media:
                    # Stage M gates Pass 2: drifting pickup never pays for a
                    # summarization call (#159).
                    m = await asyncio.to_thread(
                        classify_meaningfulness, named_part, llm_context=llm_context
                    )
                    if not m["meaningful"]:
                        logger.warning(
                            "meaningfulness_rejected",
                            session_id=session["id"],
                            partition=part_idx,
                            gates=m["gates"],
                            speech_seconds=round(m["speech_seconds"]),
                            span_seconds=round(m["span_seconds"]),
                            density=round(m["density"], 2),
                            uptake=m["uptake_exchanges"],
                            bits=m["new_information_bits"],
                        )
                        llm_result = {
                            **_AMBIENT_LLM_RESULT,
                            "notes": (
                                "auto-classified not_meaningful: "
                                f"{m['speech_seconds']:.0f}s of speech across a "
                                f"{m['span_seconds']:.0f}s span "
                                f"({m['density']:.0%} density); "
                                f"gates={m['gates']}"
                            ),
                        }
                    else:
                        llm_result = await asyncio.to_thread(
                            summarize_partition,
                            named_part,
                            llm_context=llm_context,
                        )
                else:
                    # all-media session keeps the preset not_meaningful result
                    llm_result = _MEDIA_LLM_RESULT
                category = _normalize_category(llm_result.get("category"))

                # Ambient-drift backstop: the LLM's category loses to computed
                # speech density when the partition is both tiny and scattered.
                if category in ("personal", "work"):
                    speech = _partition_speech_seconds(partition)
                    span = float(partition[-1].get("end", 0)) - float(
                        partition[0].get("start", 0)
                    )
                    density = speech / span if span > 0 else 1.0
                    if (
                        speech < AMBIENT_MIN_SPEECH_SECONDS
                        and density < AMBIENT_MAX_DENSITY
                    ):
                        logger.warning(
                            "ambient_sparse_override",
                            session_id=session["id"],
                            partition=part_idx,
                            llm_category=category,
                            speech_seconds=round(speech),
                            span_seconds=round(span),
                            density=round(density, 2),
                        )
                        llm_result = {
                            **_AMBIENT_LLM_RESULT,
                            "notes": (
                                "auto-classified not_meaningful: "
                                f"{speech:.0f}s of speech across a {span:.0f}s span "
                                f"({density:.0%} density)"
                            ),
                        }
                        category = "not_meaningful"

                # Filter transcript segments to only include those within this partition's
                # time range, so each partition recording gets only the relevant transcript.
                part_start = partition[0]["start"]
                part_end = partition[-1]["end"]
                part_transcript = [
                    seg
                    for seg in transcript_segments
                    if float(seg["start"]) < part_end and float(seg["end"]) > part_start
                ]

                if part_idx == 0:
                    # Session-level recording (partition_index=0 via session_id match)
                    recording_id = await db.save_session_recording(
                        session["user_id"],
                        session["id"],
                        {"segments": part_transcript},
                        llm_result,
                        audio_files[0] if audio_files else "",
                        speaker_segments=persisted_part,
                        session_timestamp=session_start,
                        category=category,
                        created_at=session_start,
                        title=llm_result.get("title"),
                        long_summary=llm_result.get("long_summary"),
                        split_reason_before=split_reason_before,
                        split_reason_after=split_reason_after,
                    )
                    await _save_todos(
                        recording_id, session["user_id"], llm_result.get("todos", [])
                    )
                    await _save_decisions(
                        recording_id,
                        session["user_id"],
                        llm_result.get("decisions", []),
                    )
                    await ingest.ingest_recording(session["user_id"], recording_id)
                    logger.info(
                        "session_finalized",
                        session_id=session["id"],
                        recording_id=recording_id,
                        category=category,
                        partition_index=0,
                        partition_count=len(final_partitions),
                    )
                else:
                    # Gap/LLM-split partition recording
                    partition_offset = partition[0]["start"]
                    # Rebase both the diarization (speaker_segments) and the filtered
                    # transcript segments so they start from 0 in this partition's frame.
                    rebased_diar = [
                        {
                            **seg,
                            "start": seg["start"] - partition_offset,
                            "end": seg["end"] - partition_offset,
                        }
                        for seg in persisted_part
                    ]
                    rebased_transcript = [
                        {
                            **seg,
                            "start": float(seg["start"]) - partition_offset,
                            "end": float(seg["end"]) - partition_offset,
                        }
                        for seg in part_transcript
                    ]
                    audio_range_start = _offset_to_datetime(
                        partition_offset, session_start
                    )
                    audio_range_end = _offset_to_datetime(
                        partition[-1]["end"], session_start
                    )
                    recording_id = await db.save_partition_recording(
                        session["user_id"],
                        session["id"],
                        part_idx,
                        {"segments": rebased_transcript},
                        llm_result,
                        audio_files[0] if audio_files else "",
                        rebased_diar,
                        audio_range_start,
                        audio_range_end,
                        category=category,
                        title=llm_result.get("title"),
                        long_summary=llm_result.get("long_summary"),
                        split_reason_before=split_reason_before,
                        split_reason_after=split_reason_after,
                    )
                    await _save_todos(
                        recording_id, session["user_id"], llm_result.get("todos", [])
                    )
                    await _save_decisions(
                        recording_id,
                        session["user_id"],
                        llm_result.get("decisions", []),
                    )
                    await ingest.ingest_recording(session["user_id"], recording_id)
                    logger.info(
                        "partition_recording_saved",
                        session_id=session["id"],
                        partition_idx=part_idx,
                        recording_id=recording_id,
                        category=category,
                    )

                if category != "not_meaningful":
                    reid_recording_ids.append(recording_id)

            if not final_partitions:
                # A session with utterances that produced zero recordings is
                # a "hollow session": invisible on the dashboard, and its
                # content is unattributable in the two-pass daily summary.
                # Usually a finalize bug — make it loud rather than silently
                # accumulating rows (129 hollow sessions accumulated during
                # the pre-#180 era before anyone noticed).
                logger.warning(
                    "session_finalized_zero_recordings",
                    session_id=session["id"],
                    user_id=session["user_id"],
                )

            await db.mark_session_processed(session["id"])

            # ── Speaker re-identification ──
            # Re-ID only the current session's recordings. The corpus-wide
            # unknown-speaker sweep is the O(n²) trap (#159): it used to
            # re-embed every unmatched recording in the user's history on
            # EVERY finalize, and since unmatched stays unmatched (the
            # enrollment bar is rarely met), the backlog only grew. Instead,
            # when this session enrolled a NEW voiceprint, match the STORED
            # per-recording embeddings against it — pure vector math, no
            # audio, no re-embedding.
            # reid_recording_ids already excludes not_meaningful partitions:
            # junk audio never reaches ECAPA and its hosts never become
            # enrollable speakers.
            enrolled_speaker_ids: set[int] = set()
            for rid in reid_recording_ids:
                recording = await db.get_recording(user["id"], rid)
                if recording:
                    enrolled_speaker_ids |= await _reidentify_recording(user, recording)
            if enrolled_speaker_ids:
                applied = 0
                for speaker_id in enrolled_speaker_ids:
                    result = await match_stored_speaker(user["id"], speaker_id)
                    applied += await _apply_stored_labels(
                        user, speaker_id, result.get("matches", [])
                    )
                logger.info(
                    "retroactive_stored_match",
                    session_id=session["id"],
                    enrolled_speakers=len(enrolled_speaker_ids),
                    recordings_relabelled=applied,
                )

            # ── Daily summary ──
            # Durable queue (#210): enqueue the date's regen; the work-queue
            # loop claims and regenerates it off the finalize path. Inline
            # per-finalize regen serialized the loop behind minutes of
            # chunked LLM calls (#180).
            try:
                await mark_daily_date_dirty(session["user_id"], session["started_at"])
            except Exception:
                logger.exception("daily_summary_dirty_error", session_id=session["id"])

        except Exception:
            logger.exception("session_finalize_error", session_id=session["id"])
            try:
                errors = await db.increment_session_finalize_error(session["id"])
                logger.warning(
                    "session_finalize_error_counted",
                    session_id=session["id"],
                    finalize_error_count=errors,
                    max=MAX_FINALIZE_ERRORS,
                )
            except Exception:
                logger.exception("session_finalize_error_count_error")


async def _apply_stored_labels(user: dict, speaker_id: int, matches: list[dict]) -> int:
    """Relabel recordings from stored-embedding matches (#159).

    Each match carries (recording_id, label_key) where label_key is
    "chunk_idx:raw_label"; segments with that key adopt the resolved speaker
    identity. Returns the number of recordings updated.
    """
    if not matches:
        return 0
    by_recording: dict[int, list[dict]] = {}
    for match in matches:
        by_recording.setdefault(int(match["recording_id"]), []).append(match)
    updated_recordings = 0
    updated_ids: list[int] = []
    for recording_id, rec_matches in by_recording.items():
        recording = await db.get_recording(user["id"], recording_id)
        segments = (recording or {}).get("speaker_segments")
        if not segments:
            async with db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT speaker_segments FROM recordings WHERE id = $1",
                    recording_id,
                )
            segments = row["speaker_segments"] if row else []
        if isinstance(segments, str):
            import json

            segments = json.loads(segments)
        if not segments:
            continue
        changed = False
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            key = (
                f"{seg.get('_chunk_idx', -1)}:"
                f"{seg.get('raw_speaker') or seg.get('speaker') or 'Unknown'}"
            )
            for match in rec_matches:
                if match["label_key"] == key:
                    seg["speaker"] = match["name"]
                    seg["speaker_id"] = speaker_id
                    changed = True
                    break
        if changed:
            await db.update_recording_speaker_data(recording_id, segments)
            updated_recordings += 1
            updated_ids.append(recording_id)
    if updated_ids:
        # Relabelled recordings' partition summaries (and their dates' daily
        # summaries) are stale — queue regeneration on the work queue (#210).
        # On the finalize path these recordings were finalized seconds ago;
        # queue dedup + the consumer's category/summary_edited skips make the
        # redundant enqueue cheap, so no finalize/relabel special-casing.
        try:
            await schedule_relabel_regen(user, updated_ids)
        except Exception:
            logger.exception("summary_regen_schedule_error", speaker_id=speaker_id)
    return updated_recordings


async def _cleanup_user_audio(user_id: int) -> None:
    """Enforce audio_retention_days and audio_storage_limit_gb for one user."""
    # Age-based cleanup: delete the FILES and CLEAR the DB references so
    # playback degrades explicitly instead of 404ing on missing files (#174).
    if settings.audio_retention_days > 0:
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            days=settings.audio_retention_days
        )
        async with db.pool.acquire() as conn:
            old_sessions = await conn.fetch(
                "SELECT id FROM sessions WHERE user_id = $1 AND created_at < $2",
                user_id,
                cutoff,
            )
        for session in old_sessions:
            files = await db.get_audio_files_for_session(session["id"])
            for fname in files:
                audio_crypto.delete_audio(fname)
            await db.clear_session_audio_refs(session["id"])
            await db.delete_session_utterances(session["id"])
            logger.info(
                "cleanup_age_deleted_session",
                user_id=user_id,
                session_id=session["id"],
                file_count=len(files),
            )
    # Storage-quota cleanup
    if settings.audio_storage_limit_gb > 0:
        limit_bytes = settings.audio_storage_limit_gb * 1024 * 1024 * 1024
        files = await db.get_audio_files_for_user(user_id)
        total = sum(size for _, size in files)
        if total <= limit_bytes:
            return
        recordings = await db.get_oldest_session_recordings(user_id)
        for rec in recordings:
            if total <= limit_bytes:
                break
            files_to_delete = await db.get_audio_files_for_session(rec["session_id"])
            for fname in files_to_delete:
                if audio_crypto.delete_audio(fname):
                    file_size = next((size for f, size in files if f == fname), 0)
                    total -= file_size
                    logger.info(
                        "cleanup_quota_deleted_file",
                        user_id=user_id,
                        filename=fname,
                        size=file_size,
                        remaining=total,
                    )


DANGLING_AUDIO_GRACE_HOURS = 48


async def _cleanup_dangling_audio_files() -> None:
    """Delete audio files on disk that no DB row references anymore.

    Sources of danglers: server restarts mid-queue (drained items' files),
    the #198 transcript-dedupe repair (per-chunk manifest rows removed while
    their files remained), and crashed uploads. A 48h grace period spares
    in-flight uploads whose rows haven't been written yet (#174)."""
    referenced = await db.get_all_referenced_audio_filenames()
    storage = audio_crypto.storage_path
    cutoff = time.time() - DANGLING_AUDIO_GRACE_HOURS * 3600
    deleted = 0
    for fname in os.listdir(storage):
        if not fname.endswith(".enc") or fname in referenced:
            continue
        path = os.path.join(storage, fname)
        try:
            if os.path.getmtime(path) >= cutoff:
                continue  # in-flight — grace period
            os.remove(path)
            deleted += 1
        except OSError:
            continue
    if deleted:
        logger.info(
            "dangling_audio_files_deleted",
            count=deleted,
            grace_hours=DANGLING_AUDIO_GRACE_HOURS,
        )


async def _cleanup_audio() -> None:
    """Enforce audio_retention_days and audio_storage_limit_gb per user, and
    purge dangling audio files."""
    await _cleanup_dangling_audio_files()
    if settings.audio_retention_days == 0 and settings.audio_storage_limit_gb == 0:
        return
    async with db.pool.acquire() as conn:
        # users' key column is `id` (#213: "user_id" never existed — the
        # per-user retention sweep silently no-oped on every pass).
        rows = await conn.fetch("SELECT DISTINCT id AS user_id FROM users")
    for row in rows:
        try:
            await _cleanup_user_audio(row["user_id"])
        except Exception:
            logger.exception("user_audio_cleanup_error", user_id=row["user_id"])


async def worker_loop():
    """Poll uploads, end idle sessions, and orchestrate full jobs."""
    logger.info("worker_started", poll_interval=POLL_INTERVAL)
    while True:
        try:
            for utterance in await get_pending_utterances():
                if not await claim_utterance(
                    utterance["user_id"], utterance["utterance_id"]
                ):
                    continue
                try:
                    await process_utterance(
                        utterance["user_id"], utterance["utterance_id"]
                    )
                except Exception as exc:
                    logger.exception(
                        "utterance_processing_error",
                        user_id=utterance["user_id"],
                        utterance_id=utterance["utterance_id"],
                    )
                    await fail_utterance(
                        utterance["user_id"], utterance["utterance_id"], str(exc)
                    )
            try:
                for session in await db.get_idle_active_sessions(
                    settings.session_gap_minutes
                ):
                    _drain_session_queue(session["id"])
                    await instant_close_session(session["id"])
                    _session_high_water.pop(session["id"], None)
                    await db.end_session(session["id"])
                    try:
                        await _reprocess_session(session)
                    except Exception:
                        logger.exception(
                            "idle_session_queue_error", session_id=session["id"]
                        )
            except Exception:
                logger.exception("idle_sessions_end_error")
            # Offline sessions (uploads, firmware bursts): once ended, the
            # session-recovery sweep queues their full jobs and the unified
            # core finalize below handles them — no separate offline
            # finalizer (retired 2026-12-08; the mark-processed-then-spawn
            # lifecycle it served is gone: duration-stamped uploads create
            # already-ended sessions).
            try:
                await _finalize_completed_sessions()
            except Exception:
                logger.exception("completed_sessions_finalize_error")
            # Periodic audio cleanup (storage limits + age limits)
            global _last_cleanup
            now = time.monotonic()
            if now - _last_cleanup >= CLEANUP_INTERVAL:
                _last_cleanup = now
                try:
                    await _cleanup_audio()
                except Exception:
                    logger.exception("cleanup_audio_error")
        except Exception:
            logger.exception("worker_poll_error")
        await asyncio.sleep(POLL_INTERVAL)


async def _session_recovery_sweep() -> None:
    """Re-queue bare-ended sessions + fire refinalize debounces.

    Bare-ended = 'ended' with no full transcription jobs: crash recovery
    between ended-marking and job creation, dashboard manual-reprocess resets,
    and empty sessions (mark-processed guard runs inside _reprocess_session).
    Sessions WITH full jobs are the finalize path's business and are never
    selected (#177).

    Late-arrival containment: sessions with an expired ``refinalize_after``
    deadline are reset so their full jobs are re-queued from scratch, folding
    the late-attached utterances into a fresh transcription + finalize pass.
    """
    sessions = await db.get_sessions_for_reprocessing()
    logger.debug(
        "session_recovery_sweep",
        session_count=len(sessions),
        session_ids=[s["id"] for s in sessions] if sessions else [],
    )
    for session in sessions:
        logger.debug(
            "session_recovery_session_start",
            session_id=session["id"],
            user_id=session["user_id"],
            started=session["started_at"],
        )
        try:
            await _reprocess_session(session)
        except Exception:
            logger.exception("session_reprocess_error", session_id=session["id"])

    for session in await db.get_sessions_due_for_refinalize():
        logger.info(
            "session_refinalize_due",
            session_id=session["id"],
            user_id=session["user_id"],
        )
        try:
            await db.reset_session_for_reprocessing(session["id"])
        except Exception:
            logger.exception("session_refinalize_error", session_id=session["id"])


async def session_recovery_loop():
    """Periodically recover sessions: re-queue bare-ended ones, fire
    refinalize debounces (late-arriving utterances)."""
    interval = settings.session_recovery_interval_minutes * 60
    logger.info(
        "session_recovery_loop_started",
        interval=settings.session_recovery_interval_minutes * 60,
    )

    while True:
        await asyncio.sleep(interval)

        try:
            await _session_recovery_sweep()
        except Exception:
            logger.exception("session_recovery_loop_error")


# ── Durable work queue: speaker-relabel summary regen (#210) ────────


async def schedule_relabel_regen(user: dict, recording_ids: list[int]) -> None:
    """Queue summary regeneration after speaker relabels (#210).

    Speaker renames/merges/deletes/re-identification rewrite recording
    labels, so each affected recording's partition summary (title/summary/
    long_summary) and each affected date's daily summary are stale. Enqueue
    one ``summary_regen`` per recording plus one ``daily_regen`` per distinct
    recording date; the work-queue loop regenerates them off the request
    path. Empty/falsy ids are ignored.
    """
    ids = [int(rid) for rid in recording_ids if rid]
    if not ids:
        return
    for recording_id in ids:
        await db.enqueue_work(
            user["id"], "summary_regen", {"recording_id": recording_id}
        )
    dates: dict[int, date] = await db.get_recording_dates(user["id"], ids)
    for recording_date in sorted(set(dates.values())):
        await db.enqueue_work(
            user["id"], "daily_regen", {"date": recording_date.isoformat()}
        )
    logger.info(
        "summary_regen_scheduled",
        user_id=user["id"],
        recordings=len(ids),
        dates=len(set(dates.values())),
    )


async def _process_summary_regen(user_id: int, recording_id: int) -> None:
    """Regenerate one recording's partition summary from its stored segments.

    Rebuilds the same named-segment shape finalize's Pass 2 feeds
    ``summarize_partition`` and persists ONLY the summary fields — the
    relabel is a text refresh, so todos/decisions/category are left as the
    original finalize pass wrote them (they reference stable ids, not the
    display name the relabel changed).
    """
    rec = await db.get_recording(user_id, recording_id)
    if not rec or rec.get("category") == "not_meaningful" or rec.get("summary_edited"):
        logger.info(
            "summary_regen_skipped",
            user_id=user_id,
            recording_id=recording_id,
            category=(rec or {}).get("category"),
            summary_edited=bool((rec or {}).get("summary_edited")),
        )
        return
    segments = rec.get("speaker_segments") or []
    if isinstance(segments, str):
        segments = json.loads(segments)
    if not segments:
        # No segments to summarize from — a regen here would overwrite the
        # recording's summary with summarize_partition's empty default.
        logger.info(
            "summary_regen_no_segments", user_id=user_id, recording_id=recording_id
        )
        return
    named_segments = _named_from_segments(segments)
    settings_row = await db.get_user_settings(user_id)
    llm_context = settings_row.get("llm_context", "")
    result = await asyncio.to_thread(
        summarize_partition, named_segments, llm_context=llm_context
    )
    await db.update_recording_summary_text(
        recording_id,
        result["summary"],
        result.get("long_summary"),
        result.get("title"),
    )
    logger.info("summary_regen_completed", user_id=user_id, recording_id=recording_id)


async def _process_work_item(item: dict) -> None:
    """Run one claimed work-queue item; complete, reschedule, or drop it.

    Attempts are capped at MAX_WORK_ATTEMPTS: a persistently failing item is
    dropped with an error log instead of retrying forever.
    """
    work_id = item["id"]
    kind = item.get("kind")
    user_id = item["user_id"]
    payload = item.get("payload") or {}
    attempts = item.get("attempts") or 0
    try:
        if kind == "summary_regen":
            await _process_summary_regen(user_id, int(payload["recording_id"]))
        elif kind == "daily_regen":
            target_date = date.fromisoformat(payload["date"])
            settings_row = await db.get_user_settings(user_id)
            llm_context = settings_row.get("llm_context", "")
            await _daily_reprocess_user(user_id, target_date, llm_context=llm_context)
        else:
            # Unknown kind is a producer/consumer mismatch — complete it so
            # it can never become a poison pill.
            logger.error("work_queue_unknown_kind", work_id=work_id, kind=kind)
        await db.complete_work(work_id)
    except Exception:
        if attempts >= MAX_WORK_ATTEMPTS:
            logger.exception(
                "work_queue_item_dropped",
                work_id=work_id,
                kind=kind,
                attempts=attempts,
            )
            await db.drop_work(work_id)
        else:
            logger.warning(
                "work_queue_item_rescheduled",
                work_id=work_id,
                kind=kind,
                attempts=attempts,
                exc_info=True,
            )
            await db.reschedule_work(work_id)


async def _work_queue_loop() -> None:
    """Poll the durable work queue and process due items (#210).

    Consumes ``summary_regen`` (speaker-relabel summary refresh) and
    ``daily_regen`` (daily-summary regeneration, formerly the in-memory
    dirty-date set) items enqueued by finalize, the dashboard, and the
    speaker mutation routes.

    Drains continuously while work remains: each LLM call already yields to
    the event loop, so re-claiming immediately after a batch keeps the GPU
    saturated instead of idling out the full poll interval between batches
    (the saw-tooth pattern that doubled drain time). The poll-interval sleep
    only happens once the claim comes back empty.
    """
    logger.info("work_queue_loop_started", poll_interval=POLL_INTERVAL)
    while True:
        try:
            claimed = await db.claim_due_work(limit=10, lease_minutes=10)
            if claimed:
                for item in claimed:
                    await _process_work_item(item)
                # Queue not drained — immediately look for more.
                continue
        except Exception:
            logger.exception("work_queue_loop_error")
        await asyncio.sleep(POLL_INTERVAL)


# ── Daily reprocessing ─────────────────────────────────────────────


async def _daily_reprocess_user(user_id: int, target_date=None, llm_context: str = ""):
    """Generate a daily summary from the day's dashboard-visible recordings.

    The input is EXACTLY what the dashboard shows: the day's work/personal
    recordings (get_recordings_by_date — not_meaningful and other junk are
    excluded by that query's construction, #88), each contributing its
    speaker-resolved transcript. Two passes follow: one summarize call per
    class, so Work and Personal cannot bleed together; an empty class writes
    "No X conversations recorded today." without an LLM call.

    Args:
        user_id: The user to summarize for.
        target_date: A date object or datetime. If None, uses yesterday.
    """
    from datetime import timedelta

    from lifelog.pipeline.llm import summarize_day

    if target_date is None:
        now = datetime.now(UTC)
        target_date = (now - timedelta(days=1)).date()
    elif isinstance(target_date, datetime):
        target_date = target_date.date()

    tz = await db.get_user_timezone(user_id)
    recordings = await db.get_recordings_by_date(user_id, target_date.isoformat(), tz)
    if not recordings:
        logger.info(
            "daily_reprocess_no_recordings",
            user_id=user_id,
            target_date=str(target_date),
        )
        return

    # Bucket by recording category — the partition IS the classification,
    # so no onset mapping and no spillover: a recording contributes exactly
    # the transcript the dashboard displays for it. Speaker names come from
    # speaker_segments (resolved — renames propagate) rather than the raw
    # transcript labels.
    category_lines: dict[str, list[str]] = {"work": [], "personal": []}
    for rec in recordings:
        category = (rec.get("category") or "").lower()
        if category not in category_lines:
            continue
        lines = []
        for seg in rec.get("speaker_segments") or []:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            name = seg.get("speaker") or seg.get("name") or ""
            lines.append(f"{name}: {text}" if name else text)
        if lines:
            category_lines[category].append("\n".join(lines))

    total = sum(len(v) for v in category_lines.values())
    if not total:
        logger.info(
            "daily_reprocess_no_transcripts",
            user_id=user_id,
            target_date=str(target_date),
        )
        return

    logger.info(
        "daily_reprocess_combining",
        user_id=user_id,
        recording_count=len(recordings),
        work_chars=len(category_lines["work"]),
        personal_chars=len(category_lines["personal"]),
    )

    section_titles = {"work": "Work", "personal": "Personal"}
    sections: dict[str, str] = {}
    for cat, section in section_titles.items():
        combined = "\n\n".join(category_lines[cat])
        if not combined.strip():
            sections[section] = f"No {section} conversations recorded today."
            continue
        # Interim oversize guard (#180): a clock-skew monster recording can
        # exceed the cap; the 40k-char chunk loop produces 2-char garbage at
        # ~8 s per chunk for tens of minutes. Skip the OVERSIZED CLASS rather
        # than the whole summary.
        if len(combined) > DAILY_SUMMARY_MAX_CHARS:
            logger.warning(
                "daily_summary_section_skipped_oversized",
                user_id=user_id,
                target_date=str(target_date),
                section=section,
                char_count=len(combined),
                limit=DAILY_SUMMARY_MAX_CHARS,
            )
            sections[section] = f"{section} summary skipped — oversized transcript."
            continue

        result = await asyncio.to_thread(
            summarize_day, combined, llm_context=llm_context, section_hint=cat
        )
        ds = result.get("daily_summary", "")
        other = "Personal" if cat == "work" else "Work"
        if isinstance(ds, dict):
            value = _coerce_summary_text(ds.get(section))
            if not value:
                # Single-class input mislabeled into the other key — keep the
                # content rather than reporting the class as empty.
                value = _coerce_summary_text(ds.get(other))
        else:
            value = _coerce_summary_text(ds)
        sections[section] = value or f"No {cat} conversations recorded today."

    # Short topic overview (1-3 sentences) for the day-heading tooltip — a
    # separate small LLM call over the section summaries, not a collapse of
    # the long text.
    short_summary = ""
    if any(not _degenerate_summary(v) for v in sections.values()):
        try:
            short_summary = await asyncio.to_thread(
                summarize_day_short, sections, llm_context=llm_context
            )
        except Exception:
            logger.exception("daily_summary_short_failed", target_date=str(target_date))
            short_summary = ""

    # Store daily summary (overwrites existing)
    await db.save_daily_summary(
        user_id,
        target_date,
        {"daily_summary": sections, "short_summary": short_summary},
    )

    logger.info(
        "daily_summary_created",
        user_id=user_id,
        target_date=str(target_date),
        work_chars=len(sections["Work"]),
        personal_chars=len(sections["Personal"]),
        short_chars=len(short_summary),
    )
