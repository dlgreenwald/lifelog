"""Tests for the worker's centroid-based speaker resolution."""

from unittest.mock import AsyncMock, patch

import pytest

USER = {"id": 1, "encryption_secret": "sec", "key_salt": b"salt"}


@pytest.mark.asyncio
async def test_reidentify_matched_label_appends_voiceprint():
    """A matched centroid appends to the existing speaker and rewrites segments."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            {
                "speaker": "SPEAKER_00",
                "start": 0,
                "end": 45.0,
                "text": "hello this is a longer segment",
                "audio_filename": "seg.enc",
            }
        ],
    }
    result = {
        "matched": True,
        "created": False,
        "speaker_id": 7,
        "name": "Alice Ashford",
        "similarity": 0.9,
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        created_ids = await _reidentify_recording(USER, recording)

    mock_resolve.assert_awaited_once()
    request = mock_resolve.await_args.kwargs
    assert request["user_id"] == 1
    assert request["weight"] == 30.0  # 45s non-overlap, capped at the enrollment bar
    assert (
        request["enroll_eligible"] is True
    )  # eligible group: match + absorb + enroll-capable
    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert updated[0]["speaker"] == "Alice Ashford"
    assert updated[0]["speaker_id"] == 7
    assert updated[0]["raw_speaker"] == "SPEAKER_00"
    assert created_ids == set()  # matched an existing voiceprint, not enrolled


@pytest.mark.asyncio
async def test_reidentify_unmatched_label_creates_speaker():
    """An unmatched eligible group enrolls: the service creates the speaker (#162)."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            {
                "speaker": "SPEAKER_01",
                "start": 0,
                "end": 45.0,
                "text": "hello this is a longer segment",
                "audio_filename": "seg.enc",
            }
        ],
    }
    result = {
        "matched": False,
        "created": True,
        "speaker_id": 42,
        "name": "Sam Stone",
        "similarity": None,
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        created_ids = await _reidentify_recording(USER, recording)

    mock_resolve.assert_awaited_once()
    request = mock_resolve.await_args.kwargs
    # Eligible group: single call with eligible-only audio → enrollment
    assert request["enroll_eligible"] is True
    assert request["weight"] == 30.0
    assert len(request["audio_b64"]) == 1
    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert updated[0]["speaker"] == "Sam Stone"
    assert updated[0]["speaker_id"] == 42
    assert updated[0]["raw_speaker"] == "SPEAKER_01"
    assert created_ids == {42}  # NEW voiceprint enrolled → sweep trigger


@pytest.mark.asyncio
async def test_reidentify_label_without_audio_left_raw():
    """A raw label with no segment audio stays unresolved."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            {
                "speaker": "SPEAKER_00",
                "start": 0,
                "end": 45.0,
                "text": "hello this is a longer segment",
            }
        ],
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        await _reidentify_recording(USER, recording)

    mock_resolve.assert_not_awaited()
    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert updated[0]["speaker"] == "SPEAKER_00"
    assert updated[0]["raw_speaker"] == "SPEAKER_00"


@pytest.mark.asyncio
async def test_reidentify_overlap_segment_skipped_for_enrollment():
    """Overlap audio is excluded from enrollment weights/eligibility, but still resolved."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            {
                "speaker": "SPEAKER_00",
                "start": 0,
                "end": 45.0,
                "text": "this is a long segment",
                "audio_filename": "seg.enc",
                "overlap_with": ["SPEAKER_01"],
            }
        ],
    }
    result = {
        "matched": True,
        "created": False,
        "speaker_id": 7,
        "name": "Alice Ashford",
        "similarity": 0.9,
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        await _reidentify_recording(USER, recording)

    mock_resolve.assert_called_once()
    # Matched → label applied; no server-side print insert (service owns absorbs)
    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert updated[0]["raw_speaker"] == "SPEAKER_00"
    assert updated[0]["speaker"] == "Alice Ashford"
    assert updated[0]["speaker_id"] == 7


def test_shifted_segments_shifts_word_timestamps():
    """Word-level timestamps must be shifted to absolute timebase, not left chunk-relative."""
    from lifelog.worker import _shifted_segments

    segments = [
        {
            "start": 0.0,
            "end": 3.5,
            "speaker": "SPEAKER_00",
            "words": [
                {"word": "hello", "start": 0.0, "end": 0.8},
                {"word": "world", "start": 0.9, "end": 1.5},
            ],
        },
        {
            "start": 10.0,
            "end": 13.0,
            "speaker": "SPEAKER_01",
            "words": [
                {"word": "goodbye", "start": 10.0, "end": 11.0},
            ],
        },
    ]

    # offset = 4351.5  (second chunk starts at 4351.5s into the recording)
    result = _shifted_segments(segments, 4351.5)

    # Segment-level timestamps
    assert result[0]["start"] == pytest.approx(4351.5)
    assert result[0]["end"] == pytest.approx(4355.0)
    assert result[1]["start"] == pytest.approx(4361.5)

    # Word-level timestamps must ALSO be shifted
    assert result[0]["words"][0]["start"] == pytest.approx(4351.5)
    assert result[0]["words"][0]["end"] == pytest.approx(4352.3)
    assert result[0]["words"][1]["start"] == pytest.approx(4352.4)
    assert result[0]["words"][1]["end"] == pytest.approx(4353.0)
    assert result[1]["words"][0]["start"] == pytest.approx(4361.5)
    assert result[1]["words"][0]["end"] == pytest.approx(4362.5)

    # Original segments must NOT be mutated
    assert segments[0]["words"][0]["start"] == 0.0
    assert segments[0]["start"] == 0.0


@pytest.mark.asyncio
async def test_reidentify_drops_sub_half_second_segments():
    """Sub-0.5 s items are not re-persisted, so the strip cannot be undone (#161)."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            {
                "speaker": "SPEAKER_00",
                "start": 0,
                "end": 45.0,
                "text": "hello this is a longer segment",
                "audio_filename": "seg.enc",
            },
            {
                "speaker": "SPEAKER_00",
                "start": 46,
                "end": 46.2,
                "text": "blip",
                "audio_filename": "blip.enc",
            },
        ],
    }
    result = {
        "centroid": [0.3, 0.4],
        "match": {"speaker_id": 7, "name": "Alice Ashford"},
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker",
            new_callable=AsyncMock,
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        await _reidentify_recording(USER, recording)

    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert len(updated) == 1
    assert updated[0]["end"] == 45.0


def test_persist_partition_segments_drops_short_segments():
    """Sub-0.5 s segments never reach the DB (#161 source-side filter)."""
    from lifelog.worker import _persist_partition_segments

    user = {"encryption_secret": "s", "key_salt": b"k"}
    partition = [
        {"speaker": "SPEAKER_00", "start": 0, "end": 0.3, "text": "um", "audio": None},
        {
            "speaker": "SPEAKER_01",
            "start": 2,
            "end": 8.5,
            "text": "real speech",
            "audio": None,
        },
        {"speaker": "SPEAKER_00", "start": 9, "end": 9.1, "text": "k", "audio": None},
    ]
    persisted = _persist_partition_segments(partition, user)
    assert len(persisted) == 1
    assert persisted[0]["end"] == 8.5
    assert persisted[0]["speaker"] == "SPEAKER_01"


def _seg(spk, start, end, overlap=False, fname="seg.enc"):
    item = {
        "speaker": spk,
        "start": start,
        "end": end,
        "text": "speech",
        "audio_filename": fname,
    }
    if overlap:
        item["overlap_with"] = ["SPEAKER_01"]
    return item


@pytest.mark.asyncio
async def test_enrollment_pools_short_vad_segments():
    """VAD-fragmented speech pools per channel: 15x2s non-overlap segments on one
    diarization channel are enrollment-eligible (#166 pooled-bar decision)."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            _seg("SPEAKER_00", start=i * 4, end=i * 4 + 2.0) for i in range(15)
        ],
    }
    result = {
        "matched": False,
        "created": True,
        "speaker_id": 42,
        "name": "Sam Stone",
        "similarity": None,
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        await _reidentify_recording(USER, recording)

    mock_resolve.assert_awaited_once()
    request = mock_resolve.await_args.kwargs
    assert request["enroll_eligible"] is True
    assert request["weight"] == 30.0  # pooled 30s, capped
    assert len(request["audio_b64"]) == 15  # ALL non-overlap segments sent
    (updated,) = mock_db.update_recording_speaker_data.call_args.args[1:2]
    assert updated[0]["speaker_id"] == 42


@pytest.mark.asyncio
async def test_enrollment_bar_stays_at_30s_pooled():
    """Short segments pooling below 30s stay non-eligible: full group, match-only."""
    from lifelog.worker import _reidentify_recording

    recording = {
        "id": 10,
        "speaker_segments": [
            _seg("SPEAKER_00", start=i * 4, end=i * 4 + 2.0) for i in range(10)
        ],  # pooled 20s < 30s
    }
    result = {
        "matched": True,
        "created": False,
        "speaker_id": 7,
        "name": "Alice Ashford",
        "similarity": 0.9,
    }

    with (
        patch("lifelog.worker.db") as mock_db,
        patch("lifelog.worker.audio_crypto.decrypt_audio", return_value=b"audio"),
        patch(
            "lifelog.pipeline.speaker_client.resolve_speaker", new_callable=AsyncMock
        ) as mock_resolve,
    ):
        mock_db.update_recording_speaker_data = AsyncMock()
        mock_resolve.return_value = result
        await _reidentify_recording(USER, recording)

    mock_resolve.assert_awaited_once()
    request = mock_resolve.await_args.kwargs
    assert request["enroll_eligible"] is False
    assert request["weight"] == 20.0  # pooled weight, uncapped (below the bar)
    assert len(request["audio_b64"]) == 10
