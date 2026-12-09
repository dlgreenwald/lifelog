"""Mock integration tests for dashboard routes."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.auth import validate_oidc_token
from lifelog.routes.dashboard import router


class MockPoolConnection:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *args):
        return False


def _make_mock_pool(mock_conn):
    pool = MagicMock()
    pool.acquire.return_value = MockPoolConnection(mock_conn)
    return pool


def _app_with_mocks(oidc_user=None, db_fn=None, db_mock=None):
    """Build a test app with dependency overrides."""
    app = FastAPI()
    app.include_router(router)

    async def fake_oidc(token=None):
        return oidc_user or {"id": 1, "name": "Test", "tz": "America/New_York"}

    app.dependency_overrides[validate_oidc_token] = fake_oidc
    return app


@pytest.mark.asyncio
async def test_get_all_speakers_uses_embedding_store_previews():
    """Preview recordings come from the id-keyed embedding store (#210).

    The route must NOT pull every recording's speaker_segments for the
    name-keyed Python scan (564 ms per page load at 867 speakers); same-named
    speakers must each get their OWN preview recording.
    """
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_speakers",
            new_callable=AsyncMock,
            return_value=[
                {
                    "id": 870,
                    "name": "Fiona Fletcher",
                    "is_self": False,
                    "sample_count": 2,
                },
                {
                    "id": 871,
                    "name": "Fiona Fletcher",
                    "is_self": False,
                    "sample_count": 9,
                },
            ],
        ),
        patch(
            "lifelog.routes.dashboard.get_speaker_preview_recordings",
            new_callable=AsyncMock,
            return_value={870: 4142, 871: 4001},
        ),
    ):
        client = TestClient(app)
        response = client.get("/speakers/all")

    assert response.status_code == 200
    speakers = response.json()["speakers"]
    assert speakers[0]["recording_id"] == 4142
    assert speakers[1]["recording_id"] == 4001  # same name, own preview


@pytest.mark.asyncio
async def test_get_day_recordings():
    """Dashboard recordings endpoint returns list for a date."""
    fake_recordings = [
        {"id": 1, "timestamp": "2024-01-15T10:00:00", "summary": "Morning chat"},
        {"id": 2, "timestamp": "2024-01-15T14:00:00", "summary": "Afternoon call"},
    ]

    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_recordings_by_date",
        new_callable=AsyncMock,
        return_value=fake_recordings,
    ):
        client = TestClient(app)
        response = client.get("/recordings/2024-01-15")

    assert response.status_code == 200
    data = response.json()
    assert len(data["recordings"]) == 2
    assert data["recordings"][0]["summary"] == "Morning chat"


@pytest.mark.asyncio
async def test_get_recording_detail():
    """Recording detail endpoint returns full recording data."""
    from datetime import datetime

    fake_recording = {
        "id": 1,
        "timestamp": datetime(2024, 1, 15, 10, 0, 0),
        "summary": "Morning chat",
        "speakers": [{"name": "Alice", "text": "Hi"}],
        "todos": [],
        "session_id": None,
        "audio_range_start": None,
        "audio_range_end": None,
        "session_ended_at": None,
        "speaker_segments": None,
    }

    app = _app_with_mocks()

    # Mock pool for the speaker_segments fetch in get_recording_detail.
    fake_conn = AsyncMock()
    fake_conn.fetchrow.return_value = {"speaker_segments": None}
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value=fake_recording,
        ),
        patch(
            "lifelog.routes.dashboard.get_photos_for_recording",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch("lifelog.database.pool", mock_pool),
    ):
        client = TestClient(app)
        response = client.get("/recording/1")

    assert response.status_code == 200
    assert response.json()["summary"] == "Morning chat"


@pytest.mark.asyncio
async def test_get_recording_not_found():
    """Recording detail returns 404 when not found."""
    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_recording",
        new_callable=AsyncMock,
        return_value=None,
    ):
        client = TestClient(app)
        response = client.get("/recording/999")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_todos():
    """Todos endpoint returns all todos from the todos table."""
    fake_todos = [
        {
            "id": 1,
            "task": "Buy milk",
            "owner": "Bob",
            "due": None,
            "priority": "low",
            "completed": False,
            "completed_at": None,
            "created_at": "2024-01-15T10:00:00",
            "recording_id": 10,
            "recording_timestamp": "2024-01-15T10:00:00",
        },
        {
            "id": 2,
            "task": "Fix bug",
            "owner": "Alice",
            "due": "2024-01-20",
            "priority": "high",
            "completed": False,
            "completed_at": None,
            "created_at": "2024-01-15T11:00:00",
            "recording_id": 10,
            "recording_timestamp": "2024-01-15T10:00:00",
        },
    ]

    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_todos",
        new_callable=AsyncMock,
        return_value=fake_todos,
    ):
        client = TestClient(app)
        response = client.get("/todos")

    assert response.status_code == 200
    assert len(response.json()["todos"]) == 2
    assert response.json()["todos"][0]["id"] == 1


@pytest.mark.asyncio
async def test_get_todos_for_date():
    """Todos for date endpoint returns todos from that day's recordings."""
    fake_todos = [
        {"id": 1, "task": "Buy milk", "owner": "Bob", "completed": False},
    ]

    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_todos_for_date",
        new_callable=AsyncMock,
        return_value=fake_todos,
    ):
        client = TestClient(app)
        response = client.get("/todos/2024-01-15")

    assert response.status_code == 200
    assert len(response.json()["todos"]) == 1


