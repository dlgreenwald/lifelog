"""Tests for previously untested route functions: get_calendar, get_audio."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.auth import validate_oidc_token
from lifelog.routes.dashboard import router as dashboard_router
from lifelog.routes.speakers import router as speakers_router


class _MockPoolConnection:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *args):
        return False


def _app_with_mocks(oidc_user=None):
    app = FastAPI()
    app.include_router(dashboard_router)
    app.include_router(speakers_router)

    async def fake_oidc(token=None):
        return oidc_user or {
            "id": 1,
            "name": "Test",
            "encryption_secret": "sec",
            "key_salt": b"salt",
            "tz": "America/New_York",
        }

    app.dependency_overrides[validate_oidc_token] = fake_oidc
    return app


def _make_pool(mock_conn):
    pool = MagicMock()
    pool.acquire.return_value = _MockPoolConnection(mock_conn)
    return pool


# --- get_calendar ---


@pytest.mark.asyncio
async def test_get_calendar():
    """get_calendar returns dates with recording counts."""
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = [
        {"date": "2024-01-15", "count": 3},
        {"date": "2024-01-20", "count": 1},
    ]
    pool = _make_pool(mock_conn)

    app = _app_with_mocks()

    with patch("lifelog.database.pool", pool):
        client = TestClient(app)
        response = client.get("/calendar/2024/1")

    assert response.status_code == 200
    data = response.json()
    assert len(data["dates"]) == 2
    assert data["dates"][0]["count"] == 3


# --- get_audio ---


@pytest.mark.asyncio
async def test_get_audio():
    """get_audio decrypts and streams audio file."""
    fake_audio = b"decrypted-opus-bytes"

    app = _app_with_mocks(
        {"id": 1, "name": "Test", "encryption_secret": "sec", "key_salt": b"test-salt"}
    )

    with patch("lifelog.routes.dashboard.audio_crypto") as mock_crypto:
        mock_crypto.decrypt_audio.return_value = fake_audio

        client = TestClient(app)
        response = client.get("/audio/test-file.enc")

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/ogg"


def test_speaker_audio_legacy_fallback():
    recording = {"id": 10, "audio_filename": "legacy.enc", "speaker_segments": []}
    app = _app_with_mocks({"id": 1, "encryption_secret": "sec", "key_salt": b"salt"})
    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value=recording,
        ),
        patch(
            "lifelog.routes.dashboard.audio_crypto.decrypt_audio", return_value=b"opus"
        ),
    ):
        response = TestClient(app).get("/recording/10/speaker/Unknown/audio")
    assert response.status_code == 200
    assert response.content == b"opus"
    assert response.headers["content-type"] == "audio/ogg"


def test_speaker_audio_rejects_other_users_recording():
    app = _app_with_mocks({"id": 1, "encryption_secret": "sec", "key_salt": b"salt"})
    with patch(
        "lifelog.routes.dashboard.get_recording",
        new_callable=AsyncMock,
        return_value=None,
    ):
        response = TestClient(app).get("/recording/10/speaker/Alice/audio")
    assert response.status_code == 404


def test_speaker_audio_uses_owned_matching_segments():
    recording = {
        "id": 10,
        "speaker_segments": [
            {"speaker": "Alice", "start": 2, "audio_filename": "late.enc"},
            {"speaker": "Alice", "start": 1, "audio_filename": "early.enc"},
        ],
    }
    app = _app_with_mocks({"id": 1, "encryption_secret": "sec", "key_salt": b"salt"})
    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value=recording,
        ),
        patch(
            "lifelog.routes.dashboard.audio_crypto.decrypt_audio",
            side_effect=[b"early", b"late"],
        ) as decrypt,
        patch(
            "lifelog.routes.dashboard._concatenate_wav", return_value=b"RIFF"
        ) as concat,
    ):
        response = TestClient(app).get("/recording/10/speaker/Alice/audio")
    assert response.status_code == 200
    assert response.content == b"RIFF"
    assert [call.args[0] for call in decrypt.call_args_list] == [
        "early.enc",
        "late.enc",
    ]
    concat.assert_called_once_with([b"early", b"late"])


# --- Speaker mutations reindex affected recordings ---


@pytest.mark.asyncio
async def test_rename_speaker_reindexes_affected_recordings():
    """Rename rewrites speaker_segments user-wide; every recording whose
    segments changed must be re-upserted into Meilisearch so indexed
    transcript text and participants pick up the new name."""
    mock_conn = AsyncMock()
    pool = _make_pool(mock_conn)
    calls = []

    async def _note(*args, **kwargs):
        calls.append("reindex")

    with (
        patch("lifelog.database.pool", pool),
        patch(
            "lifelog.routes.speakers.rename_speaker",
            new_callable=AsyncMock,
            return_value=[7, 8],
        ),
        patch(
            "lifelog.pipeline.speaker_client.service_rename_speaker",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("lifelog.ingest.ingest_recording", side_effect=_note),
    ):
        response = TestClient(_app_with_mocks()).post(
            "/rename", json={"speaker_id": 9, "name": "Alicia Ashford"}
        )
    assert response.status_code == 200
    assert calls == ["reindex", "reindex"]  # both affected recordings


@pytest.mark.asyncio
async def test_rename_speaker_404_skips_reindex_and_service():
    mock_conn = AsyncMock()
    pool = _make_pool(mock_conn)
    with (
        patch("lifelog.database.pool", pool),
        patch(
            "lifelog.routes.speakers.rename_speaker",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "lifelog.pipeline.speaker_client.service_rename_speaker",
            new_callable=AsyncMock,
        ) as mock_service,
        patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock) as mock_ing,
    ):
        response = TestClient(_app_with_mocks()).post(
            "/rename", json={"speaker_id": 999, "name": "X"}
        )
    assert response.status_code == 404
    mock_service.assert_not_called()
    mock_ing.assert_not_called()


# --- Recording deletion must clear its search docs ---


@pytest.mark.asyncio
async def test_delete_recording_clears_search_docs():
    """The recording's transcript/summary/notes/todo/decision docs would
    otherwise linger as orphaned search hits after deletion."""
    mock_conn = AsyncMock()
    pool = _make_pool(mock_conn)
    with (
        patch("lifelog.database.pool", pool),
        patch(
            "lifelog.routes.dashboard.delete_recording",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("lifelog.search.delete_conversation") as mock_delete_conv,
    ):
        response = TestClient(_app_with_mocks()).delete("/recording/9")
    assert response.status_code == 200
    mock_delete_conv.assert_called_once_with(1, 9)


# --- Speaker re-identification reindexes the recording ---


@pytest.mark.asyncio
async def test_reidentify_speakers_reindexes_recording():
    """Re-ID rewrites the recording's speaker labels — the index must follow
    or search keeps the stale transcript text/participants."""
    mock_conn = AsyncMock()
    pool = _make_pool(mock_conn)
    with (
        patch("lifelog.database.pool", pool),
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value={"id": 9, "user_id": 1},
        ),
        patch(
            "lifelog.routes.dashboard._reidentify_recording",
            new_callable=AsyncMock,
        ),
        patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock) as mock_ing,
    ):
        response = TestClient(_app_with_mocks()).post(
            "/recording/9/reidentify-speakers"
        )
    assert response.status_code == 200
    mock_ing.assert_awaited_once_with(1, 9)


# --- start_of_week user setting ---


@pytest.mark.asyncio
async def test_settings_rejects_invalid_start_of_week():
    with (
        patch("lifelog.database.pool", _make_pool(AsyncMock())),
        patch("lifelog.routes.dashboard.validate_llm_context", side_effect=lambda x: x),
    ):
        response = TestClient(_app_with_mocks()).post(
            "/settings",
            json={
                "language": "auto",
                "llm_context": "",
                "timezone": "America/New_York",
                "start_of_week": "monday",
            },
        )
    assert response.status_code == 422
    assert "start_of_week" in response.json()["detail"]


@pytest.mark.asyncio
async def test_settings_saves_start_of_week():
    mock_conn = AsyncMock()
    with (
        patch("lifelog.database.pool", _make_pool(mock_conn)),
        patch("lifelog.routes.dashboard.validate_llm_context", side_effect=lambda x: x),
    ):
        response = TestClient(_app_with_mocks()).post(
            "/settings",
            json={
                "language": "auto",
                "llm_context": "",
                "timezone": "America/New_York",
                "start_of_week": "saturday",
            },
        )
    assert response.status_code == 200
    args = mock_conn.execute.call_args.args
    sql = args[0]
    assert "start_of_week = EXCLUDED.start_of_week" in sql
    assert "saturday" in args  # positional param reached the upsert


@pytest.mark.asyncio
async def test_get_settings_returns_start_of_week_default():
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = None  # no settings row → defaults
    with patch("lifelog.database.pool", _make_pool(mock_conn)):
        response = TestClient(_app_with_mocks()).get("/settings")
    assert response.status_code == 200
    assert response.json()["start_of_week"] == "sunday"
    assert "start_of_week" in mock_conn.fetchrow.call_args.args[0]


# --- Daily summary route ---


@pytest.mark.asyncio
async def test_get_daily_summary_returns_stored_summary():
    """Regression: the route normalized the nested-LLM shape but never
    returned — the endpoint answered `null` for every stored summary."""
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = {
        "summary": {
            "daily_summary": {"Work": {"summary": "Did the thing."}, "Home": "relaxed"}
        }
    }
    with patch("lifelog.database.pool", _make_pool(mock_conn)):
        response = TestClient(_app_with_mocks()).get("/daily-summary/2026-12-08")
    assert response.status_code == 200
    body = response.json()
    assert body["daily_summary"]["Work"] == "Did the thing."
    assert body["daily_summary"]["Home"] == "relaxed"


@pytest.mark.asyncio
async def test_get_daily_summary_missing_returns_null():
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = None
    with patch("lifelog.database.pool", _make_pool(mock_conn)):
        response = TestClient(_app_with_mocks()).get("/daily-summary/2026-12-08")
    assert response.status_code == 200
    assert response.json() is None


@pytest.mark.asyncio
async def test_regenerate_daily_summary_queues_dirty_date():
    """Stale summaries (classification changed without a finalize) need a
    manual regeneration lever: the route queues the (user, date) pair for
    the worker's next batch."""
    with patch("lifelog.routes.dashboard.mark_daily_date_dirty") as mock_dirty:
        response = TestClient(_app_with_mocks()).post(
            "/daily-summary/2026-12-07/regenerate"
        )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "queued": True}
    mock_dirty.assert_called_once_with(1, "2026-12-07")


