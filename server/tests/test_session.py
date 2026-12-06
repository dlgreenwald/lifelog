"""Tests for session grouping logic.

Tests session assignment, meaningful speech detection, and reprocessing.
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


def _make_mock_pool(mock_conn):
    pool = MagicMock()
    pool.acquire.return_value = MockPoolConnection(mock_conn)
    return pool


@pytest.fixture
def mock_conn():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock()
    conn.fetch = AsyncMock()
    conn.execute = AsyncMock()
    return conn


# ── Session CRUD tests ─────────────────────────────────────────────


class TestSessionCRUD:
    @pytest.mark.asyncio
    async def test_get_active_session(self, mock_conn):
        from lifelog.database import get_active_session

        fake_session = {
            "id": 1,
            "user_id": 1,
            "started_at": datetime.now(UTC),
            "ended_at": None,
            "status": "active",
            "created_at": datetime.now(UTC),
        }
        mock_conn.fetchrow.return_value = fake_session
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_active_session(1)

        assert result is not None
        assert result["id"] == 1

    @pytest.mark.asyncio
    async def test_get_active_session_none(self, mock_conn):
        from lifelog.database import get_active_session

        mock_conn.fetchrow.return_value = None
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_active_session(1)

        assert result is None

    @pytest.mark.asyncio
    async def test_create_session(self, mock_conn):
        from lifelog.database import create_session

        mock_conn.fetchrow.return_value = {"id": 42}
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await create_session(1, datetime.now(UTC))

        assert result == 42

    @pytest.mark.asyncio
    async def test_end_session(self, mock_conn):
        from lifelog.database import end_session

        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            await end_session(1)

        mock_conn.execute.assert_awaited_once()
        sql = mock_conn.execute.call_args[0][0]
        assert "UPDATE sessions" in sql

    @pytest.mark.asyncio
    async def test_append_session_utterance(self, mock_conn):
        from lifelog.database import append_session_utterance

        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            await append_session_utterance(
                session_id=1,
                utterance_id=10,
                audio_filename="encrypted.opus",
                transcript={"segments": []},
                named_segments=[{"name": "Alice", "text": "hello"}],
            )

        mock_conn.execute.assert_awaited_once()
        sql = mock_conn.execute.call_args[0][0]
        assert "INSERT INTO session_utterances" in sql

    @pytest.mark.asyncio
    async def test_get_last_utterance_time(self, mock_conn):
        from lifelog.database import get_last_utterance_time

        now = datetime.now(UTC)
        mock_conn.fetchrow.return_value = {"created_at": now}
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_last_utterance_time(1)

        assert result == now

    @pytest.mark.asyncio
    async def test_get_last_utterance_time_none(self, mock_conn):
        from lifelog.database import get_last_utterance_time

        mock_conn.fetchrow.return_value = None
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_last_utterance_time(1)

        assert result is None

    @pytest.mark.asyncio
    async def test_save_session_recording_new(self, mock_conn):
        from lifelog.database import save_session_recording

        # No existing recording
        mock_conn.fetchrow.side_effect = [
            None,  # no existing
            {"id": 99},  # INSERT result
        ]
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await save_session_recording(
                user_id=1,
                session_id=5,
                transcript={"segments": []},
                speakers=[],
                result={
                    "summary": "Test summary",
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
                audio_filename="test.opus",
            )

        assert result == 99

    @pytest.mark.asyncio
    async def test_save_session_recording_update(self, mock_conn):
        from lifelog.database import save_session_recording

        # Existing recording found
        mock_conn.fetchrow.return_value = {"id": 42}
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await save_session_recording(
                user_id=1,
                session_id=5,
                transcript={"segments": []},
                speakers=[],
                result={
                    "summary": "Updated summary",
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
                audio_filename="test.opus",
            )

        assert result == 42
        sql = mock_conn.execute.call_args[0][0]
        assert "UPDATE recordings" in sql

    @pytest.mark.asyncio
    async def test_get_recording_audio_filenames(self, mock_conn):
        from lifelog.database import get_recording_audio_filenames

        mock_conn.fetch.return_value = [
            {"audio_filename": "f1.opus"},
            {"audio_filename": "f2.opus"},
        ]
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_recording_audio_filenames(1)

        assert result == ["f1.opus", "f2.opus"]

    @pytest.mark.asyncio
    async def test_get_sessions_for_reprocessing(self, mock_conn):
        from lifelog.database import get_sessions_for_reprocessing

        mock_conn.fetch.return_value = [
            {
                "id": 1,
                "user_id": 1,
                "started_at": datetime.now(UTC),
                "ended_at": datetime.now(UTC),
            }
        ]
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_sessions_for_reprocessing()

        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_sessions_by_date_range(self, mock_conn):
        from lifelog.database import get_sessions_by_date_range

        mock_conn.fetch.return_value = []
        pool = _make_mock_pool(mock_conn)

        now = datetime.now(UTC)
        with patch("lifelog.database.pool", pool):
            result = await get_sessions_by_date_range(1, now - timedelta(days=1), now)

        assert result == []

    @pytest.mark.asyncio
    async def test_get_recording_with_session_audio_filenames(self, mock_conn):
        """get_recording returns speaker_segments for session recordings."""
        from lifelog.database import get_recording

        fake_recording = {
            "id": 10,
            "user_id": 1,
            "session_id": 5,
            "audio_filename": "legacy.opus",
            "timestamp": datetime.now(UTC),
            "speaker_segments": [
                {
                    "speaker": "Alice",
                    "start": 0,
                    "end": 3,
                    "text": "Hello",
                    "audio_filename": "alice.enc",
                },
                {
                    "speaker": "Bob",
                    "start": 3,
                    "end": 6,
                    "text": "Hi",
                    "audio_filename": "bob.enc",
                },
            ],
        }
        mock_conn.fetchrow.return_value = fake_recording
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_recording(1, 10)

        assert result is not None
        assert "speaker_segments" in result
        assert len(result["speaker_segments"]) == 2
        assert result["speaker_segments"][0]["speaker"] == "Alice"
        assert result["speaker_segments"][0]["audio_filename"] == "alice.enc"

    @pytest.mark.asyncio
    async def test_get_recording_no_session_legacy(self, mock_conn):
        """get_recording without session_id returns the recording as-is."""
        from lifelog.database import get_recording

        fake_recording = {
            "id": 10,
            "user_id": 1,
            "session_id": None,
            "audio_filename": "legacy.opus",
            "timestamp": datetime.now(UTC),
            "speaker_segments": [],
        }
        mock_conn.fetchrow.return_value = fake_recording
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_recording(1, 10)

        assert result is not None
        assert result["audio_filename"] == "legacy.opus"
        assert "speaker_segments" in result

    @pytest.mark.asyncio
    async def test_get_session_utterances_in_range(self, mock_conn):
        """get_session_utterances_in_range fetches utterances within a time range."""
        from lifelog.database import get_session_utterances_in_range

        fake_utterances = [
            {
                "utterance_id": 1,
                "audio_filename": "utt1.opus",
                "transcript": {},
                "named_segments": [],
                "created_at": datetime(2025, 1, 1, 10, 0, 0),
            },
            {
                "utterance_id": 2,
                "audio_filename": "utt2.opus",
                "transcript": {},
                "named_segments": [],
                "created_at": datetime(2025, 1, 1, 10, 5, 0),
            },
        ]
        mock_conn.fetch.return_value = fake_utterances
        pool = _make_mock_pool(mock_conn)

        start = datetime(2025, 1, 1, 9, 55, 0)
        end = datetime(2025, 1, 1, 10, 10, 0)

        with patch("lifelog.database.pool", pool):
            result = await get_session_utterances_in_range(1, start, end)

        assert len(result) == 2
        mock_conn.fetch.assert_awaited_once()
        sql = mock_conn.fetch.call_args[0][0]
        assert "created_at >= $2" in sql
        assert "created_at <= $3" in sql

    @pytest.mark.asyncio
    async def test_get_session_utterances_in_range_empty(self, mock_conn):
        """get_session_utterances_in_range returns empty when no utterances in range."""
        from lifelog.database import get_session_utterances_in_range

        mock_conn.fetch.return_value = []
        pool = _make_mock_pool(mock_conn)

        start = datetime(2025, 1, 1, 11, 0, 0)
        end = datetime(2025, 1, 1, 12, 0, 0)

        with patch("lifelog.database.pool", pool):
            result = await get_session_utterances_in_range(1, start, end)

        assert result == []

    @pytest.mark.asyncio
    async def test_get_active_sessions_with_utterances(self, mock_conn):
        """get_active_sessions_with_utterances returns active sessions that have utterances."""
        from lifelog.database import get_active_sessions_with_utterances

        fake_sessions = [
            {
                "id": 1,
                "user_id": 1,
                "started_at": datetime(2025, 1, 1, 10, 0, 0),
                "ended_at": None,
            },
            {
                "id": 3,
                "user_id": 2,
                "started_at": datetime(2025, 1, 1, 11, 0, 0),
                "ended_at": None,
            },
        ]
        mock_conn.fetch.return_value = fake_sessions
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_active_sessions_with_utterances()

        assert len(result) == 2
        assert result[0]["id"] == 1
        mock_conn.fetch.assert_awaited_once()
        sql = mock_conn.fetch.call_args[0][0]
        assert "JOIN session_utterances" in sql
        assert "status = 'active'" in sql

    @pytest.mark.asyncio
    async def test_get_active_sessions_with_utterances_empty(self, mock_conn):
        """get_active_sessions_with_utterances returns empty when no active sessions."""
        from lifelog.database import get_active_sessions_with_utterances

        mock_conn.fetch.return_value = []
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await get_active_sessions_with_utterances()

        assert result == []


# ── Reprocessing tests ─────────────────────────────────────────────


class TestHourlyReprocessing:
    @pytest.mark.asyncio
    async def test_reprocess_session_queues_full_jobs(self):
        """Ended sessions enqueue missing full jobs without inline inference."""
        from lifelog.worker import _reprocess_session

        utterances = [
            {
                "utterance_id": 1,
                "audio_filename": "utt1.opus",
                "transcript": {},
                "named_segments": [],
                "created_at": datetime(2025, 1, 1, 10, 0, 0),
            }
        ]
        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_session_all_utterances = AsyncMock(return_value=utterances)
            mock_db.get_transcription_jobs = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(return_value={"language": "auto"})
            mock_db.create_transcription_job = AsyncMock()
            await _reprocess_session(
                {"id": 1, "user_id": 1, "started_at": datetime(2025, 1, 1, 10, 0, 0)}
            )

        mock_db.create_transcription_job.assert_awaited_once_with(
            1,
            datetime(2025, 1, 1, 10, 0, 0),
            datetime(2025, 1, 1, 10, 0, 1),
            0,
            language="auto",
        )

    @pytest.mark.asyncio
    async def test_finalize_offline_session_all_jobs_failed(self):
        """Terminal-failure finalize closes the session instead of crashing."""
        from lifelog.worker import _finalize_offline_session

        failed = {
            "job_type": "full",
            "status": "failed",
            "window_start": datetime(2025, 1, 1, 10, 0, 0),
            "result": {},
        }
        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_transcription_jobs = AsyncMock(return_value=[failed])
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.mark_session_processed = AsyncMock()
            await _finalize_offline_session({"id": 5})

        mock_db.update_session_utterances_transcript_by_session.assert_not_awaited()
        mock_db.mark_session_processed.assert_awaited_once_with(5)

    @pytest.mark.asyncio
    async def test_finalize_offline_session_writes_done_transcripts(self):
        """Done jobs' segments land in session_utterances with chunk offsets."""
        from lifelog.worker import _finalize_offline_session

        done_first = {
            "job_type": "full",
            "status": "done",
            "window_start": datetime(2025, 1, 1, 10, 0, 0),
            "result": {"segments": []},
        }
        done = {
            "job_type": "full",
            "status": "done",
            "window_start": datetime(2025, 1, 1, 10, 0, 30),
            "result": {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": "hello",
                        "words": [{"start": 0.0, "end": 0.5, "word": "hello"}],
                    }
                ]
            },
        }
        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_transcription_jobs = AsyncMock(return_value=[done_first, done])
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.mark_session_processed = AsyncMock()
            await _finalize_offline_session({"id": 6})

        segments = (
            mock_db.update_session_utterances_transcript_by_session.await_args.args[1][
                "segments"
            ]
        )
        assert segments[0]["start"] == 30.0
        assert segments[0]["words"][0]["start"] == 30.0
        mock_db.mark_session_processed.assert_awaited_once_with(6)

    @pytest.mark.asyncio
    async def test_reprocess_session_no_utterances(self):
        """Hourly reprocess marks an empty session processed."""
        from lifelog.worker import _reprocess_session

        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_session_all_utterances = AsyncMock(return_value=[])
            mock_db.mark_session_processed = AsyncMock()
            await _reprocess_session({"id": 1, "user_id": 1})
            mock_db.mark_session_processed.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_process_utterance_submits_to_instant_queue(self):
        from lifelog.worker import process_utterance

        timestamp = datetime(2025, 1, 1, 10)
        with (
            patch(
                "lifelog.worker.claim_utterance",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "lifelog.worker.get_utterance_chunks",
                new_callable=AsyncMock,
                return_value=[{"audio_bytes": b"opus"}],
            ),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="audio.enc"
            ),
            patch("lifelog.worker.delete_utterance_chunks", new_callable=AsyncMock),
            patch("lifelog.worker.complete_utterance", new_callable=AsyncMock),
            patch("lifelog.worker._submit_to_session_queue") as mock_submit,
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.get_utterance_queue_entry = AsyncMock(
                return_value={"created_at": timestamp}
            )
            mock_db.get_active_session = AsyncMock(return_value=None)
            mock_db.get_session_containing_time = AsyncMock(return_value=None)
            mock_db.create_session = AsyncMock(return_value=7)
            mock_db.append_session_utterance = AsyncMock()
            mock_db.get_user_settings = AsyncMock(return_value={"language": "auto"})
            await process_utterance(1, 9)
        mock_db.create_session.assert_awaited_once_with(1, timestamp)
        mock_submit.assert_called_once()
        assert mock_submit.call_args.kwargs["session_id"] == 7
        assert mock_submit.call_args.kwargs["utterance_id"] == 9

    @pytest.mark.asyncio
    async def test_finalize_completed_session_persists_encrypted_segments(self):
        from lifelog.worker import _finalize_completed_sessions

        session = {"id": 1, "user_id": 2, "started_at": datetime(2025, 1, 1, 10)}
        jobs = [
            {
                "id": 4,
                "chunk_index": 0,
                "window_start": datetime(2025, 1, 1, 10),
                "window_end": datetime(2025, 1, 1, 10, 10),
                "status": "done",
                "job_type": "full",
                "result": {
                    "segments": [
                        {
                            "start": 0,
                            "end": 1,
                            "text": "hello",
                            "speaker": "SPEAKER_00",
                        },
                        {
                            "start": 1,
                            "end": 2,
                            "text": "world",
                            "speaker": "SPEAKER_01",
                        },
                    ],
                    "speaker_map": {},
                    "speaker_segments": [
                        {
                            "speaker": "SPEAKER_00",
                            "start": 0,
                            "end": 1,
                            "text": "hello",
                            "audio": "YQ==",
                        },
                        {
                            "speaker": "SPEAKER_01",
                            "start": 1,
                            "end": 2,
                            "text": "world",
                            "audio": "YQ==",
                        },
                    ],
                },
            }
        ]
        with (
            patch("lifelog.worker.db") as mock_db,
            patch("lifelog.ingest.db", mock_db),
            patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.summarize_partition",
                return_value={
                    "category": "not_meaningful",
                    "title": "Test session",
                    "summary": "s",
                    "long_summary": "",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
            ),
            patch("lifelog.worker.detect_splits", return_value={"topic_splits": []}),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_reprocessing = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            await _finalize_completed_sessions()
        saved = mock_db.save_session_recording.call_args.kwargs["speaker_segments"]
        assert saved == [
            {
                "speaker": "SPEAKER_00",
                "start": 0.0,
                "end": 1.0,
                "text": "hello",
                "audio_filename": "segment.enc",
                "chunk_idx": 0,
            },
            {
                "speaker": "SPEAKER_01",
                "start": 1.0,
                "end": 2.0,
                "text": "world",
                "audio_filename": "segment.enc",
                "chunk_idx": 0,
            },
        ]
        assert "audio" not in saved[0]
        mock_db.mark_session_processed.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_finalize_with_topic_splits_deletes_old_recordings(self):
        """When topic splits are detected, old session recordings are deleted first."""
        from lifelog.worker import _finalize_completed_sessions

        session = {
            "id": 1,
            "user_id": 1,
            "started_at": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
            "ended_at": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
            "retry_count": 0,
        }
        jobs = [
            {
                "id": 10,
                "session_id": 1,
                "job_type": "full",
                "status": "completed",
                "window_start": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
                "window_end": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
                "result": {
                    "segments": [],
                    "speaker_map": {},
                    "speaker_segments": [
                        {
                            "speaker": "SPEAKER_00",
                            "start": 0,
                            "end": 5,
                            "text": "first topic here",
                            "audio": "YQ==",
                        },
                        {
                            "speaker": "SPEAKER_01",
                            "start": 5,
                            "end": 10,
                            "text": "second topic here",
                            "audio": "YQ==",
                        },
                    ],
                },
            }
        ]

        with (
            patch("lifelog.worker.db") as mock_db,
            patch("lifelog.ingest.db", mock_db),
            patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.summarize_partition",
                return_value={
                    "category": "personal",
                    "title": "Test",
                    "summary": "s",
                    "long_summary": "Longer summary",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
            ),
            # Two splits: one at 5s (between speakers), one at 7s (within SPEAKER_01)
            patch(
                "lifelog.worker.detect_splits",
                return_value={
                    "topic_splits": [
                        {"at_seconds": 5.0, "reason": "topic change"},
                        {"at_seconds": 7.0, "reason": "another topic"},
                    ]
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_reprocessing = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_session_recordings = AsyncMock(return_value=1)
            await _finalize_completed_sessions()

        # delete_session_recordings must be called BEFORE save_session_recording
        # when topic splits are detected
        mock_db.delete_session_recordings.assert_awaited_once_with(1)
        # 2 splits create 2 partitions: part_idx=0 (session-level) + part_idx=1 (split)
        # Note: segment at start=5 lands in partition 0 (boundary is inclusive: >=5.0),
        # so only 1 partition is created beyond the session-level one.
        assert mock_db.save_session_recording.call_count == 1
        assert mock_db.save_partition_recording.call_count == 1


class TestDailyReprocessing:
    @pytest.mark.asyncio
    async def test_daily_reprocess_generates_summary(self, mock_conn):
        """Daily reprocess collects transcripts and generates a daily summary."""
        from lifelog.worker import _daily_reprocess_user

        now = datetime.now(UTC)
        sessions = [
            {
                "id": 1,
                "user_id": 1,
                "started_at": now - timedelta(hours=3),
                "ended_at": now - timedelta(hours=2),
            },
        ]

        utterances = [
            {
                "utterance_id": 1,
                "transcript": {
                    "segments": [{"speaker": "SPEAKER_00", "text": "hello"}]
                },
            },
        ]

        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.pipeline.llm.summarize_day",
                return_value={"daily_summary": "Work: Met with team."},
            ) as mock_summarize,
        ):
            mock_db.get_sessions_by_date_range = AsyncMock(return_value=sessions)
            mock_db.get_session_all_utterances = AsyncMock(return_value=utterances)
            mock_db.save_daily_summary = AsyncMock()

            await _daily_reprocess_user(1)

            mock_summarize.assert_called_once()
            mock_db.save_daily_summary.assert_called_once()

    @pytest.mark.asyncio
    async def test_daily_reprocess_no_sessions(self, mock_conn):
        """Daily reprocess handles user with no sessions."""
        from lifelog.worker import _daily_reprocess_user

        with (
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.get_sessions_by_date_range = AsyncMock(return_value=[])

            # Should not raise
            await _daily_reprocess_user(1)

            mock_db.save_daily_summary.assert_not_called()


class TestPartitionSegments:
    """Tests for session gap-split logic."""

    def test_partition_segments_no_gap(self):
        """No split when segments are continuous."""
        from lifelog.worker import _partition_segments

        segments = [
            {"speaker": "SPEAKER_00", "start": 0, "end": 10, "text": "hello"},
            {"speaker": "SPEAKER_01", "start": 10, "end": 20, "text": "hi there"},
        ]
        result = _partition_segments(segments)
        assert len(result) == 1
        assert len(result[0]) == 2

    def test_partition_segments_within_5_min_gap(self):
        """No split for gap < 5 minutes."""
        from lifelog.worker import _partition_segments

        segments = [
            {"speaker": "SPEAKER_00", "start": 0, "end": 10, "text": "hello"},
            {
                "speaker": "SPEAKER_01",
                "start": 270,
                "end": 280,
                "text": "hi",
            },  # 4.5 min gap
        ]
        result = _partition_segments(segments)
        assert len(result) == 1

    def test_partition_segments_split_on_5_min_gap(self):
        """Split when gap > 5 minutes."""
        from lifelog.worker import _partition_segments

        segments = [
            {"speaker": "SPEAKER_00", "start": 0, "end": 10, "text": "hello"},
            {
                "speaker": "SPEAKER_01",
                "start": 310,
                "end": 320,
                "text": "hi",
            },  # 5 min 10 sec gap
        ]
        result = _partition_segments(segments)
        assert len(result) == 2
        assert result[0][0]["start"] == 0
        assert result[1][0]["start"] == 310

    def test_partition_segments_multiple_gaps(self):
        """Multiple splits for multiple large gaps."""
        from lifelog.worker import _partition_segments

        segments = [
            {"speaker": "SPEAKER_00", "start": 0, "end": 10, "text": "a"},
            {"speaker": "SPEAKER_01", "start": 310, "end": 320, "text": "b"},  # gap 1
            {"speaker": "SPEAKER_00", "start": 620, "end": 630, "text": "c"},  # gap 2
        ]
        result = _partition_segments(segments)
        assert len(result) == 3
        assert [p[0]["text"] for p in result] == ["a", "b", "c"]

    def test_partition_segments_empty(self):
        """Empty list returns empty partitions."""
        from lifelog.worker import _partition_segments

        assert _partition_segments([]) == []


class TestLateArrivalContainment:
    """Late-arrival containment: attach to a finalized session + debounced re-finalization."""

    @pytest.mark.asyncio
    async def test_late_utterance_attaches_to_containing_session(self):
        """When no session is active, an utterance inside a finalized window attaches there."""
        from lifelog.config import settings
        from lifelog.worker import process_utterance

        timestamp = datetime(2025, 1, 1, 10)
        with (
            patch(
                "lifelog.worker.claim_utterance",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "lifelog.worker.get_utterance_chunks",
                new_callable=AsyncMock,
                return_value=[{"audio_bytes": b"opus"}],
            ),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="audio.enc"
            ),
            patch("lifelog.worker.delete_utterance_chunks", new_callable=AsyncMock),
            patch(
                "lifelog.worker.complete_utterance", new_callable=AsyncMock
            ) as mock_complete,
            patch("lifelog.worker._submit_to_session_queue") as mock_submit,
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.get_utterance_queue_entry = AsyncMock(
                return_value={"created_at": timestamp}
            )
            mock_db.get_active_session = AsyncMock(return_value=None)
            mock_db.get_session_containing_time = AsyncMock(
                return_value={
                    "id": 3,
                    "user_id": 1,
                    "started_at": timestamp - timedelta(minutes=30),
                    "ended_at": timestamp,
                    "status": "processed",
                }
            )
            mock_db.append_session_utterance = AsyncMock()
            mock_db.schedule_session_refinalize = AsyncMock()

            await process_utterance(1, 9)

        mock_db.create_session.assert_not_called()
        mock_db.append_session_utterance.assert_awaited_once()
        args = mock_db.append_session_utterance.await_args.args
        assert args[0] == 3
        assert args[1] == 9
        assert args[2] == "audio.enc"
        assert args[3] == {}
        assert (
            mock_db.append_session_utterance.await_args.kwargs["utterance_timestamp"]
            == timestamp
        )
        # Debounced re-finalization scheduled ~LATE_ARRIVAL_DEBOUNCE_MINUTES out
        due_args = mock_db.schedule_session_refinalize.await_args.args
        assert due_args[0] == 3
        now = datetime.now(UTC).replace(tzinfo=None)
        expected = now + timedelta(minutes=settings.late_arrival_debounce_minutes)
        assert abs((due_args[1] - expected).total_seconds()) < 5
        mock_complete.assert_awaited_once_with(1, 9, None)
        mock_submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_late_utterance_outside_windows_creates_new_session(self):
        """A genuinely new time range still creates a new session."""
        from lifelog.worker import process_utterance

        timestamp = datetime(2025, 1, 1, 10)
        with (
            patch(
                "lifelog.worker.claim_utterance",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "lifelog.worker.get_utterance_chunks",
                new_callable=AsyncMock,
                return_value=[{"audio_bytes": b"opus"}],
            ),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="audio.enc"
            ),
            patch("lifelog.worker.delete_utterance_chunks", new_callable=AsyncMock),
            patch("lifelog.worker.complete_utterance", new_callable=AsyncMock),
            patch("lifelog.worker._submit_to_session_queue") as mock_submit,
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.get_utterance_queue_entry = AsyncMock(
                return_value={"created_at": timestamp}
            )
            mock_db.get_active_session = AsyncMock(return_value=None)
            mock_db.get_session_containing_time = AsyncMock(return_value=None)
            mock_db.create_session = AsyncMock(return_value=7)
            mock_db.append_session_utterance = AsyncMock()
            mock_db.schedule_session_refinalize = AsyncMock()
            mock_db.get_user_settings = AsyncMock(return_value={"language": "auto"})

            await process_utterance(1, 9)

        mock_db.create_session.assert_awaited_once_with(1, timestamp)
        mock_db.schedule_session_refinalize.assert_not_called()
        mock_submit.assert_called_once()
        assert mock_submit.call_args.kwargs["session_id"] == 7

    @pytest.mark.asyncio
    async def test_gap_close_utterance_attaches_to_earlier_session(self):
        """A gap-closing utterance inside a finalized window attaches instead of splitting."""
        from lifelog.worker import process_utterance

        timestamp = datetime(2025, 1, 1, 10)
        with (
            patch(
                "lifelog.worker.claim_utterance",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "lifelog.worker.get_utterance_chunks",
                new_callable=AsyncMock,
                return_value=[{"audio_bytes": b"opus"}],
            ),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="audio.enc"
            ),
            patch("lifelog.worker.delete_utterance_chunks", new_callable=AsyncMock),
            patch("lifelog.worker.complete_utterance", new_callable=AsyncMock),
            patch("lifelog.worker._submit_to_session_queue") as mock_submit,
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.worker._reprocess_session", new_callable=AsyncMock
            ) as mock_reprocess,
        ):
            mock_db.get_utterance_queue_entry = AsyncMock(
                return_value={"created_at": timestamp}
            )
            mock_db.get_active_session = AsyncMock(
                return_value={
                    "id": 9,
                    "user_id": 1,
                    "started_at": timestamp - timedelta(minutes=40),
                    "status": "active",
                }
            )
            mock_db.get_last_utterance_time = AsyncMock(
                return_value=timestamp - timedelta(minutes=10)
            )
            mock_db.get_session_containing_time = AsyncMock(
                return_value={
                    "id": 3,
                    "user_id": 1,
                    "started_at": timestamp - timedelta(minutes=90),
                    "ended_at": timestamp - timedelta(minutes=45),
                    "status": "processed",
                }
            )
            mock_db.append_session_utterance = AsyncMock()
            mock_db.schedule_session_refinalize = AsyncMock()

            await process_utterance(1, 9)

        # The active session is left untouched and the utterance goes to session 3
        mock_db.end_session.assert_not_called()
        mock_db.create_session.assert_not_called()
        mock_reprocess.assert_not_called()
        assert mock_db.append_session_utterance.await_args.args[0] == 3
        assert mock_db.schedule_session_refinalize.await_args.args[0] == 3
        mock_submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_gap_close_outside_windows_ends_active_and_creates_new(self):
        """A gap-closing utterance that matches no earlier session starts a new one."""
        from lifelog.worker import process_utterance

        timestamp = datetime(2025, 1, 1, 10)
        with (
            patch(
                "lifelog.worker.claim_utterance",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "lifelog.worker.get_utterance_chunks",
                new_callable=AsyncMock,
                return_value=[{"audio_bytes": b"opus"}],
            ),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="audio.enc"
            ),
            patch("lifelog.worker.delete_utterance_chunks", new_callable=AsyncMock),
            patch("lifelog.worker.complete_utterance", new_callable=AsyncMock),
            patch("lifelog.worker._submit_to_session_queue") as mock_submit,
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.worker._reprocess_session", new_callable=AsyncMock
            ) as mock_reprocess,
        ):
            mock_db.get_utterance_queue_entry = AsyncMock(
                return_value={"created_at": timestamp}
            )
            mock_db.get_active_session = AsyncMock(
                return_value={
                    "id": 9,
                    "user_id": 1,
                    "started_at": timestamp - timedelta(minutes=40),
                    "status": "active",
                }
            )
            mock_db.get_last_utterance_time = AsyncMock(
                return_value=timestamp - timedelta(minutes=10)
            )
            mock_db.get_session_containing_time = AsyncMock(return_value=None)
            mock_db.end_session = AsyncMock()
            mock_db.create_session = AsyncMock(return_value=11)
            mock_db.append_session_utterance = AsyncMock()
            mock_db.schedule_session_refinalize = AsyncMock()
            mock_db.get_user_settings = AsyncMock(return_value={"language": "auto"})

            await process_utterance(1, 9)

        mock_db.end_session.assert_awaited_once_with(9)
        mock_reprocess.assert_awaited_once()
        mock_db.create_session.assert_awaited_once_with(1, timestamp)
        assert mock_submit.call_args.kwargs["session_id"] == 11
        mock_db.schedule_session_refinalize.assert_not_called()

    @pytest.mark.asyncio
    async def test_refinalize_due_resets_session_for_reprocessing(self):
        """The hourly loop resets sessions whose refinalize debounce has expired."""
        from lifelog.worker import _reprocess_due_sessions

        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_sessions_for_reprocessing = AsyncMock(return_value=[])
            mock_db.get_sessions_due_for_refinalize = AsyncMock(
                return_value=[
                    {"id": 7, "user_id": 1, "started_at": datetime(2025, 1, 1, 10)}
                ]
            )
            mock_db.reset_session_for_reprocessing = AsyncMock()

            await _reprocess_due_sessions()

        mock_db.reset_session_for_reprocessing.assert_awaited_once_with(7)