@pytest.mark.asyncio
async def test_complete_todo():
    """Complete todo endpoint marks a todo as done."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_todo_owner",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "lifelog.routes.dashboard.update_todo_completion", new_callable=AsyncMock
        ),
    ):
        client = TestClient(app)
        response = client.post("/todos/5/complete", json={"completed": True})

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_update_category_dirties_daily_date():
    """#180: reclassifying a recording queues its session date for a
    daily-summary regen (the not_meaningful filter includes/excludes the
    recording's content by category)."""
    from datetime import date as date_cls
    from unittest.mock import AsyncMock, patch

    with patch("lifelog.worker.db") as mock_worker_db:
        mock_worker_db.enqueue_work = AsyncMock()
        app = _app_with_mocks()
        with (
            patch(
                "lifelog.routes.dashboard.get_recording",
                new_callable=AsyncMock,
                return_value={"id": 7, "session_id": 3},
            ),
            patch(
                "lifelog.routes.dashboard.update_recording_category",
                new_callable=AsyncMock,
            ) as mock_update,
            patch(
                "lifelog.routes.dashboard.get_recording_session_date",
                new_callable=AsyncMock,
                return_value=date_cls(2026, 12, 1),
            ),
        ):
            client = TestClient(app)
            response = client.post("/recording/7/category", json={"category": "work"})

        assert response.status_code == 200
        mock_update.assert_awaited_once_with(7, "work")
        mock_worker_db.enqueue_work.assert_awaited_once_with(
            1, "daily_regen", {"date": "2026-12-01"}
        )


@pytest.mark.asyncio
async def test_update_category_without_session_date_noop():
    """#180: no session date (orphan) → no regen enqueued, no crash."""
    from unittest.mock import AsyncMock, patch

    with patch("lifelog.worker.db") as mock_worker_db:
        mock_worker_db.enqueue_work = AsyncMock()
        app = _app_with_mocks()
        with (
            patch(
                "lifelog.routes.dashboard.get_recording",
                new_callable=AsyncMock,
                return_value={"id": 7},
            ),
            patch(
                "lifelog.routes.dashboard.update_recording_category",
                new_callable=AsyncMock,
            ),
            patch(
                "lifelog.routes.dashboard.get_recording_session_date",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            client = TestClient(app)
            response = client.post(
                "/recording/7/category", json={"category": "not_meaningful"}
            )

        assert response.status_code == 200
        mock_worker_db.enqueue_work.assert_not_awaited()


@pytest.mark.asyncio
async def test_mark_daily_date_dirty_accepts_datetime():
    """#180 helper: datetime input normalizes to date."""
    from datetime import datetime
    from unittest.mock import AsyncMock, patch

    from lifelog import worker

    with patch("lifelog.worker.db") as mock_worker_db:
        mock_worker_db.enqueue_work = AsyncMock()
        await worker.mark_daily_date_dirty(1, datetime(2026, 12, 1, 9, 30))
        mock_worker_db.enqueue_work.assert_awaited_once_with(
            1, "daily_regen", {"date": "2026-12-01"}
        )


@pytest.mark.asyncio
async def test_complete_todo_not_found():
    """Complete todo returns 404 for nonexistent todo."""
    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_todo_owner",
        new_callable=AsyncMock,
        return_value=None,
    ):
        client = TestClient(app)
        response = client.post("/todos/999/complete", json={"completed": True})

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_delete_todo_endpoint():
    """Delete todo endpoint removes a todo."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_todo_owner",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "lifelog.routes.dashboard.get_todo_recording_id",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("lifelog.routes.dashboard.delete_todo", new_callable=AsyncMock),
        patch("lifelog.routes.dashboard.search_module.delete_document"),
    ):
        client = TestClient(app)
        response = client.delete("/todos/5")

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_delete_todo_not_found():
    """Delete todo returns 404 for nonexistent todo."""
    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_todo_owner",
        new_callable=AsyncMock,
        return_value=None,
    ):
        client = TestClient(app)
        response = client.delete("/todos/999")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_recording_todos():
    """Recording todos endpoint returns todos for a specific recording."""
    fake_todos = [
        {"id": 1, "task": "Buy milk", "completed": False},
    ]

    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value={"id": 10},
        ),
        patch(
            "lifelog.routes.dashboard.get_todos_for_recording",
            new_callable=AsyncMock,
            return_value=fake_todos,
        ),
    ):
        client = TestClient(app)
        response = client.get("/recording/10/todos")

    assert response.status_code == 200
    assert len(response.json()["todos"]) == 1


@pytest.mark.asyncio
async def test_get_decisions():
    """Decisions endpoint returns recent decisions."""
    fake_decisions = [
        {
            "id": 1,
            "decision": "Launch v2",
            "made_by": "Alice",
            "context": "Team agreed",
            "reason": "Deadline pressure",
            "archived": False,
            "created_at": "2024-01-15T10:00:00",
            "recording_id": 10,
            "recording_timestamp": "2024-01-15T10:00:00",
        },
    ]

    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_decisions",
        new_callable=AsyncMock,
        return_value=fake_decisions,
    ):
        client = TestClient(app)
        response = client.get("/decisions")

    assert response.status_code == 200
    assert len(response.json()["decisions"]) == 1
    assert response.json()["decisions"][0]["decision"] == "Launch v2"


@pytest.mark.asyncio
async def test_get_recording_decisions():
    """Per-recording decisions endpoint returns decisions."""
    fake_recording = {"id": 10, "timestamp": "2024-01-15"}
    fake_decisions = [
        {
            "id": 1,
            "decision": "Go with A",
            "made_by": "Bob",
            "context": None,
            "reason": None,
            "archived": False,
            "created_at": "2024-01-15",
        },
    ]

    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value=fake_recording,
        ),
        patch(
            "lifelog.routes.dashboard.get_decisions_for_recording",
            new_callable=AsyncMock,
            return_value=fake_decisions,
        ),
    ):
        client = TestClient(app)
        response = client.get("/recording/10/decisions")

    assert response.status_code == 200
    assert len(response.json()["decisions"]) == 1


@pytest.mark.asyncio
async def test_archive_decision():
    """Archive decision endpoint returns 200."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_decision_owner",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "lifelog.routes.dashboard.update_decision_archive", new_callable=AsyncMock
        ),
    ):
        client = TestClient(app)
        response = client.post("/decisions/1/archive", json={"archived": True})

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_delete_decision_endpoint():
    """Delete decision endpoint returns 200."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_decision_owner",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "lifelog.routes.dashboard.get_decision_recording_id",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("lifelog.routes.dashboard.delete_decision", new_callable=AsyncMock),
        patch("lifelog.routes.dashboard.search_module.delete_document"),
    ):
        client = TestClient(app)
        response = client.delete("/decisions/1")

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_get_unknown_speakers():
    """Unknown speakers endpoint returns recordings with Unknown speakers."""
    fake_unknowns = [
        {
            "id": 5,
            "timestamp": "2024-01-15",
            "speakers": [{"name": "Unknown"}],
            "audio_filename": "abc.enc",
        },
    ]

    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_unknown_speakers",
        new_callable=AsyncMock,
        return_value=fake_unknowns,
    ):
        client = TestClient(app)
        response = client.get("/unknown-speakers")

    assert response.status_code == 200
    assert len(response.json()["recordings"]) == 1


@pytest.mark.asyncio
async def test_create_todo():
    """Create todo endpoint returns id."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.create_todo",
            new_callable=AsyncMock,
            return_value=42,
        ),
        patch("lifelog.routes.dashboard.search_module.upsert_todo"),
    ):
        client = TestClient(app)
        response = client.post(
            "/todos", json={"task": "Buy milk", "owner": "Bob", "priority": "high"}
        )

    assert response.status_code == 200
    assert response.json()["id"] == 42


