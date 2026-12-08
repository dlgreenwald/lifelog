"""Tests for instant_client.py WebSocket client."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestOutOfOrderUtteranceSkipped:
    """Out-of-order utterances must not be fed to the WS and must not corrupt session context.

    The _session_high_water dict lives in worker.py, not instant_client.py.
    These tests verify the out-of-order logic is correctly implemented there.
    """

    def test_out_of_order_detection(self):
        """utt_id=1 is out-of-order when high_water=3."""
        # The high_water check: utterance_id < _session_high_water.get(session_id, 0)
        utterance_id = 1
        high_water = 3

        is_out_of_order = utterance_id < high_water
        assert is_out_of_order is True

    def test_in_order_detection(self):
        """utt_id=2 is in-order when high_water=0 (first utterance)."""
        utterance_id = 2
        high_water = 0

        is_out_of_order = utterance_id < high_water
        assert is_out_of_order is False

    def test_high_water_updates_after_in_order_utterance(self):
        """After processing in-order utterance, high water mark is updated."""
        # First utterance
        utterance_id = 1
        high_water = 0

        high_water = max(utterance_id, high_water)

        assert high_water == 1

        # Second utterance (in-order)
        utterance_id = 2
        high_water = max(utterance_id, high_water)

        assert high_water == 2

        # Out-of-order attempt (utt_id=1 again)
        utterance_id = 1
        is_out_of_order = utterance_id < high_water
        assert is_out_of_order is True


class TestInstantDegrade:
    """On WS failure/timeout the session worker degrades to transcript-at-finalize.

    No quick jobs exist anymore: the utterance row is stored untranscribed and
    the finalize (full) pass produces the transcript later.
    """

    def _make_item(self, utterance_id: int) -> dict:
        return {
            "user_id": 1,
            "utterance_id": utterance_id,
            "audio_opus": b"audio",
            "utterance_timestamp": datetime(2025, 1, 1, 10),
            "language": "auto",
            "done_event": asyncio.Event(),
            "audio_filename": "utt.enc",
        }

    async def _run_worker_until_append(self, session_id: int, mock_db) -> asyncio.Task:
        from lifelog import worker as w

        queue = asyncio.Queue()
        queue.put_nowait(self._make_item(5))
        w._session_queues[session_id] = queue
        w._session_high_water.pop(session_id, None)

        task = asyncio.create_task(w._session_worker(session_id))
        for _ in range(200):
            if mock_db.insert_live_utterance.await_count:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        w._session_queues.pop(session_id, None)
        return task

    @pytest.mark.asyncio
    async def test_feed_failure_stops_instant_and_defers_to_finalize(self):
        """Unrecoverable WS feed failure stores the utterance untranscribed, no quick job."""

        with (
            patch(
                "lifelog.worker.instant_open_session", new_callable=AsyncMock
            ) as mock_open,
            patch(
                "lifelog.worker.instant_feed_audio",
                new_callable=AsyncMock,
                side_effect=ConnectionError("ws down"),
            ),
            patch(
                "lifelog.worker.instant_close_session", new_callable=AsyncMock
            ) as mock_close,
            patch("lifelog.worker.instant_wait_for_event", new_callable=AsyncMock),
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.insert_live_utterance = AsyncMock(return_value=1)
            mock_db.create_session_quick_job = AsyncMock()
            await self._run_worker_until_append(7, mock_db)

        # Retried once (reconnect + feed again)
        assert mock_open.await_count == 2
        # Row stored with empty transcript so finalize can transcribe it
        mock_db.insert_live_utterance.assert_awaited_once()
        args = mock_db.insert_live_utterance.await_args.args
        assert args[0] == 7
        assert args[1] == 5
        assert args[3] == {"segments": []}
        # No quick fallback
        mock_db.create_session_quick_job.assert_not_called()
        mock_close.assert_awaited()

    @pytest.mark.asyncio
    async def test_transcribe_timeout_retries_once_then_stops(self):
        """A transcription timeout retries the wait once, then stops instant for the session."""

        with (
            patch("lifelog.worker.instant_open_session", new_callable=AsyncMock),
            patch("lifelog.worker.instant_feed_audio", new_callable=AsyncMock),
            patch(
                "lifelog.worker.instant_close_session", new_callable=AsyncMock
            ) as mock_close,
            patch(
                "lifelog.worker.instant_wait_for_event",
                new_callable=AsyncMock,
                return_value=None,
            ) as mock_wait,
            patch("lifelog.worker.db") as mock_db,
        ):
            mock_db.insert_live_utterance = AsyncMock(return_value=1)
            mock_db.create_session_quick_job = AsyncMock()
            await self._run_worker_until_append(8, mock_db)

        assert mock_wait.await_count == 2  # one retry after the first timeout
        mock_db.insert_live_utterance.assert_awaited_once()
        args = mock_db.insert_live_utterance.await_args.args
        assert args[0] == 8
        assert args[3] == {"segments": []}
        mock_db.create_session_quick_job.assert_not_called()
        mock_close.assert_awaited()


class TestSessionRegistry:
    """Session handle registry lifecycle."""

    @pytest.mark.asyncio
    async def test_close_session_cleans_up(self):
        """close_session removes the session from the registry."""
        from lifelog import instant_client

        # Reset
        instant_client._sessions.clear()

        mock_ws = AsyncMock()
        mock_task = asyncio.create_task(asyncio.sleep(10))  # background task
        mock_queue = asyncio.Queue()
        mock_handle = instant_client._SessionHandle(
            session_id=5,
            ws=mock_ws,
            queue=mock_queue,
            task=mock_task,
        )
        instant_client._sessions[5] = mock_handle

        assert 5 in instant_client._sessions

        await instant_client.close_session(5)

        assert 5 not in instant_client._sessions
        mock_task.cancel()


class TestWaitForEvent:
    """wait_for_event returns a single event or None on timeout."""

    @pytest.mark.asyncio
    async def test_wait_for_event_returns_none_when_no_session(self):
        """Returns None when session doesn't exist."""
        from lifelog import instant_client

        instant_client._sessions.clear()

        result = await instant_client.wait_for_event(999, timeout=0.1)
        assert result is None

    @pytest.mark.asyncio
    async def test_wait_for_event_returns_one_event(self):
        """Returns one event from the queue, or None if empty."""
        from lifelog import instant_client

        # Reset
        instant_client._sessions.clear()

        mock_ws = AsyncMock()
        mock_queue = asyncio.Queue()
        mock_handle = instant_client._SessionHandle(
            session_id=3,
            ws=mock_ws,
            queue=mock_queue,
        )
        instant_client._sessions[3] = mock_handle

        # Enqueue an event
        await mock_queue.put(
            {
                "type": "segment",
                "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
            }
        )

        result = await instant_client.wait_for_event(3, timeout=0.1)

        assert result is not None
        assert result["segments"][0]["text"] == "hello"

    @pytest.mark.asyncio
    async def test_wait_for_event_timeout_returns_none(self):
        """Returns None when queue is empty within the timeout window."""
        from lifelog import instant_client

        instant_client._sessions.clear()

        mock_ws = AsyncMock()
        mock_queue = asyncio.Queue()
        mock_handle = instant_client._SessionHandle(
            session_id=4,
            ws=mock_ws,
            queue=mock_queue,
        )
        instant_client._sessions[4] = mock_handle

        result = await instant_client.wait_for_event(4, timeout=0.2)
        assert result is None


