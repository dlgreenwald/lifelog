"""Tests for the durable work-queue consumer + relabel-regen hooks (#210)."""

import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from lifelog.worker import (
    _apply_stored_labels,
    _process_work_item,
    mark_daily_date_dirty,
    schedule_relabel_regen,
)

USER = {"id": 1, "encryption_secret": "sec", "key_salt": b"salt"}

SEGMENTS = [
    {
        "speaker": "Alice",
        "start": 0.0,
        "end": 45.0,
        "text": "hello this is a longer segment",
        "audio_filename": "seg.enc",
    },
    {
        "speaker": "Bob",
        "start": 50.0,
        "end": 95.0,
        "text": "and my reply segment",
        "audio_filename": "seg2.enc",
    },
]


def _rec(**overrides):
    rec = {
        "id": 10,
        "category": "work",
        "summary_edited": False,
        "speaker_segments": SEGMENTS,
    }
    rec.update(overrides)
    return rec


def _mock_db(**async_fns):
    patcher = patch("lifelog.worker.db")
    mock_db = patcher.start()
    for name, value in async_fns.items():
        setattr(mock_db, name, value)
    return patcher, mock_db


async def test_mark_daily_date_dirty_enqueues_daily_regen():
    patcher, mock_db = _mock_db(enqueue_work=AsyncMock())
    try:
        await mark_daily_date_dirty(1, datetime(2026, 12, 9, 14, 30))
        await mark_daily_date_dirty(1, date(2026, 12, 10))
        await mark_daily_date_dirty(1, "2026-12-11")
    finally:
        patcher.stop()
    assert mock_db.enqueue_work.await_count == 3
    calls = [c.args for c in mock_db.enqueue_work.await_args_list]
    assert calls == [
        (1, "daily_regen", {"date": "2026-12-09"}),
        (1, "daily_regen", {"date": "2026-12-10"}),
        (1, "daily_regen", {"date": "2026-12-11"}),
    ]


async def test_schedule_relabel_regen_enqueues_per_recording_and_distinct_date():
    patcher, mock_db = _mock_db(
        enqueue_work=AsyncMock(),
        get_recording_dates=AsyncMock(
            return_value={
                10: date(2026, 12, 9),
                11: date(2026, 12, 9),
                12: date(2026, 12, 8),
            }
        ),
    )
    try:
        await schedule_relabel_regen(USER, [10, 11, 12])
    finally:
        patcher.stop()
    mock_db.get_recording_dates.assert_awaited_once_with(1, [10, 11, 12])
    calls = [c.args for c in mock_db.enqueue_work.await_args_list]
    assert calls == [
        (1, "summary_regen", {"recording_id": 10}),
        (1, "summary_regen", {"recording_id": 11}),
        (1, "summary_regen", {"recording_id": 12}),
        (1, "daily_regen", {"date": "2026-12-08"}),
        (1, "daily_regen", {"date": "2026-12-09"}),
    ]


async def test_schedule_relabel_regen_guards_empty_list():
    patcher, mock_db = _mock_db(
        enqueue_work=AsyncMock(), get_recording_dates=AsyncMock()
    )
    try:
        await schedule_relabel_regen(USER, [])
        await schedule_relabel_regen(USER, [0, None])
    finally:
        patcher.stop()
    mock_db.enqueue_work.assert_not_awaited()
    mock_db.get_recording_dates.assert_not_awaited()


async def test_work_queue_summary_regen_persists_only_summary_fields():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(return_value=_rec()),
        get_user_settings=AsyncMock(return_value={"llm_context": "ctx"}),
        update_recording_summary_text=AsyncMock(),
        complete_work=AsyncMock(),
    )
    result = {
        "summary": "new summary",
        "long_summary": "new long summary",
        "title": "New Title",
        "todos": [{"text": "should not persist"}],
        "decisions": [{"text": "should not persist"}],
        "category": "personal",
    }
    try:
        with patch("lifelog.worker.summarize_partition", return_value=result):
            await _process_work_item(
                {
                    "id": 5,
                    "user_id": 1,
                    "kind": "summary_regen",
                    "payload": {"recording_id": 10},
                    "attempts": 0,
                }
            )
    finally:
        patcher.stop()
    mock_db.update_recording_summary_text.assert_awaited_once_with(
        10, "new summary", "new long summary", "New Title"
    )
    # Todos/decisions/category are NOT persisted by the relabel regen.
    persisted = mock_db.update_recording_summary_text.await_args.args
    assert len(persisted) == 4
    assert all(v not in persisted for v in (result["todos"], result["decisions"]))
    assert "personal" not in persisted
    mock_db.complete_work.assert_awaited_once_with(5)


async def test_work_queue_summary_regen_skips_not_meaningful():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(return_value=_rec(category="not_meaningful")),
        update_recording_summary_text=AsyncMock(),
        complete_work=AsyncMock(),
    )
    try:
        await _process_work_item(
            {
                "id": 5,
                "user_id": 1,
                "kind": "summary_regen",
                "payload": {"recording_id": 10},
                "attempts": 0,
            }
        )
    finally:
        patcher.stop()
    mock_db.update_recording_summary_text.assert_not_awaited()
    mock_db.complete_work.assert_awaited_once_with(5)


