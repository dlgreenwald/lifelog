"""Merged transcription service (issue #226).

One process serves both surfaces that used to be separate containers:

- ``WS /ws/instant/{session_id}`` — the instant stream (from live.py).
- The full-job poller (from full.py) — claims jobs from the server's
  internal API and runs Parakeet ASR + Nemotron-3 diarization + S1-mini
  cleanup.

Both surfaces share ONE ModelManager and therefore ONE Parakeet instance.
Before the merge, live and full each loaded their own copy (~2.6-2.9 GiB
allocated each), which doubled GPU residency and — combined with Ollama on
the same card — left big full jobs short of the headroom they need
(session 3945's CUDA OOM hot-loop, the OOM-era transcription_failed
recordings of sessions 3907/3943/3992/3728).

Policy notes:

- ``allow_process_restart=False``: live's no-restart invariant is
  load-bearing (a restart drops connected WebSocket clients mid-stream),
  so it wins over full's old self-restart insurance.
- Idle unload: one knob (``IDLE_UNLOAD_SECONDS``, default 600) — longer
  than live's old 120 s so a slow job stream doesn't saw-tooth the model
  in and out of VRAM, shorter than running forever.
- The merged load function returns both ``"asr"`` and ``"diarize"`` keys:
  live sessions pay Nemotron's ~0.4 GiB residency too, in exchange for a
  single copy of the big model.
"""

import asyncio
from contextlib import asynccontextmanager

import structlog

from config import settings
from full import _poll_loop
from lifecycle import ModelManager
from live import _warmup
from models import load_diarization, load_parakeet

logger = structlog.get_logger()


def _merged_load_models() -> dict:
    return {
        "asr": load_parakeet(settings.parakeet_model, settings.model_cache_dir),
        "diarize": load_diarization(
            settings.diarization_model, settings.model_cache_dir
        ),
    }


model_manager = ModelManager(
    _merged_load_models,
    idle_unload_seconds=settings.idle_unload_seconds,
    warm_keepalive_seconds=settings.warm_keepalive_seconds,
    allow_process_restart=False,
    label="merged",
)

# Both surfaces run against the shared manager: the WS handler reads
# live.model_manager and the poller reads full.model_manager — point both
# names at the one instance so a single Parakeet serves everything. The
# per-module managers constructed at import are STOPPED immediately: their
# watchdog threads are NOT harmless — full.py's manager carries
# allow_process_restart=True (its standalone self-restart insurance), and
# 15 minutes after boot its idle check calls os._exit(0), killing the
# whole merged process (82 container restarts overnight, 2026-12-10/11).
# shutdown() on an unloaded manager only stops the watchdog thread.
import full as _full
import live as _live
from full import model_manager as _full_standalone_manager
from live import model_manager as _live_standalone_manager

_live.model_manager = model_manager
_full.model_manager = model_manager
_full_standalone_manager.shutdown()
_live_standalone_manager.shutdown()
del _full_standalone_manager, _live_standalone_manager


async def _start_poller() -> asyncio.Task:
    return asyncio.create_task(_poll_loop())


@asynccontextmanager
async def lifespan(app):
    # Warm Parakeet (triton JIT) at boot so the first WS utterance doesn't
    # pay model load + kernel compile inside the instant-transcribe timeout.
    try:
        await asyncio.to_thread(_warmup)
        logger.info("service_warmup_complete")
    except Exception:
        logger.exception("service_warmup_error")
    poll_task = await _start_poller()
    try:
        yield
    finally:
        poll_task.cancel()
        await asyncio.gather(poll_task, return_exceptions=True)
        model_manager.shutdown()


app = _live.app
app.title = "LifeLog transcription"
app.router.lifespan_context = lifespan


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "models_loaded": bool(model_manager.get_models()),
        "active_sessions": model_manager._active_users,
        "last_activity": model_manager._last_activity,
    }
