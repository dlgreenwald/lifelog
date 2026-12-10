import base64
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from lifelog import database as db
from lifelog.crypto import audio_crypto

logger = structlog.get_logger()
router = APIRouter()


class StageUpdate(BaseModel):
    stage: str


class JobResult(BaseModel):
    segments: list[dict]
    full_transcript: dict
    speaker_segments: list[dict] = Field(default_factory=list)
    speaker_map: dict
    speaker_embeddings: dict = Field(default_factory=dict)


class JobError(BaseModel):
    error: str


_ALLOWED_STAGES = {
    "queued",
    "concatenating",
    "transcribing",
    "diarizing",
    "identifying",
    "done",
}


def _iso(value):
    return value.isoformat() if value is not None else None


def _epoch_iso(value: int | None) -> str | None:
    """Serialize a voice-window epoch (#223) like created_at: naive-UTC ISO,
    or None when the device clock was unsynced and the window is absent."""
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=UTC).replace(tzinfo=None).isoformat()


def _json_value(value, default):
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return default
    return value if value is not None else default


async def _job_owner(job: dict) -> dict:
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT u.encryption_secret, u.key_salt
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.id = $1
            """,
            job["session_id"],
        )
    return dict(row) if row else None


@router.post("/claim")
async def claim_job():
    job = await db.claim_transcription_job()
    if job is None:
        return Response(status_code=204)
    return {
        "job_id": job["id"],
        "session_id": job["session_id"],
        "window_start": _iso(job.get("window_start")),
        "window_end": _iso(job.get("window_end")),
        "chunk_index": job.get("chunk_index"),
        "job_type": job.get("job_type") or "full",
        "result": _json_value(job.get("result"), {}),
    }


@router.get("/audio/{job_id}")
async def get_job_audio(job_id: int):
    job = await db.get_transcription_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "processing":
        raise HTTPException(status_code=409, detail="Job is not processing")

    owner = await _job_owner(job)
    if not owner:
        raise HTTPException(status_code=404, detail="Session not found")
    secret = owner["encryption_secret"]
    salt = bytes(owner["key_salt"])
    # Full job: fetch session utterances in range
    utterances = await db.get_session_utterances_in_range(
        job["session_id"],
        job["window_start"],
        job["window_end"],
    )
    audio_segments = []
    timestamps = []
    metadata = []
    for utterance in utterances:
        filename = utterance.get("audio_filename")
        if not filename:
            continue
        try:
            audio = audio_crypto.decrypt_audio(filename, secret, salt)
        except Exception:
            logger.warning(
                "audio_unavailable_for_job",
                filename=filename,
                job_id=job_id,
                exc_info=True,
            )
            continue
        audio_segments.append(base64.b64encode(audio).decode("ascii"))
        created_at = utterance["created_at"]
        timestamps.append(_iso(created_at))
        metadata.append(
            {
                "utterance_id": utterance["utterance_id"],
                "audio_filename": filename,
                "created_at": _iso(created_at),
                "voice_start_epoch": _epoch_iso(utterance.get("voice_start_epoch")),
                "voice_end_epoch": _epoch_iso(utterance.get("voice_end_epoch")),
            }
        )
    if not audio_segments:
        raise HTTPException(status_code=404, detail="No usable audio for job")
    return {
        "audio_segments": audio_segments,
        "timestamps": timestamps,
        "utterances": metadata,
    }


@router.post("/stage/{job_id}")
async def update_stage(job_id: int, body: StageUpdate):
    if body.stage not in _ALLOWED_STAGES:
        raise HTTPException(status_code=422, detail="Invalid transcription stage")
    await db.update_job_stage(job_id, body.stage)
    return {"status": "ok"}


@router.post("/complete/{job_id}")
async def complete_job(job_id: int, body: JobResult):
    job = await db.get_transcription_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") == "done":
        # Idempotent re-complete (#64 Option B): a lost response after a
        # committed complete is retried by the worker — treat as success.
        return {"status": "ok", "idempotent": True}
    if job.get("status") != "processing":
        raise HTTPException(status_code=409, detail="Job is not processing")
    await db.complete_transcription_job(
        job_id,
        {
            "segments": body.segments,
            "full_transcript": body.full_transcript,
            "speaker_map": body.speaker_map,
            "speaker_segments": body.speaker_segments,
            "speaker_embeddings": body.speaker_embeddings,
        },
    )
    return {"status": "ok"}


@router.post("/fail/{job_id}")
async def fail_job(job_id: int, body: JobError):
    job = await db.get_transcription_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "processing":
        # A stale fail for a done/failed job must not resurrect it (#64).
        raise HTTPException(status_code=409, detail="Job is not processing")
    await db.fail_transcription_job(job_id, body.error)
    return {"status": "ok"}


@router.get("/status")
async def worker_status():
    return {"status": "ok"}
