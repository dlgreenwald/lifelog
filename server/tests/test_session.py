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
        # live ingest must never attach to an offline session (#183 finding:
        # a dashboard upload became the live-stream target and captured the
        # device's chunks into the offline session)
        assert "offline = false" in mock_conn.fetchrow.call_args.args[0]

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
                result={
                    "summary": "Test summary",
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
                audio_filename="test.opus",
            )

        assert result == 99
        insert_sql = mock_conn.fetchrow.call_args.args[0]
        assert "split_reason_before" in insert_sql
        assert "split_reason_after" in insert_sql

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
        assert "split_reason_before = $17" in sql
        assert "split_reason_after = $18" in sql
        # Binding order regression: asyncpg binds args by placeholder number,
        # so the arg list must match $1..$N exactly — existing["id"] at $15,
        # not before audio_range_start ($10).
        args = mock_conn.execute.call_args[0][1:]
        assert len(args) == 18
        assert args[14] == 42  # existing id -> $15
        assert args[15] == -1  # partition_index -> $16
        assert args[16] is None  # split_reason_before -> $17
        assert args[17] is None  # split_reason_after -> $18

    @pytest.mark.asyncio
    async def test_save_session_recording_update_with_timestamp_binding_order(
        self, mock_conn
    ):
        from datetime import datetime

        from lifelog.database import save_session_recording

        mock_conn.fetchrow.return_value = {"id": 42}
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            result = await save_session_recording(
                user_id=1,
                session_id=5,
                transcript={"segments": []},
                result={"summary": "s", "todos": [], "calendar": [], "notes": []},
                audio_filename="test.opus",
                session_timestamp=datetime(2025, 1, 1, 10, 0, 0),
                audio_range_start=datetime(2025, 1, 1, 10, 0, 0),
                audio_range_end=datetime(2025, 1, 1, 10, 5, 0),
                created_at=datetime(2025, 1, 1, 10, 0, 0),
            )

        assert result == 42
        args = mock_conn.execute.call_args[0][1:]
        assert len(args) == 19
        assert args[8] == datetime(2025, 1, 1, 10, 0, 0)  # ts -> $9
        assert args[9] is None  # category -> $10
        assert args[10] == datetime(2025, 1, 1, 10, 0, 0)  # audio_range_start -> $11
        assert args[11] == datetime(2025, 1, 1, 10, 5, 0)  # audio_range_end -> $12
        assert args[15] == 42  # existing id -> $16
        assert args[16] == -1  # partition_index -> $17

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
    async def test_get_sessions_for_reprocessing_bare_ended_only(self, mock_conn):
        """#177: the recovery sweep selects only ended sessions with NO full
        jobs — sessions with jobs belong to the finalize path."""
        from lifelog.database import get_sessions_for_reprocessing

        mock_conn.fetch.return_value = []
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            await get_sessions_for_reprocessing()

        sql = mock_conn.fetch.call_args.args[0]
        assert "s.status = 'ended'" in sql
        assert (
            "NOT EXISTS (\n                      SELECT 1 FROM transcription_jobs j"
            in sql
        )
        assert "j.job_type = 'full' OR j.job_type IS NULL" in sql
        # vestigial quick-era clause gone
        assert "FROM recordings" not in sql
        assert "created_at < s.ended_at" not in sql

    @pytest.mark.asyncio
    async def test_get_sessions_for_finalization_requires_jobs(self, mock_conn):
        """#178 regression: the finalize loop selects ended sessions WITH full
        jobs (waiting/failed/done); bare-ended ones belong to the sweep."""
        from lifelog.database import get_sessions_for_finalization

        mock_conn.fetch.return_value = []
        pool = _make_mock_pool(mock_conn)

        with patch("lifelog.database.pool", pool):
            await get_sessions_for_finalization()

        sql = mock_conn.fetch.call_args.args[0]
        assert "s.status = 'ended'" in sql
        assert (
            "EXISTS (\n                      SELECT 1 FROM transcription_jobs j" in sql
        )
        assert "j.job_type = 'full' OR j.job_type IS NULL" in sql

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
            # Media pass stubbed to all-DIALOGUE so the partitions match the
            # pre-#159 behaviour this test pins.
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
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
        # Single-partition path: leftover partition rows are cleaned up while
        # the session-level row keeps its stable recording id.
        mock_db.delete_stale_partition_recordings.assert_awaited_once_with(1)
        mock_db.mark_session_processed.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_finalize_skips_reid_for_not_meaningful_partition(self):
        """A Stage-M-rejected junk partition never reaches speaker re-ID.

        The re-ID selector only feeds non-`not_meaningful` recordings to
        `_reidentify_recording`: junk audio must not burn ECAPA embedding
        CPU, and podcast/audiobook hosts must not become enrollable
        voiceprints.
        """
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
                    "segments": [],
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
                return_value={"id": 2, "encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.classify_meaningfulness",
                return_value={
                    "exchanges": 0,
                    "uptake_exchanges": 0,
                    "new_information_bits": 0,
                    "flow": None,
                    "verdict": "not_meaningful",
                    "reason": None,
                    "speech_seconds": 1.0,
                    "span_seconds": 600.0,
                    "density": 0.002,
                    "gates": ["total_speech_under_10s"],
                    "meaningful": False,
                },
            ),
            patch("lifelog.worker.summarize_partition", new_callable=AsyncMock),
            patch("lifelog.worker.detect_splits", return_value={"topic_splits": []}),
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch(
                "lifelog.worker._reidentify_recording", new_callable=AsyncMock
            ) as mock_reid,
            patch("lifelog.worker._cleanup_raw_audio", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value={"id": 99})
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            await _finalize_completed_sessions()

        # Junk partition: saved as not_meaningful but re-ID never fires.
        saved_category = mock_db.save_session_recording.call_args.kwargs["category"]
        assert saved_category == "not_meaningful"
        mock_reid.assert_not_awaited()
        mock_db.get_recording.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_finalize_reids_meaningful_partition(self):
        """The sibling path: a meaningful partition IS re-identified."""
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
                    "segments": [],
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
        user = {"id": 2, "encryption_secret": "s", "key_salt": b"salt"}
        with (
            patch("lifelog.worker.db") as mock_db,
            patch("lifelog.ingest.db", mock_db),
            patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.classify_meaningfulness",
                return_value={
                    "exchanges": 2,
                    "uptake_exchanges": 2,
                    "new_information_bits": 2,
                    "flow": "responsive",
                    "verdict": "meaningful",
                    "reason": None,
                    "speech_seconds": 2.0,
                    "span_seconds": 2.0,
                    "density": 1.0,
                    "gates": [],
                    "meaningful": True,
                },
            ),
            patch(
                "lifelog.worker.summarize_partition",
                return_value={
                    "category": "personal",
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
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch(
                "lifelog.worker._reidentify_recording", new_callable=AsyncMock
            ) as mock_reid,
            patch("lifelog.worker._cleanup_raw_audio", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_reid.return_value = set()
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value={"id": 99})
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            await _finalize_completed_sessions()

        mock_reid.assert_awaited_once_with(user, {"id": 99})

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
                            "end": 60,
                            "text": "first topic here",
                            "audio": "YQ==",
                        },
                        {
                            "speaker": "SPEAKER_01",
                            "start": 60,
                            "end": 120,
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
            # One split at 60s (between speakers) plus an unused candidate at
            # 70s (inside SPEAKER_01's segment, so no partition opens there).
            patch(
                "lifelog.worker.detect_splits",
                return_value={
                    "topic_splits": [
                        {"at_seconds": 60.0, "reason": "topic change"},
                        {"at_seconds": 70.0, "reason": "another topic"},
                    ]
                },
            ),
            # Media pass stubbed to all-DIALOGUE so the partitions match the
            # pre-#159 behaviour this test pins.
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_session_recordings = AsyncMock(return_value=1)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            await _finalize_completed_sessions()

        # delete_session_recordings must be called BEFORE save_session_recording
        # when topic splits are detected
        mock_db.delete_session_recordings.assert_awaited_once_with(1)
        # 1 split creates 2 partitions: part_idx=0 (session-level) + part_idx=1
        # (split). Note: the boundary is inclusive (>=60.0), so the segment at
        # start=60 opens partition 1; the 70s candidate opens no partition.
        assert mock_db.save_session_recording.call_count == 1
        assert mock_db.save_partition_recording.call_count == 1
        # Split reasons persist: partition 0 has none before, the boundary's
        # reason after; partition 1 mirrors it.
        session_kwargs = mock_db.save_session_recording.call_args.kwargs
        assert session_kwargs["split_reason_before"] is None
        assert session_kwargs["split_reason_after"] == "topic change"
        partition_kwargs = mock_db.save_partition_recording.call_args.kwargs
        assert partition_kwargs["split_reason_before"] == "topic change"
        assert partition_kwargs["split_reason_after"] is None

    @pytest.mark.asyncio
    async def test_finalize_nosplit_offline_session_single_recording(self):
        """Maintainer directive 2026-12-08: uploaded (offline) conversations
        are ONE recording — no media pass, no topic splits, no partitions.
        The whole file is summarized as a single unit."""
        from lifelog.worker import _finalize_completed_sessions

        session = {
            "id": 1,
            "user_id": 1,
            "started_at": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
            "ended_at": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
            "retry_count": 0,
            "offline": True,
        }
        jobs = [
            {
                "id": 10,
                "session_id": 1,
                "job_type": "full",
                "status": "done",
                "window_start": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
                "window_end": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
                "result": {
                    "segments": [],
                    "speaker_map": {},
                    "speaker_segments": [
                        {
                            "speaker": "SPEAKER_00",
                            "start": 0,
                            "end": 60,
                            "text": "first topic here",
                            "audio": "YQ==",
                        },
                        {
                            "speaker": "SPEAKER_01",
                            "start": 60,
                            "end": 120,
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
                return_value={"id": 1, "encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.summarize_partition",
                return_value={
                    "category": "personal",
                    "title": "Whole upload",
                    "summary": "s",
                    "long_summary": "",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
            ),
            # Spies that must NOT be reached on the nosplit path
            patch(
                "lifelog.worker.detect_splits",
                side_effect=AssertionError("nosplit must not call detect_splits"),
            ),
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=AssertionError("nosplit must not classify media"),
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_session_processed_at = AsyncMock(return_value=None)
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            await _finalize_completed_sessions()

        # ONE recording: the stable session-level recording, no partitions
        mock_db.save_session_recording.assert_awaited_once()
        mock_db.save_partition_recording.assert_not_called()
        # Both segments (both topics) live in the single recording
        saved = mock_db.save_session_recording.call_args.kwargs["speaker_segments"]
        assert len(saved) == 2
        mock_db.mark_session_processed.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_finalize_splits_media_run_into_own_recording(self):
        """#159: a media run between dialogue stretches becomes its OWN
        not_meaningful recording (no LLM extraction); the dialogue
        partitions are analyzed normally."""
        from lifelog.worker import _finalize_completed_sessions

        dialogue_0 = {
            "speaker": "SPEAKER_00",
            "start": 0,
            "end": 60,
            "text": "what did you get up to this weekend",
            "audio": "YQ==",
        }
        media = {
            "speaker": "SPEAKER_01",
            "start": 100,
            "end": 220,
            "text": "In January of 1963 the president announced the new program",
            "audio": "YQ==",
        }
        dialogue_1 = {
            "speaker": "SPEAKER_00",
            "start": 400,
            "end": 460,
            "text": "anyway, back to the project plan",
            "audio": "YQ==",
        }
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
                    "speaker_segments": [dialogue_0, media, dialogue_1],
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
                    "category": "work",
                    "title": "Test",
                    "summary": "s",
                    "long_summary": "",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                },
            ) as mock_summarize,
            patch("lifelog.worker.detect_splits", return_value={"topic_splits": []}),
            # Two dialogue stretches (0-60, 400-460) with a media run
            # (100-220) between them, as the classifier would return.
            patch(
                "lifelog.worker.classify_media_dialogue",
                return_value={
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [
                        {
                            "label": "MEDIA",
                            "start_time": 100.0,
                            "end_time": 220.0,
                            "segments": [media],
                        }
                    ],
                    "dialogue_segments": [dialogue_0, dialogue_1],
                    "media_segments": [media],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_session_recordings = AsyncMock(return_value=1)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            await _finalize_completed_sessions()

        # Three partitions: dialogue [0-60], media [100-220] (own recording,
        # no LLM), dialogue [400-460]. The >=300s gap separates the dialogue
        # stretches; the media run is its own partition at both seams.
        assert mock_db.save_session_recording.call_count == 1
        assert mock_db.save_partition_recording.call_count == 2
        session_saved = mock_db.save_session_recording.call_args.kwargs[
            "speaker_segments"
        ]
        assert [(s["start"], s["end"]) for s in session_saved] == [(0.0, 60.0)]
        session_kwargs = mock_db.save_session_recording.call_args.kwargs
        assert session_kwargs["split_reason_after"] == "media: classifier MEDIA stretch"
        assert mock_db.save_session_recording.call_args.kwargs["category"] == "work"

        part_calls = mock_db.save_partition_recording.call_args_list
        media_call = part_calls[0]  # time-ordered: media run is partition 1
        # partition-local rebase: [100-220] becomes [0-120]
        assert [(s["start"], s["end"]) for s in media_call.args[6]] == [(0.0, 120.0)]
        assert media_call.kwargs["category"] == "not_meaningful"
        assert (
            media_call.kwargs["split_reason_before"]
            == "media: classifier MEDIA stretch"
        )
        assert (
            media_call.kwargs["split_reason_after"] == "media: classifier MEDIA stretch"
        )
        dialogue_call = part_calls[1]
        assert [(s["start"], s["end"]) for s in dialogue_call.args[6]] == [(0.0, 60.0)]
        # the dialogue partition after the media run carries the media reason too
        assert (
            dialogue_call.kwargs["split_reason_before"]
            == "media: classifier MEDIA stretch"
        )
        # summarize_partition ran for the two dialogue partitions only
        assert mock_summarize.call_count == 2

    @pytest.mark.asyncio
    async def test_finalize_all_media_session_skips_llm(self):
        """#159: a session the classifier marks entirely MEDIA is forced to
        not_meaningful with no LLM extraction — narration must not become a
        'work' recording with invented todos (verified on sessions 3836/3838)."""
        from lifelog.worker import _finalize_completed_sessions

        media_0 = {
            "speaker": "SPEAKER_00",
            "start": 0,
            "end": 210,
            "text": "In January of 1963 the president announced the new program",
            "audio": "YQ==",
        }
        media_1 = {
            "speaker": "SPEAKER_01",
            "start": 240,
            "end": 400,
            "text": "Wing Stop is scrambling as the stock reaches its peak",
            "audio": "YQ==",
        }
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
                    "speaker_segments": [media_0, media_1],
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
                return_value={"category": "work", "summary": "invented"},
            ) as mock_summarize,
            patch(
                "lifelog.worker.detect_splits",
                return_value={"topic_splits": [{"at_seconds": 100.0, "reason": "x"}]},
            ) as mock_detect_splits,
            patch(
                "lifelog.worker.classify_media_dialogue",
                return_value={
                    "window_labels": [],
                    "runs": [{"label": "MEDIA", "start_time": 0.0, "end_time": 400.0}],
                    "seams": [],
                    "media_runs": [
                        {
                            "label": "MEDIA",
                            "start_time": 0.0,
                            "end_time": 400.0,
                            "segments": [media_0, media_1],
                        }
                    ],
                    "dialogue_segments": [],
                    "media_segments": [media_0, media_1],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_session_recordings = AsyncMock(return_value=1)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            await _finalize_completed_sessions()

        # No LLM extraction on an all-media session
        mock_detect_splits.assert_not_called()
        mock_summarize.assert_not_called()
        assert mock_db.save_partition_recording.call_count == 0
        assert mock_db.save_session_recording.call_count == 1
        kwargs = mock_db.save_session_recording.call_args.kwargs
        assert kwargs["category"] == "not_meaningful"
        llm_result = mock_db.save_session_recording.call_args.args[3]
        assert "no conversation detected" in llm_result["summary"].lower()
        assert llm_result["todos"] == [] and llm_result["decisions"] == []
        # the whole session (media included) lands in one partition
        saved_segments = kwargs["speaker_segments"]
        assert [(s["start"], s["end"]) for s in saved_segments] == [
            (0.0, 210.0),
            (240.0, 400.0),
        ]

    @pytest.mark.asyncio
    async def test_finalize_ambient_backstop_overrides_sparse_meaningful(self):
        """#159: the LLM calls drifting pickup 'personal', but a partition
        with <40s speech and <20% density is forced not_meaningful with an
        audited note (verified on Dec 6 drifting sessions)."""
        from lifelog.worker import _finalize_completed_sessions

        # Two 5s fragments across a 400s span: 10s speech, 2% density.
        frag_0 = {
            "speaker": "SPEAKER_00",
            "start": 0,
            "end": 5,
            "text": "They can't they can't",
            "audio": "YQ==",
        }
        frag_1 = {
            "speaker": "SPEAKER_00",
            "start": 395,
            "end": 400,
            "text": "You're dry, huh?",
            "audio": "YQ==",
        }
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
                    "speaker_segments": [frag_0, frag_1],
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
                    "title": "Invented Coherence",
                    "summary": "A discussion of plans.",
                    "long_summary": "",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                    "conversation_changes": [],
                },
            ),
            patch("lifelog.worker.detect_splits", return_value={"topic_splits": []}),
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            await _finalize_completed_sessions()

        # The >=300s gap splits the fragments; the fragment guard merges them
        # back (both <30s span) into ONE partition, which the backstop then
        # overrides: 10s speech / 400s span = 2% density.
        assert mock_db.save_session_recording.call_count == 1
        kwargs = mock_db.save_session_recording.call_args.kwargs
        assert kwargs["category"] == "not_meaningful"
        llm_result = mock_db.save_session_recording.call_args.args[3]
        assert "ambient" in llm_result["summary"].lower()
        assert llm_result["todos"] == [] and llm_result["decisions"] == []
        assert "auto-classified" in llm_result["notes"]
        assert "2%" in llm_result["notes"]

    @pytest.mark.asyncio
    async def test_finalize_retroactive_match_only_on_enrollment(self):
        """#159: enrollment triggers a STORED-embedding match (vector math),
        not an audio re-resolve of the corpus. Without the enrollment, no
        retroactive anything — the O(n²) sweep is gone."""
        from lifelog.worker import _finalize_completed_sessions

        seg = {
            "speaker": "SPEAKER_00",
            "start": 0,
            "end": 80,
            "text": "talking about the weekend plans",
            "audio": "YQ==",
        }
        seg2 = {
            "speaker": "SPEAKER_01",
            "start": 80,
            "end": 150,
            "text": "yeah and then the other thing",
            "audio": "YQ==",
        }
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
                    "speaker_segments": [seg, seg2],
                },
            }
        ]
        # ── Case 1: no new enrollment → no stored match ──
        with (
            patch("lifelog.worker.db") as mock_db,
            patch("lifelog.ingest.db", mock_db),
            patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={
                    "id": 1,
                    "encryption_secret": "s",
                    "key_salt": b"salt",
                },
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch(
                "lifelog.worker.summarize_partition",
                return_value={
                    "category": "personal",
                    "title": "T",
                    "summary": "s",
                    "long_summary": "",
                    "decisions": [],
                    "todos": [],
                    "calendar": [],
                    "notes": [],
                    "conversation_changes": [],
                },
            ),
            patch("lifelog.worker.detect_splits", return_value={"topic_splits": []}),
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch(
                "lifelog.worker._reidentify_recording",
                new_callable=AsyncMock,
                return_value=set(),
            ) as mock_reid,
            patch(
                "lifelog.worker.match_stored_speaker", new_callable=AsyncMock
            ) as mock_match_stored,
            patch(
                "lifelog.worker._apply_stored_labels", new_callable=AsyncMock
            ) as mock_apply,
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value={"id": 99})
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.save_partition_recording = AsyncMock(return_value=100)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            mock_db.get_session_processed_at = AsyncMock(return_value=None)

            # ── Case 1: no enrollment → no stored match ──
            await _finalize_completed_sessions()
            mock_match_stored.assert_not_awaited()
            assert mock_reid.await_count == 1  # only the current recording

            # ── Case 2: enrollment → stored match + relabel ──
            mock_reid.return_value = {42}
            mock_match_stored.return_value = {
                "matches": [
                    {
                        "recording_id": 555,
                        "label_key": "0:SPEAKER_03",
                        "similarity": 0.91,
                        "speaker_id": 42,
                        "name": "New Voice",
                    }
                ],
                "count": 1,
            }
            mock_apply.return_value = 1
            await _finalize_completed_sessions()

            mock_match_stored.assert_awaited_once_with(1, 42)
            mock_apply.assert_awaited_once()
            applied_matches = mock_apply.await_args.args[2]
            assert applied_matches[0]["recording_id"] == 555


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
            mock_db.get_session_recordings = AsyncMock(return_value=[])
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

    @pytest.mark.asyncio
    async def test_daily_reprocess_skips_oversized_transcript(self):
        """#180: a date whose combined transcript exceeds the cap skips the
        chunked LLM regen entirely (garbage at that scale) instead of blocking
        the finalize loop for ~25 minutes."""
        from lifelog.worker import DAILY_SUMMARY_MAX_CHARS, _daily_reprocess_user

        sessions = [{"id": 1, "started_at": datetime(2026, 10, 5, 9, 0), "user_id": 1}]
        giant = "x" * (DAILY_SUMMARY_MAX_CHARS + 1000)
        utterances = [
            {
                "utterance_id": 1,
                "transcript": {"segments": [{"speaker": "S1", "text": giant}]},
            },
        ]

        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.pipeline.llm.summarize_day",
                return_value={"daily_summary": "should not run"},
            ) as mock_summarize,
        ):
            mock_db.get_sessions_by_date_range = AsyncMock(return_value=sessions)
            mock_db.get_session_recordings = AsyncMock(return_value=[])
            mock_db.get_session_all_utterances = AsyncMock(return_value=utterances)
            mock_db.save_daily_summary = AsyncMock()

            await _daily_reprocess_user(1)

            mock_summarize.assert_not_called()
            mock_db.save_daily_summary.assert_not_called()


class TestDailyBatching:
    """#180: finalize marks dates dirty; regen happens once per date at batch end."""

    def setup_method(self):
        from lifelog import worker

        worker._dirty_daily_dates.clear()

    def teardown_method(self):
        from lifelog import worker

        worker._dirty_daily_dates.clear()

    @pytest.mark.asyncio
    async def test_finalize_marks_date_dirty_without_inline_regen(self):
        from lifelog.worker import _dirty_daily_dates, _finalize_completed_sessions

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
                return_value={
                    "id": 2,
                    "encryption_secret": "s",
                    "key_salt": b"salt",
                },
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
            patch(
                "lifelog.worker.classify_media_dialogue",
                side_effect=lambda segments, llm_context="": {
                    "window_labels": [],
                    "runs": [],
                    "seams": [],
                    "media_runs": [],
                    "dialogue_segments": list(segments),
                    "media_segments": [],
                },
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker._daily_reprocess_user", new_callable=AsyncMock
            ) as mock_daily,
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.delete_stale_partition_recordings = AsyncMock(return_value=0)
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_session_processed_at = AsyncMock(return_value=None)
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            await _finalize_completed_sessions()

        assert (2, datetime(2025, 1, 1).date()) in _dirty_daily_dates
        mock_daily.assert_not_called()

    @pytest.mark.asyncio
    async def test_flush_regens_once_per_dirty_date(self):
        from datetime import date as date_cls

        from lifelog.worker import (
            _dirty_daily_dates,
            _flush_dirty_daily_summaries,
        )

        _dirty_daily_dates.update(
            {(1, date_cls(2026, 12, 1)), (1, date_cls(2026, 12, 2))}
        )
        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.worker._daily_reprocess_user", new_callable=AsyncMock
            ) as mock_daily,
        ):
            mock_db.get_user_settings = AsyncMock(return_value={"llm_context": "ctx"})
            await _flush_dirty_daily_summaries()

        assert mock_daily.await_count == 2
        assert len(_dirty_daily_dates) == 0

    @pytest.mark.asyncio
    async def test_flush_redirties_on_failure(self):
        from datetime import date as date_cls

        from lifelog.worker import (
            _dirty_daily_dates,
            _flush_dirty_daily_summaries,
        )

        _dirty_daily_dates.add((1, date_cls(2026, 12, 1)))
        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.worker._daily_reprocess_user",
                new_callable=AsyncMock,
                side_effect=RuntimeError("llm down"),
            ),
        ):
            mock_db.get_user_settings = AsyncMock(return_value={"llm_context": ""})
            await _flush_dirty_daily_summaries()

        assert (1, date_cls(2026, 12, 1)) in _dirty_daily_dates