@pytest.mark.asyncio
async def test_create_todo_missing_task():
    """Create todo returns 422 when task is empty (Pydantic validation)."""
    app = _app_with_mocks()

    client = TestClient(app)
    response = client.post("/todos", json={"task": "", "owner": "Bob"})

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_todo_standalone():
    """Create todo without recording_id creates standalone todo."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.create_todo",
            new_callable=AsyncMock,
            return_value=99,
        ) as mock_create,
        patch("lifelog.routes.dashboard.search_module.upsert_todo"),
    ):
        client = TestClient(app)
        response = client.post("/todos", json={"task": "Standalone task"})

    assert response.status_code == 200
    assert response.json()["id"] == 99
    mock_create.assert_called_once()
    call_kwargs = mock_create.call_args
    assert call_kwargs.kwargs["recording_id"] is None


@pytest.mark.asyncio
async def test_create_decision():
    """Create decision endpoint returns id."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.create_decision",
            new_callable=AsyncMock,
            return_value=7,
        ),
        patch("lifelog.routes.dashboard.search_module.upsert_decision"),
    ):
        client = TestClient(app)
        response = client.post(
            "/decisions", json={"decision": "Use PostgreSQL", "made_by": "Alice"}
        )

    assert response.status_code == 200
    assert response.json()["id"] == 7


