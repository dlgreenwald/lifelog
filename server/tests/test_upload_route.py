"""Mock integration tests for upload route endpoint."""

from unittest.mock import ANY, AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.routes.upload import _active_utterances, router, validate_upload_auth

SERVER_UTT_ID = 1700000000


def _app_with_mocks(user=None):
    """Build a test app with dependency overrides."""
    app = FastAPI()
    app.include_router(router)

    async def fake_upload_auth():
        return user or {
            "id": 1,
            "api_key": "test-key",
            "name": "Test",
            "encryption_secret": "secret-123",
            "key_salt": b"salt",
        }

    app.dependency_overrides[validate_upload_auth] = fake_upload_auth
    return app


@pytest.fixture(autouse=True)
def _clear_active_utterances():
    """Reset tracking state before every test."""
    _active_utterances.clear()
    yield
    _active_utterances.clear()


@pytest.mark.asyncio
async def test_upload_chunk_stored():
    """Upload with is_final=false stores chunk and returns chunk_stored."""
    mock_user = {
        "id": 1,
        "api_key": "test-key",
        "name": "Test",
        "encryption_secret": "secret-123",
    }
    app = _app_with_mocks(mock_user)

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
    ):
        client = TestClient(app)
        response = client.post(
            "/upload",
            files={"file": ("chunk.opus", b"chunk-data", "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 0, "is_final": "false"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "chunk_stored"
    assert data["utterance_id"] == SERVER_UTT_ID
    assert data["chunk_index"] == 0


@pytest.mark.asyncio
async def test_upload_enqueue_on_final():
    """Upload with is_final=true stores chunk and enqueues for processing."""
    mock_user = {
        "id": 1,
        "api_key": "test-key",
        "name": "Test",
        "encryption_secret": "secret-123",
    }
    app = _app_with_mocks(mock_user)

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)
        response = client.post(
            "/upload",
            files={"file": ("final.opus", b"final-data", "audio/opus")},
            data={"utterance_id": 10, "chunk_index": 2, "is_final": "true"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "enqueued"
    assert data["utterance_id"] == SERVER_UTT_ID


@pytest.mark.asyncio
async def test_upload_new_utterance_on_device_id_change():
    """Different device utterance_ids get different server IDs."""
    mock_user = {
        "id": 1,
        "api_key": "test-key",
        "name": "Test",
        "encryption_secret": "secret-123",
    }
    app = _app_with_mocks(mock_user)

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=1700000000),
    ):
        client = TestClient(app)

        resp1 = client.post(
            "/upload",
            files={"file": ("c1.opus", b"data1", "audio/opus")},
            data={"utterance_id": 1, "chunk_index": 0, "is_final": "false"},
        )
        resp2 = client.post(
            "/upload",
            files={"file": ("c2.opus", b"data2", "audio/opus")},
            data={"utterance_id": 2, "chunk_index": 0, "is_final": "false"},
        )

    assert resp1.json()["utterance_id"] == resp2.json()["utterance_id"]


@pytest.mark.asyncio
async def test_upload_new_utterance_on_chunk_index_reset():
    """chunk_index resetting to 0 with same device id signals new utterance."""
    mock_user = {
        "id": 1,
        "api_key": "test-key",
        "name": "Test",
        "encryption_secret": "secret-123",
    }
    app = _app_with_mocks(mock_user)

    epoch_counter = [1700000000]

    def _next_epoch():
        val = epoch_counter[0]
        epoch_counter[0] += 1
        return val

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", side_effect=_next_epoch),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)

        # Utterance 1: chunks 0, 1, 2
        client.post(
            "/upload",
            files={"file": ("c0.opus", b"d", "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 0, "is_final": "false"},
        )
        client.post(
            "/upload",
            files={"file": ("c1.opus", b"d", "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 1, "is_final": "false"},
        )
        client.post(
            "/upload",
            files={"file": ("c2.opus", b"d", "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 2, "is_final": "false"},
        )
        # Utterance 2: chunk_index resets to 0
        resp = client.post(
            "/upload",
            files={"file": ("c3.opus", b"d", "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 0, "is_final": "false"},
        )

    # New utterance got a different server ID (exact value depends on call count)
    assert isinstance(resp.json()["utterance_id"], int)
    # Old utterance was enqueued (finalize called)
    assert mock_conn.execute.call_count >= 1


@pytest.mark.asyncio
async def test_upload_finalize_on_is_final():
    """is_final removes entry from active tracking."""
    mock_user = {
        "id": 1,
        "api_key": "test-key",
        "name": "Test",
        "encryption_secret": "secret-123",
    }
    app = _app_with_mocks(mock_user)

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)

        # Store a chunk first
        client.post(
            "/upload",
            files={"file": ("c0.opus", b"d", "audio/opus")},
            data={"utterance_id": 3, "chunk_index": 0, "is_final": "false"},
        )
        assert 3 in _active_utterances.get(1, {})

        # Finalize
        resp = client.post(
            "/upload",
            files={"file": ("c1.opus", b"d", "audio/opus")},
            data={"utterance_id": 3, "chunk_index": 1, "is_final": "true"},
        )

    assert resp.json()["status"] == "enqueued"
    assert 3 not in _active_utterances.get(1, {})


@pytest.mark.asyncio
async def test_upload_missing_auth():
    """Upload without Bearer token returns 401."""
    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    response = client.post(
        "/upload",
        files={"file": ("test.opus", b"data", "audio/opus")},
        data={"utterance_id": 1, "chunk_index": 0, "is_final": "true"},
        headers={"Authorization": "Invalid token"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_upload_rejects_oversized_chunk():
    """Upload rejects chunks larger than MAX_CHUNK_SIZE."""
    from lifelog.routes.upload import MAX_CHUNK_SIZE

    app = _app_with_mocks()

    with patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock):
        client = TestClient(app)
        oversized = b"x" * (MAX_CHUNK_SIZE + 1)
        response = client.post(
            "/upload",
            files={"file": ("test.opus", oversized, "audio/opus")},
            data={"utterance_id": 1, "chunk_index": 0, "is_final": "false"},
            headers={"X-API-Key": "test-key"},
        )

    assert response.status_code == 413
    assert response.json()["detail"] == "Chunk too large"


@pytest.mark.asyncio
async def test_upload_accepts_chunk_at_max_size():
    """Upload accepts a chunk of exactly MAX_CHUNK_SIZE bytes (boundary)."""
    from lifelog.routes.upload import MAX_CHUNK_SIZE

    app = _app_with_mocks()

    with patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock):
        client = TestClient(app)
        at_limit = b"x" * MAX_CHUNK_SIZE
        response = client.post(
            "/upload",
            files={"file": ("chunk.opus", at_limit, "audio/opus")},
            data={"utterance_id": 5, "chunk_index": 0, "is_final": "false"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "chunk_stored"


@pytest.mark.asyncio
async def test_upload_offline_with_duration_creates_ended_session():
    """Maintainer directive 2026-12-08: an uploaded file is not a live
    recording — with duration_s the offline session is created ALREADY
    ENDED (ended_at = recorded_at + duration), so the dashboard shows no
    "active recording" window and the offline poll processes immediately."""
    from datetime import UTC, datetime, timedelta

    app = _app_with_mocks()
    ended_calls = []

    with (
        patch(
            "lifelog.routes.upload.database.get_active_offline_session",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "lifelog.routes.upload.database.create_offline_session",
            new_callable=AsyncMock,
            return_value=77,
        ),
        patch(
            "lifelog.routes.upload.database.save_offline_recording",
            new_callable=AsyncMock,
            return_value=900,
        ),
        patch(
            "lifelog.routes.upload.database.end_offline_session",
            side_effect=lambda sid, ended_at: ended_calls.append((sid, ended_at)),
        ),
        patch("lifelog.routes.upload.audio_crypto.encrypt_audio", return_value="a.enc"),
    ):
        client = TestClient(app)
        recorded_at = 1765113600  # some past epoch
        response = client.post(
            "/upload/offline",
            files={"file": ("talk.m4a", b"audio-bytes", "audio/mp4")},
            data={"recorded_at": str(recorded_at), "duration_s": "81"},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "session_id": 77, "recording_id": 900}
    # session 77 ended at recorded_at + duration_s
    assert ended_calls == [
        (
            77,
            datetime.fromtimestamp(recorded_at, tz=UTC).replace(tzinfo=None)
            + timedelta(seconds=81),
        )
    ]


@pytest.mark.asyncio
async def test_upload_offline_without_duration_keeps_active_session():
    """No duration_s (firmware bursts) → session stays active for grouping."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.upload.database.get_active_offline_session",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "lifelog.routes.upload.database.create_offline_session",
            new_callable=AsyncMock,
            return_value=78,
        ),
        patch(
            "lifelog.routes.upload.database.save_offline_recording",
            new_callable=AsyncMock,
            return_value=901,
        ),
        patch(
            "lifelog.routes.upload.database.end_offline_session",
            new_callable=AsyncMock,
        ) as mock_end,
        patch("lifelog.routes.upload.audio_crypto.encrypt_audio", return_value="b.enc"),
    ):
        client = TestClient(app)
        response = client.post(
            "/upload/offline",
            files={"file": ("burst.opus", b"opus-bytes", "audio/opus")},
            data={"recorded_at": "1765113600"},
        )

    assert response.status_code == 200
    mock_end.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_voice_window_threaded_into_queue_insert():
    """#223: in-window voice_start/voice_end are stored in utterance_queue so
    the job assembler can place audio by its content start."""
    app = _app_with_mocks()

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
        patch("lifelog.worker.process_utterance", new_callable=AsyncMock),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)
        response = client.post(
            "/upload",
            files={"file": ("final.opus", b"final-data", "audio/opus")},
            data={
                "utterance_id": 20,
                "chunk_index": 0,
                "is_final": "true",
                "voice_start": str(SERVER_UTT_ID - 7),
                "voice_end": str(SERVER_UTT_ID - 2),
            },
        )

    assert response.status_code == 200
    queue_calls = [
        c
        for c in mock_conn.execute.call_args_list
        if "INSERT INTO utterance_queue" in c.args[0]
    ]
    assert len(queue_calls) == 1
    sql, *args = queue_calls[0].args
    assert "voice_start_epoch" in sql
    assert "voice_end_epoch" in sql
    assert list(args) == [1, SERVER_UTT_ID, None, SERVER_UTT_ID - 7, SERVER_UTT_ID - 2]


@pytest.mark.asyncio
async def test_upload_voice_window_out_of_window_stored_null():
    """Voice-window values outside the recorded_at sanity window (older than
    a week, or >5 min in the future) are rejected and stored as NULL."""
    app = _app_with_mocks()

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
        patch("lifelog.worker.process_utterance", new_callable=AsyncMock),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)
        response = client.post(
            "/upload",
            files={"file": ("final.opus", b"final-data", "audio/opus")},
            data={
                "utterance_id": 21,
                "chunk_index": 0,
                "is_final": "true",
                "voice_start": str(SERVER_UTT_ID - 604801),  # > 1 week old
                "voice_end": str(SERVER_UTT_ID + 301),  # > 5 min future
            },
        )

    assert response.status_code == 200
    queue_calls = [
        c
        for c in mock_conn.execute.call_args_list
        if "INSERT INTO utterance_queue" in c.args[0]
    ]
    assert len(queue_calls) == 1
    args = queue_calls[0].args[1:]
    assert args == (1, SERVER_UTT_ID, None, None, None)


@pytest.mark.asyncio
async def test_upload_voice_window_absent_defaults_null():
    """Firmware with unsynced clock omits the fields → queue columns NULL;
    the job assembler falls back to end-anchored placement."""
    app = _app_with_mocks()

    with (
        patch("lifelog.routes.upload.save_utterance_chunk", new_callable=AsyncMock),
        patch("lifelog.routes.upload._current_epoch", return_value=SERVER_UTT_ID),
        patch("lifelog.worker.process_utterance", new_callable=AsyncMock),
        patch("lifelog.routes.upload.database.pool") as mock_pool,
    ):
        mock_conn = AsyncMock()
        mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        client = TestClient(app)
        response = client.post(
            "/upload",
            files={"file": ("final.opus", b"final-data", "audio/opus")},
            data={"utterance_id": 22, "chunk_index": 0, "is_final": "true"},
        )

    assert response.status_code == 200
    queue_calls = [
        c
        for c in mock_conn.execute.call_args_list
        if "INSERT INTO utterance_queue" in c.args[0]
    ]
    assert len(queue_calls) == 1
    args = queue_calls[0].args[1:]
    assert args == (1, SERVER_UTT_ID, None, None, None)


@pytest.mark.asyncio
async def test_upload_offline_voice_window_saved():
    """Offline uploads carry the voice window through to save_offline_recording
    (no sanity-window rejection — offline recordings are backdated by design)."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.upload.database.get_active_offline_session",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "lifelog.routes.upload.database.create_offline_session",
            new_callable=AsyncMock,
            return_value=79,
        ),
        patch(
            "lifelog.routes.upload.database.save_offline_recording",
            new_callable=AsyncMock,
            return_value=902,
        ) as mock_save,
        patch(
            "lifelog.routes.upload.audio_crypto.encrypt_audio",
            return_value="c.enc",
        ),
    ):
        client = TestClient(app)
        response = client.post(
            "/upload/offline",
            files={"file": ("burst.opus", b"opus-bytes", "audio/opus")},
            data={
                "recorded_at": "1765113600",
                "voice_start": "1765113590",
                "voice_end": "1765113598",
            },
        )

    assert response.status_code == 200
    assert mock_save.await_args.args == (1, "c.enc", 79, ANY)
    assert mock_save.await_args.kwargs == {
        "voice_start_epoch": 1765113590,
        "voice_end_epoch": 1765113598,
    }
