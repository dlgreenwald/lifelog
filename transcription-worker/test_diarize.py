"""Word→speaker join, turn assembly, relabeling, and JobResult pieces."""

import numpy as np
import pytest

from diarize import (
    assemble_turns,
    assign_speakers_to_words,
    build_segments_and_speaker_segments,
    diarize_probs,
    relabel_speakers,
)


def _word(text, start, end):
    return {"word": text, "start": start, "end": end}


# ---------- diarize_probs ----------


class _FakeDiarModel:
    def __init__(self, preds):
        self._preds = preds
        self.calls = []

    def diarize(self, audio, sample_rate, batch_size, include_tensor_outputs):
        self.calls.append(
            {
                "audio": audio,
                "sample_rate": sample_rate,
                "batch_size": batch_size,
                "include_tensor_outputs": include_tensor_outputs,
            }
        )
        return ([["0.000 1.000 speaker_0"]], self._preds)


def test_diarize_probs_passes_tensor_outputs_and_returns_first_batch():
    probs = np.array([[0.9, 0.1], [0.8, 0.2]])
    model = _FakeDiarModel([probs])
    result = diarize_probs(model, np.zeros(16000), 16000)
    assert np.array_equal(result, probs)
    call = model.calls[0]
    assert call["include_tensor_outputs"] is True
    assert call["batch_size"] == 1
    assert call["sample_rate"] == 16000
    assert isinstance(call["audio"], list) and len(call["audio"]) == 1


def test_diarize_probs_rejects_non_2d():
    model = _FakeDiarModel([np.array([0.1, 0.2])])
    with pytest.raises(ValueError, match="shape"):
        diarize_probs(model, np.zeros(16000), 16000)


# ---------- word→speaker join ----------


def test_assign_speakers_uses_argmax_and_overlap_threshold():
    """10 frames at 0.1 s each (1 s audio). Channel 0 active in the first
    half, channel 1 nearly as strong in the last word → overlap flagged."""
    probs = np.zeros((10, 2))
    probs[0:5, 0] = 0.9
    probs[5:10, 1] = 0.8
    words = [
        _word("one", 0.0, 0.5),  # frames 0..5: ch0 wins clearly
        _word("two", 0.5, 1.0),  # frames 5..10: ch1 wins clearly
        _word("both", 0.2, 0.8),  # frames 2..8: mixed → overlap
    ]
    assigned = assign_speakers_to_words(words, probs, audio_duration_s=1.0)
    assert assigned[0]["speaker"] == 0
    assert assigned[1]["speaker"] == 1
    assert assigned[2]["speaker"] == 1 or assigned[2]["speaker"] == 0
    # The mixed word's runner-up activity is well over half the winner's.
    assert assigned[2]["overlap"] is True
    # Pure single-speaker words must not be flagged.
    assert assigned[0]["overlap"] is False
    assert assigned[1]["overlap"] is False


def test_assign_frame_duration_derived_not_hardcoded():
    """frame_dur = audio_duration / T — a 2 s audio over 10 frames puts a
    0.5 s word on frames 0..3 (0.5 s / 0.2 s per frame), not 10 ms frames."""
    probs = np.zeros((10, 2))
    probs[0:3, 1] = 1.0
    assigned = assign_speakers_to_words([_word("x", 0.0, 0.5)], probs, 2.0)
    assert assigned[0]["speaker"] == 1


def test_assign_empty_words_returns_empty():
    probs = np.zeros((4, 2))
    assert assign_speakers_to_words([], probs, 1.0) == []


def test_assign_without_frames_defaults_to_channel_zero():
    probs = np.zeros((4, 2))
    assigned = assign_speakers_to_words([_word("x", 0.0, 0.1)], probs, 0.0)
    assert assigned[0]["speaker"] == 0
    assert assigned[0]["overlap"] is False


# ---------- turn assembly ----------


def _assigned(text, start, end, speaker, overlap=False):
    return {
        "word": text,
        "start": start,
        "end": end,
        "speaker": speaker,
        "overlap": overlap,
    }


def test_turns_merge_same_speaker_within_gap():
    words = [
        _assigned("hello", 0.0, 0.5, 0),
        _assigned("world", 0.6, 1.0, 0),
        _assigned("bye", 1.1, 1.5, 0),
    ]
    turns = assemble_turns(words)
    assert len(turns) == 1
    assert turns[0]["start"] == 0.0
    assert turns[0]["end"] == 1.5
    assert len(turns[0]["words"]) == 3


def test_turns_split_on_speaker_change():
    words = [
        _assigned("hello", 0.0, 0.5, 0),
        _assigned("hi", 0.6, 1.0, 1),
    ]
    turns = assemble_turns(words)
    assert [t["speaker"] for t in turns] == [0, 1]