@pytest.mark.asyncio
async def test_create_decision_missing_text():
    """Create decision returns 422 when decision is empty (Pydantic validation)."""
    app = _app_with_mocks()

    client = TestClient(app)
    response = client.post("/decisions", json={"decision": "", "made_by": "Alice"})

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_decision_standalone():
    """Create decision without recording_id creates standalone decision."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.create_decision",
            new_callable=AsyncMock,
            return_value=88,
        ) as mock_create,
        patch("lifelog.routes.dashboard.search_module.upsert_decision"),
    ):
        client = TestClient(app)
        response = client.post("/decisions", json={"decision": "Use React"})

    assert response.status_code == 200
    assert response.json()["id"] == 88
    mock_create.assert_called_once()
    call_kwargs = mock_create.call_args
    assert call_kwargs.kwargs["recording_id"] is None


@pytest.mark.asyncio
async def test_end_session():
    """End session marks session as ended for the current user."""
    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_session_user_id",
            new_callable=AsyncMock,
            return_value=1,
        ) as mock_get_owner,
        patch(
            "lifelog.routes.dashboard.end_session",
            new_callable=AsyncMock,
        ) as mock_end,
    ):
        client = TestClient(app)
        response = client.post("/sessions/42/end")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    mock_get_owner.assert_called_once_with(42)
    mock_end.assert_called_once_with(42)


@pytest.mark.asyncio
async def test_end_session_not_found():
    """End session returns 404 when session does not exist."""
    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_session_user_id",
        new_callable=AsyncMock,
        return_value=None,
    ):
        client = TestClient(app)
        response = client.post("/sessions/999/end")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_end_session_forbidden():
    """End session returns 403 when session belongs to another user."""
    app = _app_with_mocks(oidc_user={"id": 1, "name": "Alice", "tz": "UTC"})

    with patch(
        "lifelog.routes.dashboard.get_session_user_id",
        new_callable=AsyncMock,
        return_value=999,  # different user
    ):
        client = TestClient(app)
        response = client.post("/sessions/42/end")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_recording_detail_includes_photos():
    """Recording detail embeds photo metadata from the recording's time window."""
    from datetime import datetime

    fake_recording = {
        "id": 1,
        "timestamp": datetime(2024, 1, 15, 10, 0, 0),
        "session_id": 7,
        "audio_range_start": None,
        "audio_range_end": None,
        "session_ended_at": datetime(2024, 1, 15, 11, 0, 0),
        "summary": "Morning chat",
        "speaker_segments": None,
    }
    fake_photos = [
        {
            "id": 9,
            "captured_at": datetime(2024, 1, 15, 10, 5, 0),
            "content_type": "image/jpeg",
        }
    ]

    app = _app_with_mocks()

    with (
        patch(
            "lifelog.routes.dashboard.get_recording",
            new_callable=AsyncMock,
            return_value=fake_recording,
        ),
        patch(
            "lifelog.routes.dashboard.get_photos_for_recording",
            new_callable=AsyncMock,
            return_value=fake_photos,
        ) as mock_photos,
    ):
        client = TestClient(app)
        response = client.get("/recording/1")

    assert response.status_code == 200
    data = response.json()
    assert data["photos"] == [
        {
            "id": 9,
            "uri": "/api/v1/photos/9",
            "captured_at": "2024-01-15T10:05:00",
            "content_type": "image/jpeg",
        }
    ]
    # Window = audio_range fallback chain: recording timestamp → session end.
    assert mock_photos.call_args.args[0] == 1  # user_id
    assert mock_photos.call_args.args[1] == 1  # recording_id
    assert mock_photos.call_args.args[2] == 7  # session_id
    assert mock_photos.call_args.args[3] == datetime(2024, 1, 15, 10, 0, 0)
    assert mock_photos.call_args.args[4] == datetime(2024, 1, 15, 11, 0, 0)


