"""Idle-unload lifecycle shared by the live and full services.

``ModelManager`` tracks concurrent users (jobs for the full poller, open
WebSocket sessions for live) and a watchdog thread unloads the models once
nobody is active and idleness exceeds the service's grace window.

The full service keeps a second stage — process restart via ``os._exit`` —
as insurance against CUDA state the in-process unload cannot free. The live
service never restarts: a restart would drop connected instant clients, so
``allow_process_restart=False`` there.
"""

from __future__ import annotations

import logging
import threading
import time

import structlog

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


def _cuda_allocated_mib() -> int:
    """CUDA allocated bytes in MiB for watchdog diagnostics (0 without CUDA)."""
    try:
        import torch

        if torch.cuda.is_available():
            return int(torch.cuda.memory_allocated() / 1024 / 1024)
    except Exception as e:
        logger.debug("Could not get CUDA memory: %s", e)
    return 0


class ModelManager:
    def __init__(
        self,
        load_fn,
        *,
        idle_unload_seconds: int,
        warm_keepalive_seconds: int = 0,
        allow_process_restart: bool = False,
        restart_threshold_seconds: int = 0,
        label: str = "model",
    ):
        self._load_fn = load_fn
        self._idle_unload_seconds = idle_unload_seconds
        self._warm_keepalive_seconds = warm_keepalive_seconds
        self._allow_process_restart = allow_process_restart
        self._restart_threshold_seconds = restart_threshold_seconds
        self._label = label
        self._models: dict = {}
        # RLock so that user accounting (which may hold the lock while
        # loading) can nest inside load() / get_models() / shutdown(),
        # preventing the watchdog from unloading while a job is running.
        self._lock = threading.RLock()
        self._last_activity = time.time()
        self._active_users = 0
        self._watchdog_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._watchdog_interval = 30
        self._start_watchdog()

    def _start_watchdog(self):
        def watchdog_loop():
            while not self._stop_event.wait(self._watchdog_interval):
                self._check_idle()

        self._watchdog_thread = threading.Thread(
            target=watchdog_loop, daemon=True, name="tw-watchdog"
        )
        self._watchdog_thread.start()
        logger.info(
            "Idle-unload watchdog started (service=%s, interval=%ds, "
            "idle_timeout=%ds, warm_keepalive=%ds, restart=%s)",
            self._label,
            self._watchdog_interval,
            self._idle_unload_seconds,
            self._warm_keepalive_seconds,
            self._restart_threshold_seconds if self._allow_process_restart else "off",
        )

    def _check_idle(self):
        if self._idle_unload_seconds == 0:
            return
        with self._lock:
            # Re-check active users under lock — begin_user() increments
            # under the same lock, so this is authoritative and prevents
            # the race where a user arrives between the check above and
            # the lock acquisition here.
            if self._active_users > 0:
                return
            idle = time.time() - self._last_activity
            threshold = self._idle_unload_seconds + self._warm_keepalive_seconds
            if idle < threshold:
                return
            # First stage: in-process unload. Drops the NeMo models and
            # releases most cached GPU blocks via ``gc.collect`` +
            # ``torch.cuda.empty_cache`` (see ``models.unload_models``).
            if self._models:
                logger.info(
                    "Models idle for %.1fs (timeout=%ds), "
                    "keys before unload=%d, cuda_allocated=%dMiB, unloading",
                    idle,
                    self._idle_unload_seconds,
                    len(self._models),
                    _cuda_allocated_mib(),
                )
                try:
                    self._unload()
                except Exception as exc:
                    logger.error(
                        "unload raised %s — forcing restart to recover CUDA state: %s",
                        type(exc).__name__,
                        exc,
                    )
                    import os as _os

                    _os._exit(1)
                logger.info(
                    "Models unloaded — keys after=%d, cuda_allocated=%dMiB",
                    len(self._models),
                    _cuda_allocated_mib(),
                )
            # Second stage (full service only): process restart. When
            # idleness exceeds the restart threshold AND unload has run at
            # least once, exit so docker-compose's ``restart: unless-stopped``
            # policy resurrects the container with fully reclaimed GPU
            # memory. ``os._exit`` skips atexit handlers / FastAPI shutdown
            # hooks that can hang on NeMo ``__del__`` chains.
            restart_threshold = int(self._restart_threshold_seconds or 0)
            if (
                self._allow_process_restart
                and restart_threshold > 0
                and idle >= restart_threshold
            ):
                logger.warning(
                    "Idle for %.1fs exceeds restart threshold %ds — "
                    "exiting so container can be resurrected and "
                    "release pinned GPU memory",
                    idle,
                    restart_threshold,
                )
                import os as _os

                _os._exit(0)

    def _unload(self):
        from models import unload_models

        unload_models(self._models)

    def load(self) -> dict:
        """Load models (acquiring the lock) and reset the idle timer."""
        with self._lock:
            self._last_activity = time.time()
            if not self._models:
                try:
                    self._models = self._load_fn()
                except Exception:
                    self._models = {}
                    raise
            return self._models

    def get_models(self) -> dict:
        """Current models dict without reloading. Thread-safe."""
        with self._lock:
            return self._models

    def record_activity(self):
        """Call on each request/chunk to reset the idle timer."""
        self._last_activity = time.time()

    def begin_user(self):
        """Register an active user (job or WS session), holding the lock so
        the watchdog's re-check inside _check_idle sees the count first."""
        with self._lock:
            self._active_users += 1

    def end_user(self):
        with self._lock:
            self._active_users -= 1

    def shutdown(self):
        self._stop_event.set()
        if self._watchdog_thread:
            self._watchdog_thread.join(timeout=5)
        with self._lock:
            if self._models:
                self._unload()
                logger.info("ModelManager shut down")
