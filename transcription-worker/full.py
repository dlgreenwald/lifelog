"""Full transcription service (port 9001, /health only inbound).

HTTP-polling worker for ``full`` transcription jobs (the quick branch is
gone — live instant results come from the WS service, and a failed live
stream simply degrades to "transcript at finalize"). Pipeline per plan
steps 1–8:

1. Claim → decrypt (server) → concatenate.
2. Parakeet single pass with ``timestamps=True`` and planned chunking
   (30 s / 2 s context).
3. Nemotron-3 diarization with raw frame probabilities.
4. Word→speaker join (mean frame activity argmax + overlap flag).
5. Turn assembly (max gap 0.6 s, max turn 45 s, never split on
   punctuation, relabel to ``SPEAKER_00…``).
6. S1-mini per turn (English-gated, skip <4 words, verbatim system prompt
   + fixed control line, temperature 0, content-keyed cache, raw fallback).
7. Protected-token guard (digits / capitalized non-fillers / negations
   survive; token ratio band; else raw) with firing-rate logging.
8. JobResult assembly + per-speaker ffmpeg Opus 24k mono b64 audio.

Idle lifecycle: in-process unload after ``idle_unload_seconds`` +
``warm_keepalive_seconds``, then process restart after
``idle_process_restart_seconds`` as insurance against CUDA state the
unload cannot reclaim.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import subprocess
import tempfile
import wave
from contextlib import asynccontextmanager

import httpx
import numpy as np
import structlog
from fastapi import FastAPI

from asr import transcribe_words
from audio import concatenate_segments, waveform_to_numpy
from config import settings
from diarize import (
    assemble_turns,
    assign_speakers_to_words,
    build_segments_and_speaker_segments,
    diarize_probs,
    relabel_speakers,
)
from lifecycle import ModelManager, _cuda_allocated_mib
from models import load_diarization, load_parakeet, release_gpu_cache
from normalize import Normalizer, is_english

structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=False,
)
logger = structlog.get_logger()

SERVER_URL = settings.server_url.rstrip("/")
POLL_INTERVAL = settings.poll_interval

# OOM circuit breaker: a CUDA OOM means the shared GPU has no headroom for
# this job right now — hammering it back immediately only thrashes the
# allocator (job 11957, session 3945: hot-retry every 30 s under an Ollama
# load). First OOM backs off briefly; every further consecutive OOM backs
# off long. Any success or non-OOM failure resets the streak.
OOM_BACKOFF_FIRST_S = float(settings.oom_backoff_first_s)
OOM_BACKOFF_MAX_S = float(settings.oom_backoff_max_s)
_oom_streak = 0


def is_oom(exc: BaseException) -> bool:
    """Detect CUDA OOM without importing torch (works with injected fakes)."""
    if type(exc).__name__ == "OutOfMemoryError":
        return True
    text = str(exc).lower()
    if "cuda out of memory" in text:
        return True
    # Triton shared-memory autotune failure: the same "no headroom for this
    # kernel right now" class — the pad-retry in asr.transcribe_words
    # usually recovers it, but if it propagates the breaker should pace the
    # retries like any other resource exhaustion.
    return "no valid triton configs" in text and "out of resource" in text


def oom_backoff_seconds(streak: int) -> float:
    """Backoff after the Nth consecutive OOM: 60 s once, then 5 min."""
    if streak <= 0:
        return 0.0
    return OOM_BACKOFF_FIRST_S if streak == 1 else OOM_BACKOFF_MAX_S


MIN_NORMALIZE_WORDS = 4

normalizer = Normalizer()


def _full_load_models() -> dict:
    return {
        "asr": load_parakeet(settings.parakeet_model, settings.model_cache_dir),
        "diarize": load_diarization(
            settings.diarization_model, settings.model_cache_dir
        ),
    }


model_manager = ModelManager(
    _full_load_models,
    idle_unload_seconds=settings.idle_unload_seconds,
    warm_keepalive_seconds=settings.warm_keepalive_seconds,
    allow_process_restart=True,
    restart_threshold_seconds=settings.idle_process_restart_seconds,
    label="full",
)

app = FastAPI(title="LifeLog transcription-full")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "models_loaded": bool(model_manager.get_models()),
        "active_jobs": model_manager._active_users,
        "last_activity": model_manager._last_activity,
    }


def _extract_segment_opus(
    audio_np, sample_rate: int, spans: list[tuple[float, float]]
) -> str:
    """Render time spans as a single base64-encoded Opus track (24k mono).

    Used for voiceprint enrollment on the server: each speaker turn becomes
    downloadable audio. Reuses the long-standing ffmpeg libopus 24k mono
    invocation of the old WhisperX worker.
    """
    audio_np = waveform_to_numpy(audio_np)
    if sample_rate <= 0 or not spans:
        return ""
    slices = []
    for start, end in spans:
        begin = max(0, int(float(start) * sample_rate))
        stop = min(len(audio_np), int(float(end) * sample_rate))
        if stop <= begin:
            continue
        slices.append(audio_np[begin:stop])
    if not slices:
        return ""
    samples = np.concatenate(slices)
    pcm = np.clip(samples * 32768.0, -32768, 32767).astype("<i2").tobytes()
    with tempfile.TemporaryDirectory(prefix="opus-seg-") as tmpdir:
        wav_path = os.path.join(tmpdir, "input.wav")
        opus_path = os.path.join(tmpdir, "output.opus")
        with wave.open(wav_path, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(pcm)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                wav_path,
                "-c:a",
                "libopus",
                "-b:a",
                "24k",
                opus_path,
            ],
            capture_output=True,
            timeout=60,
            check=True,
        )
        with open(opus_path, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")


def run_pipeline(
    models: dict, audio_np, sample_rate: int, language: str | None
) -> dict:
    """Full pipeline steps 2–8 over a concatenated waveform (step 1 done)."""
    audio_np = waveform_to_numpy(audio_np)
    duration_s = len(audio_np) / sample_rate if sample_rate else 0.0

    # Step 2: Parakeet single pass with planned chunking.
    asr_result = transcribe_words(models["asr"], audio_np, language)
    words = asr_result["words"]
    language = asr_result["language"]
    if not words:
        return _empty_result(language)

    # Step 3: Nemotron-3 diarization (raw frame probabilities).
    probs = diarize_probs(models["diarize"], audio_np, sample_rate)

    # Step 4: word→speaker join with overlap flag.
    assigned = assign_speakers_to_words(words, probs, duration_s)

    # Step 5: turn assembly + relabel to SPEAKER_00… format.
    turns = assemble_turns(assigned, settings.max_turn_gap_s, settings.max_turn_s)
    turns = relabel_speakers(turns)

    # Step 6+7: S1-mini per turn, English-gated, with the guard. The raw
    # turn text is always retained on the segment as ``raw_text``; the
    # cleaned text replaces ``text`` only when normalization produced one
    # and the guard passed.
    for turn in turns:
        turn["raw_text"] = turn["text"]
        if turn["word_count"] < MIN_NORMALIZE_WORDS or not is_english(language):
            continue
        cleaned = normalizer.clean(turn["text"], language)
        if cleaned != turn["text"]:
            turn["text"] = cleaned

    # Step 8: JobResult assembly + per-turn Opus audio extraction.
    segments, speaker_segments = build_segments_and_speaker_segments(
        turns, audio_np, sample_rate, _extract_segment_opus
    )

    return {
        "segments": segments,
        "full_transcript": {"segments": segments, "language": language},
        "speaker_map": {},
        "speaker_segments": speaker_segments,
        "speaker_embeddings": {},
    }


def _empty_result(language: str) -> dict:
    segments: list[dict] = []
    return {
        "segments": segments,
        "full_transcript": {"segments": segments, "language": language},
        "speaker_map": {},
        "speaker_segments": [],
        "speaker_embeddings": {},
    }


async def _post_stage(client: httpx.AsyncClient, job_id: int, stage: str) -> None:
    response = await client.post(
        f"{SERVER_URL}/internal/transcription/stage/{job_id}", json={"stage": stage}
    )
    response.raise_for_status()


async def _process_job(client: httpx.AsyncClient, job: dict) -> None:
    job_id = job["job_id"]
    job_type = job.get("job_type", "full")
    language = job.get("language") or None
    if language == "auto":
        language = None
    audio_response = await client.get(
        f"{SERVER_URL}/internal/transcription/audio/{job_id}"
    )
    audio_response.raise_for_status()
    payload = audio_response.json()
    audio_segments = [base64.b64decode(value) for value in payload["audio_segments"]]
    # Per-segment voice-start placement (#223): the server attaches
    # voice_start_epoch to each utterance when the device reported the
    # voice window; old-server payloads have no field at all, and
    # concatenate_segments falls back to END-anchoring nulls.
    voice_starts: list[str | None] | None = None
    utterances = payload.get("utterances")
    if isinstance(utterances, list):
        voice_starts = [
            entry.get("voice_start_epoch") if isinstance(entry, dict) else None
            for entry in utterances
        ]
    model_manager.begin_user()
    model_manager.record_activity()
    try:
        models = model_manager.load()
        await _post_stage(client, job_id, "concatenating")
        audio_np, sample_rate = concatenate_segments(
            audio_segments, payload["timestamps"], voice_starts
        )
        await _post_stage(client, job_id, "transcribing")
        await _post_stage(client, job_id, "diarizing")
        complete = run_pipeline(models, audio_np, sample_rate, language)
        await _post_stage(client, job_id, "done")
        response = await client.post(
            f"{SERVER_URL}/internal/transcription/complete/{job_id}", json=complete
        )
        response.raise_for_status()
    except Exception as exc:
        total_bytes = sum(len(s) for s in audio_segments)
        logger.error(
            "transcription_failed",
            job_id=job_id,
            session_id=job.get("session_id"),
            job_type=job_type,
            language=language,
            audio_segment_count=len(audio_segments),
            total_audio_bytes=total_bytes,
            error_type=type(exc).__name__,
            error_message=str(exc),
        )
        try:
            await client.post(
                f"{SERVER_URL}/internal/transcription/fail/{job_id}",
                json={
                    "error": f"{type(exc).__name__}: {exc}",
                    "job_type": job_type,
                    "language": language,
                    "audio_segment_count": len(audio_segments),
                    "total_audio_bytes": total_bytes,
                    "session_id": job.get("session_id"),
                },
            )
        except Exception:
            logger.exception("failed_to_mark_job_failed job_id=%d", job_id)
        raise
    finally:
        model_manager.end_user()
        # Post-job release: the allocator's full-session high-water mark
        # would otherwise stay reserved until process exit, starving
        # speaker-id and ollama on the shared GPU.
        release_gpu_cache()
        logger.info(
            "gpu_cache_released job_id=%d allocated_mib=%d",
            job_id,
            _cuda_allocated_mib(),
        )


async def poll_once(client: httpx.AsyncClient) -> bool:
    global _oom_streak
    response = await client.post(f"{SERVER_URL}/internal/transcription/claim")
    if response.status_code == 204:
        return False
    response.raise_for_status()
    job = response.json()
    try:
        await _process_job(client, job)
        _oom_streak = 0  # success clears the circuit breaker
    except Exception as exc:
        logger.exception("Transcription job %s failed", job.get("job_id"))
        # _process_job already reported the failure to the server; the old
        # duplicate report here hit an already-failed job and always failed
        # ("Unable to report transcription job failure" in the logs).
        if is_oom(exc):
            _oom_streak += 1
            wait_s = oom_backoff_seconds(_oom_streak)
            logger.warning(
                "oom_backoff",
                job_id=job.get("job_id"),
                streak=_oom_streak,
                wait_s=wait_s,
                hint="VRAM contention on the shared GPU — backing off before the next claim",
            )
            await asyncio.sleep(wait_s)
        else:
            _oom_streak = 0  # non-OOM failure: normal retry cadence
    return True


async def _poll_loop() -> None:
    limits = httpx.Limits(
        max_keepalive_connections=2,
        keepalive_expiry=max(1.0, POLL_INTERVAL - 1.0),
    )
    async with httpx.AsyncClient(timeout=300, limits=limits) as http_client:
        while True:
            try:
                await poll_once(http_client)
            except httpx.HTTPError:
                logger.exception("Transcription worker server transport failure")
            except Exception:
                logger.exception("Transcription worker poll failure")
            await asyncio.sleep(POLL_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: do not preload — let idle mechanism handle first load
    _poll_task_local = asyncio.create_task(_poll_loop())
    globals()["_poll_task"] = _poll_task_local
    try:
        yield
    finally:
        # Shutdown: cancel poll task, then unload models
        if _poll_task_local is not None:
            _poll_task_local.cancel()
            await asyncio.gather(_poll_task_local, return_exceptions=True)
        model_manager.shutdown()


app.router.lifespan_context = lifespan