def test_resolve_transcript_speaker_labels_preserves_raw_speaker():
    """Resolved names overwrite `speaker`; the index-time SPEAKER_NN label is
    preserved as `raw_speaker` for the frontend's search-offset mapping."""
    from lifelog.routes.dashboard import _resolve_transcript_speaker_labels

    rec = {
        "transcript": {
            "segments": [
                {"start": 0, "end": 5, "text": "hi", "speaker": "SPEAKER_00"},
                {"start": 10, "end": 15, "text": "yo", "speaker": "SPEAKER_01"},
            ]
        }
    }
    diar = [
        {"start": 0, "end": 6, "speaker": "Dad", "speaker_id": 3},
        {"start": 8, "end": 20, "speaker": "Mom", "speaker_id": 4},
    ]
    _resolve_transcript_speaker_labels(rec, diar)
    segs = rec["transcript"]["segments"]
    assert segs[0]["speaker"] == "Dad"
    assert segs[0]["raw_speaker"] == "SPEAKER_00"
    assert segs[1]["speaker"] == "Mom"
    assert segs[1]["raw_speaker"] == "SPEAKER_01"


def test_resolve_transcript_speaker_labels_unresolved_left_alone():
    """Segments outside any diarization range keep their raw label and gain
    no raw_speaker (they were never overwritten)."""
    from lifelog.routes.dashboard import _resolve_transcript_speaker_labels

    rec = {
        "transcript": {
            "segments": [
                {"start": 100, "end": 105, "text": "out", "speaker": "SPEAKER_02"}
            ]
        }
    }
    _resolve_transcript_speaker_labels(
        rec, [{"start": 0, "end": 6, "speaker": "Dad", "speaker_id": 3}]
    )
    seg = rec["transcript"]["segments"][0]
    assert seg["speaker"] == "SPEAKER_02"
    assert "raw_speaker" not in seg


@pytest.mark.asyncio
async def test_mark_daily_date_dirty_accepts_iso_string():
    """The manual regeneration endpoint passes an ISO string; the helper
    normalizes it to a date before enqueuing."""
    from unittest.mock import AsyncMock, patch

    from lifelog import worker

    with patch("lifelog.worker.db") as mock_worker_db:
        mock_worker_db.enqueue_work = AsyncMock()
        await worker.mark_daily_date_dirty(1, "2026-12-07")
        mock_worker_db.enqueue_work.assert_awaited_once_with(
            1, "daily_regen", {"date": "2026-12-07"}
        )


