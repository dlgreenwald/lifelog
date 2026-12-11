"""Merged service (#226): one process, one shared Parakeet.

Guards the invariants the merge exists for: live's WS surface and full's
poller must run against a SINGLE ModelManager (one Parakeet copy on the
GPU), the merged lifespan must start the poller and warm the shared
manager, and the health endpoint must report the shared state.
"""

import asyncio
from unittest.mock import patch

import full as full_mod
import live as live_mod
import service as service_mod
from service import app, health, model_manager


def test_live_and_full_share_one_model_manager():
    """The whole point of #226: no second Parakeet instance."""
    assert live_mod.model_manager is service_mod.model_manager
    assert full_mod.model_manager is service_mod.model_manager


def test_merged_load_models_shape(monkeypatch):
    """The shared load fn returns both keys — the WS surface reads 'asr',
    run_pipeline reads 'asr' and 'diarize'."""
    monkeypatch.setattr(service_mod, "load_parakeet", lambda *a, **k: "asr-fake")
    monkeypatch.setattr(service_mod, "load_diarization", lambda *a, **k: "diar-fake")
    models = service_mod._merged_load_models()
    assert set(models.keys()) == {"asr", "diarize"}


def test_service_uses_live_app_with_merged_title():
    assert service_mod.app is live_mod.app
    assert app.title == "LifeLog transcription"


def test_health_reports_shared_manager_state():
    with patch.object(
        service_mod.model_manager, "get_models", return_value={"asr": object()}
    ):
        out = asyncio.run(health())
    assert out["status"] == "ok"
    assert out["models_loaded"] is True
    assert "active_sessions" in out
    assert "last_activity" in out


def test_merged_manager_has_no_process_restart():
    """A restart would drop connected live WebSocket clients — the merged
    service must keep live's no-restart invariant."""
    assert model_manager._allow_process_restart is False


def test_lifespan_warms_and_starts_poller():
    """The merged lifespan runs live's warmup against the shared manager,
    starts full's poller task, and on shutdown cancels it + unloads."""
    warmup_calls: list[str] = []
    poll_loop_calls: list[str] = []

    def fake_warmup():
        warmup_calls.append("warmup")

    async def fake_poll_loop():
        poll_loop_calls.append("poll")
        await asyncio.sleep(3600)

    with (
        patch.object(service_mod, "_warmup", side_effect=fake_warmup),
        patch.object(service_mod, "_poll_loop", side_effect=fake_poll_loop),
        patch.object(service_mod.model_manager, "shutdown") as shutdown_mock,
    ):

        async def run():
            async with service_mod.lifespan(app):
                # The poll task is running inside the lifespan.
                await asyncio.sleep(0.05)
                assert poll_loop_calls == ["poll"]

        asyncio.run(asyncio.wait_for(run(), timeout=5))
    assert warmup_calls == ["warmup"]
    shutdown_mock.assert_called_once()


def test_shutdown_stops_watchdog_thread():
    """The mechanism service.py relies on: an unloaded manager's
    shutdown() must terminate its watchdog thread. full.py's standalone
    manager carries allow_process_restart=True — a live orphan watchdog
    os._exit(0)s the merged process 15 minutes after boot (82 container
    restarts overnight, 2026-12-10/11)."""
    from lifecycle import ModelManager

    m = ModelManager(dict, idle_unload_seconds=0, label="shutdown-test")
    thread = m._watchdog_thread
    assert thread is not None and thread.is_alive()
    m.shutdown()
    assert not thread.is_alive()
