import os
import subprocess
import tempfile
from datetime import date as _date
from datetime import timedelta
from zoneinfo import ZoneInfo

import structlog


def _sanitize(value: str) -> str:
    """Escape log injection chars from user-supplied strings."""
    if not isinstance(value, str):
        return value
    return value.replace("%", "%%").replace("${", "${").replace("\n", "\\n")


from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from lifelog import ingest
from lifelog import search as search_module
from lifelog.auth import validate_oidc_token
from lifelog.crypto import audio_crypto
from lifelog.database import (
    create_decision,
    create_todo,
    delete_decision,
    delete_recording,
    delete_todo,
    end_session,
    get_active_session_recording,
    get_daily_summary,
    get_decision_owner,
    get_decision_recording_id,
    get_decisions,
    get_decisions_for_recording,
    get_photos_for_recording,
    get_queue_status,
    get_recording,
    get_recording_session_date,
    get_recordings_by_date,
    get_session_user_id,
    get_speaker_preview_recordings,
    get_speakers,
    get_todo_owner,
    get_todo_recording_id,
    get_todos,
    get_todos_for_date,
    get_todos_for_recording,
    get_unknown_speakers,
    get_user_settings,
    reset_session_for_reprocessing,
    save_user_settings,
    update_decision_archive,
    update_recording_category,
    update_recording_notes,
    update_recording_summary,
    update_todo_completion,
)
from lifelog.models import CreateDecision, CreateTodo, UserSettings
from lifelog.validation import validate_llm_context
from lifelog.worker import (
    _reidentify_recording,
    mark_daily_date_dirty,
    schedule_relabel_regen,
)

logger = structlog.get_logger()


def _normalize_recording(rec: dict) -> dict:
    """Ensure summary is a string — LLM may return {"summary": "..."} instead of "..."."""
    summary = rec.get("summary")
    if isinstance(summary, dict):
        rec["summary"] = summary.get("summary", str(summary))
    elif isinstance(summary, str) and summary.startswith("{"):
        try:
            import json

            parsed = json.loads(summary)
            if isinstance(parsed, dict):
                rec["summary"] = parsed.get("summary", str(parsed))
        except (json.JSONDecodeError, ValueError):
            pass
    return rec


def _resolve_transcript_speaker_labels(rec: dict, speaker_segments: list) -> None:
    """Apply resolved speaker names to transcript.segments and their word-level labels in-place.

    speaker_segments has ~95 diarization segments covering the whole recording.
    transcript.segments has ~458 fine-grained ASR word-level segments.
    A diarization segment's [start, end] range spans multiple transcript segments.

    Strategy: for each transcript segment, check if any of its words' timestamps
    fall inside a diarization segment's [start, end] range. If so, inherit that
    diarization segment's resolved speaker name for both the segment-level and
    word-level speaker fields.
    """
    import json

    # Build diarization segment list with resolved name and time range.
    diar_segments: list[tuple[float, float, str, int | None]] = []
    for seg in speaker_segments:
        if not isinstance(seg, dict):
            continue
        try:
            start = float(seg.get("start", 0))
            end = float(seg.get("end", 0))
        except (ValueError, TypeError):
            continue
        resolved_name = seg.get("speaker") or seg.get("name")
        speaker_id = seg.get("speaker_id")
        if resolved_name:
            diar_segments.append((start, end, resolved_name, speaker_id))

    if not diar_segments:
        return

    transcript = rec.get("transcript")
    if isinstance(transcript, str):
        try:
            transcript = json.loads(transcript)
        except (json.JSONDecodeError, ValueError):
            transcript = None
        else:
            # Write the parsed dict back so the resolved labels persist in the
            # returned object and are serialized correctly by FastAPI.
            rec["transcript"] = transcript
    if not isinstance(transcript, dict) or not isinstance(
        transcript.get("segments"), list
    ):
        return

    def resolve_speaker_label(
        start: float, end: float
    ) -> tuple[str | None, int | None]:
        """Find which diarization segment covers [start, end], return (resolved_name, speaker_id)."""
        for diar_start, diar_end, name, speaker_id in diar_segments:
            if diar_start <= start <= diar_end or diar_start <= end <= diar_end:
                return name, speaker_id
        return None, None

    for seg in transcript["segments"]:
        if not isinstance(seg, dict):
            continue
        try:
            seg_start = float(seg.get("start", 0))
            seg_end = float(seg.get("end", 0))
        except (ValueError, TypeError):
            continue

        resolved, speaker_id = resolve_speaker_label(seg_start, seg_end)
        if resolved:
            # Preserve the raw SPEAKER_NN label: the search index was built
            # from the stored (raw) transcript, so the frontend needs it to
            # map _matchesPosition offsets back onto segments.
            if "raw_speaker" not in seg:
                seg["raw_speaker"] = seg.get("speaker")
            seg["speaker"] = resolved
            if speaker_id is not None:
                seg["speaker_id"] = speaker_id
            # Also resolve per-word speaker labels.
            words = seg.get("words")
            if isinstance(words, list):
                for word_entry in words:
                    if isinstance(word_entry, dict):
                        try:
                            w_start = float(word_entry.get("start", 0))
                            w_end = float(word_entry.get("end", 0))
                        except (ValueError, TypeError):
                            continue
                        word_resolved, word_speaker_id = resolve_speaker_label(
                            w_start, w_end
                        )
                        if word_resolved:
                            word_entry["speaker"] = word_resolved
                            if word_speaker_id is not None:
                                word_entry["speaker_id"] = word_speaker_id


