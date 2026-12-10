"""Audio decoding and timestamp-aware waveform assembly for transcription."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import wave
from datetime import datetime

import numpy as np


def decode_audio(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode an audio payload (Opus/Ogg, MP4/M4A, WAV) to mono float32.

    The payload is written to a temp file first: the MP4/M4A demuxer must
    seek (its moov index sits at the end), which is impossible on the stdin
    pipe — pipe-decoding container files fails with "partial file" even
    though the bytes are complete (dashboard-uploaded m4a, 2026-12-08).
    Streamed formats (device Opus/OGG) are unaffected either way.
    """
    if not audio_bytes:
        raise ValueError("audio input is empty")
    fd, src_path = tempfile.mkstemp(suffix=".audio")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(audio_bytes)
        process = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                src_path,
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
    finally:
        os.unlink(src_path)
    if process.returncode != 0 or not process.stdout:
        detail = process.stderr.decode(errors="replace").strip()[:300]
        raise ValueError(
            f"unable to decode audio: {detail or 'ffmpeg returned no output'}"
        )
    try:
        with wave.open(io.BytesIO(process.stdout), "rb") as wav:
            sample_rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
    except (EOFError, wave.Error) as exc:
        raise ValueError("ffmpeg produced an invalid WAV payload") from exc
    if sample_rate <= 0 or not frames or sample_width != 2:
        raise ValueError("decoded audio has no usable 16-bit samples")
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1, dtype=np.float32)
    return samples, sample_rate


def _timestamp(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def concatenate_segments(
    audio_segments: list[bytes],
    timestamps: list[str],
    voice_starts: list[str | None] | None = None,
) -> tuple[np.ndarray, int]:
    """Decode segments and place them at their relative timestamps.

    Each segment is placed by its content start when its voice window is
    known: with ``voice_starts`` supplied and a non-null entry, the segment
    occupies ``[voice_start - start_time, ... + dur)`` in the returned
    waveform's timebase (#223 — the device reports the exact voice start,
    so the leading non-speech ramp no longer shifts the audio later).
    Otherwise the segment is END-anchored to its timestamp, occupying
    ``[ts - start_time - dur, ts - start_time)``: the timestamps are the
    moments the chunks finished, so back-to-back chunks stay seamless
    instead of leaving a ``dur``-sized hole. Overlaps write last-wins.

    Returns the assembled waveform and the detected sample rate. Segments
    start at 0.0 in the returned waveform's timebase; the server maps the
    result back onto the session by adding the job's window offset
    (see ``asr`` module docstring for the timestamp convention).
    """
    if not audio_segments or not timestamps:
        raise ValueError("audio segments and timestamps are required")
    if len(audio_segments) != len(timestamps):
        raise ValueError("audio segments and timestamps must have equal lengths")
    if voice_starts is not None and len(voice_starts) != len(timestamps):
        raise ValueError("voice starts and timestamps must have equal lengths")
    decoded = [decode_audio(segment) for segment in audio_segments]
    sample_rate = decoded[0][1]
    if any(rate != sample_rate for _, rate in decoded):
        raise ValueError("audio segments have different sample rates")
    start_time = _timestamp(timestamps[0])
    placements = []
    total_samples = 0
    for index, (samples, _) in enumerate(decoded):
        if voice_starts is not None and voice_starts[index] is not None:
            content_start = (
                _timestamp(voice_starts[index]) - start_time
            ).total_seconds()
            offset = max(0.0, content_start)
        else:
            end_offset = (_timestamp(timestamps[index]) - start_time).total_seconds()
            offset = max(0.0, end_offset - len(samples) / sample_rate)
        begin = round(offset * sample_rate)
        placements.append((begin, samples))
        total_samples = max(total_samples, begin + len(samples))
    if total_samples <= 0:
        raise ValueError("decoded audio contains no samples")
    output = np.zeros(total_samples, dtype=np.float32)
    for begin, samples in placements:
        output[begin : begin + len(samples)] = samples
    return output, sample_rate


def waveform_to_numpy(waveform: np.ndarray) -> np.ndarray:
    """Normalize a waveform to a one-dimensional float32 array."""
    array = np.asarray(waveform)
    if array.ndim == 0:
        array = array.reshape(1)
    elif array.ndim > 1:
        array = array.reshape(-1)
    if array.dtype != np.float32:
        array = array.astype(np.float32)
    return array