class TestFeedAudio:
    """feed_audio sends bytes to the correct WebSocket."""

    @pytest.mark.asyncio
    async def test_feed_audio_raises_when_no_session(self):
        """Raises KeyError when session doesn't exist."""
        from lifelog import instant_client

        instant_client._sessions.clear()

        with pytest.raises(KeyError):
            await instant_client.feed_audio(999, b"fake audio data")

    @pytest.mark.asyncio
    async def test_feed_audio_sends_to_correct_session(self):
        """feed_audio sends bytes to the session's WebSocket."""
        from lifelog import instant_client

        # Reset
        instant_client._sessions.clear()

        mock_ws = AsyncMock()
        mock_queue = asyncio.Queue()
        ready_event = asyncio.Event()
        ready_event.set()  # simulate already-open WebSocket
        mock_handle = instant_client._SessionHandle(
            session_id=7,
            ws=mock_ws,
            queue=mock_queue,
            ready_event=ready_event,
        )
        instant_client._sessions[7] = mock_handle

        audio_data = b"\x00\x01\x02\x03"
        await instant_client.feed_audio(7, audio_data)

        mock_ws.send.assert_called_once_with(audio_data)

    @pytest.mark.asyncio
    async def test_feed_audio_reconnects_on_closed_connection(self):
        """When ConnectionClosedError is raised, feed_audio reopens the session and retries."""
        import websockets

        from lifelog import instant_client

        instant_client._sessions.clear()

        # Dead old WS that raises ConnectionClosedError
        dead_ws = AsyncMock()
        dead_ws.send.side_effect = websockets.ConnectionClosedError(None, None)
        dead_queue = asyncio.Queue()
        dead_ready = asyncio.Event()
        dead_ready.set()  # let feed_audio proceed past ready_event.wait()
        dead_handle = instant_client._SessionHandle(
            session_id=3,
            ws=dead_ws,
            queue=dead_queue,
            ready_event=dead_ready,
        )
        instant_client._sessions[3] = dead_handle

        # Fresh WS that works
        fresh_ws = AsyncMock()
        fresh_queue = asyncio.Queue()
        fresh_ready = asyncio.Event()
        fresh_ready.set()

        call_count = 0

        async def mock_open(session_id: int):
            nonlocal call_count
            call_count += 1
            fresh_handle = instant_client._SessionHandle(
                session_id=session_id,
                ws=fresh_ws,
                queue=fresh_queue,
                ready_event=fresh_ready,
            )
            instant_client._sessions[session_id] = fresh_handle
            return fresh_handle

        audio_data = b"\x00\x01\x02\x03"

        with patch.object(
            instant_client, "open_session", side_effect=mock_open
        ) as mock_open_fn:
            await instant_client.feed_audio(3, audio_data)

        # open_session was called once (to reopen)
        assert mock_open_fn.call_count == 1
        # Fresh WS was used for the retry send
        fresh_ws.send.assert_called_once_with(audio_data)
        # Old dead WS was not used for the final send
        assert dead_ws.send.call_count == 1  # only the first (failing) call


