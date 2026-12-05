"""Live transcription service (port 9000).

Serves ``WS /ws/instant/{session_id}``: the server streams Opus chunks, the
service decodes them in-process and runs a single-pass Parakeet ASR per
utterance (no alignment, no diarization — instant results only; the
authoritative transcript always comes from the full service at finalize).

The only model is Parakeet. It unloads when no WebSocket sessions have been
active for ``live_idle_grace_seconds`` (+ ``warm_keepalive_seconds``); the
process NEVER restarts because a restart would drop connected clients.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from contextlib import asynccontextmanager

import numpy as np
import soundfile as sf
import structlog
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from asr import transcribe_words
from audio import waveform_to_numpy
from config import settings
from lifecycle import ModelManager, _cuda_allocated_mib
from models import load_parakeet, release_gpu_cache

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


def _live_load_models() -> dict:
    return {
        "asr": load_parakeet(settings.parakeet_model, settings.model_cache_dir),
    }


model_manager = ModelManager(
    _live_load_models,
    idle_unload_seconds=settings.live_idle_grace_seconds,
    warm_keepalive_seconds=settings.warm_keepalive_seconds,
    allow_process_restart=False,
    label="live",
)


def _spectral_flatness(audio: np.ndarray) -> float:
    """Spectral flatness: geometric_mean / arithmetic_mean of the power spectrum.

    ~0.0 = pure tone / structured (speech formants); ~1.0 = white noise
    (impulsive, click-like). Speech typically 0.1–0.4, clicks 0.5–1.0.
    """
    if len(audio) < 64:
        return 1.0
    windowed = audio * np.hanning(len(audio))
    fft = np.fft.rfft(windowed)
    power = np.abs(fft) ** 2
    power = power[power > 1e-12]  # avoid log(0)
    if len(power) == 0:
        return 1.0
    geometric_mean = np.exp(np.mean(np.log(power)))
    arithmetic_mean = np.mean(power)
    return geometric_mean / arithmetic_mean if arithmetic_mean > 1e-12 else 1.0


def _chunk_impulsive(audio_np: np.ndarray, sr: int) -> bool:
    """True when the chunk looks like an impulsive transient, not speech.

    Clicks and pops are broadband impulses (high flatness); real speech has
    formant structure (low flatness). For longer chunks the most-energetic
    300 ms window is checked so silence/pauses don't average in.
    """
    FLATNESS_THRESHOLD = 0.55

    duration = len(audio_np) / sr
    if duration <= 1.0:
        flatness = _spectral_flatness(audio_np)
    else:
        window_size = int(0.3 * sr)
        step = window_size // 4
        best_rms = -np.inf
        best_window = audio_np[:window_size]
        for i in range(0, len(audio_np) - window_size + 1, step):
            window = audio_np[i : i + window_size]
            rms = float(np.mean(window**2))
            if rms > best_rms:
                best_rms = rms
                best_window = window
        flatness = _spectral_flatness(best_window)

    return flatness > FLATNESS_THRESHOLD


SILENCE_RMS_DBFS_THRESHOLD = -70.0
SILENCE_MAX_DURATION_S = 3.0

app = FastAPI(title="LifeLog transcription-live")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "models_loaded": bool(model_manager.get_models()),
        "active_sessions": model_manager._active_users,
        "last_activity": model_manager._last_activity,
    }


@app.websocket("/ws/instant/{session_id}")
async def ws_instant(websocket: WebSocket, session_id: int):
    """Receive Opus audio from the server, transcribe with Parakeet, stream results.

    Per utterance the server gets ``{"type": "segment", "segments":
    [{start, end, text}, ...], "is_silent": bool}``. Timestamps are 0-based
    at each chunk's audio start (see ``asr`` docstring) — the server maps
    them back onto the session by wall-clock ``created_at``.
    """
    await websocket.accept()
    model_manager.begin_user()
    # Per-session language cache. Parakeet auto-detects language and cannot
    # be forced (NVIDIA-NeMo/Speech #15097), so this stays None today; the
    # cache is kept so the flow shape survives if a language-conditioned
    # model replaces Parakeet.
    session_language: str | None = None
    try:
        while True:
            opus_data = await websocket.receive_bytes()
            model_manager.record_activity()
            chunk_start = time.monotonic()
            try:
                # Decode Opus/OGG to float32 numpy via soundfile (in-process, no subprocess)
                audio_np, sr = sf.read(io.BytesIO(opus_data), dtype="float32")
                audio_np = waveform_to_numpy(audio_np)
                audio_duration_s = len(audio_np) / sr if sr else 0.0

                decoded_samples = audio_np.size
                audio_max_abs = (
                    float(np.max(np.abs(audio_np))) if audio_np.size else 0.0
                )
                if audio_np.size:
                    rms = float(np.sqrt(np.mean(audio_np.astype(np.float64) ** 2)))
                    rms_dbfs = (20 * np.log10(rms)) if rms > 0 else -96.0
                    peak = float(np.max(np.abs(audio_np)))
                    peak_dbfs = (20 * np.log10(peak)) if peak > 0 else -96.0
                    clipping_pct = round(
                        100 * int(np.sum(np.abs(audio_np) > 0.99)) / audio_np.size, 2
                    )
                else:
                    rms_dbfs = peak_dbfs = -96.0
                    clipping_pct = 0.0

                logger.debug(
                    "instant_audio_received",
                    session_id=session_id,
                    audio_duration_s=round(audio_duration_s, 2),
                    decoded_samples=decoded_samples,
                    sample_rate=sr,
                    audio_max_abs=round(audio_max_abs, 6),
                    rms_dbfs=round(rms_dbfs, 1),
                    peak_dbfs=round(peak_dbfs, 1),
                    clipping_pct=clipping_pct,
                )

                # Guard against the ASR hallucinating on near-silence: silent
                # audio (rms_dbfs < -70) shorter than 3 s never reaches the model.
                if (
                    rms_dbfs < SILENCE_RMS_DBFS_THRESHOLD
                    and audio_duration_s < SILENCE_MAX_DURATION_S
                ):
                    logger.info(
                        "instant_silence_rejected",
                        session_id=session_id,
                        audio_duration_s=round(audio_duration_s, 2),
                        decoded_samples=decoded_samples,
                        sample_rate=sr,
                        audio_max_abs=round(audio_max_abs, 6),
                        rms_dbfs=round(rms_dbfs, 1),
                    )
                    await websocket.send_json(
                        {"type": "segment", "segments": [], "is_silent": True}
                    )
                    continue

                # Short chunks (<1 s) are unreliable for instant transcription —
                # still streamed for final transcription, just not shown live.
                if audio_duration_s < 1.0:
                    logger.info(
                        "instant_short_chunk_rejected",
                        session_id=session_id,
                        audio_duration_s=round(audio_duration_s, 2),
                        decoded_samples=decoded_samples,
                        sample_rate=sr,
                        rms_dbfs=round(rms_dbfs, 1),
                    )
                    await websocket.send_json(
                        {"type": "segment", "segments": [], "is_silent": False}
                    )
                    continue

                # Sanity check: confirm decoded audio has real signal before
                # wasting GPU cycles (catches silent decode failures).
                if audio_max_abs < 1e-5:
                    logger.warning(
                        "instant_zero_audio_rejected",
                        session_id=session_id,
                        audio_duration_s=round(audio_duration_s, 2),
                        decoded_samples=decoded_samples,
                        sample_rate=sr,
                        audio_max_abs=audio_max_abs,
                        rms_dbfs=round(rms_dbfs, 1),
                    )
                    await websocket.send_json(
                        {"type": "segment", "segments": [], "is_silent": True}
                    )
                    continue

                models = model_manager.get_models()
                asr_model = models.get("asr") if models else None
                if not asr_model:
                    models = model_manager.load()
                    asr_model = models.get("asr")
                if not asr_model:
                    raise RuntimeError("ASR model not available after load")

                transcript_error = None
                result: dict = {}
                try:
                    result = transcribe_words(asr_model, audio_np, session_language)
                    segments = result["segments"]
                    words = result["words"]
                except Exception as e:
                    transcript_error = f"{type(e).__name__}: {e}"
                    segments, words = [], []

                elapsed_s = time.monotonic() - chunk_start
                full_text = " ".join(
                    s["text"].strip() for s in segments if s.get("text", "").strip()
                )

                chunk_flatness = round(_spectral_flatness(audio_np), 4)
                chunk_impulsive = _chunk_impulsive(audio_np, sr)

                logger.info(
                    "instant_transcribe",
                    session_id=session_id,
                    audio_duration_s=round(audio_duration_s, 2),
                    decoded_samples=decoded_samples,
                    sample_rate=sr,
                    rms_dbfs=round(rms_dbfs, 1),
                    peak_dbfs=round(peak_dbfs, 1),
                    clipping_pct=clipping_pct,
                    segment_count=len(segments),
                    word_count=len(words),
                    transcript=full_text[:500],
                    language=session_language or "auto",
                    elapsed_s=round(elapsed_s, 3),
                    rt_factor=round(audio_duration_s / elapsed_s, 2)
                    if elapsed_s > 0
                    else 0,
                    transcript_error=transcript_error,
                    chunk_flatness=chunk_flatness,
                    chunk_impulsive=chunk_impulsive,
                    cuda_allocated_mib=_cuda_allocated_mib(),
                )

                if transcript_error:
                    logger.warning(
                        "instant_transcribe_warning",
                        session_id=session_id,
                        audio_duration_s=round(audio_duration_s, 2),
                        error=transcript_error,
                        chunk_flatness=chunk_flatness,
                        chunk_impulsive=chunk_impulsive,
                    )
                    await websocket.send_json(
                        {"type": "segment", "segments": [], "is_silent": True}
                    )
                else:
                    await websocket.send_json(
                        {
                            "type": "segment",
                            "segments": [
                                {
                                    "start": s["start"],
                                    "end": s["end"],
                                    "text": s["text"],
                                }
                                for s in segments
                            ],
                            # Flag as silent when the model ran but found no
                            # speech (catches very quiet real speech).
                            "is_silent": len(words) == 0,
                        }
                    )
            except Exception as e:
                # Catch unexpected errors so the websocket stays open
                logger.error(
                    "instant_transcribe_error",
                    session_id=session_id,
                    error=f"{type(e).__name__}: {e}",
                )
            finally:
                # Per-chunk release: the allocator's high-water mark would
                # otherwise stay reserved between utterances on the shared GPU.
                release_gpu_cache()
    except WebSocketDisconnect:
        pass
    finally:
        model_manager.end_user()


def _warmup() -> None:
    """Load Parakeet and force triton's JIT compile at container boot.

    Without this, the first WS utterance after every (re)deploy pays
    ~30-60s of model load + triton kernel compilation inside the server's
    instant-transcribe timeout, which degrades the whole session to
    transcript-at-finalize. Triton's compile cache persists across idle
    unload/reload inside this container; only a container restart pays
    this warmup again.
    """
    model_manager.begin_user()
    try:
        try:
            models = model_manager.load()
            asr = models.get("asr")
            if asr is not None:
                # 1 s of silence is enough to launch the encoder kernels
                # triton compiles; the transcript is (validly) empty.
                transcribe_words(asr, np.zeros(16000, dtype="float32"), language="en")
        except Exception:
            # Never block serving on warmup failure — the lazy per-session
            # load path stays in charge.
            logger.warning("live_warmup_failed", exc_info=True)
    finally:
        model_manager.end_user()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: preload + JIT-warm Parakeet so the first instant utterance is
    # served warm. The idle-unload watchdog still reclaims the GPU after
    # ``live_idle_grace_seconds`` of no sessions.
    try:
        await asyncio.to_thread(_warmup)
        logger.info("live_warmup_complete")
    except Exception:
        logger.exception("live_warmup_error")
    try:
        yield
    finally:
        model_manager.shutdown()


app.router.lifespan_context = lifespan
