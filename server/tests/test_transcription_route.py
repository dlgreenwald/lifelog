from datetime import datetime
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.routes.transcription import router


def _client():
    app = FastAPI()
    app.include_router(router, prefix="/internal/transcription")
    return TestClient(app)


def test_claim_returns_204_without_work():
    with patch(
        "lifelog.routes.transcription.db.claim_transcription_job",
        new_callable=AsyncMock,
        return_value=None,
    ):
        response = _client().post("/internal/transcription/claim")
    assert response.status_code == 204
    assert response.content == b""


def test_claim_serializes_job():
    job = {
        "id": 4,
        "session_id": 2,
        "window_start": datetime(2025, 1, 1, 10),
        "window_end": datetime(2025, 1, 1, 10, 10),
        "chunk_index": 0,
        "job_type": None,
        "result": None,
    }
    with patch(
        "lifelog.routes.transcription.db.claim_transcription_job",
        new_callable=AsyncMock,
        return_value=job,
    ):
        response = _client().post("/internal/transcription/claim")
    assert response.status_code == 200
    assert response.json()["job_type"] == "full"
    assert response.json()["window_start"] == "2025-01-01T10:00:00"


def test_stage_rejects_unknown_stage():
    response = _client().post("/internal/transcription/stage/4", json={"stage": "bad"})
    assert response.status_code == 422


def test_completion_persists_all_result_fields():
    with (
        patch(
            "lifelog.routes.transcription.db.get_transcription_job",
            new_callable=AsyncMock,
        ) as get_job,
        patch(
            "lifelog.routes.transcription.db.complete_transcription_job",
            new_callable=AsyncMock,
        ) as complete,
    ):
        get_job.return_value = {"id": 4, "status": "processing"}
        response = _client().post(
            "/internal/transcription/complete/4",
            json={
                "segments": [],
                "full_transcript": {"segments": []},
                "speaker_map": {},
                "speaker_segments": [{"speaker": "SPEAKER_00"}],
            },
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert complete.await_args.args == (
        4,
        {
            "segments": [],
            "full_transcript": {"segments": []},
            "speaker_map": {},
            "speaker_segments": [{"speaker": "SPEAKER_00"}],
            "speaker_embeddings": {},
        },
    )


def test_audio_rejects_non_processing_job():
    with patch(
        "lifelog.routes.transcription.db.get_transcription_job",
        new_callable=AsyncMock,
        return_value={"status": "done"},
    ):
        response = _client().get("/internal/transcription/audio/4")
    assert response.status_code == 409


def test_complete_is_idempotent_for_done_job():
    """A retried complete for an already-done job is a no-op success (#64)."""
    with (
        patch(
            "lifelog.routes.transcription.db.get_transcription_job",
            new_callable=AsyncMock,
        ) as get_job,
        patch(
            "lifelog.routes.transcription.db.complete_transcription_job",
            new_callable=AsyncMock,
        ) as complete,
    ):
        get_job.return_value = {"id": 4, "status": "done"}
        response = _client().post(
            "/internal/transcription/complete/4",
            json={
                "segments": [],
                "full_transcript": {"segments": []},
                "speaker_map": {},
                "speaker_segments": [],
            },
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "idempotent": True}
    complete.assert_not_awaited()


def test_fail_rejects_done_job():
    """A stale fail must not resurrect a done job (#64)."""
    with (
        patch(
            "lifelog.routes.transcription.db.get_transcription_job",
            new_callable=AsyncMock,
        ) as get_job,
        patch(
            "lifelog.routes.transcription.db.fail_transcription_job",
            new_callable=AsyncMock,
        ) as fail,
    ):
        get_job.return_value = {"id": 4, "status": "done"}
        response = _client().post(
            "/internal/transcription/fail/4",
            json={"error": "late duplicate"},
        )
    assert response.status_code == 409
    fail.assert_not_awaited()


def test_audio_payload_includes_voice_window():
    """#223: each segment in the job payload carries its device-reported
    voice window, serialized like created_at (naive-UTC ISO); absent window
    serializes as null."""
    job = {
        "id": 4,
        "session_id": 2,
        "status": "processing",
        "window_start": datetime(2025, 1, 1, 10),
        "window_end": datetime(2025, 1, 1, 10, 10),
    }
    utterances = [
        {
            "utterance_id": 11,
            "audio_filename": "a.enc",
            "created_at": datetime(2025, 1, 1, 10, 1),
            "voice_start_epoch": 1735725640,
            "voice_end_epoch": 1735725660,
        },
        {
            "utterance_id": 12,
            "audio_filename": "b.enc",
            "created_at": datetime(2025, 1, 1, 10, 2),
            "voice_start_epoch": None,
            "voice_end_epoch": None,
        },
    ]
    with (
        patch(
            "lifelog.routes.transcription.db.get_transcription_job",
            new_callable=AsyncMock,
            return_value=job,
        ),
        patch(
            "lifelog.routes.transcription._job_owner",
            new_callable=AsyncMock,
            return_value={"encryption_secret": "s", "key_salt": b"k"},
        ),
        patch(
            "lifelog.routes.transcription.db.get_session_utterances_in_range",
            new_callable=AsyncMock,
            return_value=utterances,
        ),
        patch(
            "lifelog.routes.transcription.audio_crypto.decrypt_audio",
            return_value=b"opus",
        ),
    ):
        response = _client().get("/internal/transcription/audio/4")

    assert response.status_code == 200
    data = response.json()
    assert data["utterances"][0]["voice_start_epoch"] == "2025-01-01T10:00:40"
    assert data["utterances"][0]["voice_end_epoch"] == "2025-01-01T10:01:00"
    assert data["utterances"][1]["voice_start_epoch"] is None
    assert data["utterances"][1]["voice_end_epoch"] is None