@pytest.mark.asyncio
async def test_daily_reprocess_two_pass_per_category():
    """Two-pass daily summary built from the DASHBOARD-VISIBLE recordings
    (get_recordings_by_date — junk excluded by that query's construction):
    each summarize_day call sees ONLY its category's transcripts, and an
    empty category writes its placeholder WITHOUT an LLM call."""
    from datetime import datetime as _dt

    from lifelog import worker

    recordings = [
        {
            "id": 11,
            "category": "work",
            "title": "Work talk",
            "speaker_segments": [
                {
                    "speaker": "Alice",
                    "start": 0,
                    "end": 5,
                    "text": "quarterly roadmap talk",
                }
            ],
        },
        {
            "id": 12,
            "category": "personal",
            "title": "Home talk",
            "speaker_segments": [
                {"speaker": "Bob", "start": 0, "end": 5, "text": "family dinner plans"}
            ],
        },
    ]

    seen_inputs = []

    def fake_summarize_day(transcripts, llm_context="", section_hint=None):
        seen_inputs.append((section_hint, transcripts))
        summary = (
            {
                "Work": "work summary",
                "Personal": "No personal conversations recorded today.",
            }
            if section_hint == "work"
            else {
                "Work": "No work conversations recorded today.",
                "Personal": "personal summary",
            }
        )
        return {"daily_summary": summary}

    async def fake_save(user_id, target_date, summary):
        fake_save.saved = summary

    fake_save.saved = None

    mock_conn = AsyncMock()
    pool = _make_mock_pool(mock_conn)

    with (
        patch("lifelog.database.pool", pool),
        patch.object(
            worker.db,
            "get_user_timezone",
            new_callable=AsyncMock,
            return_value="America/New_York",
        ),
        patch.object(
            worker.db,
            "get_recordings_by_date",
            new_callable=AsyncMock,
            return_value=recordings,
        ),
        patch.object(
            worker.db,
            "save_daily_summary",
            new_callable=AsyncMock,
            side_effect=fake_save,
        ),
        patch(
            "lifelog.pipeline.llm.summarize_day",
            side_effect=fake_summarize_day,
        ),
        patch(
            "lifelog.worker.summarize_day_short",
            return_value="Work roadmap talk and family dinner plans filled the day.",
        ),
    ):
        await worker._daily_reprocess_user(1, _dt(2026, 12, 7).date())

    # One pass per category, each seeing ONLY its own recording's transcript.
    assert len(seen_inputs) == 2
    by_hint = dict(seen_inputs)
    assert "quarterly roadmap talk" in by_hint["work"]
    assert "family dinner plans" not in by_hint["work"]
    assert "family dinner plans" in by_hint["personal"]
    assert "quarterly roadmap talk" not in by_hint["personal"]
    assert fake_save.saved == {
        "daily_summary": {
            "Work": "work summary",
            "Personal": "personal summary",
        },
        "short_summary": "Work roadmap talk and family dinner plans filled the day.",
    }


@pytest.mark.asyncio
async def test_dangling_audio_sweep_deletes_unreferenced_old_files(tmp_path):
    """#174 dangling sweep: files no DB row references are deleted once
    older than the grace period; referenced files and in-flight (recent)
    files survive."""
    import os
    import time as time_mod

    from lifelog import worker
    from lifelog.crypto import audio_crypto

    real_storage = audio_crypto.storage_path
    audio_crypto.storage_path = str(tmp_path)
    try:
        old_unref = tmp_path / "aaaa1111-1111-4111-8111-111111111111.enc"
        old_ref = tmp_path / "aaaa2222-2222-4222-8222-222222222222.enc"
        recent_unref = tmp_path / "aaaa3333-3333-4333-8333-333333333333.enc"
        for f in (old_unref, old_ref, recent_unref):
            f.write_bytes(b"x")
        two_days_ago = time_mod.time() - 72 * 3600
        os.utime(old_unref, (two_days_ago, two_days_ago))
        os.utime(old_ref, (two_days_ago, two_days_ago))
        # recent_unref keeps its fresh mtime (in-flight)

        mock_conn = AsyncMock()
        with (
            patch("lifelog.database.pool", _make_mock_pool(mock_conn)),
            patch.object(
                worker.db,
                "get_all_referenced_audio_filenames",
                new_callable=AsyncMock,
                return_value={"aaaa2222-2222-4222-8222-222222222222.enc"},
            ),
        ):
            await worker._cleanup_dangling_audio_files()

        assert not old_unref.exists()  # unreferenced + old → deleted
        assert old_ref.exists()  # referenced → kept
        assert recent_unref.exists()  # in-flight (grace) → kept
    finally:
        audio_crypto.storage_path = real_storage