@pytest.mark.asyncio
async def test_regenerate_daily_summary_rejects_bad_date():
    with patch("lifelog.routes.dashboard.mark_daily_date_dirty") as mock_dirty:
        response = TestClient(_app_with_mocks()).post(
            "/daily-summary/not-a-date/regenerate"
        )
    assert response.status_code == 422
    mock_dirty.assert_not_called()


@pytest.mark.asyncio
async def test_reprocess_rejected_when_audio_purged():
    """Retention (#174) clears recordings.audio_filename — reprocessing a
    purged recording would create an empty-transcription job. The route
    must reject it instead of queueing a doomed reset."""
    mock_conn = AsyncMock()
    pool = _make_pool(mock_conn)
    with (
        patch("lifelog.database.pool", pool),
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value={"id": 9, "user_id": 1, "session_id": 3, "audio_filename": ""},
        ),
        patch(
            "lifelog.routes.dashboard.reset_session_for_reprocessing",
            new_callable=AsyncMock,
        ) as mock_reset,
    ):
        response = TestClient(_app_with_mocks()).post("/recording/9/reprocess")
    assert response.status_code == 400
    assert "no longer available" in response.json()["detail"]
    mock_reset.assert_not_called()


@pytest.mark.asyncio
async def test_reprocess_allows_recording_with_audio():
    with (
        patch("lifelog.database.pool", _make_pool(AsyncMock())),
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value={
                "id": 9,
                "user_id": 1,
                "session_id": 3,
                "audio_filename": "a.enc",
            },
        ),
        patch(
            "lifelog.routes.dashboard.reset_session_for_reprocessing",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        response = TestClient(_app_with_mocks()).post("/recording/9/reprocess")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "session_id": 3}