def test_turns_split_on_gap_beyond_max():
    words = [
        _assigned("hello", 0.0, 0.5, 0),
        _assigned("world", 1.4, 2.0, 0),  # gap 0.9 > 0.6
    ]
    turns = assemble_turns(words, max_gap_s=0.6)
    assert len(turns) == 2


def test_turns_split_at_max_turn_length():
    words = [
        _assigned("a", 0.0, 20.0, 0),
        _assigned("b", 20.0, 50.0, 0),  # pushing turn to 50 > 45
    ]
    turns = assemble_turns(words, max_turn_s=45.0)
    assert len(turns) == 2
    assert turns[0]["end"] == 20.0
    assert turns[1]["start"] == 20.0


def test_turns_never_split_on_punctuation():
    words = [
        _assigned("hello,", 0.0, 0.5, 0),
        _assigned("world.", 0.6, 1.0, 0),
        _assigned("more?", 1.1, 1.5, 0),
    ]
    turns = assemble_turns(words)
    assert len(turns) == 1


def test_turns_split_at_boundary_gap_exactly_max_stays_merged():
    # Gap exactly at max_gap (0.5 s) → still merged. Word times chosen to
    # avoid float error (0.6 is not exactly representable in binary).
    words = [
        _assigned("a", 0.0, 0.5, 0),
        _assigned("b", 1.0, 1.5, 0),
    ]
    turns = assemble_turns(words, max_gap_s=0.5)
    assert len(turns) == 1


def test_empty_words_make_no_turns():
    assert assemble_turns([]) == []


# ---------- relabeling ----------


def test_relabel_uses_first_appearance_order():
    turns = assemble_turns(
        [
            _assigned("hi", 0.0, 0.5, 3),
            _assigned("yo", 0.6, 1.0, 1),
            _assigned("back", 1.1, 1.5, 3),
        ]
    )
    relabeled = relabel_speakers(turns)
    assert [t["speaker"] for t in relabeled] == [
        "SPEAKER_00",
        "SPEAKER_01",
        "SPEAKER_00",
    ]
    assert relabeled[0]["words"][0]["speaker"] == "SPEAKER_00"


def test_relabel_finalizes_text_and_word_count():
    turns = assemble_turns(
        [
            _assigned("hello", 0.0, 0.5, 0),
            _assigned("world", 0.6, 1.0, 0),
        ]
    )
    (turn,) = relabel_speakers(turns)
    assert turn["text"] == "hello world"
    assert turn["word_count"] == 2
    assert turn["start"] == 0.0
    assert turn["end"] == 1.0


# ---------- JobResult pieces ----------


def _do_build(turns):
    from unittest.mock import MagicMock

    extract = MagicMock(return_value="b3B1cw==")
    segments, speaker_segments = build_segments_and_speaker_segments(
        turns, np.zeros(16000, dtype=np.float32), 16000, extract
    )
    return segments, speaker_segments, extract


def test_build_segments_exact_shape():
    turns = relabel_speakers(
        assemble_turns(
            [
                _assigned("hello", 0.0, 0.5, 0),
                _assigned("world", 0.6, 1.0, 0, overlap=True),
            ]
        )
    )
    segments, speaker_segments, extract = _do_build(turns)
    (segment,) = segments
    assert set(segment) == {"start", "end", "text", "speaker", "words"}
    assert segment["text"] == "hello world"
    assert segment["words"][1] == {
        "start": 0.6,
        "end": 1.0,
        "word": "world",
        "speaker": "SPEAKER_00",
        "overlap": True,
    }
    (speaker_segment,) = speaker_segments
    assert speaker_segment["speaker"] == "SPEAKER_00"
    assert speaker_segment["text"] == "hello world"
    assert speaker_segment["audio"] == "b3B1cw=="
    # Overlap flag only present when a constituent word overlapped.
    assert speaker_segment["overlap_with"] is True
    # Audio extraction got the turn's exact span.
    extract.assert_called_once()
    args = extract.call_args.args
    assert args[2] == [(0.0, 1.0)]


def test_build_segments_no_overlap_flag_when_clean():
    turns = relabel_speakers(
        assemble_turns(
            [_assigned("hello", 0.0, 0.5, 0), _assigned("world", 0.6, 1.0, 0)]
        )
    )
    segments, speaker_segments, _ = _do_build(turns)
    assert all(w["overlap"] is False for w in segments[0]["words"])
    assert "overlap_with" not in speaker_segments[0]


def test_build_segments_includes_raw_text_when_present():
    turns = relabel_speakers(assemble_turns([_assigned("hello", 0.0, 0.5, 0)]))
    turns[0]["raw_text"] = "um hello"
    segments, _, _ = _do_build(turns)
    assert segments[0]["text"] == "hello"
    assert segments[0]["raw_text"] == "um hello"