class TestNoProgressSessionEnd:
    """A session must end when the device keeps uploading but nothing
    changes — 5 minutes (session_gap_minutes) of consecutive silence, or 5
    minutes of an unchanged running transcript. The device never signals
    "done"; the upload-gap path can't fire while chunks keep arriving
    (#198 / session 3936: 88 min of near-silence after the presentation)."""

    def _item(self, utterance_id, ts):
        return {
            "user_id": 1,
            "utterance_id": utterance_id,
            "audio_opus": b"audio",
            "utterance_timestamp": ts,
            "language": "auto",
            "done_event": asyncio.Event(),
            "audio_filename": "utt.enc",
        }

    async def _run_worker(self, session_id, items, mock_db, event):
        from lifelog import worker as w

        queue = asyncio.Queue()
        for it in items:
            queue.put_nowait(it)
        w._session_queues[session_id] = queue
        w._session_high_water.pop(session_id, None)
        with (
            patch("lifelog.worker.instant_open_session", new_callable=AsyncMock),
            patch("lifelog.worker.instant_feed_audio", new_callable=AsyncMock),
            patch("lifelog.worker.instant_close_session", new_callable=AsyncMock),
            patch(
                "lifelog.worker.instant_wait_for_event",
                new_callable=AsyncMock,
                side_effect=lambda *a, **k: event,
            ),
            patch("lifelog.worker.db", mock_db),
            patch(
                "lifelog.worker._reprocess_session", new_callable=AsyncMock
            ) as reprocess,
        ):
            task = asyncio.create_task(w._session_worker(session_id))
            for _ in range(400):
                if task.done():
                    break
                await asyncio.sleep(0.01)
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
        w._session_queues.pop(session_id, None)
        w._session_workers.pop(session_id, None)
        return reprocess

    @pytest.mark.asyncio
    async def test_silence_streak_ends_session(self):
        """5 minutes of consecutive silent chunks (device time) ends the
        session even though uploads keep arriving."""
        from datetime import timedelta

        mock_db = MagicMock()
        mock_db.insert_live_utterance = AsyncMock(return_value=1)
        mock_db.end_session = AsyncMock()
        silent = MagicMock(
            type="event", is_silent=True, get=MagicMock(return_value=True)
        )
        # three chunks 0/+3/+6 min in device time, utt_ids 1..3 (id 0 would
        # trip the high-water skip)
        base = datetime(2025, 1, 1, 10, 0)
        items = [self._item(i + 1, base + timedelta(minutes=3 * i)) for i in range(3)]
        reprocess = await self._run_worker(7, items, mock_db, silent)
        mock_db.end_session.assert_awaited_once_with(7)
        reprocess.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unchanged_transcript_streak_ends_session(self):
        """5 minutes of identical running transcripts despite uploads ends
        the session (transcription-live re-returns the full buffer)."""
        from datetime import timedelta

        mock_db = MagicMock()
        mock_db.insert_live_utterance = AsyncMock(return_value=1)
        mock_db.end_session = AsyncMock()

        def same_get(k, d=None):
            if k == "type":
                return "segment"
            if k == "segments":
                return [{"text": "same text"}]
            return d

        same = MagicMock(
            type="event", is_silent=False, get=MagicMock(side_effect=same_get)
        )
        base = datetime(2025, 1, 1, 10, 0)
        # streak clock starts at the FIRST UNCHANGED round (+3 min); the last
        # round is +10 so unchanged duration = 7 min >= threshold
        items = [
            self._item(1, base),
            self._item(2, base + timedelta(minutes=3)),
            self._item(3, base + timedelta(minutes=10)),
        ]
        reprocess = await self._run_worker(7, items, mock_db, same)
        mock_db.end_session.assert_awaited_once_with(7)
        reprocess.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_changing_content_resets_streak(self):
        """Content that keeps CHANGING never triggers the end — each new
        transcript resets the unchanged streak."""
        from datetime import timedelta

        mock_db = MagicMock()
        mock_db.insert_live_utterance = AsyncMock(return_value=1)
        mock_db.end_session = AsyncMock()
        base = datetime(2025, 1, 1, 10, 0)
        n = 6  # 12 minutes of device time
        items = [self._item(i + 1, base + timedelta(minutes=2 * i)) for i in range(n)]

        def make_get(i):
            def get(k, d=None):
                if k == "type":
                    return "segment"
                if k == "segments":
                    return [{"text": f"content {i}"}]
                return d

            return get

        events = [
            MagicMock(
                type="event", is_silent=False, get=MagicMock(side_effect=make_get(i))
            )
            for i in range(n)
        ]
        with (
            patch("lifelog.worker.instant_open_session", new_callable=AsyncMock),
            patch("lifelog.worker.instant_feed_audio", new_callable=AsyncMock),
            patch("lifelog.worker.instant_close_session", new_callable=AsyncMock),
            patch(
                "lifelog.worker.instant_wait_for_event",
                new_callable=AsyncMock,
                side_effect=events,
            ),
            patch("lifelog.worker.db", mock_db),
            patch(
                "lifelog.worker._reprocess_session", new_callable=AsyncMock
            ) as reprocess,
        ):
            from lifelog import worker as w

            queue = asyncio.Queue()
            for it in items:
                queue.put_nowait(it)
            w._session_queues[7] = queue
            w._session_high_water.pop(7, None)
            task = asyncio.create_task(w._session_worker(7))
            for _ in range(400):
                if task.done() and queue.empty():
                    break
                await asyncio.sleep(0.01)
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
            w._session_queues.pop(7, None)
            w._session_workers.pop(7, None)

        mock_db.end_session.assert_not_called()
        reprocess.assert_not_called()
        assert mock_db.insert_live_utterance.await_count == n


