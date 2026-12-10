"""Full service: pipeline JobResult shape, stage transitions, GPU-cache
release, and poller failure semantics."""

import asyncio
import base64
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

import full as full_mod
from full import _process_job, poll_once, run_pipeline

# ---------- run_pipeline / JobResult shape ----------


def _models():
    return {"asr": MagicMock(), "diarize": MagicMock()}


def _wired_pipeline(monkeypatch, words=None, probs=None, language="auto"):
    words = (
        words
        if words is not None
        else [
            {"word": "hello", "start": 0.0, "end": 0.5},
            {"word": "world", "start": 0.6, "end": 1.0},
        ]
    )
    probs = probs if probs is not None else np.array([[1.0, 0.0], [1.0, 0.0]])
    monkeypatch.setattr(
        full_mod,
        "transcribe_words",
        MagicMock(return_value={"words": words, "segments": [], "language": language}),
    )
    monkeypatch.setattr(full_mod, "diarize_probs", MagicMock(return_value=probs))
    monkeypatch.setattr(full_mod.settings, "s1mini_url", "")
    return full_mod.transcribe_words, full_mod.diarize_probs


def test_jobresult_exact_shape(monkeypatch):
    _wired_pipeline(monkeypatch)
    result = run_pipeline(
        _models(),
        np.zeros(16000, dtype=np.float32),
        16000,
        "auto",
    )
    # Exact top-level contract (utterance_spans/utterance_ids are gone).
    assert set(result) == {
        "segments",
        "full_transcript",
        "speaker_map",
        "speaker_segments",
        "speaker_embeddings",
    }
    assert result["speaker_map"] == {}
    assert result["speaker_embeddings"] == {}
    assert set(result["full_transcript"]) == {"segments", "language"}

    (segment,) = result["segments"]
    assert set(segment) == {"start", "end", "text", "speaker", "words", "raw_text"}
    assert set(segment["words"][0]) == {"start", "end", "word", "speaker", "overlap"}
    assert segment["speaker"] == "SPEAKER_00"
    assert segment["raw_text"] == segment["text"] == "hello world"

    (speaker_segment,) = result["speaker_segments"]
    assert set(speaker_segment) == {"speaker", "start", "end", "text", "audio"}
    assert speaker_segment["speaker"] == "SPEAKER_00"
    assert base64.b64decode(speaker_segment["audio"]).startswith(b"OggS")


def test_empty_transcription_yields_empty_result(monkeypatch):
    _wired_pipeline(monkeypatch, words=[])
    result = run_pipeline(_models(), np.zeros(16, dtype=np.float32), 16000, None)
    assert result == {
        "segments": [],
        "full_transcript": {"segments": [], "language": "auto"},
        "speaker_map": {},
        "speaker_segments": [],
        "speaker_embeddings": {},
    }


def test_normalization_replaces_text_and_keeps_raw(monkeypatch):
    _wired_pipeline(monkeypatch)
    monkeypatch.setattr(full_mod, "MIN_NORMALIZE_WORDS", 0)
    monkeypatch.setattr(
        full_mod.normalizer, "clean", MagicMock(return_value="Hello, world!")
    )
    result = run_pipeline(_models(), np.zeros(16000, dtype=np.float32), 16000, "en")
    (segment,) = result["segments"]
    assert segment["text"] == "Hello, world!"
    assert segment["raw_text"] == "hello world"


def test_short_turns_skip_normalization(monkeypatch):
    _wired_pipeline(monkeypatch, words=[{"word": "hi", "start": 0.0, "end": 0.5}])
    clean = MagicMock(side_effect=AssertionError("must not normalize <4 words"))
    monkeypatch.setattr(full_mod.normalizer, "clean", clean)
    result = run_pipeline(_models(), np.zeros(16000, dtype=np.float32), 16000, "en")
    assert result["segments"][0]["text"] == "hi"


def test_non_english_jobs_skip_normalization(monkeypatch):
    _wired_pipeline(monkeypatch, language="de")
    monkeypatch.setattr(full_mod, "MIN_NORMALIZE_WORDS", 0)
    clean = MagicMock(side_effect=AssertionError("must not normalize non-English"))
    monkeypatch.setattr(full_mod.normalizer, "clean", clean)
    result = run_pipeline(_models(), np.zeros(16000, dtype=np.float32), 16000, "de")
    assert result["segments"][0]["text"] == "hello world"