@pytest.mark.asyncio
async def test_age_purge_drops_utterance_manifest_rows(tmp_path):
    """#174, same pass: once a session's audio files are purged, its
    session_utterances rows (the per-chunk audio manifest) are dead weight —
    the dashboard's conversation record lives on the recordings row. The
    age purge drops them in the same sweep."""
    from lifelog import worker
    from lifelog.crypto import audio_crypto

    real_storage = audio_crypto.storage_path
    audio_crypto.storage_path = str(tmp_path)
    try:
        f = tmp_path / "aaaa4444-4444-4444-8444-444444444444.enc"
        f.write_bytes(b"x")
        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = [{"id": 9}]  # one old session
        with (
            patch("lifelog.database.pool", _make_mock_pool(mock_conn)),
            patch.object(
                worker.db,
                "get_audio_files_for_session",
                new_callable=AsyncMock,
                return_value=["aaaa4444-4444-4444-8444-444444444444.enc"],
            ),
            patch.object(audio_crypto, "delete_audio", return_value=True),
            patch.object(
                worker.db, "clear_session_audio_refs", new_callable=AsyncMock
            ) as mock_clear,
            patch.object(
                worker.db, "delete_session_utterances", new_callable=AsyncMock
            ) as mock_drop,
        ):
            await worker._cleanup_user_audio(1)

        mock_clear.assert_awaited_once()
        mock_drop.assert_awaited_once()
        # same pass, same session set
        assert mock_clear.await_args.args[0] == mock_drop.await_args.args[0]
    finally:
        audio_crypto.storage_path = real_storage


@pytest.mark.asyncio
async def test_cleanup_audio_enumerates_users_by_id_column():
    """#213: the per-user sweep reads users.id (AS user_id) — the old
    "SELECT DISTINCT user_id FROM users" referenced a nonexistent column, so
    the retention sweep silently no-oped on every pass (asyncpg fails at
    statement-prepare time, which mock pools can't catch)."""
    from lifelog import worker

    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = [{"user_id": 1}, {"user_id": 2}]
    with (
        patch("lifelog.database.pool", _make_mock_pool(mock_conn)),
        patch.object(worker.settings, "audio_retention_days", 7),
        patch.object(worker.settings, "audio_storage_limit_gb", 0),
        patch.object(worker, "_cleanup_dangling_audio_files", new_callable=AsyncMock),
        patch.object(
            worker, "_cleanup_user_audio", new_callable=AsyncMock
        ) as mock_user_cleanup,
    ):
        await worker._cleanup_audio()

    users_sql = mock_conn.fetch.call_args.args[0]
    assert "SELECT DISTINCT id AS user_id FROM users" in users_sql
    assert mock_user_cleanup.await_count == 2


@pytest.mark.asyncio
async def test_queue_status_route():
    """GET /queue-status returns the get_queue_status payload for the caller."""
    fake_status = {
        "queues": [
            {
                "key": "summary_regen",
                "pending": 1,
                "assigned": 0,
                "completed_count": 3,
                "last_completed_at": "2026-12-09T12:00:00",
            },
            {
                "key": "daily_regen",
                "pending": 0,
                "assigned": 0,
                "completed_count": 0,
                "last_completed_at": None,
            },
            {
                "key": "transcription",
                "pending": 2,
                "assigned": 1,
                "completed_count": 5,
                "last_completed_at": None,
            },
            {
                "key": "upload",
                "pending": 0,
                "assigned": 0,
                "completed_count": 4,
                "last_completed_at": None,
            },
            {
                "key": "refinalize",
                "pending": 0,
                "assigned": 0,
                "completed_count": 0,
                "last_completed_at": None,
            },
        ]
    }
    app = _app_with_mocks()

    with patch(
        "lifelog.routes.dashboard.get_queue_status",
        new_callable=AsyncMock,
        return_value=fake_status,
    ) as mock_get:
        client = TestClient(app)
        response = client.get("/queue-status")

    assert response.status_code == 200
    assert response.json() == fake_status
    mock_get.assert_awaited_once_with(1)