router = APIRouter()


@router.get("/calendar/{year}/{month}")
async def get_calendar(
    year: int, month: int, user: dict = Depends(validate_oidc_token)
):
    """Get calendar data for a month (days with recordings)."""
    logger.debug("calendar_request", user_id=user["id"], year=year, month=month)

    from lifelog.database import pool

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DATE(timestamp AT TIME ZONE 'UTC' AT TIME ZONE $4) as date, COUNT(*) as count
            FROM recordings
            WHERE user_id = $1
              AND EXTRACT(YEAR FROM timestamp AT TIME ZONE 'UTC' AT TIME ZONE $4) = $2
              AND EXTRACT(MONTH FROM timestamp AT TIME ZONE 'UTC' AT TIME ZONE $4) = $3
            GROUP BY date
            ORDER BY date
        """,
            user["id"],
            year,
            month,
            user["tz"],
        )
        return {"dates": [dict(row) for row in rows]}


@router.get("/recordings/{date}")
async def get_day_recordings(
    date: str,
    user: dict = Depends(validate_oidc_token),
    category: str | None = None,
):
    """Get all recordings for a specific day (YYYY-MM-DD).

    Optional query param: category (personal, work, not_meaningful).
    """
    logger.debug(
        "day_recordings_request",
        user_id=user["id"],
        date=_sanitize(date) if date else None,
        category=_sanitize(category) if category else None,
    )
    recordings = await get_recordings_by_date(
        user["id"], date, user["tz"], category=category
    )
    logger.debug(
        "recordings_found",
        count=len(recordings),
        date=_sanitize(date) if date else None,
    )
    return {"recordings": [_normalize_recording(r) for r in recordings]}


@router.get("/recording/{recording_id}")
async def get_recording_detail(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Get full recording details including speakers and segments."""
    logger.debug(
        "recording_detail_request", user_id=user["id"], recording_id=recording_id
    )
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        logger.warning(
            "recording_not_found", recording_id=recording_id, user_id=user["id"]
        )
        raise HTTPException(status_code=404, detail="Recording not found")

    # Resolve SPEAKER_XX labels in transcript using speaker_segments from get_recording.
    _resolve_transcript_speaker_labels(
        recording, recording.get("speaker_segments") or []
    )

    # Photos captured within this recording's time window.  The window is
    # the recording's audio range, falling back to the recording timestamp
    # and the session end; sibling partitions' windows exclude their photos.
    window_start = recording.get("audio_range_start") or recording.get("timestamp")
    window_end = (
        recording.get("audio_range_end")
        or recording.get("session_ended_at")
        or (window_start + timedelta(hours=1) if window_start else None)
    )
    photos = []
    if window_start and window_end:
        photos = await get_photos_for_recording(
            user["id"],
            recording_id,
            recording.get("session_id"),
            window_start,
            window_end,
        )
    recording["photos"] = [
        {
            "id": p["id"],
            "uri": f"/api/v1/photos/{p['id']}",
            "captured_at": p["captured_at"].isoformat(),
            "content_type": p["content_type"],
        }
        for p in photos
    ]
    return _normalize_recording(recording)


