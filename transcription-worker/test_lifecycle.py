"""ModelManager (shared lifecycle) tests: idle unload, user accounting,
and the process-restart insurance that only the full service enables."""

import time
from unittest.mock import MagicMock, patch

import pytest

from lifecycle import ModelManager


@pytest.fixture
def manager_fns(monkeypatch):
    unload_marker = MagicMock(name="unload_models")
    monkeypatch.setattr(
        "lifecycle.ModelManager._unload", lambda self: unload_marker(self._models)
    )
    return unload_marker


def _manager(load_result=None, **kwargs):
    loads = {"count": 0}

    def load_fn():
        loads["count"] += 1
        return load_result if load_result is not None else {"asr": "stub"}

    manager = ModelManager(
        load_fn, idle_unload_seconds=5, warm_keepalive_seconds=1, **kwargs
    )
    return manager, loads


def test_load_calls_load_fn_once_and_reuses_models():
    manager, loads = _manager()
    first = manager.load()
    second = manager.load()
    assert first == {"asr": "stub"}
    assert second is first
    assert loads["count"] == 1


def test_record_activity_updates_last_activity():
    manager, _ = _manager()
    manager._last_activity = 0.0
    manager.record_activity()
    assert manager._last_activity > 0
    assert manager._last_activity <= time.time()


def test_begin_and_end_user_track_active_count():
    manager, _ = _manager()
    manager.begin_user()
    manager.begin_user()
    assert manager._active_users == 2
    manager.end_user()
    manager.end_user()
    assert manager._active_users == 0


def test_check_idle_does_not_unload_with_active_users(manager_fns):
    manager, _ = _manager()
    manager.load()
    manager._last_activity = time.time() - 10000  # ancient
    manager.begin_user()
    manager._check_idle()
    assert manager_fns.call_count == 0
    assert manager.get_models() != {}


def test_check_idle_unloads_after_timeout_plus_warmup(manager_fns):
    manager, _ = _manager()
    manager.load()
    manager._active_users = 0
    manager._last_activity = time.time() - 10000
    manager._check_idle()
    assert manager_fns.call_count == 1


def test_check_idle_no_unload_within_threshold(manager_fns):
    manager, _ = _manager()
    manager.load()
    manager._last_activity = time.time() - 2  # threshold is 5+1=6s
    manager._check_idle()
    assert manager_fns.call_count == 0


def test_health_shape_fields_present(manager_fns):
    manager, _ = _manager()
    manager.load()
    assert bool(manager.get_models()) is True
    assert isinstance(manager._last_activity, float)


def test_full_service_restarts_after_restart_threshold(manager_fns):
    """Full service: when idleness exceeds the restart threshold (and the
    unload stage has passed), the watchdog calls ``os._exit(0)`` so
    docker-compose's ``restart: unless-stopped`` policy resurrects the
    container and reclaims GPU memory the in-process unload cannot."""
    manager, _ = _manager(
        allow_process_restart=True,
        restart_threshold_seconds=20,
    )
    manager.load()
    manager._active_users = 0
    manager._last_activity = time.time() - 100
    with patch("os._exit") as exit_marker:
        manager._check_idle()
    exit_marker.assert_called_once_with(0)


def test_restart_requires_unload_stage_first(manager_fns):
    """Restart must not fire before the unload-stage threshold has passed:
    the unload threshold is the gate, not restart_threshold by itself."""
    manager, _ = _manager(
        allow_process_restart=True,
        restart_threshold_seconds=20,
    )
    manager.load()
    manager._active_users = 0
    # Idle 10s: unload threshold (6s) passed, restart threshold (20s) not.
    manager._last_activity = time.time() - 10
    with patch("os._exit") as exit_marker:
        manager._check_idle()
    exit_marker.assert_not_called()


def test_live_service_never_restarts(manager_fns):
    """Live: unload-only, NO process restart — a restart would drop
    connected WS clients."""
    manager, _ = _manager()
    assert manager._allow_process_restart is False
    manager.load()
    manager._active_users = 0
    manager._last_activity = time.time() - 10000
    with patch("os._exit") as exit_marker:
        manager._check_idle()
    exit_marker.assert_not_called()
    assert manager_fns.call_count == 1


def test_unload_failure_forces_restart(manager_fns, monkeypatch):
    """If unload_models raises, the watchdog exits(1) so the container is
    resurrected from whatever CUDA state broke the unload."""
    manager, _ = _manager()
    monkeypatch.setattr(
        "lifecycle.ModelManager._unload",
        lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    manager.load()
    manager._active_users = 0
    manager._last_activity = time.time() - 10000
    with patch("os._exit") as exit_marker:
        manager._check_idle()
    exit_marker.assert_called_once_with(1)


def test_shutdown_unloads_and_stops_watchdog(manager_fns):
    manager, _ = _manager()
    manager.load()
    thread = manager._watchdog_thread
    manager.shutdown()
    assert manager_fns.call_count == 1
    assert not thread.is_alive()


def test_load_failure_leaves_models_empty_and_reraises():
    def bad_loader():
        raise RuntimeError("no GPU")

    manager = ModelManager(bad_loader, idle_unload_seconds=0)
    with pytest.raises(RuntimeError):
        manager.load()
    assert manager.get_models() == {}


def test_watchdog_thread_is_daemon():
    manager, _ = _manager()
    assert manager._watchdog_thread.daemon is True
    manager.shutdown()