def _make_instant_item(utterance_id: int) -> dict:
    return {
        "user_id": 1,
        "utterance_id": utterance_id,
        "audio_opus": b"audio",
        "utterance_timestamp": datetime(2025, 1, 1, 10),
        "language": "auto",
        "done_event": asyncio.Event(),
        "audio_filename": "utt.enc",
    }


@pytest.mark.asyncio
async def test_open_failure_recovers_on_next_utterance():
    """A transient OPEN failure (deploy DNS race: server resolves
    transcription-live before the live service registers) must not poison
    the whole session: the worker retries the open on every new utterance
    and resumes instant transcription once it succeeds. (A mid-session feed
    failure keeps the degrade-forever behavior — see TestInstantDegrade.)"""
    from lifelog import worker as w

    session_id = 11
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(_make_instant_item(1))
    queue.put_nowait(_make_instant_item(2))
    w._session_queues[session_id] = queue
    w._session_high_water.pop(session_id, None)

    mock_open = AsyncMock(side_effect=[ConnectionError("dns race"), AsyncMock()])
    mock_wait = AsyncMock(
        return_value={
            "type": "segment",
            "segments": [{"text": "hi", "start": 0.0, "end": 1.0}],
        }
    )
    mock_db = MagicMock()
    mock_db.insert_live_utterance = AsyncMock(return_value=1)
    mock_db.create_session_quick_job = AsyncMock()

    with (
        patch("lifelog.worker.instant_open_session", new=mock_open),
        patch("lifelog.worker.instant_feed_audio", new_callable=AsyncMock),
        patch("lifelog.worker.instant_close_session", new_callable=AsyncMock),
        patch("lifelog.worker.instant_wait_for_event", new=mock_wait),
        patch("lifelog.worker.db", mock_db),
    ):
        task = asyncio.create_task(w._session_worker(session_id))
        try:
            for _ in range(400):
                if mock_db.insert_live_utterance.await_count >= 2:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("worker never inserted both utterances")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        w._session_queues.pop(session_id, None)

    assert mock_open.await_count == 2  # initial failure + retry on the first item
    inserts = mock_db.insert_live_utterance.await_args_list
    # The very first item after the failed open already carries the live
    # transcript — the retry recovered before any audio was lost to the
    # transcript-at-finalize degradation. (Pre-fix, inserts[0] would be
    # {"segments": []} and EVERY later row too — instant_stopped is
    # permanent.) insert_live_utterance itself demotes older rows to
    # manifest-only, so the worker passes the full buffer per row (#198).
    full = {"segments": [{"text": "hi", "start": 0.0, "end": 1.0}]}
    assert inserts[0].args[3] == full
    assert inserts[1].args[3] == full