def _detect_audio_media_type(audio_bytes: bytes) -> str:
    """Detect MIME type from audio content magic bytes."""
    if len(audio_bytes) < 4:
        return "application/octet-stream"
    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return "audio/wav"
    if audio_bytes[:4] == b"OggS":
        return "audio/ogg"
    if audio_bytes[:4] == b"\x1aE\xdf\xa3":
        return "audio/webm"
    return "audio/ogg"


@router.get("/audio/{filename}")
async def get_audio(filename: str, user: dict = Depends(validate_oidc_token)):
    """Stream decrypted audio file."""
    logger.debug("audio_stream_request", user_id=user["id"], filename=filename)
    try:
        audio_bytes = audio_crypto.decrypt_audio(
            filename, user["encryption_secret"], bytes(user["key_salt"])
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename")
    media_type = _detect_audio_media_type(audio_bytes)
    return StreamingResponse(
        iter([audio_bytes]),
        media_type=media_type,
        headers={"Content-Disposition": f"inline; filename={filename}"},
    )


def _concatenate_wav(audio_files: list[bytes]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="speaker-playback-") as directory:
        paths = []
        for index, audio in enumerate(audio_files):
            path = os.path.join(directory, f"segment-{index}.wav")
            with open(path, "wb") as output:
                output.write(audio)
            paths.append(path)
        list_path = os.path.join(directory, "concat.txt")
        with open(list_path, "w") as output:
            for path in paths:
                output.write(f"file '{path}'\n")
        process = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-f",
                "wav",
                "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
        return process.stdout if process.returncode == 0 else b""


@router.get("/recording/{recording_id}/speaker/{speaker_label}/audio")
async def get_speaker_audio(
    recording_id: int, speaker_label: str, user: dict = Depends(validate_oidc_token)
):
    """Stream chronological audio for one owned speaker."""
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")
    speaker_segments = recording.get("speaker_segments") or []
    if speaker_segments:
        audio_files = []
        for segment in sorted(speaker_segments, key=lambda item: item.get("start", 0)):
            label = segment.get("speaker") or segment.get("name")
            filename = segment.get("audio_filename")
            if label != speaker_label or not filename:
                continue
            try:
                audio_files.append(
                    audio_crypto.decrypt_audio(
                        filename, user["encryption_secret"], bytes(user["key_salt"])
                    )
                )
            except Exception:
                logger.warning(
                    "speaker_playback_file_unavailable",
                    filename=filename,
                    exc_info=True,
                )
        audio = _concatenate_wav(audio_files) if audio_files else b""
        if not audio:
            raise HTTPException(status_code=404, detail="Speaker audio not found")
        return StreamingResponse(iter([audio]), media_type="audio/wav")
    filename = recording.get("audio_filename")
    if not filename:
        raise HTTPException(status_code=404, detail="Speaker audio not found")
    try:
        audio = audio_crypto.decrypt_audio(
            filename, user["encryption_secret"], bytes(user["key_salt"])
        )
    except Exception as exc:
        raise HTTPException(status_code=404, detail="Speaker audio not found") from exc
    return StreamingResponse(iter([audio]), media_type="audio/ogg")


@router.get("/todos")
async def get_todos_route(user: dict = Depends(validate_oidc_token)):
    """Get all todos across all recordings."""
    todos = await get_todos(user["id"])
    logger.debug("todos_request", user_id=user["id"], found=len(todos))
    return {"todos": todos}


@router.post("/todos")
async def create_todo_route(
    body: CreateTodo, user: dict = Depends(validate_oidc_token)
):
    """Create a new todo. recording_id is optional (null for standalone)."""
    if body.recording_id is not None:
        recording = await get_recording(user["id"], body.recording_id)
        if not recording:
            raise HTTPException(status_code=404, detail="Recording not found")
    todo_id = await create_todo(
        user_id=user["id"],
        task=body.task,
        owner=body.owner,
        due=body.due,
        priority=body.priority,
        recording_id=body.recording_id,
    )
    # Index in Meilisearch so standalone and recording-attached todos are searchable
    search_module.upsert_todo(
        user_id=user["id"],
        conversation_id=body.recording_id or 0,
        idx=todo_id,
        text=body.task,
        status=body.priority or "medium",
        title="",
    )
    return {"id": todo_id}


@router.get("/todos/{date}")
async def get_todos_for_date_route(
    date: str, user: dict = Depends(validate_oidc_token)
):
    """Get todos from recordings on a specific date (YYYY-MM-DD)."""
    todos = await get_todos_for_date(user["id"], date, user["tz"])
    return {"todos": todos}


@router.get("/recording/{recording_id}/todos")
async def get_recording_todos_route(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Get todos for a specific recording. Verifies user owns the recording."""
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")
    todos = await get_todos_for_recording(recording_id)
    return {"todos": todos}


@router.post("/todos/{todo_id}/complete")
async def complete_todo_route(
    todo_id: int, body: dict, user: dict = Depends(validate_oidc_token)
):
    """Mark a todo as completed or incomplete. Verifies user owns the todo."""
    owner = await get_todo_owner(todo_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Todo not found")
    if owner != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    completed = body.get("completed", False)
    await update_todo_completion(todo_id, completed)
    return {"ok": True}


@router.delete("/todos/{todo_id}")
async def delete_todo_route(todo_id: int, user: dict = Depends(validate_oidc_token)):
    """Delete a todo. Verifies user owns the todo."""
    owner = await get_todo_owner(todo_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Todo not found")
    if owner != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    recording_id = await get_todo_recording_id(todo_id) or 0
    await delete_todo(todo_id)
    search_module.delete_document(f"u{owner}_c{recording_id}_todo_{todo_id}")
    return {"ok": True}


@router.get("/decisions")
async def get_decisions_route(
    user: dict = Depends(validate_oidc_token),
    limit: int = 50,
    include_archived: bool = False,
):
    """Get recent decisions across all recordings."""
    decisions = await get_decisions(user["id"], limit, include_archived)
    logger.debug("decisions_request", user_id=user["id"], found=len(decisions))
    return {"decisions": decisions}


@router.post("/decisions")
async def create_decision_route(
    body: CreateDecision, user: dict = Depends(validate_oidc_token)
):
    """Create a new decision. recording_id is optional (null for standalone)."""
    if body.recording_id is not None:
        recording = await get_recording(user["id"], body.recording_id)
        if not recording:
            raise HTTPException(status_code=404, detail="Recording not found")
    decision_id = await create_decision(
        user_id=user["id"],
        decision=body.decision,
        made_by=body.made_by,
        context=body.context,
        reason=body.reason,
        recording_id=body.recording_id,
    )
    # Index in Meilisearch so standalone and recording-attached decisions are searchable
    search_module.upsert_decision(
        user_id=user["id"],
        conversation_id=body.recording_id or 0,
        idx=decision_id,
        text=body.decision,
        title="",
    )
    return {"id": decision_id}


@router.get("/recording/{recording_id}/decisions")
async def get_recording_decisions_route(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Get all decisions for a specific recording."""
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")
    decisions = await get_decisions_for_recording(recording_id)
    return {"decisions": decisions}


@router.post("/decisions/{decision_id}/archive")
async def archive_decision_route(
    decision_id: int, body: dict, user: dict = Depends(validate_oidc_token)
):
    """Archive or unarchive a decision."""
    owner = await get_decision_owner(decision_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    if owner != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    await update_decision_archive(decision_id, body.get("archived", False))
    return {"ok": True}


@router.delete("/decisions/{decision_id}")
async def delete_decision_route(
    decision_id: int, user: dict = Depends(validate_oidc_token)
):
    """Delete a decision."""
    owner = await get_decision_owner(decision_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    if owner != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    recording_id = await get_decision_recording_id(decision_id) or 0
    await delete_decision(decision_id)
    search_module.delete_document(f"u{owner}_c{recording_id}_decision_{decision_id}")
    return {"ok": True}


@router.get("/unknown-speakers")
async def get_unknown_speakers_route(user: dict = Depends(validate_oidc_token)):
    """Get all recordings with unknown speakers for labeling."""
    recordings = await get_unknown_speakers(user["id"])
    logger.debug("unknown_speakers_request", user_id=user["id"], found=len(recordings))
    return {"recordings": recordings}


@router.get("/speakers/all")
async def get_all_speakers_route(user: dict = Depends(validate_oidc_token)):
    """Get all enrolled speakers with voiceprint counts and a preview recording."""
    speakers = await get_speakers(user["id"])
    # Id-keyed preview pick off the embedding store (#210): O(speakers) with a
    # covering index, instead of scanning every recording's speaker_segments
    # per speaker in Python. Same-named speakers get their OWN preview.
    previews = await get_speaker_preview_recordings(user["id"])
    for speaker in speakers:
        speaker["recording_id"] = previews.get(speaker["id"])
    return {"speakers": speakers}


@router.delete("/recording/{recording_id}")
async def delete_recording_route(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Delete a recording."""
    deleted = await delete_recording(user["id"], recording_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Recording not found")
    # The recording's docs (transcript/summary/notes/todos/decisions) would
    # otherwise linger as orphaned search hits (#issue: delete_conversation
    # existed but was never wired to this route).
    search_module.delete_conversation(user["id"], recording_id)
    return {"ok": True}


@router.post("/recording/{recording_id}/reprocess")
async def reprocess_recording_route(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Requeue a recording for reprocessing at the next recovery sweep.

    Resets the session status to 'ended' and deletes the existing recording
    and its transcription jobs. The session-recovery sweep re-queues the
    full jobs (bare-ended selection) and the finalize loop regenerates the
    recording.
    """
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    if not recording.get("audio_filename"):
        # Retention purge (#174) cleared the audio — reprocessing would
        # produce an empty-transcription job.
        raise HTTPException(
            status_code=400,
            detail="Audio no longer available — reprocessing is unavailable for this recording.",
        )

    session_id = recording.get("session_id")
    if not session_id:
        raise HTTPException(
            status_code=400, detail="Recording has no associated session"
        )

    reset = await reset_session_for_reprocessing(session_id)
    if not reset:
        raise HTTPException(status_code=404, detail="Session not found")

    logger.info("recording_requeued", recording_id=recording_id, session_id=session_id)
    return {"ok": True, "session_id": session_id}


@router.post("/recording/{recording_id}/reidentify-speakers")
async def reidentify_speakers_route(
    recording_id: int, user: dict = Depends(validate_oidc_token)
):
    """Re-run speaker identification for a recording's raw labels.

    Unlike ``/reprocess``, this only re-runs the speaker resolve step —
    it does not re-transcribe or reset the session. Suitable for recordings
    that failed speaker resolution due to short audio segments (now fixed)
    or other transient speaker-id errors.
    """
    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    recording["encryption_secret"] = user["encryption_secret"]
    recording["key_salt"] = user["key_salt"]
    await _reidentify_recording(user, recording)
    # Re-identification rewrote the recording's speaker labels — the indexed
    # transcript text and participants must follow or search keeps the old
    # labels.
    await ingest.ingest_recording(user["id"], recording_id)
    # Relabelled recording's summary + its date's daily summary are stale —
    # queue regeneration on the work queue (#210).
    await schedule_relabel_regen(user, [recording_id])
    return {"ok": True}


@router.post("/recording/{recording_id}/category")
async def update_category_route(
    recording_id: int,
    body: dict,
    user: dict = Depends(validate_oidc_token),
):
    """Update the category classification for a recording."""
    category = body.get("category")
    if category not in ("work", "personal", "not_meaningful", ""):
        raise HTTPException(status_code=400, detail="Invalid category")

    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    await update_recording_category(recording_id, category)

    # The not_meaningful filter (#180) includes/excludes this recording's
    # content in the daily summary by category — queue the affected date's
    # summary for regeneration at the next batch end.
    session_date = await get_recording_session_date(recording_id)
    if session_date is not None:
        await mark_daily_date_dirty(user["id"], session_date)

    logger.info(
        "recording_category_updated",
        recording_id=recording_id,
        category=_sanitize(category),
    )
    return {"ok": True}


@router.patch("/recording/{recording_id}/notes")
async def update_recording_notes_route(
    recording_id: int,
    body: dict,
    user: dict = Depends(validate_oidc_token),
):
    """Update or clear the notes field for a recording."""
    notes = body.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise HTTPException(status_code=400, detail="notes must be a string or null")

    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    await update_recording_notes(recording_id, user["id"], notes or "")
    logger.info("recording_notes_updated", recording_id=recording_id)
    await ingest.ingest_recording(user["id"], recording_id)
    return {"notes": notes or None}


@router.patch("/recording/{recording_id}/summary")
async def update_recording_summary_route(
    recording_id: int,
    body: dict,
    user: dict = Depends(validate_oidc_token),
):
    """Update or clear the long_summary field for a recording."""
    summary = body.get("summary")
    if summary is not None and not isinstance(summary, str):
        raise HTTPException(status_code=400, detail="summary must be a string or null")

    recording = await get_recording(user["id"], recording_id)
    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    await update_recording_summary(recording_id, user["id"], summary or "")
    logger.info("recording_summary_updated", recording_id=recording_id)
    await ingest.ingest_recording(user["id"], recording_id)
    return {"summary": summary or None}


@router.get("/active-recording")
async def get_active_recording_route(user: dict = Depends(validate_oidc_token)):
    """Get the current active session as a recording (live view)."""
    recording = await get_active_session_recording(user["id"])
    return recording


@router.post("/sessions/{session_id}/end")
async def end_session_route(session_id: int, user: dict = Depends(validate_oidc_token)):
    """Manually end an active session. The next device utterance will start a new session."""
    owner_id = await get_session_user_id(session_id)
    if owner_id is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if owner_id != user["id"]:
        raise HTTPException(status_code=403, detail="Not your session")
    await end_session(session_id)
    return {"ok": True}


@router.get("/daily-summary/{date}")
async def get_daily_summary_route(date: str, user: dict = Depends(validate_oidc_token)):
    """Get the daily summary for a specific date (YYYY-MM-DD)."""
    summary = await get_daily_summary(user["id"], date)
    # Normalize nested objects — LLM may return {"Work": {"summary": "..."}} instead of {"Work": "..."}
    if isinstance(summary, dict) and isinstance(summary.get("daily_summary"), dict):
        for key, val in summary["daily_summary"].items():
            if isinstance(val, dict):
                summary["daily_summary"][key] = val.get("summary", str(val))
    return summary


@router.post("/daily-summary/{date}/regenerate")
async def regenerate_daily_summary_route(
    date: str, user: dict = Depends(validate_oidc_token)
):
    """Queue a daily-summary regeneration for the given date (YYYY-MM-DD).

    Stale summaries happen when classification changes without a finalize
    (e.g. the #180/#182 rework landed after a bulk reprocess). The worker
    regenerates dirty (user, date) pairs at the end of its next poll.
    """
    try:
        _date.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid date: {date!r}") from None
    await mark_daily_date_dirty(user["id"], date)
    logger.info("daily_summary_regenerate_requested", user_id=user["id"], date=date)
    return {"ok": True, "queued": True}


@router.get("/queue-status")
async def get_queue_status_route(user: dict = Depends(validate_oidc_token)):
    """Queue counters for the dashboard queue-status tab (all five queues)."""
    return await get_queue_status(user["id"])


@router.get("/settings")
async def get_settings(user: dict = Depends(validate_oidc_token)):
    """Get the current user's settings."""
    return await get_user_settings(user["id"])


@router.post("/settings")
async def save_settings(body: UserSettings, user: dict = Depends(validate_oidc_token)):
    """Save user settings. llm_context is validated for prompt injection.
    timezone must be a valid IANA timezone name."""
    settings_model = UserSettings.model_validate(body)
    try:
        llm_context = validate_llm_context(settings_model.llm_context)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    # Validate IANA timezone name
    try:
        ZoneInfo(settings_model.timezone)
    except KeyError:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid timezone: {settings_model.timezone!r}",
        )
    if settings_model.start_of_week not in ("sunday", "saturday"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid start_of_week: {settings_model.start_of_week!r}",
        )
    await save_user_settings(
        user["id"],
        settings_model.language,
        llm_context,
        settings_model.timezone,
        settings_model.start_of_week,
    )
    return {"ok": True}
