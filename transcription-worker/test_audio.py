import subprocess
from unittest.mock import patch

import numpy as np
import pytest

from audio import concatenate_segments, decode_audio, waveform_to_numpy

# The real subprocess.run, captured at import time — the autouse conftest
# fixture monkeypatches subprocess.run with a fake ffmpeg for most tests;
# the M4A integration test below needs the genuine one.
_REAL_SUBPROCESS_RUN = subprocess.run


def test_decode_rejects_empty_audio():
    with pytest.raises(ValueError, match="empty"):
        decode_audio(b"")


def test_decode_m4a_with_trailing_moov():
    """Regression (2026-12-08): MP4/M4A demuxing must not go through the
    stdin pipe — the moov index sits at the end and the demuxer needs to
    seek, which a pipe can't do ("partial file" on complete bytes). Builds
    a real M4A (moov at end, no faststart) and decodes with real ffmpeg,
    overriding the autouse fake-ffmpeg fixture."""
    import shutil
    import tempfile

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not available")
    import audio as audio_mod

    with tempfile.TemporaryDirectory(prefix="m4a-") as tmp:
        wav_in = f"{tmp}/in.wav"
        m4a = f"{tmp}/out.m4a"
        _REAL_SUBPROCESS_RUN(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-ar",
                "16000",
                "-ac",
                "1",
                wav_in,
            ],
            check=True,
            capture_output=True,
        )
        # no +faststart → moov stays at the END (the failure mode)
        _REAL_SUBPROCESS_RUN(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                wav_in,
                "-c:a",
                "aac",
                "-b:a",
                "24k",
                m4a,
            ],
            check=True,
            capture_output=True,
        )
        with open(m4a, "rb") as f:
            payload = f.read()
        # confirm the moov is NOT at the front (moov-at-end layout)
        assert b"moov" not in payload[:64]

        # bypass the conftest fake-ffmpeg for this integration test
        with patch.object(audio_mod.subprocess, "run", _REAL_SUBPROCESS_RUN):
            samples, rate = decode_audio(payload)

    assert rate == 16000
    assert samples.dtype == np.float32
    assert len(samples) >= 16000  # at least 1 s of 16 kHz audio
    assert np.abs(samples).max() > 0


def test_concatenate_rejects_mismatched_lists():
    with pytest.raises(ValueError, match="equal lengths"):
        concatenate_segments([b"a"], ["2025-01-01T00:00:00", "2025-01-01T00:00:01"])


def test_concatenate_rejects_empty_input():
    with pytest.raises(ValueError, match="required"):
        concatenate_segments([], [])


def test_concatenate_end_anchors_fallback():
    """Without voice_starts, segments are END-anchored: each occupies
    [ts - dur, ts), so back-to-back chunks stay seamless (#221)."""
    samples = np.ones(4, dtype=np.float32)
    with patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]):
        result, rate = concatenate_segments(
            [b"a", "b" * 1],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:02"],
        )
    assert rate == 4
    # 1 s chunks END-anchored at t=0 and t=+2 s → [0, 1) and [1, 2)
    assert result.tolist() == [1, 1, 1, 1, 1, 1, 1, 1]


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
    # 1 s chunks END-anchored at +0 s and +3 s → [0, 1) and [2, 3)
    assert waveform[:2].tolist() == [3, 3]
    assert waveform[4:6].tolist() == [3, 3]
    assert waveform[2:4].tolist() == [0, 0]


def test_concatenate_end_anchors_long_chunk_no_hole():
    """Regression (#221): chunks whose duration matches the timestamp
    spacing must butt seamlessly when END-anchored. Start-anchoring the
    same chunks would leave a hole between them."""
    samples = np.ones(12, dtype=np.float32)  # 3 s at 4 Hz
    with patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]):
        waveform, rate = concatenate_segments(
            [b"a", b"b"],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:05"],
        )
    assert rate == 4
    # END-anchored at +0 s and +5 s → [0, 3) and [2, 5): no hole
    assert waveform.tolist() == [1.0] * 20


def test_concatenate_places_by_voice_start():
    """(#223) A known voice_start wins: the segment occupies
    [voice_start, voice_start + dur) — neither start-anchored at its
    timestamp nor END-anchored, which would both place it differently."""
    samples = np.ones(24, dtype=np.float32)  # 6 s at 4 Hz
    with patch("audio.decode_audio", side_effect=[(samples, 4)]):
        result, rate = concatenate_segments(
            [b"a"],
            ["2025-01-01T00:00:00"],
            ["2025-01-01T00:00:19"],
        )
    assert rate == 4
    # content start +19 s → samples 76..100; start-anchoring the +26 s
    # timestamp would be 104, END-anchoring it would be 80
    assert result[76:100].tolist() == [1.0] * 24
    assert result[:76].tolist() == [0.0] * 76
    assert len(result) == 100


def test_concatenate_voice_start_before_window_clamps():
    """A voice_start earlier than the job's first timestamp is clamped to
    the window start instead of producing a negative sample offset."""
    samples = np.ones(4, dtype=np.float32)
    with patch("audio.decode_audio", side_effect=[(samples, 4)]):
        result, rate = concatenate_segments(
            [b"a"],
            ["2025-01-01T00:00:10"],
            ["2025-01-01T00:00:02"],
        )
    assert rate == 4
    assert result.tolist() == [1, 1, 1, 1]


def test_concatenate_mixed_voice_start_and_fallback():
    """(#223) Per-segment placement: a present voice_start places that
    segment by content start, a null entry falls back to END-anchor."""
    samples = np.ones(4, dtype=np.float32)  # 1 s at 4 Hz
    with patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]):
        result, rate = concatenate_segments(
            [b"a", b"b"],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:20"],
            ["2025-01-01T00:00:12", None],
        )
    assert rate == 4
    # first: voice_start +12 s → [48, 52)
    assert result[48:52].tolist() == [1, 1, 1, 1]
    # second: no voice_start → END-anchor (20 − 1) s → [76, 80)
    assert result[76:80].tolist() == [1, 1, 1, 1]
    assert result[52:76].tolist() == [0] * 24


def test_concatenate_rejects_mismatched_voice_starts():
    samples = np.ones(4, dtype=np.float32)
    with (
        patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]),
        pytest.raises(ValueError, match="equal lengths"),
    ):
        concatenate_segments(
            [b"a", b"b"],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:01"],
            ["2025-01-01T00:00:00"],
        )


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
