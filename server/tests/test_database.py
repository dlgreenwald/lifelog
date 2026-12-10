"""Tests for database module using mocked asyncpg pool.

asyncpg's pool.acquire() returns an async context manager directly
(not a coroutine). The mock must replicate this pattern.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class MockPoolConnection:
    """Simulates asyncpg pool.acquire() returning an async context manager."""

    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *args):
        return False


class MockTransaction:
    """Simulates conn.transaction() returning an async context manager."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _make_mock_pool(mock_conn):
    """Create a mock pool whose acquire() returns an async context manager."""
    pool = MagicMock()
    pool.acquire.return_value = MockPoolConnection(mock_conn)
    mock_conn.transaction = MagicMock(return_value=MockTransaction())
    return pool


@pytest.fixture
def mock_conn():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock()
    conn.fetch = AsyncMock()
    conn.execute = AsyncMock()
    return conn


@pytest.mark.asyncio
async def test_get_user_by_api_key(mock_conn):
    from lifelog.database import get_user_by_api_key

    fake_row = {
        "id": 1,
        "api_key": "key-123",
        "oidc_sub": None,
        "name": "Test",
        "encryption_secret": "sec",
    }
    mock_conn.fetchrow.return_value = fake_row
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_user_by_api_key("key-123")

    assert result == fake_row
    mock_conn.fetchrow.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_user_by_api_key_not_found(mock_conn):
    from lifelog.database import get_user_by_api_key

    mock_conn.fetchrow.return_value = None
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_user_by_api_key("nonexistent")

    assert result is None


@pytest.mark.asyncio
async def test_get_user_by_oidc_sub(mock_conn):
    from lifelog.database import get_user_by_oidc_sub

    fake_row = {
        "id": 2,
        "api_key": None,
        "oidc_sub": "oidc-abc",
        "name": "OIDC User",
        "encryption_secret": "sec",
    }
    mock_conn.fetchrow.return_value = fake_row
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_user_by_oidc_sub("oidc-abc")

    assert result == fake_row


@pytest.mark.asyncio
async def test_create_user(mock_conn):
    from lifelog.database import create_user

    mock_conn.fetchrow.return_value = {"id": 5}
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await create_user(api_key="new-key", oidc_sub="sub-1", name="New User")

    assert result["id"] == 5
    assert result["api_key"] == "new-key"
    assert len(result["encryption_secret"]) == 64


