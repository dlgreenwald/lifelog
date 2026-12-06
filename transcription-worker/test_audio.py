from unittest.mock import patch

import numpy as np
import pytest

from audio import concatenate_segments, decode_audio, waveform_to_numpy


def test_decode_rejects_empty_audio():
    with pytest.raises(ValueError, match="empty"):
        decode_audio(b"")


def test_concatenate_rejects_mismatched_lists():
    with pytest.raises(ValueError, match="equal lengths"):
        concatenate_segments([b"a"], ["2025-01-01T00:00:00", "2025-01-01T00:00:01"])


def test_concatenate_rejects_empty_input():
    with pytest.raises(ValueError, match="required"):
        concatenate_segments([], [])


def test_concatenate_places_timestamp_gap():
    samples = np.ones(4, dtype=np.float32)
    with patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]):
        result, rate = concatenate_segments(
            [b"a", "b" * 1],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:02"],
        )
    assert rate == 4
    assert result.tolist() == [1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1]


def test_concatenate_offsets_are_chunk_relative():
    """The concatenated waveform's timebase starts at 0 — the server adds
    the job's window offset to segments AND words (see asr.py docstring)."""
    samples = np.full(2, 3.0, dtype=np.float32)
    with patch("audio.decode_audio", side_effect=[(samples, 2), (samples, 2)]):
        waveform, rate = concatenate_segments(
            [b"a", b"b"],
            ["2025-01-01T00:05:00", "2025-01-01T00:05:03"],
        )
    assert rate == 2
    assert waveform[:2].tolist() == [3, 3]
    assert waveform[6:8].tolist() == [3, 3]
    assert waveform[2:6].tolist() == [0, 0, 0, 0]


def test_concatenate_rejects_mixed_sample_rates():
    side_effect = [(np.ones(2, np.float32), 4), (np.ones(2, np.float32), 8)]
    with (
        patch("audio.decode_audio", side_effect=side_effect),
        pytest.raises(ValueError, match="sample rates"),
    ):
        concatenate_segments(
            [b"a", b"b"],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:01"],
        )


def test_waveform_to_numpy_preserves_suitable_array():
    waveform = np.zeros(4, dtype=np.float32)
    assert waveform_to_numpy(waveform) is waveform


def test_waveform_to_numpy_flattens_and_casts():
    two_d = np.zeros((2, 2), dtype=np.float64)
    out = waveform_to_numpy(two_d)
    assert out.shape == (4,)
    assert out.dtype == np.float32