def test_multiple_speakers_get_ordered_labels(monkeypatch):
    words = [
        {"word": "one", "start": 0.0, "end": 0.4},
        {"word": "two", "start": 0.5, "end": 0.9},
        {"word": "three", "start": 1.0, "end": 1.4},
    ]
    probs = np.zeros((15, 3))
    probs[0:4, 0] = 0.9  # 0.0-0.4
    probs[5:9, 1] = 0.9  # 0.5-0.9
    probs[10:14, 0] = 0.9  # 1.0-1.4 back to first speaker
    _wired_pipeline(monkeypatch, words=words, probs=probs)
    result = run_pipeline(_models(), np.zeros(24000, dtype=np.float32), 16000, "auto")
    speakers = [s["speaker"] for s in result["segments"]]
    assert speakers == ["SPEAKER_00", "SPEAKER_01", "SPEAKER_00"]


def test_extract_segment_opus_clamps_spans():
    from full import _extract_segment_opus

    encoded = _extract_segment_opus(np.arange(10, dtype=np.float32), 10, [(-1.0, 0.5)])
    assert base64.b64decode(encoded).startswith(b"OggS")


def test_extract_segment_opus_skips_empty_spans():
    from full import _extract_segment_opus

    assert (
        _extract_segment_opus(np.arange(10, dtype=np.float32), 10, [(0.5, 0.2)]) == ""
    )
    assert _extract_segment_opus(np.arange(10, dtype=np.float32), 10, []) == ""


# ---------- stage transitions + GPU cache release ----------


def _job_client(payload: dict) -> MagicMock:
    audio_response = MagicMock()
    audio_response.json.return_value = payload
    complete_response = MagicMock(status_code=200)
    client = MagicMock()
    client.get = AsyncMock(return_value=audio_response)
    client.post = AsyncMock(return_value=complete_response)
    return client


@pytest.fixture
def wired_job(monkeypatch):
    release = MagicMock()
    monkeypatch.setattr(full_mod.model_manager, "load", MagicMock(return_value={}))
    monkeypatch.setattr(full_mod.model_manager, "begin_user", MagicMock())
    monkeypatch.setattr(full_mod.model_manager, "end_user", MagicMock())
    monkeypatch.setattr(full_mod.model_manager, "record_activity", MagicMock())
    monkeypatch.setattr(full_mod, "release_gpu_cache", release)
    monkeypatch.setattr(
        full_mod, "run_pipeline", MagicMock(return_value={"segments": []})
    )
    # Decoding the claimed audio is a full-path concern tested separately;
    # return an empty waveform so the job runner needs no ffmpeg here.
    monkeypatch.setattr(
        full_mod,
        "concatenate_segments",
        MagicMock(return_value=(np.zeros(1600, dtype=np.float32), 16000)),
    )
    return release


def _job_payload():
    return {
        "audio_segments": [base64.b64encode(b"opus-bytes").decode()],
        "timestamps": ["2025-01-01T00:00:00"],
    }


def test_process_job_stage_transitions_and_complete(wired_job):
    client = _job_client(_job_payload())
    asyncio.run(_process_job(client, {"job_id": 3, "job_type": "full"}))
    stage_posts = [
        call.kwargs["json"]["stage"]
        for call in client.post.call_args_list
        if "/stage/" in call.args[0]
    ]
    assert stage_posts == ["concatenating", "transcribing", "diarizing", "done"]
    complete_calls = [
        c for c in client.post.call_args_list if "/complete/" in c.args[0]
    ]
    assert complete_calls and complete_calls[0].kwargs["json"] == {"segments": []}


def test_process_job_releases_gpu_cache_after_completion(wired_job):
    """Completed jobs return the allocator's full-session high-water mark
    to the driver — without this the worker ratchets toward the card limit
    and starves speaker-id into CUDA OOM."""
    client = _job_client(_job_payload())
    asyncio.run(_process_job(client, {"job_id": 3, "job_type": "full"}))
    wired_job.assert_called_once_with()