class TestDailyNotMeaningfulFilter:
    """#180: utterances inside not_meaningful recordings are excluded from the
    daily-summary input; unmapped utterances stay included."""

    @pytest.mark.asyncio
    async def test_excludes_not_meaningful_ranges(self):
        from datetime import datetime as dt

        from lifelog.worker import _daily_reprocess_user

        session = {"id": 5, "started_at": dt(2026, 12, 1, 9, 0)}
        # Recording 0: 0-60s not_meaningful; recording 1: 60-120s work
        recordings = [
            {
                "id": 1,
                "category": "not_meaningful",
                "partition_index": 0,
                "audio_range_start": dt(2026, 12, 1, 9, 0),
                "audio_range_end": dt(2026, 12, 1, 9, 1),
            },
            {
                "id": 2,
                "category": "work",
                "partition_index": 1,
                "audio_range_start": dt(2026, 12, 1, 9, 1),
                "audio_range_end": dt(2026, 12, 1, 9, 2),
            },
        ]
        utterances = [
            {
                "utterance_id": 1,
                "transcript": {
                    "segments": [
                        {
                            "speaker": "S1",
                            "start": 10.0,
                            "end": 15.0,
                            "text": "ambient junk",
                        }
                    ]
                },
            },
            {
                "utterance_id": 2,
                "transcript": {
                    "segments": [
                        {
                            "speaker": "S1",
                            "start": 70.0,
                            "end": 80.0,
                            "text": "real conversation",
                        }
                    ]
                },
            },
            # unmapped: beyond all ranges — must stay included
            {
                "utterance_id": 3,
                "transcript": {
                    "segments": [
                        {
                            "speaker": "S1",
                            "start": 500.0,
                            "end": 505.0,
                            "text": "unmapped content",
                        }
                    ]
                },
            },
        ]

        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.pipeline.llm.summarize_day",
                return_value={"daily_summary": "ok"},
            ) as mock_summarize,
        ):
            mock_db.get_sessions_by_date_range = AsyncMock(return_value=[session])
            mock_db.get_session_recordings = AsyncMock(return_value=recordings)
            mock_db.get_session_all_utterances = AsyncMock(return_value=utterances)
            mock_db.save_daily_summary = AsyncMock()

            await _daily_reprocess_user(1)

        combined = mock_summarize.call_args.args[0]
        assert "ambient junk" not in combined
        assert "real conversation" in combined
        assert "unmapped content" in combined

    @pytest.mark.asyncio
    async def test_all_not_meaningful_yields_no_transcripts(self):
        from datetime import datetime as dt

        from lifelog.worker import _daily_reprocess_user

        session = {"id": 5, "started_at": dt(2026, 12, 1, 9, 0)}
        recordings = [
            {
                "id": 1,
                "category": "not_meaningful",
                "partition_index": 0,
                "audio_range_start": dt(2026, 12, 1, 9, 0),
                "audio_range_end": dt(2026, 12, 1, 9, 2),
            },
        ]
        utterances = [
            {
                "utterance_id": 1,
                "transcript": {
                    "segments": [
                        {
                            "speaker": "S1",
                            "start": 10.0,
                            "end": 15.0,
                            "text": "ambient junk",
                        }
                    ]
                },
            },
        ]

        with (
            patch("lifelog.worker.db") as mock_db,
            patch(
                "lifelog.pipeline.llm.summarize_day",
                return_value={"daily_summary": "should not run"},
            ) as mock_summarize,
        ):
            mock_db.get_sessions_by_date_range = AsyncMock(return_value=[session])
            mock_db.get_session_recordings = AsyncMock(return_value=recordings)
            mock_db.get_session_all_utterances = AsyncMock(return_value=utterances)
            mock_db.save_daily_summary = AsyncMock()

            await _daily_reprocess_user(1)

        mock_summarize.assert_not_called()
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


