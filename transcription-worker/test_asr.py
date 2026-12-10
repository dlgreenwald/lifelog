"""Parakeet call shape, timestamp extraction, and the segment fallback."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

import asr as asr_mod
from asr import transcribe_words


@pytest.fixture(autouse=True)
def _fake_chunking(monkeypatch):
    """Stand in for NeMo's ChunkingConfig — NeMo itself is never imported."""
    monkeypatch.setattr(
        asr_mod,
        "_chunking_config",
        lambda: SimpleNamespace(
            chunk_size=asr_mod.CHUNK_SIZE_S, context_size=asr_mod.CONTEXT_SIZE_S
        ),
    )


class _FakeHypothesis(SimpleNamespace):
    pass


def _fake_asr(timestamp):
    model = MagicMock()
    model.transcribe.return_value = [
        _FakeHypothesis(timestamp=timestamp, text="hello world")
    ]
    return model


def test_transcribe_uses_planned_chunking_and_single_pass():
    model = _fake_asr({"word": [], "segment": []})
    transcribe_words(model, np.zeros(16, dtype=np.float32))
    kwargs = model.transcribe.call_args.kwargs
    audio_list = model.transcribe.call_args.args[0]
    assert isinstance(audio_list, list) and len(audio_list) == 1
    assert kwargs["batch_size"] == 1
    assert kwargs["timestamps"] is True
    chunking = kwargs["chunking"]
    assert chunking.chunk_size == 30.0
    assert chunking.context_size == 2.0


def test_word_and_segment_extraction_absolute_seconds():
    """Words/segments come back in seconds from the start of the audio array
    (NeMo applies chunk offsets itself — see asr.py docstring)."""
    model = _fake_asr(
        {
            "word": [
                {"word": "hello", "start": 0.02, "end": 0.4},
                {"word": "world", "start": 0.5, "end": 0.9},
            ],
            "segment": [
                {"segment": "hello world", "start": 0.02, "end": 0.9},
            ],
        }
    )
    result = transcribe_words(model, [0.0] * 16)
    assert result["words"] == [
        {"word": "hello", "start": 0.02, "end": 0.4},
        {"word": "world", "start": 0.5, "end": 0.9},
    ]
    assert result["segments"] == [
        {"start": 0.02, "end": 0.9, "text": "hello world"},
    ]
    assert result["language"] == "auto"


def test_language_recorded_not_forced():
    """``language`` is recorded for parity with the job payload but never
    passed to the model: Parakeet v3 auto-detects and cannot be forced."""
    model = _fake_asr({"word": [], "segment": []})
    result = transcribe_words(model, [0.0] * 16, language="en")
    assert result["language"] == "en"
    assert "language" not in model.transcribe.call_args.kwargs


def test_segment_fallback_spans_all_words():
    model = _fake_asr(
        {
            "word": [
                {"word": "hi", "start": 0.0, "end": 0.3},
                {"word": "there", "start": 0.4, "end": 0.8},
            ],
            "segment": [],
        }
    )
    result = transcribe_words(model, [0.0] * 16)
    assert result["segments"] == [
        {"start": 0.0, "end": 0.8, "text": "hi there"},
    ]


def test_empty_hypothesis_yields_empty_words_and_segments():
    model = _fake_asr({"word": [], "segment": []})
    result = transcribe_words(model, [0.0] * 16)
    assert result["words"] == []
    assert result["segments"] == []


def test_normalizes_strips_words_and_skips_empty():
    model = _fake_asr(
        {
            "word": [
                {"word": "  hi  ", "start": 0.0, "end": 0.3},
                {"word": "   ", "start": 0.3, "end": 0.4},
            ],
            "segment": [],
        }
    )
    result = transcribe_words(model, [0.0] * 16)
    assert result["words"] == [{"word": "hi", "start": 0.0, "end": 0.3}]


def test_triton_smem_error_retries_with_silence_pad():
    """Blackwell triton autotune failure (job 11985): the fused-kernel shape
    has no valid config; retrying with +0.5 s silence re-derives the shape
    and compiles. The retry result wins; word times stay 0-based."""
    smem_error = RuntimeError(
        "No valid triton configs. OutOfMemoryError: out of resource: "
        "triton_tem_fused_0 Required: 131072 Hardware limit:101376"
    )
    model = MagicMock()
    model.transcribe.side_effect = [
        smem_error,
        [
            {"timestamp": {"word": [{"word": "hi", "start": 0.0, "end": 0.3}]}},
        ],
    ]
    result = transcribe_words(model, np.zeros(16000, dtype=np.float32))
    assert model.transcribe.call_count == 2
    padded = model.transcribe.call_args.args[0][0]
    # Padded to the ≥2 s floor (32000 samples): the live surface compiles
    # this size in the same process, so the FX cache holds a known-good
    # shape for it.
    assert len(padded) == 32000
    assert padded[:16000].tolist() == [0.0] * 16000
    assert result["words"] == [{"word": "hi", "start": 0.0, "end": 0.3}]


def test_triton_smem_pad_keeps_lengths_above_the_floor():
    smem_error = RuntimeError(
        "No valid triton configs. OutOfMemoryError: out of resource: "
        "triton_tem_fused_0 Required: 131072 Hardware limit:101376"
    )
    model = MagicMock()
    model.transcribe.side_effect = [
        smem_error,
        [{"timestamp": {"word": []}}],
    ]
    transcribe_words(model, np.zeros(40000, dtype=np.float32))
    padded = model.transcribe.call_args.args[0][0]
    assert len(padded) == 48000  # 40000 + the 8000-sample floor pad


def test_non_smem_error_is_not_retried():
    model = MagicMock()
    model.transcribe.side_effect = RuntimeError("decode failed")
    with pytest.raises(RuntimeError, match="decode failed"):
        transcribe_words(model, np.zeros(16, dtype=np.float32))
    assert model.transcribe.call_count == 1


def test_is_triton_smem_error_matches_only_the_class():
    smem = RuntimeError(
        "No valid triton configs. OutOfMemoryError: out of resource: "
        "triton_tem_fused_0 Required: 131072"
    )
    assert asr_mod._is_triton_smem_error(smem)
    assert not asr_mod._is_triton_smem_error(RuntimeError("CUDA out of memory."))
    assert not asr_mod._is_triton_smem_error(RuntimeError("boom"))