async def test_work_queue_summary_regen_skips_summary_edited():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(return_value=_rec(summary_edited=True)),
        update_recording_summary_text=AsyncMock(),
        complete_work=AsyncMock(),
    )
    try:
        await _process_work_item(
            {
                "id": 5,
                "user_id": 1,
                "kind": "summary_regen",
                "payload": {"recording_id": 10},
                "attempts": 0,
            }
        )
    finally:
        patcher.stop()
    mock_db.update_recording_summary_text.assert_not_awaited()
    mock_db.complete_work.assert_awaited_once_with(5)


async def test_work_queue_summary_regen_skips_missing_recording():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(return_value=None),
        update_recording_summary_text=AsyncMock(),
        complete_work=AsyncMock(),
    )
    try:
        await _process_work_item(
            {
                "id": 5,
                "user_id": 1,
                "kind": "summary_regen",
                "payload": {"recording_id": 10},
                "attempts": 0,
            }
        )
    finally:
        patcher.stop()
    mock_db.update_recording_summary_text.assert_not_awaited()
    mock_db.complete_work.assert_awaited_once_with(5)


async def test_work_queue_failure_under_cap_reschedules():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(side_effect=RuntimeError("db down")),
        reschedule_work=AsyncMock(),
        drop_work=AsyncMock(),
    )
    try:
        await _process_work_item(
            {
                "id": 5,
                "user_id": 1,
                "kind": "summary_regen",
                "payload": {"recording_id": 10},
                "attempts": 0,
            }
        )
    finally:
        patcher.stop()
    mock_db.reschedule_work.assert_awaited_once_with(5)
    mock_db.drop_work.assert_not_awaited()


async def test_work_queue_failure_at_cap_drops():
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(side_effect=RuntimeError("db down")),
        reschedule_work=AsyncMock(),
        drop_work=AsyncMock(),
    )
    try:
        await _process_work_item(
            {
                "id": 5,
                "user_id": 1,
                "kind": "summary_regen",
                "payload": {"recording_id": 10},
                "attempts": 3,
            }
        )
    finally:
        patcher.stop()
    mock_db.drop_work.assert_awaited_once_with(5)
    mock_db.reschedule_work.assert_not_awaited()


async def test_work_queue_daily_regen_runs_daily_reprocess():
    patcher, mock_db = _mock_db(
        get_user_settings=AsyncMock(return_value={"llm_context": "ctx"}),
        complete_work=AsyncMock(),
    )
    try:
        with patch(
            "lifelog.worker._daily_reprocess_user", new_callable=AsyncMock
        ) as mock_reprocess:
            await _process_work_item(
                {
                    "id": 5,
                    "user_id": 1,
                    "kind": "daily_regen",
                    "payload": {"date": "2026-12-09"},
                    "attempts": 0,
                }
            )
    finally:
        patcher.stop()
    mock_reprocess.assert_awaited_once_with(1, date(2026, 12, 9), llm_context="ctx")
    mock_db.complete_work.assert_awaited_once_with(5)


async def test_apply_stored_labels_schedules_regen_for_relabelled_recordings():
    matches = [
        {"recording_id": 10, "label_key": "-1:SPEAKER_00", "name": "Alice"},
        {"recording_id": 11, "label_key": "-1:SPEAKER_00", "name": "Alice"},
    ]
    patcher, mock_db = _mock_db(
        get_recording=AsyncMock(
            side_effect=lambda _uid, rid: _rec(
                id=rid,
                speaker_segments=[
                    {
                        "speaker": "SPEAKER_00",
                        "raw_speaker": "SPEAKER_00",
                        "start": 0.0,
                        "end": 45.0,
                        "text": "hello this is a longer segment",
                    }
                ],
            )
        ),
        update_recording_speaker_data=AsyncMock(),
        enqueue_work=AsyncMock(),
        get_recording_dates=AsyncMock(
            return_value={10: date(2026, 12, 9), 11: date(2026, 12, 9)}
        ),
    )
    try:
        applied = await _apply_stored_labels(USER, 7, matches)
    finally:
        patcher.stop()
    assert applied == 2
    calls = [c.args for c in mock_db.enqueue_work.await_args_list]
    assert calls == [
        (1, "summary_regen", {"recording_id": 10}),
        (1, "summary_regen", {"recording_id": 11}),
        (1, "daily_regen", {"date": "2026-12-09"}),
    ]


@pytest.mark.asyncio
async def test_work_queue_loop_drains_without_sleeping_between_batches():
    """A non-empty claim re-loops immediately: the GPU should stay saturated
    while the queue drains instead of idling out the full poll interval
    between batches (#210 perf follow-up). Sleeps only happen on empty
    claims."""
    from lifelog import worker

    item = {
        "id": 1,
        "user_id": 1,
        "kind": "summary_regen",
        "payload": {"recording_id": 5},
        "attempts": 1,
    }
    claim_returns = [[item], [], []]
    sleep_calls: list[float] = []

    async def fake_claim(*args, **kwargs):
        if claim_returns:
            return claim_returns.pop(0)
        raise asyncio.CancelledError()

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    with (
        patch.object(worker.db, "claim_due_work", side_effect=fake_claim),
        patch.object(worker, "_process_work_item", new_callable=AsyncMock) as proc,
        patch.object(worker.asyncio, "sleep", side_effect=fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await worker._work_queue_loop()

    assert proc.await_count == 1  # the one claimed item was processed
    assert sleep_calls == [60.0, 60.0]  # sleeps only after EMPTY claims