def test_process_job_releases_gpu_cache_on_failure(wired_job):
    """Failed jobs (e.g. undecodable audio) also release the peak."""
    full_mod.run_pipeline.side_effect = ValueError("decode failed")
    client = _job_client(_job_payload())
    with pytest.raises(ValueError):
        asyncio.run(_process_job(client, {"job_id": 4, "job_type": "full"}))
    wired_job.assert_called_once_with()
    fail_calls = [c for c in client.post.call_args_list if "/fail/" in c.args[0]]
    assert fail_calls and fail_calls[0].kwargs["json"]["error"].startswith("ValueError")


def test_process_job_passes_language_through(wired_job):
    client = _job_client(_job_payload())
    asyncio.run(
        _process_job(client, {"job_id": 5, "job_type": "full", "language": "auto"})
    )
    assert full_mod.run_pipeline.call_args.args[3] is None
    asyncio.run(
        _process_job(client, {"job_id": 6, "job_type": "full", "language": "en"})
    )
    assert full_mod.run_pipeline.call_args.args[3] == "en"


# ---------- poller ----------


def test_poll_returns_false_on_204():
    client = MagicMock()
    client.post = AsyncMock(return_value=MagicMock(status_code=204))
    assert asyncio.run(poll_once(client)) is False


def test_poll_reports_per_job_failure_and_continues():
    """Failure bookkeeping is _process_job's job: poll_once must NOT post a
    second /fail report — the duplicate hit an already-failed job and always
    failed ("Unable to report transcription job failure", job 11957)."""
    claim = MagicMock(status_code=200)
    claim.json.return_value = {"job_id": 7, "job_type": "full"}
    client = MagicMock()
    client.post = AsyncMock(return_value=claim)
    with patch(
        "full._process_job",
        new_callable=AsyncMock,
        side_effect=RuntimeError("decode failed"),
    ):
        assert asyncio.run(poll_once(client))
    # claim only — no duplicate fail report
    assert client.post.call_count == 1
    assert full_mod._oom_streak == 0  # non-OOM failure: normal cadence


# ---------- OOM circuit breaker ----------


def _oom_claim_client(job_id=9):
    claim = MagicMock(status_code=200)
    claim.json.return_value = {"job_id": job_id, "job_type": "full"}
    client = MagicMock()
    client.post = AsyncMock(return_value=claim)
    return client


def test_is_oom_detects_torch_and_generic():
    class OutOfMemoryError(Exception):
        pass

    assert full_mod.is_oom(OutOfMemoryError("CUDA out of memory"))
    assert full_mod.is_oom(RuntimeError("CUDA out of memory. Tried to allocate"))
    assert not full_mod.is_oom(RuntimeError("decode failed"))
    assert not full_mod.is_oom(ValueError("boom"))


def test_oom_backoff_schedule():
    assert full_mod.oom_backoff_seconds(0) == 0.0
    assert full_mod.oom_backoff_seconds(1) == 60.0  # first OOM: 60 s
    assert full_mod.oom_backoff_seconds(2) == 300.0  # then 5 min
    assert full_mod.oom_backoff_seconds(5) == 300.0  # capped, not exponential


def test_poll_backs_off_after_first_oom(monkeypatch):
    monkeypatch.setattr(full_mod, "_oom_streak", 0)
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    with (
        patch("full._process_job", new_callable=AsyncMock) as proc,
        patch("full.asyncio.sleep", side_effect=fake_sleep),
    ):
        proc.side_effect = RuntimeError("CUDA out of memory. Tried to allocate")
        assert asyncio.run(poll_once(_oom_claim_client()))
    assert full_mod._oom_streak == 1
    assert sleeps == [60.0]


def test_poll_backs_off_longer_on_consecutive_oom(monkeypatch):
    monkeypatch.setattr(full_mod, "_oom_streak", 1)  # previous job OOM'd
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    with (
        patch("full._process_job", new_callable=AsyncMock) as proc,
        patch("full.asyncio.sleep", side_effect=fake_sleep),
    ):
        proc.side_effect = RuntimeError("CUDA out of memory. Tried to allocate")
        assert asyncio.run(poll_once(_oom_claim_client()))
    assert full_mod._oom_streak == 2
    assert sleeps == [300.0]


def test_poll_success_resets_oom_streak(monkeypatch):
    monkeypatch.setattr(full_mod, "_oom_streak", 3)
    with patch("full._process_job", new_callable=AsyncMock):
        assert asyncio.run(poll_once(_oom_claim_client()))
    assert full_mod._oom_streak == 0
