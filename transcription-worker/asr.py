"""Parakeet ASR invocation shared by the live and full services.

TIMESTAMP CONVENTION (verified against the pinned NeMo sources, Speech git
@ 7cf9190a1a6471c4dd1696e80b9755eb2c17a303):
``ASRModel.transcribe(..., timestamps=True, chunking=ChunkingConfig(...))``
returns word and segment timestamps in **seconds from the start of the
audio array passed in** — not per-chunk times. With planned chunking,
NeMo's ``longform_inference.select_chunk_words`` adds
``chunk.read_start / sample_rate`` to every word it keeps, so the assembled
hypothesis is absolute within the source utterance; without chunking the
TDT frame times are already 0-based at the array start. NeMo's segment
timestamps are derived from the word times, so they share the convention.

The full service therefore emits JobResult segments AND words 0-based at
the start of the job's concatenated audio — exactly what the server's
``worker._shifted_segments`` expects: it adds the job's window offset
(``window_start - first``) to both segment and word times so the dashboard
can match word stamps against absolute-timebase diarization data.
"""

from __future__ import annotations

import numpy as np

from audio import waveform_to_numpy


def _get(obj, key, default=None):
    """Read ``key`` from a dict- or attribute-style hypothesis object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


# Parakeet planned-chunking parameters: 30 s owned chunks with 2 s read
# context on each side (plan step 2). Indirected into a function so tests
# can inject a stand-in without importing NeMo.
CHUNK_SIZE_S = 30.0
CONTEXT_SIZE_S = 2.0


def _chunking_config():
    from nemo.collections.asr.parts.mixins.transcription import ChunkingConfig

    return ChunkingConfig(chunk_size=CHUNK_SIZE_S, context_size=CONTEXT_SIZE_S)


def _normalize_words(raw_words: list) -> list[dict]:
    words = []
    for entry in raw_words or []:
        word = (
            str(entry.get("word", "")).strip()
            if isinstance(entry, dict)
            else str(entry)
        )
        if not word:
            continue
        start = (
            float(entry.get("start", 0.0) or 0.0) if isinstance(entry, dict) else 0.0
        )
        end = (
            float(entry.get("end", start) or start) if isinstance(entry, dict) else 0.0
        )
        words.append({"word": word, "start": start, "end": end})
    return words


def _is_triton_smem_error(exc: BaseException) -> bool:
    """Triton shared-memory autotune failure (RTX 5060 Ti / Blackwell).

    Inductor's fused-matmul template autotuner can find NO valid config for
    a given input shape ("No valid triton configs ... out of resource:
    triton_tem_fused_0 Required: 131072 Hardware limit: 101376"). The
    failure is deterministic per shape but the shape boundary is fine —
    padding the input by a fraction of a second re-derives the kernel and
    usually compiles.
    """
    text = str(exc)
    return "No valid triton configs" in text and "out of resource" in text


def transcribe_words(asr_model, audio_np, language: str | None = None) -> dict:
    """Run one Parakeet pass over a mono float32 waveform.

    Returns ``{"words": [{word, start, end}...], "segments":
    [{start, end, text}...], "language": language}``.

    ``language`` is accepted for parity with the job payload and recorded in
    the result, but deliberately NOT passed to the model: Parakeet TDT 0.6B
    v3 auto-detects language and exposes no forcing mechanism in
    nemo-toolkit 3.0.0 (NVIDIA-NeMo/Speech #15097, discussion #14620), so
    ``None``/"auto" and any explicit code both mean auto-detect.

    Triton SMEM autotune failures (``_is_triton_smem_error``) are retried
    once with +0.5 s of silence appended: the appended samples shift the
    fused-kernel shape, and the words come back 0-based from the audio
    start either way, so the transcript is unaffected.
    """
    audio_np = waveform_to_numpy(audio_np)
    try:
        results = _transcribe_call(asr_model, audio_np)
    except Exception as exc:
        if not _is_triton_smem_error(exc):
            raise
        # Pad to at least 2 s (32000 samples): the live surface transcribes
        # chunks of this size successfully in the same process, so the
        # inductor FX cache already holds a known-good compiled shape this
        # length lands on. A bare +0.5 s pad was not enough of a shape
        # change (job 11985 failed again on the padded call).
        _pad = max(8000, 32000 - len(audio_np))
        padded = np.pad(audio_np, (0, _pad))
        results = _transcribe_call(asr_model, padded)
    hypothesis = results[0]
    words = _normalize_words(_get(hypothesis, "timestamp", {}).get("word") or [])
    segments = _segments_from_hypothesis(hypothesis, words)
    return {
        "words": words,
        "segments": segments,
        "language": language or "auto",
    }


def _transcribe_call(asr_model, audio_np) -> list:
    return asr_model.transcribe(
        [audio_np],
        batch_size=1,
        timestamps=True,
        chunking=_chunking_config(),
    )


def _segments_from_hypothesis(hypothesis, words: list[dict]) -> list[dict]:
    """Extract segment dicts from the hypothesis, falling back to one
    segment spanning all words when the model provided none."""
    timestamp = _get(hypothesis, "timestamp", {}) or {}
    raw_segments = timestamp.get("segment") or []
    segments = []
    for entry in raw_segments:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("segment", "")).strip()
        if not text:
            continue
        segments.append(
            {
                "start": float(entry.get("start", 0.0) or 0.0),
                "end": float(entry.get("end", 0.0) or 0.0),
                "text": text,
            }
        )
    if segments:
        return segments
    if words:
        return [
            {
                "start": words[0]["start"],
                "end": words[-1]["end"],
                "text": " ".join(w["word"] for w in words),
            }
        ]
    return []