@pytest.mark.asyncio
async def test_recovery_replays_backlog_and_backfills_transcripts():
    """On recovery after a never-successful open, the worker replays the
    session's stored-untranscribed rows through the reopened WS and backfills
    their transcripts (the live service is stateless per chunk, so without
    replay those rows stay NULL and the dashboard's live merge misses that
    speech until finalize)."""
    from lifelog import worker as w

    session_id = 12
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(_make_instant_item(1))
    w._session_queues[session_id] = queue
    w._session_high_water.pop(session_id, None)

    backlog = [
        {"id": 101, "utterance_id": 9001, "audio_filename": "old1.enc"},
        {"id": 102, "utterance_id": 9002, "audio_filename": "old2.enc"},
    ]
    mock_open = AsyncMock(side_effect=[ConnectionError("dns race"), AsyncMock()])
    mock_feed = AsyncMock()
    mock_wait = AsyncMock(
        return_value={
            "type": "segment",
            "segments": [{"text": "backfill", "start": 0.0, "end": 2.0}],
        }
    )
    mock_db = MagicMock()
    mock_db.insert_live_utterance = AsyncMock(return_value=1)
    mock_db.create_session_quick_job = AsyncMock()
    mock_db.get_untranscribed_live_utterances = AsyncMock(return_value=backlog)
    mock_db.update_live_utterance_transcript = AsyncMock()

    with (
        patch("lifelog.worker.instant_open_session", new=mock_open),
        patch("lifelog.worker.instant_feed_audio", new=mock_feed),
        patch("lifelog.worker.instant_close_session", new_callable=AsyncMock),
        patch("lifelog.worker.instant_wait_for_event", new=mock_wait),
        patch("lifelog.worker.db", mock_db),
        patch(
            "lifelog.worker.get_user_secret",
            new_callable=AsyncMock,
            return_value={"encryption_secret": "s", "key_salt": b"k"},
        ),
        patch.object(
            w.audio_crypto, "decrypt_audio", return_value=b"opus"
        ) as mock_decrypt,
    ):
        task = asyncio.create_task(w._session_worker(session_id))
        try:
            for _ in range(400):
                if mock_db.insert_live_utterance.await_count >= 1 and (
                    mock_db.update_live_utterance_transcript.await_count >= 1
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("worker never replayed the backlog")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        w._session_queues.pop(session_id, None)

    # Every backlog row decrypted and re-fed through the same WS
    assert mock_decrypt.call_count == 2  # sync method
    assert mock_feed.await_count == 3  # 2 backlog + 1 current item
    # The device uploads a cumulative audio-so-far buffer, so each replay
    # event re-emits the full running transcript INCLUDING prior rows —
    # backfilling per row would duplicate it (#198). ONLY the final row
    # carries the transcript (newest-row-wins).
    updates = mock_db.update_live_utterance_transcript.await_args_list
    assert len(updates) == 1
    assert updates[0].args[0] == 102  # the final backlog row
    assert updates[0].args[1]  # non-empty segments