class TestFragmentGuard:
    """Sub-30s-span partitions merge away instead of becoming recordings."""

    def test_single_partition_untouched(self):
        from lifelog.worker import _merge_fragment_partitions

        segments = [{"speaker": "S", "start": 0, "end": 10, "text": "hi"}]
        assert _merge_fragment_partitions([segments]) == [segments]

    def test_partition_at_threshold_untouched(self):
        from lifelog.worker import (
            MIN_PARTITION_SPAN_SECONDS,
            _merge_fragment_partitions,
        )

        segments = [
            {"speaker": "S", "start": 0, "end": MIN_PARTITION_SPAN_SECONDS, "text": "a"}
        ]
        assert _merge_fragment_partitions([segments, [dict(segments[0])]]) == [
            segments,
            [dict(segments[0])],
        ]

    def test_short_fragment_merges_into_larger_neighbor(self):
        from lifelog.worker import _merge_fragment_partitions

        big = [{"speaker": "S", "start": 0, "end": 60, "text": "a"}]
        tiny = [{"speaker": "S", "start": 60, "end": 61, "text": "b"}]
        result = _merge_fragment_partitions([big, tiny])
        assert len(result) == 1
        assert result[0] == big + tiny

    def test_first_partition_fragment_merges_into_next(self):
        from lifelog.worker import _merge_fragment_partitions

        tiny = [{"speaker": "S", "start": 0, "end": 1, "text": "a"}]
        big = [{"speaker": "S", "start": 1, "end": 61, "text": "b"}]
        result = _merge_fragment_partitions([tiny, big])
        assert len(result) == 1
        assert result[0] == tiny + big

    def test_tiny_fragments_cascade_into_large_neighbor(self):
        from lifelog.worker import _merge_fragment_partitions

        left = [{"speaker": "S", "start": 0, "end": 3, "text": "a"}]
        mid = [{"speaker": "S", "start": 3, "end": 4, "text": "b"}]
        right = [{"speaker": "S", "start": 4, "end": 64, "text": "c"}]
        # mid (1s) merges right (60s speech > 3s); then left (3s) also merges.
        result = _merge_fragment_partitions([left, mid, right])
        assert len(result) == 1
        assert result[0] == left + mid + right

    def test_tie_merges_into_previous(self):
        from lifelog.worker import _merge_fragment_partitions

        left = [{"speaker": "S", "start": 0, "end": 60, "text": "a"}]
        frag = [{"speaker": "S", "start": 60, "end": 61, "text": "b"}]
        right = [{"speaker": "S", "start": 61, "end": 121, "text": "c"}]
        # frag (1s) has equal 60s speech on both sides → merges into previous.
        result = _merge_fragment_partitions([left, frag, right])
        assert len(result) == 2
        assert result[0] == left + frag
        assert result[1] == right

    def test_two_tiny_fragments_merge_together(self):
        from lifelog.worker import _merge_fragment_partitions

        a = [{"speaker": "S", "start": 0, "end": 2, "text": "a"}]
        b = [{"speaker": "S", "start": 2, "end": 4, "text": "b"}]
        result = _merge_fragment_partitions([a, b])
        assert len(result) == 1
        assert result[0] == a + b