@pytest.mark.asyncio
async def test_get_recordings_by_date(mock_conn):
    from lifelog.database import get_recordings_by_date

    mock_conn.fetch.return_value = [
        {"id": 1, "timestamp": datetime(2024, 1, 15, tzinfo=UTC), "summary": "Chat"}
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_recordings_by_date(1, "2024-01-15")

    assert len(result) == 1
    assert result[0]["summary"] == "Chat"


@pytest.mark.asyncio
async def test_get_recording(mock_conn):
    from lifelog.database import get_recording

    mock_conn.fetchrow.return_value = {"id": 10, "user_id": 1, "summary": "Test"}
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_recording(1, 10)

    assert result["id"] == 10


@pytest.mark.asyncio
async def test_get_recording_not_found(mock_conn):
    from lifelog.database import get_recording

    mock_conn.fetchrow.return_value = None
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_recording(1, 999)

    assert result is None


@pytest.mark.asyncio
async def test_get_unknown_speakers(mock_conn):
    from lifelog.database import get_unknown_speakers

    mock_conn.fetch.return_value = [
        {
            "id": 5,
            "timestamp": datetime(2024, 1, 15, tzinfo=UTC),
            "audio_filename": "abc.enc",
        },
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_unknown_speakers(1)

    # speaker_segments is a json column; jsonb functions need the explicit cast
    sql = mock_conn.fetch.call_args.args[0]
    assert "jsonb_typeof(speaker_segments::jsonb)" in sql
    assert "THEN speaker_segments::jsonb ELSE '[]'::jsonb END" in sql
    assert len(result) == 1


@pytest.mark.asyncio
async def test_get_speakers(mock_conn):
    from lifelog.database import get_speakers

    mock_conn.fetch.return_value = [
        {"id": 9, "name": "Alice Ashford", "sample_count": 2, "recording_count": 7},
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_speakers(1)

    sql = mock_conn.fetch.call_args.args[0]
    assert "FROM speakers s" in sql
    assert "sample_count" in sql
    assert result[0]["sample_count"] == 2
    # #210: recordings attributed via the embedding store are the user-facing
    # metric (COUNT(DISTINCT recording_id) — label rows can repeat per recording).
    assert "COUNT(DISTINCT re.recording_id) AS recording_count" in sql
    assert "LEFT JOIN recording_embeddings re ON re.speaker_id = s.id" in sql
    assert result[0]["recording_count"] == 7


@pytest.mark.asyncio
async def test_get_speaker_preview_recordings(mock_conn):
    """Preview map: DISTINCT ON speaker_id, most recent recording first."""
    from lifelog.database import get_speaker_preview_recordings

    mock_conn.fetch.return_value = [
        {"speaker_id": 870, "recording_id": 4142},
        {"speaker_id": 871, "recording_id": 4001},
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_speaker_preview_recordings(1)

    assert result == {870: 4142, 871: 4001}
    sql = mock_conn.fetch.call_args.args[0]
    assert "DISTINCT ON (re.speaker_id)" in sql
    assert "ORDER BY re.speaker_id, re.recording_id DESC" in sql
    assert "re.speaker_id IS NOT NULL" in sql


@pytest.mark.asyncio
async def test_rename_speaker(mock_conn):
    from lifelog.database import rename_speaker

    mock_conn.fetchrow.return_value = {"name": "Alice Ashford"}
    mock_conn.fetch.return_value = [{"id": 5}, {"id": 7}]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await rename_speaker(1, 9, "Alicia Ashford")

    assert result == [5, 7]
    # Affected ids are captured BEFORE the rewrite, with the same predicate
    # the jsonb rewrite matches on (needed to reindex only touched docs).
    # Id-first (#210): duplicate names are legal, so speaker_id wins and the
    # name fallback fires only for legacy elements with no speaker_id.
    affected_sql = mock_conn.fetch.call_args.args[0]
    assert "(elem->>'speaker_id')::int = $3" in affected_sql
    assert "elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2" in affected_sql
    assert "speaker_segments::jsonb @>" not in affected_sql
    execute_calls = [call.args[0] for call in mock_conn.execute.call_args_list]
    assert not any(
        "UPDATE speakers" in sql for sql in execute_calls
    )  # #162: service owns the speakers row
    rewrite = next(sql for sql in execute_calls if "UPDATE recordings" in sql)
    assert "(elem->>'speaker_id')::int = $4" in rewrite
    assert "elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2" in rewrite
    assert "jsonb_set(elem, '{speaker}', $3::jsonb)" in rewrite
    rewrite_call = next(
        call for call in mock_conn.execute.call_args_list if call.args[0] is rewrite
    )
    assert rewrite_call.args[1:] == (1, "Alice Ashford", "Alicia Ashford", 9)
    assert "speakers = " not in rewrite  # #121: legacy column dropped
    todos_sql = next(sql for sql in execute_calls if "UPDATE todos" in sql)
    assert "speaker_id = $4 OR (speaker_id IS NULL AND owner = $2)" in todos_sql
    decisions_sql = next(sql for sql in execute_calls if "UPDATE decisions" in sql)
    assert "speaker_id = $4 OR (speaker_id IS NULL AND made_by = $2)" in decisions_sql


@pytest.mark.asyncio
async def test_rename_speaker_missing(mock_conn):
    from lifelog.database import rename_speaker

    mock_conn.fetchrow.return_value = None
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await rename_speaker(1, 999, "Alicia Ashford")

    assert result is None


@pytest.mark.asyncio
async def test_merge_speakers(mock_conn):
    from lifelog.database import merge_speakers

    # fetch call 1: speakers lookup; fetch call 2: affected recording ids.
    mock_conn.fetch.side_effect = [
        [
            {"id": 3, "name": "Bob Brown"},
            {"id": 9, "name": "Alice Ashford"},
        ],
        [{"id": 12}],
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await merge_speakers(1, 3, 9)

    assert result == [12]
    affected_sql = mock_conn.fetch.call_args_list[1].args[0]
    # Id-first (#210/#212): merge targets the source's speaker_id, name only
    # for legacy id-less elements — duplicate names never cross-contaminate.
    assert "(elem->>'speaker_id')::int = $3" in affected_sql
    assert "elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2" in affected_sql
    assert "speaker_segments::jsonb @>" not in affected_sql
    assert mock_conn.fetch.call_args_list[1].args[1:] == (1, "Bob Brown", 3)
    execute_calls = [call.args[0] for call in mock_conn.execute.call_args_list]
    assert not any(
        "voiceprints" in sql for sql in execute_calls
    )  # #162: service owns the VP store
    assert not any("DELETE FROM speakers" in sql for sql in execute_calls)  # #162
    rewrite = next(sql for sql in execute_calls if "UPDATE recordings" in sql)
    assert "'{speaker_id}'" in rewrite
    # Id-first targeting in the rewrite predicate too (same-named sources
    # never leak in), and the id lands as a JSON NUMBER (#212): the old
    # $4::text::jsonb crashed asyncpg (int vs text codec) and stored a
    # string id, which breaks the dashboard's number-typed self matching.
    assert "(elem->>'speaker_id')::int = $4" in rewrite
    assert "to_jsonb($4::int)" in rewrite
    assert "$4::text::jsonb" not in rewrite
    assert any("UPDATE todos SET speaker_id" in sql for sql in execute_calls)
    assert any("UPDATE decisions SET speaker_id" in sql for sql in execute_calls)


@pytest.mark.asyncio
async def test_merge_speakers_missing(mock_conn):
    from lifelog.database import merge_speakers

    mock_conn.fetch.return_value = []
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await merge_speakers(1, 3, 999)

    assert result is None


@pytest.mark.asyncio
async def test_delete_speaker(mock_conn):
    from lifelog.database import delete_speaker

    mock_conn.fetchrow.return_value = {"name": "Alice Ashford"}
    mock_conn.fetch.return_value = [{"id": 5}]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await delete_speaker(1, 9)

    assert result == [5]
    affected_sql = mock_conn.fetch.call_args.args[0]
    # Id-first (#212): deleting one of two same-named speakers never touches
    # the twin's segments.
    assert "(elem->>'speaker_id')::int = $3" in affected_sql
    assert "elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2" in affected_sql
    execute_calls = [call.args[0] for call in mock_conn.execute.call_args_list]
    rewrite = next(sql for sql in execute_calls if "UPDATE recordings" in sql)
    assert "raw_speaker" in rewrite
    assert "- 'speaker_id'" in rewrite
    assert not any(
        "DELETE" in sql for sql in execute_calls
    )  # #162: service owns deletion


@pytest.mark.asyncio
async def test_delete_speaker_missing(mock_conn):
    from lifelog.database import delete_speaker

    mock_conn.fetchrow.return_value = None
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await delete_speaker(1, 999)

    assert result is None


@pytest.mark.asyncio
async def test_get_todos(mock_conn):
    from lifelog.database import get_todos

    mock_conn.fetch.return_value = [
        {
            "id": 1,
            "task": "Buy milk",
            "owner": "Bob",
            "due": None,
            "priority": "low",
            "completed": False,
            "completed_at": None,
            "created_at": datetime(2024, 1, 15, tzinfo=UTC),
            "recording_id": 10,
            "recording_timestamp": datetime(2024, 1, 15, tzinfo=UTC),
        },
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_todos(1)

    assert len(result) == 1
    assert result[0]["task"] == "Buy milk"
    assert result[0]["recording_id"] == 10
    assert result[0]["completed"] is False


@pytest.mark.asyncio
async def test_save_todos(mock_conn):
    from lifelog.database import save_todos

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await save_todos(
            recording_id=10,
            user_id=1,
            todos=[
                {"task": "Buy milk", "owner": "Bob", "priority": "low"},
                {"task": "Fix bug", "owner": "Alice", "priority": "high"},
            ],
        )

    assert mock_conn.execute.await_count == 2
    first_sql = mock_conn.execute.call_args_list[0].args[0]
    assert "INSERT INTO todos" in first_sql


@pytest.mark.asyncio
async def test_update_todo_completion(mock_conn):
    from lifelog.database import update_todo_completion

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await update_todo_completion(todo_id=5, completed=True)

    sql = mock_conn.execute.call_args.args[0]
    assert "UPDATE todos" in sql
    assert mock_conn.execute.call_args.args[1] is True
    assert mock_conn.execute.call_args.args[2] == 5


@pytest.mark.asyncio
async def test_delete_todo(mock_conn):
    from lifelog.database import delete_todo

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await delete_todo(todo_id=5)

    sql = mock_conn.execute.call_args.args[0]
    assert "DELETE FROM todos" in sql
    assert mock_conn.execute.call_args.args[1] == 5


@pytest.mark.asyncio
async def test_save_decisions(mock_conn):
    from lifelog.database import save_decisions

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await save_decisions(
            10,
            1,
            [
                {
                    "decision": "Use Postgres",
                    "made_by": "Alice",
                    "context": "DB choice",
                    "reason": "Team experience",
                },
                {"decision": "Launch Friday", "made_by": "Bob"},
            ],
        )

    # First call is DELETE, then two INSERTs
    assert mock_conn.execute.await_count == 3
    sql_first = mock_conn.execute.call_args_list[0].args[0]
    assert "DELETE FROM decisions" in sql_first


@pytest.mark.asyncio
async def test_get_decisions(mock_conn):
    from lifelog.database import get_decisions

    mock_conn.fetch.return_value = [
        {
            "id": 1,
            "decision": "Use Postgres",
            "made_by": "Alice",
            "context": "DB choice",
            "reason": "Team experience",
            "archived": False,
            "created_at": datetime(2024, 1, 15, tzinfo=UTC),
            "recording_id": 10,
            "recording_timestamp": datetime(2024, 1, 15, tzinfo=UTC),
        },
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_decisions(1, limit=10)

    assert len(result) == 1
    assert result[0]["decision"] == "Use Postgres"
    assert result[0]["reason"] == "Team experience"


@pytest.mark.asyncio
async def test_get_decisions_for_recording(mock_conn):
    from lifelog.database import get_decisions_for_recording

    mock_conn.fetch.return_value = [
        {
            "id": 1,
            "decision": "Go with A",
            "made_by": "Bob",
            "context": None,
            "reason": None,
            "archived": False,
            "created_at": datetime(2024, 1, 15, tzinfo=UTC),
        },
    ]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_decisions_for_recording(10)

    assert len(result) == 1
    assert result[0]["decision"] == "Go with A"


@pytest.mark.asyncio
async def test_update_decision_archive(mock_conn):
    from lifelog.database import update_decision_archive

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await update_decision_archive(1, True)

    sql = mock_conn.execute.call_args.args[0]
    assert "UPDATE decisions" in sql


@pytest.mark.asyncio
async def test_delete_decision(mock_conn):
    from lifelog.database import delete_decision

    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        await delete_decision(1)

    sql = mock_conn.execute.call_args.args[0]
    assert "DELETE FROM decisions" in sql


@pytest.mark.asyncio
async def test_create_transcription_job(mock_conn):
    from lifelog.database import create_transcription_job

    mock_conn.fetchrow.return_value = {"id": 7}
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        result = await create_transcription_job(
            2, datetime(2025, 1, 1, 10), datetime(2025, 1, 1, 10, 10), 0
        )
    assert result == 7
    assert "INSERT INTO transcription_jobs" in mock_conn.fetchrow.call_args.args[0]


@pytest.mark.asyncio
async def test_claim_transcription_job_updates_processing(mock_conn):
    from lifelog.database import claim_transcription_job

    mock_conn.fetchrow.return_value = {
        "id": 8,
        "session_id": 2,
        "window_start": datetime(2025, 1, 1, 10),
        "window_end": datetime(2025, 1, 1, 10, 10),
        "chunk_index": 0,
        "status": "pending",
        "job_type": "full",
        "result": {},
    }
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        result = await claim_transcription_job()
    assert result["status"] == "processing"
    assert result["id"] == 8
    assert "status = 'processing'" in mock_conn.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_claim_reclaims_stale_processing_job(mock_conn):
    """A processing job past the lease age is claimable again (#64)."""
    from lifelog.database import claim_transcription_job

    mock_conn.fetchrow.return_value = {
        "id": 9,
        "session_id": 2,
        "window_start": datetime(2025, 1, 1, 10),
        "window_end": datetime(2025, 1, 1, 10, 10),
        "chunk_index": 0,
        "status": "processing",
        "job_type": "full",
        "result": {},
    }
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        result = await claim_transcription_job()
    assert result["status"] == "processing"
    sql = mock_conn.fetchrow.call_args.args[0]
    assert "status = 'processing'" in sql
    assert "started_at < NOW() - make_interval(mins => $1)" in sql
    # Lease reclaim counts as a failure attempt
    update_sql = mock_conn.execute.call_args.args[0]
    assert "failed_count = failed_count + 1" in update_sql


@pytest.mark.asyncio
async def test_complete_transcription_job_requires_processing(mock_conn):
    from lifelog.database import complete_transcription_job

    mock_conn.execute.return_value = "UPDATE 0"
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        updated = await complete_transcription_job(8, {"segments": []})
    assert updated is False
    assert "AND status = 'processing'" in mock_conn.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_fail_transcription_job_requires_processing(mock_conn):
    from lifelog.database import fail_transcription_job

    mock_conn.execute.return_value = "UPDATE 1"
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        updated = await fail_transcription_job(8, "cuda error")
    assert updated is True
    assert "AND status = 'processing'" in mock_conn.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_increment_session_finalize_error(mock_conn):
    from lifelog.database import increment_session_finalize_error

    mock_conn.fetchrow.return_value = {"finalize_error_count": 2}
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        count = await increment_session_finalize_error(5)
    assert count == 2
    assert (
        "finalize_error_count = finalize_error_count + 1"
        in (mock_conn.fetchrow.call_args.args[0])
    )


@pytest.mark.asyncio
async def test_transcription_job_failure_is_retried(mock_conn):
    from lifelog.database import fail_transcription_job

    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        await fail_transcription_job(8, "cuda error")
    sql = mock_conn.execute.call_args.args[0]
    assert "failed_count = failed_count + 1" in sql
    assert "status = CASE" in sql


@pytest.mark.asyncio
async def test_save_partition_recording_inserts_with_partition_index(mock_conn):
    from lifelog.database import save_partition_recording

    mock_conn.fetchrow.return_value = {"id": 42}
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        recording_id = await save_partition_recording(
            user_id=1,
            session_id=10,
            partition_index=2,
            transcript={"segments": []},
            result={"summary": "test", "todos": [], "calendar": [], "notes": []},
            audio_filename="audio.enc",
            stored_segments=[
                {
                    "speaker": "SPEAKER_00",
                    "start": 0,
                    "end": 5,
                    "text": "hello",
                    "audio_filename": "seg.enc",
                }
            ],
            partition_start=datetime(2025, 1, 1, 10, 0, 0),
            partition_end=datetime(2025, 1, 1, 10, 5, 0),
            category="work",
        )
    assert recording_id == 42
    sql = mock_conn.fetchrow.call_args.args[0]
    assert "$2" in sql  # session_id
    assert "split_reason_before" in sql
    assert "split_reason_after" in sql
    assert "split_reason_before = EXCLUDED.split_reason_before" in sql
    assert "split_reason_after = EXCLUDED.split_reason_after" in sql
    # Binding order regression: INSERT args are bound by placeholder number.
    args = mock_conn.fetchrow.call_args.args[1:]
    assert args[0] == 1  # user_id -> $1
    assert args[1] == 10  # session_id -> $2
    assert args[2] == 2  # partition_index -> $3
    assert args[3] == datetime(2025, 1, 1, 10, 0, 0)  # partition_start -> $4
    assert args[17] is None  # split_reason_before -> $18
    assert args[18] is None  # split_reason_after -> $19


@pytest.mark.asyncio
async def test_delete_stale_partition_recordings_keeps_session_row(mock_conn):
    from lifelog.database import delete_stale_partition_recordings

    mock_conn.execute.return_value = "DELETE 2"
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        deleted = await delete_stale_partition_recordings(7)
    assert deleted == 2
    sql = mock_conn.execute.call_args.args[0]
    assert (
        "DELETE FROM recordings WHERE session_id = $1 AND partition_index >= 1" in sql
    )
    assert mock_conn.execute.call_args.args[1] == 7


@pytest.mark.asyncio
async def test_delete_stale_partition_recordings_none(mock_conn):
    from lifelog.database import delete_stale_partition_recordings

    mock_conn.execute.return_value = "DELETE 0"
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        deleted = await delete_stale_partition_recordings(7)
    assert deleted == 0


# ── Late-arrival containment tests ──────────────────────────────────


class TestLateArrivalSessionLookup:
    @pytest.mark.asyncio
    async def test_finds_ended_session_containing_timestamp(self, mock_conn):
        from lifelog.database import get_session_containing_time

        ts = datetime(2025, 6, 1, 10, 30, 0, tzinfo=UTC)
        mock_conn.fetchrow.return_value = {
            "id": 7,
            "user_id": 1,
            "started_at": ts - timedelta(minutes=30),
            "ended_at": ts - timedelta(minutes=1),
            "status": "processed",
        }
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await get_session_containing_time(1, ts)
        assert result is not None
        assert result["id"] == 7
        sql = mock_conn.fetchrow.call_args.args[0]
        # Only ended/processed sessions are containment candidates
        assert "IN ('ended', 'processed')" in sql
        assert "audio_range_start" in sql
        assert mock_conn.fetchrow.call_args.args[1] == 1
        assert mock_conn.fetchrow.call_args.args[2] == ts.replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_returns_none_when_no_session_contains_timestamp(self, mock_conn):
        from lifelog.database import get_session_containing_time

        mock_conn.fetchrow.return_value = None
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await get_session_containing_time(
                1, datetime(2025, 6, 1, 10, 30, 0, tzinfo=UTC)
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_schedule_session_refinalize_sets_deadline(self, mock_conn):
        from lifelog.database import schedule_session_refinalize

        due = datetime(2025, 6, 1, 10, 40, 0, tzinfo=UTC)
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            await schedule_session_refinalize(7, due)
        sql = mock_conn.execute.call_args.args[0]
        assert "refinalize_after = $2" in sql
        assert mock_conn.execute.call_args.args[1] == 7
        assert mock_conn.execute.call_args.args[2] == due.replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_get_sessions_due_for_refinalize(self, mock_conn):
        from lifelog.database import get_sessions_due_for_refinalize

        mock_conn.fetch.return_value = [
            {"id": 7, "user_id": 1, "started_at": datetime(2025, 6, 1, 10, tzinfo=UTC)}
        ]
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await get_sessions_due_for_refinalize()
        assert result[0]["id"] == 7
        sql = mock_conn.fetch.call_args.args[0]
        assert "refinalize_after IS NOT NULL AND refinalize_after <= NOW()" in sql


# ── Inactivity timeout tests ────────────────────────────────────────


class TestGetLastUtteranceWithTextTime:
    @pytest.mark.asyncio
    async def test_returns_created_at_when_segments_exist(self, mock_conn):
        from lifelog.database import get_last_utterance_with_text_time

        now = datetime(2025, 6, 1, 10, 30, 0, tzinfo=UTC)
        mock_conn.fetchrow.return_value = {"created_at": now}
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await get_last_utterance_with_text_time(session_id=5)
        assert result == now
        sql = mock_conn.fetchrow.call_args.args[0]
        assert "jsonb_path_exists" in sql
        assert "jsonb_array_length" in sql

    @pytest.mark.asyncio
    async def test_returns_none_when_no_segments(self, mock_conn):
        from lifelog.database import get_last_utterance_with_text_time

        mock_conn.fetchrow.return_value = None
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await get_last_utterance_with_text_time(session_id=5)
        assert result is None


class TestCheckAndEndInactiveSession:
    @pytest.mark.asyncio
    async def test_ends_session_when_gap_exceeds_threshold(self, mock_conn):
        """When last text-bearing utterance is > 5 min ago, end_session is called."""
        from lifelog.database import check_and_end_inactive_session

        now = datetime.now(UTC)
        past = now - timedelta(minutes=10)
        mock_conn.fetchrow.return_value = {"created_at": past}
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await check_and_end_inactive_session(session_id=3)
        assert result is True
        mock_conn.execute.assert_awaited_once()
        call_sql = mock_conn.execute.call_args.args[0]
        assert "UPDATE sessions" in call_sql

    @pytest.mark.asyncio
    async def test_does_not_end_session_when_within_threshold(self, mock_conn):
        """When last text-bearing utterance is < 5 min ago, end_session is NOT called."""
        from lifelog.database import check_and_end_inactive_session

        now = datetime.now(UTC)
        recent = now - timedelta(minutes=2)
        mock_conn.fetchrow.return_value = {"created_at": recent}
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await check_and_end_inactive_session(session_id=3)
        assert result is False
        mock_conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_end_session_when_no_text_utterances(self, mock_conn):
        """When no text-bearing utterances exist, session is not ended."""
        from lifelog.database import check_and_end_inactive_session

        mock_conn.fetchrow.return_value = None
        with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
            result = await check_and_end_inactive_session(session_id=3)
        assert result is False
        mock_conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_get_unknown_speakers_ignores_permanent_short_labels(mock_conn):
    """Sub-0.5 s raw labels are never re-picked (#161): they can never resolve."""
    from lifelog.database import get_unknown_speakers

    mock_conn.fetch.return_value = []
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        await get_unknown_speakers(1)
    sql = mock_conn.fetch.call_args.args[0]
    assert ">= 0.5" in sql


@pytest.mark.asyncio
async def test_count_photos_for_recordings_sql_contract(mock_conn):
    """The set-based photo-count query replicates get_photos_for_recording's
    association: audio-range window with timestamp/session-end fallbacks,
    sibling-partition exclusion guard, user scoping, and the empty-input
    short-circuit (no DB round-trip)."""
    from lifelog import database

    mock_conn.fetch.return_value = [
        {"recording_id": 7, "photo_count": 3},
    ]
    with patch.object(database, "pool") as mock_pool:
        mock_pool.acquire.return_value = MockPoolConnection(mock_conn)

        counts = await database.count_photos_for_recordings(1, [7, 9])
        assert counts == {7: 3}

        sql = mock_conn.fetch.call_args.args[0]
        # Same association semantics as get_photos_for_recording.
        assert "COALESCE(r.audio_range_start, r.timestamp)" in sql
        assert "COALESCE(r.audio_range_end, s.ended_at" in sql
        assert "interval '1 hour'" in sql
        assert "NOT EXISTS" in sql and "r2.session_id = rec.session_id" in sql
        assert "p.captured_at >= rec.ws AND p.captured_at < rec.we" in sql
        assert "r.user_id = $1" in sql
        # ids passed as an array, user as $1
        assert mock_conn.fetch.call_args.args[1] == 1
        assert mock_conn.fetch.call_args.args[2] == [7, 9]

        # Empty input: short-circuit, no query.
        mock_conn.fetch.reset_mock()
        assert await database.count_photos_for_recordings(1, []) == {}
        mock_conn.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_delete_conversation_uses_supported_client_api():
    """delete_documents_by_filter doesn't exist in meilisearch>=0.31 — the
    filter deletion must go through delete_documents(filter=...) or every
    search cleanup silently fails (observed during the 2026-12-08 bulk
    reprocess: all deletes raised AttributeError)."""
    from unittest.mock import MagicMock, patch

    from lifelog import search as search_module

    mock_index = MagicMock()
    with patch.object(search_module, "get_client") as mock_client:
        mock_client.return_value.index.return_value = mock_index
        search_module.delete_conversation(1, 99)
    mock_index.delete_documents.assert_called_once_with(
        filter="user_id = 1 AND conversation_id = 99"
    )


def _live_insert_mocks(mock_conn, prev_transcript: str | None, new_id: int = 7):
    """fetchrow call order: 1) newest stored transcript lookup, 2) INSERT."""
    mock_conn.fetchrow.side_effect = [
        {"t": prev_transcript} if prev_transcript is not None else None,
        {"id": new_id},
    ]
    return _make_mock_pool(mock_conn)


@pytest.mark.asyncio
async def test_insert_live_utterance_keeps_delta_transcripts(mock_conn):
    """Live rows carry their OWN per-chunk delta transcript: the device
    uploads per-utterance deltas and the live service is stateless per chunk,
    so the dashboard's live merge accumulates the session from the rows.
    (2026-12-08 regression: the #199 blanket demotion blanked every older
    row, so the live view REPLACED the transcript with each new utterance
    instead of accumulating.)"""
    from lifelog.database import insert_live_utterance

    with patch(
        "lifelog.database.pool",
        _live_insert_mocks(
            mock_conn, prev_transcript='{"segments": [{"text": "earlier"}]}'
        ),
    ):
        row_id = await insert_live_utterance(
            1, 99, "chunk.enc", {"segments": [{"text": "later"}]}, None
        )
    assert row_id == 7
    insert_sql = mock_conn.fetchrow.call_args_list[1].args[0]
    assert "INSERT INTO session_utterances" in insert_sql
    mock_conn.execute.assert_not_called()  # distinct delta → no demotion


@pytest.mark.asyncio
async def test_insert_live_utterance_demotes_identical_reupload(mock_conn):
    """The only duplication case (#199, session 3936): a device jam re-sends
    the SAME delta — byte-identical transcript. That case keeps
    newest-row-wins (older rows demoted to manifest-only), so storage stays
    O(1) in transcript bytes."""
    from lifelog.database import insert_live_utterance

    with patch(
        "lifelog.database.pool",
        _live_insert_mocks(
            mock_conn, prev_transcript='{"segments": [{"text": "same"}]}'
        ),
    ):
        row_id = await insert_live_utterance(
            1, 99, "chunk.enc", {"segments": [{"text": "same"}]}, None
        )
    assert row_id == 7
    demote_sql = mock_conn.execute.call_args.args[0]
    assert "SET transcript = NULL" in demote_sql
    assert "id <> $2" in demote_sql
    assert "transcript IS NOT NULL" in demote_sql
    # session-scoped
    demote_args = mock_conn.execute.call_args.args
    assert demote_args[1] == 1
    assert demote_args[2] == 7


@pytest.mark.asyncio
async def test_insert_live_utterance_first_row_never_demotes(mock_conn):
    from lifelog.database import insert_live_utterance

    with patch("lifelog.database.pool", _live_insert_mocks(mock_conn, None)):
        await insert_live_utterance(1, 99, "chunk.enc", {"segments": []}, None)
    mock_conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_get_audio_files_for_session_reads_jsonb_segment_refs(mock_conn):
    """#174: the old query referenced a `speaker_segments` TABLE that doesn't
    exist — per-segment audio refs live in the recordings.speaker_segments
    JSONB column."""
    from lifelog.database import get_audio_files_for_session

    mock_conn.fetch.side_effect = [
        [{"audio_filename": "utt1.enc"}],
        [{"audio_filename": "seg1.enc"}],
    ]
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        files = await get_audio_files_for_session(5)
    assert set(files) == {"utt1.enc", "seg1.enc"}
    seg_sql = mock_conn.fetch.call_args_list[1].args[0]
    assert "jsonb_typeof(r.speaker_segments::jsonb) = 'array'" in seg_sql
    assert "speaker_segments ss" not in seg_sql  # the nonexistent table


@pytest.mark.asyncio
async def test_get_all_referenced_audio_filenames_unions_sources(mock_conn):
    from lifelog.database import get_all_referenced_audio_filenames

    mock_conn.fetch.return_value = [{"audio_filename": f"f{i}.enc"} for i in range(3)]
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        refs = await get_all_referenced_audio_filenames()
    assert refs == {"f0.enc", "f1.enc", "f2.enc"}
    sql = mock_conn.fetch.call_args.args[0]
    assert sql.count("UNION") == 2
    assert "FROM recordings" in sql and "FROM session_utterances" in sql


@pytest.mark.asyncio
async def test_clear_session_audio_refs_blanks_filenames(mock_conn):
    from lifelog.database import clear_session_audio_refs

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await clear_session_audio_refs(9)
    calls = [
        c for c in mock_conn.execute.call_args_list if "SET audio_filename" in c.args[0]
    ]
    assert len(calls) == 2
    assert any("UPDATE recordings" in c.args[0] for c in calls)
    assert any("UPDATE session_utterances" in c.args[0] for c in calls)


@pytest.mark.asyncio
async def test_get_active_session_recording_skips_null_transcript(mock_conn):
    """Live devices produce utterance rows with transcript=NULL (zero-audio
    guard / failed chunk in flight) — the active-recording merge must skip
    them instead of crashing the dashboard's /recording/active endpoint
    (seen live on deploy 2026-12-08)."""
    mock_conn.fetchrow.return_value = {
        "id": 42,
        "session_id": 7,
        "started_at": datetime(2026, 12, 8, 12, 0),
    }
    mock_conn.fetch.return_value = [
        {"transcript": None, "named_segments": [], "audio_filename": ""},
        {
            "transcript": {"segments": [{"text": "hello", "start": 0.0, "end": 1.0}]},
            "named_segments": [],
            "audio_filename": "a.enc",
        },
    ]
    from lifelog.database import get_active_session_recording

    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        recording = await get_active_session_recording(1)
    assert recording is not None
    assert recording["transcript"]["segments"][0]["text"] == "hello"


# ── Work queue (#210) ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_work_inserts_deduped(mock_conn):
    from lifelog.database import enqueue_work

    pool = _make_mock_pool(mock_conn)
    payload = {"recording_id": 42}
    with patch("lifelog.database.pool", pool):
        await enqueue_work(1, "summary_regen", payload)
    sql = mock_conn.execute.call_args.args[0]
    assert "INSERT INTO work_queue (user_id, kind, payload)" in sql
    assert "ON CONFLICT DO NOTHING" in sql  # partial unique indexes dedup pending
    assert mock_conn.execute.call_args.args[1:] == (1, "summary_regen", payload)


@pytest.mark.asyncio
async def test_claim_due_work_sql_contract(mock_conn):
    """Single-statement claim: stale leases are re-claimable, rows are locked
    SKIP LOCKED, attempts increment at claim, and the claimed rows come back
    via RETURNING."""
    from lifelog.database import claim_due_work

    mock_conn.fetch.return_value = [
        {
            "id": 3,
            "user_id": 1,
            "kind": "summary_regen",
            "payload": {"recording_id": 42},
            "attempts": 1,
        }
    ]
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        rows = await claim_due_work(5, 10)
    assert rows == [
        {
            "id": 3,
            "user_id": 1,
            "kind": "summary_regen",
            "payload": {"recording_id": 42},
            "attempts": 1,
        }
    ]
    sql = mock_conn.fetch.call_args.args[0]
    assert mock_conn.fetch.call_args.args[1:] == (5, 10)
    # claim scan: pending rows plus expired leases
    assert "status = 'pending'" in sql
    assert (
        "status = 'assigned'\n                       AND assigned_at < now() - make_interval(mins => $2::int)"
        in sql
    )
    assert "ORDER BY id" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "LIMIT $1" in sql
    # claim write: lease + attempt bookkeeping, claimed rows returned
    assert "UPDATE work_queue w SET" in sql
    assert "status = 'assigned'" in sql
    assert "assigned_at = now()" in sql
    assert "attempts = attempts + 1" in sql
    assert "RETURNING w.id, w.user_id, w.kind, w.payload, w.attempts" in sql


@pytest.mark.asyncio
async def test_complete_work_deletes_row(mock_conn):
    from lifelog.database import complete_work

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await complete_work(3)
    sql = mock_conn.execute.call_args.args[0]
    assert "DELETE FROM work_queue WHERE id = $1" in sql
    assert mock_conn.execute.call_args.args[1] == 3


@pytest.mark.asyncio
async def test_reschedule_work_returns_row_to_pending(mock_conn):
    from lifelog.database import reschedule_work

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await reschedule_work(3)
    sql = mock_conn.execute.call_args.args[0]
    assert "SET status = 'pending', assigned_at = NULL" in sql
    assert "attempts" not in sql  # already counted at claim
    assert mock_conn.execute.call_args.args[1] == 3


@pytest.mark.asyncio
async def test_drop_work_deletes_row(mock_conn):
    from lifelog.database import drop_work

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await drop_work(3)
    sql = mock_conn.execute.call_args.args[0]
    assert "DELETE FROM work_queue WHERE id = $1" in sql
    assert mock_conn.execute.call_args.args[1] == 3


# ── Summary regen write paths (#210) ───────────────────────────────


@pytest.mark.asyncio
async def test_update_recording_summary_text_writes_only_three_fields(mock_conn):
    """Regeneration must not clobber user state: only the three LLM summary
    fields are SET (summary_edited and the user-edit path are untouched)."""
    from lifelog.database import update_recording_summary_text

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await update_recording_summary_text(42, "short", "long", "Title")
    sql = mock_conn.execute.call_args.args[0]
    assert (
        "UPDATE recordings\n            SET summary = $2, long_summary = $3, title = $4\n            WHERE id = $1"
        in sql
    )
    assert "summary_edited" not in sql
    assert "notes" not in sql
    assert mock_conn.execute.call_args.args[1:] == (42, "short", "long", "Title")


@pytest.mark.asyncio
async def test_mark_summary_edited_sets_flag(mock_conn):
    from lifelog.database import mark_summary_edited

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await mark_summary_edited(42)
    sql = mock_conn.execute.call_args.args[0]
    assert "SET summary_edited = true" in sql
    assert mock_conn.execute.call_args.args[1] == 42


@pytest.mark.asyncio
async def test_get_recording_dates_maps_session_dates(mock_conn):
    """Same derivation as get_recording_session_date: date(session.started_at);
    recordings without a session map to None."""
    from lifelog.database import get_recording_dates

    mock_conn.fetch.return_value = [
        {"id": 42, "started_at": datetime(2026, 12, 8, 12, 0)},
        {"id": 43, "started_at": None},
    ]
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        dates = await get_recording_dates(1, [42, 43])
    assert dates == {42: datetime(2026, 12, 8, 12, 0).date(), 43: None}
    sql = mock_conn.fetch.call_args.args[0]
    assert "JOIN sessions s ON s.id = r.session_id" in sql
    assert "WHERE r.user_id = $1 AND r.id = ANY($2)" in sql
    assert mock_conn.fetch.call_args.args[1:] == (1, [42, 43])


# ── Speaker rename id-first scoping (#210) ─────────────────────────


@pytest.mark.asyncio
async def test_rename_speaker_duplicate_names_renames_only_target_id(mock_conn):
    """Two speakers for one user with the SAME name (legal since 042): the
    rename targets one by id, so elements with that speaker_id are renamed
    even though another speaker shares the name — and the name fallback only
    fires for legacy elements with no speaker_id at all."""
    from lifelog.database import rename_speaker

    mock_conn.fetchrow.return_value = {"name": "Alice Ashford"}
    mock_conn.fetch.return_value = [{"id": 5}]
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await rename_speaker(1, 9, "Alicia Ashford")

    assert result == [5]
    affected_sql = mock_conn.fetch.call_args.args[0]
    rewrite_sql = next(
        call.args[0]
        for call in mock_conn.execute.call_args_list
        if "UPDATE recordings" in call.args[0]
    )
    for sql, id_param in ((affected_sql, "$3"), (rewrite_sql, "$4")):
        # id-first: same-named other speakers never match — a match needs
        # this speaker's id; the bare name only counts when the element
        # carries no speaker_id (legacy rows).
        assert f"(elem->>'speaker_id')::int = {id_param}" in sql
        assert "elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2" in sql
        assert "jsonb_build_array(jsonb_build_object('speaker'" not in sql
    # speaker_id is a bind parameter of every rewrite statement
    assert mock_conn.fetch.call_args.args[1:] == (1, "Alice Ashford", 9)


@pytest.mark.asyncio
async def test_update_recording_summary_marks_summary_edited(mock_conn):
    """update_recording_summary IS the user-edit path (PATCH
    /recording/{id}/summary is its only caller), so it flags summary_edited
    for the regen consumer."""
    from lifelog.database import update_recording_summary

    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await update_recording_summary(42, 1, "my summary")
    update_sql, edited_sql = (c.args[0] for c in mock_conn.execute.call_args_list)
    assert "SET long_summary = $1" in update_sql
    assert "WHERE id = $2 AND user_id = $3" in update_sql
    assert mock_conn.execute.call_args_list[0].args[1:] == ("my summary", 42, 1)
    assert "SET summary_edited = true" in edited_sql
    assert mock_conn.execute.call_args_list[1].args[1] == 42


@pytest.mark.asyncio
async def test_complete_work_bumps_queue_stats(mock_conn):
    """complete_work upserts queue_stats for the row's kind, then deletes.

    The kind must be fetched BEFORE the delete (the upsert needs it), the
    upsert increments the existing counter (INSERT ... ON CONFLICT ... +1),
    and the delete still removes the row.
    """
    from lifelog.database import complete_work

    mock_conn.fetchval.return_value = "summary_regen"
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await complete_work(7)

    fetch_sql = mock_conn.fetchval.call_args.args[0]
    assert "SELECT kind FROM work_queue WHERE id = $1" in fetch_sql
    assert mock_conn.fetchval.call_args.args[1] == 7
    upsert_sql, delete_sql = (c.args[0] for c in mock_conn.execute.call_args_list)
    assert "INSERT INTO queue_stats" in upsert_sql
    assert "ON CONFLICT (kind) DO UPDATE SET" in upsert_sql
    assert "completed_count = queue_stats.completed_count + 1" in upsert_sql
    assert "last_completed_at = NOW()" in upsert_sql
    # the fetched kind is bound, not re-selected in the upsert
    assert mock_conn.execute.call_args_list[0].args[1] == "summary_regen"
    assert "DELETE FROM work_queue WHERE id = $1" in delete_sql
    assert mock_conn.execute.call_args_list[1].args[1] == 7


@pytest.mark.asyncio
async def test_complete_work_missing_row_skips_stats(mock_conn):
    """A row that is already gone deletes (no-op) and never bumps stats."""
    from lifelog.database import complete_work

    mock_conn.fetchval.return_value = None
    pool = _make_mock_pool(mock_conn)
    with patch("lifelog.database.pool", pool):
        await complete_work(7)

    (only_sql,) = (c.args[0] for c in mock_conn.execute.call_args_list)
    assert "DELETE FROM work_queue" in only_sql
    assert "queue_stats" not in only_sql


@pytest.mark.asyncio
async def test_get_queue_status_shape_and_sql(mock_conn):
    """All five queues, in contract order; work_queue kinds join queue_stats
    (kinds with rows but no stats count zero completions, stats without rows
    still appear), transcription sums both job types by status, upload reads
    utterance_queue for the user, refinalize counts pending sessions."""
    from datetime import datetime

    from lifelog.database import get_queue_status

    work_rows = [
        {"kind": "summary_regen", "pending": 2, "assigned": 1},
        {"kind": "daily_regen", "pending": 0, "assigned": 3},
    ]
    stats_rows = [
        {
            "kind": "summary_regen",
            "completed_count": 10,
            "last_completed_at": datetime(2026, 12, 9, 12, 0, 0),
        },
        {
            "kind": "upload",
            "completed_count": 4,
            "last_completed_at": datetime(2026, 12, 8, 9, 30, 0),
        },
    ]
    transcription_row = {
        "pending": 5,
        "assigned": 6,
        "completed_count": 7,
        "last_completed_at": datetime(2026, 12, 9, 13, 0, 0),
    }
    upload_row = {
        "pending": 1,
        "assigned": 0,
        "completed_count": 2,
        "last_completed_at": None,
    }
    mock_conn.fetch.side_effect = [work_rows, stats_rows]
    mock_conn.fetchrow.side_effect = [transcription_row, upload_row]
    mock_conn.fetchval.return_value = 9
    pool = _make_mock_pool(mock_conn)

    with patch("lifelog.database.pool", pool):
        result = await get_queue_status(1)

    queues = result["queues"]
    assert [q["key"] for q in queues] == [
        "summary_regen",
        "daily_regen",
        "transcription",
        "upload",
        "refinalize",
    ]
    summary_regen, daily_regen, transcription, upload, refinalize = queues
    assert summary_regen == {
        "key": "summary_regen",
        "pending": 2,
        "assigned": 1,
        "completed_count": 10,
        "last_completed_at": "2026-12-09T12:00:00",
    }
    # rows but no stats: zero completions
    assert daily_regen["completed_count"] == 0
    assert daily_regen["last_completed_at"] is None
    assert daily_regen["assigned"] == 3
    assert transcription == {
        "key": "transcription",
        "pending": 5,
        "assigned": 6,
        "completed_count": 7,
        "last_completed_at": "2026-12-09T13:00:00",
    }
    assert upload == {
        "key": "upload",
        "pending": 1,
        "assigned": 0,
        "completed_count": 2,
        "last_completed_at": None,
    }
    assert refinalize == {
        "key": "refinalize",
        "pending": 9,
        "assigned": 0,
        "completed_count": 0,
        "last_completed_at": None,
    }

    # SQL contracts
    work_sql, stats_sql = (c.args[0] for c in mock_conn.fetch.call_args_list)
    assert "FROM work_queue" in work_sql
    assert "WHERE user_id = $1" in work_sql
    assert "GROUP BY kind" in work_sql
    assert "status = 'pending'" in work_sql
    assert "status = 'assigned'" in work_sql
    assert "FROM queue_stats" in stats_sql
    assert "completed_count" in stats_sql
    trans_sql = mock_conn.fetchrow.call_args_list[0].args[0]
    assert "FROM transcription_jobs" in trans_sql
    assert "status = 'pending'" in trans_sql
    assert "status = 'processing'" in trans_sql
    assert "status = 'done'" in trans_sql
    assert "MAX(completed_at)" in trans_sql
    upload_sql, upload_user = mock_conn.fetchrow.call_args_list[1].args[:2]
    assert "FROM utterance_queue" in upload_sql
    assert "WHERE user_id = $1" in upload_sql
    assert upload_user == 1
    refinalize_sql = mock_conn.fetchval.call_args.args[0]
    assert "refinalize_after IS NOT NULL" in refinalize_sql
    assert "user_id = $1" in refinalize_sql


@pytest.mark.asyncio
async def test_insert_live_utterance_stores_voice_window(mock_conn):
    """#223: the live insert carries the device-reported voice window so the
    job assembler can place each row by content start."""
    from lifelog.database import insert_live_utterance

    with patch("lifelog.database.pool", _live_insert_mocks(mock_conn, None)):
        await insert_live_utterance(
            1,
            99,
            "chunk.enc",
            {"segments": []},
            None,
            voice_start_epoch=1700000000,
            voice_end_epoch=1700000010,
        )
    insert_call = mock_conn.fetchrow.call_args_list[1]
    assert "voice_start_epoch" in insert_call.args[0]
    assert "voice_end_epoch" in insert_call.args[0]
    args = insert_call.args[1:]
    assert args[6] == 1700000000
    assert args[7] == 1700000010


@pytest.mark.asyncio
async def test_insert_live_utterance_voice_window_defaults_null(mock_conn):
    """Absent window (unsynced clock) → NULL columns, placement falls back
    to end-anchored created_at."""
    from lifelog.database import insert_live_utterance

    with patch("lifelog.database.pool", _live_insert_mocks(mock_conn, None)):
        await insert_live_utterance(1, 99, "chunk.enc", {"segments": []}, None)
    args = mock_conn.fetchrow.call_args_list[1].args[1:]
    assert args[6] is None
    assert args[7] is None


@pytest.mark.asyncio
async def test_save_offline_recording_stores_voice_window(mock_conn):
    """Offline recordings persist the voice window on their
    session_utterances manifest row (#223)."""
    from lifelog.database import save_offline_recording

    mock_conn.fetchrow.side_effect = [{"next_index": 0}, {"id": 5}]
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        recording_id = await save_offline_recording(
            1,
            "a.enc",
            2,
            datetime(2025, 1, 1, 10),
            voice_start_epoch=1735725590,
            voice_end_epoch=1735725660,
        )
    assert recording_id == 5
    sql, *args = mock_conn.execute.call_args.args
    assert "INSERT INTO session_utterances" in sql
    assert "voice_start_epoch" in sql
    assert "voice_end_epoch" in sql
    assert args[4] == 1735725590
    assert args[5] == 1735725660


@pytest.mark.asyncio
async def test_get_session_utterances_in_range_selects_voice_window(mock_conn):
    """get_job_audio relies on the voice window being in the row payload."""
    from lifelog.database import get_session_utterances_in_range

    mock_conn.fetch.return_value = []
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        await get_session_utterances_in_range(
            1, datetime(2025, 1, 1), datetime(2025, 1, 2)
        )
    sql = mock_conn.fetch.call_args.args[0]
    assert "voice_start_epoch" in sql
    assert "voice_end_epoch" in sql


@pytest.mark.asyncio
async def test_get_utterance_queue_entry_selects_voice_window(mock_conn):
    """The worker's drain reads the window straight from the queue entry."""
    from lifelog.database import get_utterance_queue_entry

    mock_conn.fetchrow.return_value = None
    with patch("lifelog.database.pool", _make_mock_pool(mock_conn)):
        assert await get_utterance_queue_entry(1, 2) is None
    sql = mock_conn.fetchrow.call_args.args[0]
    assert "voice_start_epoch" in sql
    assert "voice_end_epoch" in sql
