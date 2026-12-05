"""WS instant flow: guards, transcription path, GPU-cache release."""

import base64
import io
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from fastapi import WebSocketDisconnect

import live as live_mod
from live import ws_instant


class FakeWebSocket:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.sent = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def receive_bytes(self):
        if not self._chunks:
            raise WebSocketDisconnect()
        return self._chunks.pop(0)

    async def send_json(self, payload):
        self.sent.append(payload)


def _opus_bytes(samples, sr=16000):
    buffer = io.BytesIO()
    sf.write(buffer, samples, sr, format="OGG", subtype="OPUS")
    return buffer.getvalue()


def _speech_samples(sr=16000, seconds=1.5):
    t = np.linspace(0, seconds, int(sr * seconds), endpoint=False)
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


@pytest.fixture
def wired(monkeypatch):
    """Patch the model manager, the ASR fake, and the GPU-cache release."""
    fake_asr = MagicMock(name="asr")
    transcribe = MagicMock(
        return_value={
            "words": [{"word": "hello", "start": 0.0, "end": 0.5}],
            "segments": [{"start": 0.0, "end": 0.5, "text": "Hello."}],
            "language": "auto",
        }
    )
    release = MagicMock()
    monkeypatch.setattr(
        live_mod.model_manager, "get_models", MagicMock(return_value={"asr": fake_asr})
    )
    monkeypatch.setattr(
        live_mod.model_manager, "load", MagicMock(return_value={"asr": fake_asr})
    )
    monkeypatch.setattr(live_mod.model_manager, "begin_user", MagicMock())
    monkeypatch.setattr(live_mod.model_manager, "end_user", MagicMock())
    monkeypatch.setattr(live_mod, "transcribe_words", transcribe)
    monkeypatch.setattr(live_mod, "release_gpu_cache", release)
    return transcribe, release


async def _run(chunks, wired):
    transcribe, release = wired
    sock = FakeWebSocket(chunks)
    await ws_instant(sock, session_id=42)
    return sock, transcribe, release


async def test_silence_guard_rejects_short_silent_audio(wired):
    chunk = _opus_bytes(np.zeros(int(16000 * 0.5), dtype=np.float32))
    sock, transcribe, _ = await _run([chunk], wired)
    assert sock.accepted
    assert sock.sent == [{"type": "segment", "segments": [], "is_silent": True}]
    transcribe.assert_not_called()


async def test_short_chunk_rejected_without_silence_flag(wired):
    chunk = _opus_bytes(_speech_samples(seconds=0.5))
    sock, transcribe, _ = await _run([chunk], wired)
    assert sock.sent == [{"type": "segment", "segments": [], "is_silent": False}]
    transcribe.assert_not_called()


async def test_zero_audio_guard_rejects_long_silent_audio(wired):
    # 3.5 s of digital silence: passes the RMS (<-70 dBFS but >=3 s) and
    # short-chunk guards, then trips the all-zero guard.
    chunk = _opus_bytes(np.zeros(int(16000 * 3.5), dtype=np.float32))
    sock, transcribe, _ = await _run([chunk], wired)
    assert sock.sent == [{"type": "segment", "segments": [], "is_silent": True}]
    transcribe.assert_not_called()


async def test_successful_chunk_streams_segments_and_releases_gpu(wired):
    transcribe, release = wired
    chunk = _opus_bytes(_speech_samples())
    sock, _, _ = await _run([chunk], wired)
    assert sock.sent[-1] == {
        "type": "segment",
        "segments": [{"start": 0.0, "end": 0.5, "text": "Hello."}],
        "is_silent": False,
    }
    assert transcribe.call_count == 1
    assert release.call_count == 1


async def test_transcription_error_is_caught_and_reports_silent(wired):
    transcribe, _ = wired
    transcribe.side_effect = RuntimeError("cuda exploded")
    chunk = _opus_bytes(_speech_samples())
    sock, _, release = await _run([chunk], wired)
    assert sock.sent == [{"type": "segment", "segments": [], "is_silent": True}]
    assert release.call_count == 1  # released even on failure


async def test_per_session_language_cache_reused_across_chunks(wired):
    transcribe, _ = wired
    chunks = [_opus_bytes(_speech_samples()), _opus_bytes(_speech_samples())]
    sock, _, _ = await _run(chunks, wired)
    assert transcribe.call_count == 2
    # The cached session language (None → auto) is passed on every chunk.
    assert all(call.args[2] is None for call in transcribe.call_args_list)
    assert sock.sent[-1]["is_silent"] is False


async def test_empty_transcription_is_flagged_silent(wired):
    transcribe, _ = wired
    transcribe.return_value = {"words": [], "segments": [], "language": "auto"}
    chunk = _opus_bytes(_speech_samples())
    sock, _, _ = await _run([chunk], wired)
    assert sock.sent[-1]["is_silent"] is True


async def test_receive_error_ends_session_without_crash(wired):
    # Garbage that soundfile cannot decode → the per-chunk handler logs and
    # the loop continues until the disconnect.
    garbage = base64.b64encode(b"not audio").decode()
    chunk = _opus_bytes(_speech_samples())
    sock, transcribe, release = await _run([garbage, chunk], wired)
    # The good chunk after the bad one still transcribed.
    assert transcribe.call_count == 1
    assert sock.sent[-1]["is_silent"] is False
    assert release.call_count == 2


def test_health_shape():
    import asyncio

    with patch.object(live_mod.model_manager, "get_models", return_value={}):
        response = asyncio.run(live_mod.health())
    assert response["status"] == "ok"
    assert response["models_loaded"] is False
    assert "active_sessions" in response
    assert "last_activity" in response


def test_warmup_loads_models_and_compiles(monkeypatch):
    """Boot warmup: load Parakeet and run one silence transcribe (triton JIT)."""
    fake_asr = MagicMock(name="asr")
    transcribe = MagicMock(return_value={"words": [], "segments": [], "language": "en"})
    monkeypatch.setattr(
        live_mod.model_manager, "load", MagicMock(return_value={"asr": fake_asr})
    )
    monkeypatch.setattr(live_mod.model_manager, "begin_user", MagicMock())
    monkeypatch.setattr(live_mod.model_manager, "end_user", MagicMock())
    monkeypatch.setattr(live_mod, "transcribe_words", transcribe)

    live_mod._warmup()

    live_mod.model_manager.load.assert_called_once_with()
    assert transcribe.call_count == 1
    audio = transcribe.call_args.args[1]
    assert len(audio) == 16000  # 1 s of silence at 16 kHz


def test_warmup_survives_model_load_failure(monkeypatch):
    """A failed warmup logs and leaves the lazy path in charge, never raises."""
    monkeypatch.setattr(
        live_mod.model_manager,
        "load",
        MagicMock(side_effect=RuntimeError("CUDA unavailable")),
    )
    monkeypatch.setattr(live_mod.model_manager, "begin_user", MagicMock())
    monkeypatch.setattr(live_mod.model_manager, "end_user", MagicMock())

    live_mod._warmup()  # must not raise

    live_mod.model_manager.end_user.assert_called_once_with()


def test_warmup_runs_during_lifespan_startup(monkeypatch):
    """The lifespan calls the warmup before serving, and shuts down after."""
    called = []
    monkeypatch.setattr(live_mod, "_warmup", lambda: called.append(True))
    shutdown = MagicMock()
    monkeypatch.setattr(live_mod.model_manager, "shutdown", shutdown)

    async def run():
        async with live_mod.lifespan(live_mod.app):
            pass

    import asyncio

    asyncio.run(run())
    assert called == [True]
    shutdown.assert_called_once_with()