class TestMergeBoundaries:
    """Union of LLM topic splits and mechanical >=300s gap boundaries."""

    def test_mechanical_only(self):
        from lifelog.worker import _MECHANICAL_GAP_REASON, _merge_boundaries

        merged = _merge_boundaries([], [310.0, 620.0])
        assert [s["at_seconds"] for s in merged] == [310.0, 620.0]
        assert all(s["reason"] == _MECHANICAL_GAP_REASON for s in merged)

    def test_llm_boundary_wins_within_dedupe_window(self):
        from lifelog.worker import _merge_boundaries

        llm = [{"at_seconds": 308.0, "reason": "sign-off then new topic"}]
        merged = _merge_boundaries(llm, [310.0])
        assert len(merged) == 1
        assert merged[0]["reason"] == "sign-off then new topic"

    def test_distinct_boundaries_both_kept(self):
        from lifelog.worker import _merge_boundaries

        llm = [{"at_seconds": 100.0, "reason": "llm split"}]
        merged = _merge_boundaries(llm, [310.0])
        assert [s["at_seconds"] for s in merged] == [100.0, 310.0]
        assert [s["reason"] for s in merged] == ["llm split", "mechanical: >=300s gap"]


class TestSplitReasonLookup:
    """Boundary reason lookup for partition persistence."""

    def test_exact_match(self):
        from lifelog.worker import _split_reason_before_partition

        splits = [{"at_seconds": 60.0, "reason": "closure then opening"}]
        partition = [{"start": 60.0, "end": 120.0}]
        assert (
            _split_reason_before_partition(splits, partition) == "closure then opening"
        )

    def test_nearest_preceding_when_no_exact_match(self):
        from lifelog.worker import _split_reason_before_partition

        splits = [
            {"at_seconds": 55.0, "reason": "first"},
            {"at_seconds": 120.0, "reason": "second"},
        ]
        partition = [{"start": 58.0, "end": 120.0}]
        assert _split_reason_before_partition(splits, partition) == "first"

    def test_no_preceding_boundary_returns_none(self):
        from lifelog.worker import _split_reason_before_partition

        splits = [{"at_seconds": 300.0, "reason": "later"}]
        partition = [{"start": 0.0, "end": 60.0}]
        assert _split_reason_before_partition(splits, partition) is None

    def test_empty_splits_returns_none(self):
        from lifelog.worker import _split_reason_before_partition

        assert _split_reason_before_partition([], [{"start": 0.0}]) is None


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
    async def test_offline_failed_retry_keeps_session_for_offline_finalizer(self):
        """#184: when the core finalize schedules a transcription retry for an
        OFFLINE session, it must NOT mark it processed — the offline finalizer
        revisits it (session_processed_at IS NULL) once the re-queued job
        completes, and marks processed there."""
        from lifelog.worker import _finalize_completed_sessions

        session = {
            "id": 1,
            "user_id": 1,
            "started_at": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
            "ended_at": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
            "retry_count": 0,
            "offline": True,
        }
        jobs = [
            {
                "id": 10,
                "session_id": 1,
                "job_type": "full",
                "status": "failed",
                "window_start": datetime(2026, 9, 28, 10, 0, 0, tzinfo=UTC),
                "window_end": datetime(2026, 9, 28, 10, 30, 0, tzinfo=UTC),
                "error": "CUDA OOM",
            }
        ]
        with (
            patch("lifelog.worker.db") as mock_db,
            patch("lifelog.ingest.db", mock_db),
            patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock),
            patch(
                "lifelog.worker.get_user_secret",
                new_callable=AsyncMock,
                return_value={"id": 1, "encryption_secret": "s", "key_salt": b"salt"},
            ),
            patch(
                "lifelog.worker.audio_crypto.encrypt_audio", return_value="segment.enc"
            ),
            patch("lifelog.worker._reidentify_recording", new_callable=AsyncMock),
            patch("lifelog.worker._daily_reprocess_user", new_callable=AsyncMock),
        ):
            mock_db.get_sessions_for_finalization = AsyncMock(return_value=[session])
            mock_db.get_transcription_jobs = AsyncMock(return_value=jobs)
            mock_db.get_recording_audio_filenames = AsyncMock(return_value=["full.enc"])
            mock_db.get_recording = AsyncMock(return_value=None)
            mock_db.save_session_recording = AsyncMock(return_value=99)
            mock_db.update_session_utterances_transcript_by_session = AsyncMock()
            mock_db.mark_session_processed = AsyncMock()
            mock_db.get_session_processed_at = AsyncMock(return_value=None)
            mock_db.get_unknown_speakers = AsyncMock(return_value=[])
            mock_db.get_user_settings = AsyncMock(
                return_value={"language": "auto", "llm_context": ""}
            )
            mock_db.check_and_end_inactive_session = AsyncMock(return_value=False)
            mock_db.reset_session_for_reprocessing = AsyncMock(return_value=True)

            await _finalize_completed_sessions()

        mock_db.reset_session_for_reprocessing.assert_awaited_once_with(1)
        # offline sessions stay open for the offline finalizer
        mock_db.mark_session_processed.assert_not_called()

    @pytest.mark.asyncio
    async def test_refinalize_due_resets_session_for_reprocessing(self):
        """The hourly loop resets sessions whose refinalize debounce has expired."""
        from lifelog.worker import _session_recovery_sweep

        with patch("lifelog.worker.db") as mock_db:
            mock_db.get_sessions_for_reprocessing = AsyncMock(return_value=[])
            mock_db.get_sessions_due_for_refinalize = AsyncMock(
                return_value=[
                    {"id": 7, "user_id": 1, "started_at": datetime(2025, 1, 1, 10)}
                ]
            )
            mock_db.reset_session_for_reprocessing = AsyncMock()

            await _session_recovery_sweep()

        mock_db.reset_session_for_reprocessing.assert_awaited_once_with(7)
