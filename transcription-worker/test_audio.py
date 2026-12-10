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


def test_concatenate_places_timestamp_gap():
    """END-anchored placement (#185): each chunk ends at its timestamp.
    seg1 (ts +0s) occupies [0, 1s]; seg2 (ts +2s, 1s of audio) occupies
    [1s, 2s] — contiguous, no gap."""
    samples = np.ones(4, dtype=np.float32)
    with patch("audio.decode_audio", side_effect=[(samples, 4), (samples, 4)]):
        result, rate = concatenate_segments(
            [b"a", "b" * 1],
            ["2025-01-01T00:00:00", "2025-01-01T00:00:02"],
        )
    assert rate == 4
    assert result.tolist() == [1, 1, 1, 1, 1, 1, 1, 1]


def test_concatenate_end_anchors_long_chunk_no_hole():
    """#185 regression: a LONG chunk whose timestamp is its voice END must
    occupy [ts − dur, ts], not [ts, ts + dur]. Start-anchoring left a
    silent hole exactly as wide as the chunk (observed: 24.2 s chunk →
    23.9 s transcript gap) and later chunks overwrote the displaced audio."""
    # seg1: 1s of audio (4 samples @ 4Hz) at ts +0s
    # seg2: 6s of audio (24 samples) at ts +26s  (voice spans [+20, +26])
    # seg3: 1s of audio at ts +27s
    with patch(
        "audio.decode_audio",
        side_effect=[
            (np.full(4, 1.0, dtype=np.float32), 4),
            (np.full(24, 2.0, dtype=np.float32), 4),
            (np.full(4, 3.0, dtype=np.float32), 4),
        ],
    ):
        result, rate = concatenate_segments(
            [b"a", b"b", b"c"],
            [
                "2025-01-01T00:00:00",
                "2025-01-01T00:00:26",
                "2025-01-01T00:00:27",
            ],
        )
    assert rate == 4
    # 108 samples total: [0-1]=seg1, [20-26]=seg2, [26-27]=seg3, no holes
    assert len(result) == 108
    assert result[0:4].tolist() == [1.0] * 4
    assert result[4:80].tolist() == [0.0] * 76  # silence before seg2's voice
    assert result[80:104].tolist() == [2.0] * 24  # seg2 content in place
    assert result[104:108].tolist() == [3.0] * 4  # seg3 after seg2
    # the old start-anchor would have put seg2 at [104, 128] (overwritten by
    # seg3) leaving [16, 80] silent — assert seg2 is NOT there
    assert (result[16:80] == 2.0).sum() == 0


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
    # END-anchored: seg2 (1s of audio, ts +3s) occupies [2s, 3s] = samples [4, 6]
    assert waveform[2:4].tolist() == [0, 0]
    assert waveform[4:6].tolist() == [3, 3]
    # END-anchored full waveform: seg1 [0, 2], silence [2, 4], seg2 [4, 6]
    assert waveform.tolist() == [3, 3, 0, 0, 3, 3]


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
