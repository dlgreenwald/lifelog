"""Nemotron-3 diarization: frame probabilities, word→speaker join, turns.

Pipeline pieces (full service, plan steps 3–5):
1. ``diarize_probs`` runs the Sortformer diarization model and returns raw
   per-frame speaker activity probabilities ``[T, S]``.
2. ``assign_speakers_to_words`` joins ASR words to speakers by mean frame
   activity over each word's span (argmax), flagging cross-speaker overlap
   when the runner-up channel exceeds half the winner's activity.
3. ``assemble_turns`` merges consecutive same-speaker words into turns,
   splitting on speaker change, silence gap, or the maximum turn length —
   never on punctuation — and relabels channels to ``SPEAKER_00…`` format
   in order of first appearance.
"""

from __future__ import annotations

import numpy as np


def diarize_probs(diar_model, audio_np, sample_rate: int) -> np.ndarray:
    """Run Nemotron-3 diarization and return raw activity probs ``[T, S]``.

    ``include_tensor_outputs=True`` is what surfaces the raw probability
    tensor; the RTTM-style output lines that come with it are ignored (the
    word join below works directly on frames).
    """
    result = diar_model.diarize(
        audio=[np.asarray(audio_np)],
        sample_rate=sample_rate,
        batch_size=1,
        include_tensor_outputs=True,
    )
    # diarize() returns (lines_list, preds_list) with a batch of one: the
    # first entries are this file's output lines and its activity tensor.
    # The tensor carries a batch dim on this NeMo build — (1, T, S) — so
    # squeeze it; T is the ~10 ms subpixel-upsampled frame count.
    _, preds = result
    probs = np.asarray(preds[0])
    if probs.ndim == 3 and probs.shape[0] == 1:
        probs = probs[0]
    if probs.ndim != 2:
        raise ValueError(
            f"diarization returned unexpected probability shape {probs.shape}"
        )
    return probs


def _frame_slice(start: float, end: float, frame_dur: float, num_frames: int) -> range:
    first = int(np.floor(start / frame_dur))
    last = int(np.ceil(end / frame_dur))
    # Clamp into [0, num_frames): a word starting at/after the last frame
    # still gets one frame so its activity mean is well-defined.
    first = max(0, min(first, num_frames - 1))
    last = min(num_frames, max(first + 1, last))
    return range(first, last)


def assign_speakers_to_words(
    words: list[dict], probs: np.ndarray, audio_duration_s: float
) -> list[dict]:
    """Attach ``speaker`` (0-based channel) and ``overlap`` to each word.

    Speaker activity per channel is averaged across the frames that overlap
    the word span; the argmax channel wins, and the word is flagged as
    overlapping when the runner-up channel's mean activity exceeds half the
    winner's. ``frame_dur`` is derived from the audio duration and the
    probability frame count — never hardcoded.
    """
    if not words:
        return []
    num_frames, num_speakers = probs.shape
    if num_frames <= 0 or audio_duration_s <= 0:
        frame_dur = 0.0
    else:
        frame_dur = audio_duration_s / num_frames
    assigned = []
    for word in words:
        if frame_dur <= 0:
            channel, overlap = 0, False
        else:
            frames = _frame_slice(word["start"], word["end"], frame_dur, num_frames)
            activity = probs[list(frames)].mean(axis=0)
            order = np.argsort(activity)[::-1]
            channel = int(order[0])
            winner = float(activity[channel])
            runner_up = float(activity[order[1]]) if num_speakers > 1 else 0.0
            overlap = winner > 0 and runner_up > 0.5 * winner
        assigned.append({**word, "speaker": channel, "overlap": overlap})
    return assigned


def assemble_turns(
    words: list[dict],
    max_gap_s: float = 0.6,
    max_turn_s: float = 45.0,
) -> list[dict]:
    """Merge consecutive same-speaker words into turns.

    A turn breaks when the speaker changes, when the silence gap to the
    next word exceeds ``max_gap_s``, or when a word would push the turn
    past ``max_turn_s``. Punctuation is never a split point. Returns turns
    with channel-level ``speaker`` ints and their constituent words.
    """
    turns: list[dict] = []
    current: dict | None = None
    for word in words:
        if current is not None:
            gap = word["start"] - current["words"][-1]["end"]
            turn_len = word["end"] - current["start"]
            same_speaker = word["speaker"] == current["speaker"]
            if same_speaker and gap <= max_gap_s and turn_len <= max_turn_s:
                current["words"].append(word)
                current["end"] = word["end"]
                continue
            turns.append(current)
        current = {
            "speaker": word["speaker"],
            "start": word["start"],
            "end": word["end"],
            "words": [word],
        }
    if current is not None:
        turns.append(current)
    return turns


def relabel_speakers(turns: list[dict]) -> list[dict]:
    """Rename channel ints to ``SPEAKER_00``-style labels in order of first
    appearance, and finalize each turn's text/word fields for JobResult."""
    labels: dict[int, str] = {}

    def label_for(channel: int) -> str:
        if channel not in labels:
            labels[channel] = f"SPEAKER_{len(labels):02d}"
        return labels[channel]

    finalized = []
    for turn in turns:
        speaker = label_for(turn["speaker"])
        words = [{**word, "speaker": speaker} for word in turn["words"]]
        finalized.append(
            {
                "speaker": speaker,
                "start": turn["start"],
                "end": turn["end"],
                "text": " ".join(word["word"] for word in words),
                "words": words,
                "word_count": len(words),
            }
        )
    return finalized


def build_segments_and_speaker_segments(
    turns: list[dict], audio_np, sample_rate: int, extract_opus
) -> tuple[list[dict], list[dict]]:
    """Assemble JobResult ``segments`` and ``speaker_segments`` from turns.

    ``extract_opus(audio_np, sample_rate, spans)`` renders per-turn audio as
    base64 Opus (ffmpeg libopus 24k mono). ``overlap_with`` is set when any
    constituent word overlapped cross-speaker activity (flag retained for
    later multi-talker detection).
    """
    segments = []
    speaker_segments = []
    for turn in turns:
        words = turn["words"]
        span = [(turn["start"], turn["end"])]
        segment = {
            "start": turn["start"],
            "end": turn["end"],
            "text": turn["text"],
            "speaker": turn["speaker"],
            "words": [
                {
                    "start": w["start"],
                    "end": w["end"],
                    "word": w["word"],
                    "speaker": w["speaker"],
                    "overlap": w["overlap"],
                }
                for w in words
            ],
        }
        if "raw_text" in turn:
            # Raw turn text is always retained alongside the cleaned text
            # (plan decision 5) so the eval week can diff them.
            segment["raw_text"] = turn["raw_text"]
        segments.append(segment)
        overlap_with = any(w["overlap"] for w in words)
        speaker_segment = {
            "speaker": turn["speaker"],
            "start": turn["start"],
            "end": turn["end"],
            "text": turn["text"],
            "audio": extract_opus(audio_np, sample_rate, span),
        }
        if overlap_with:
            # Only present on overlap so enrollments can exclude the turn.
            speaker_segment["overlap_with"] = True
        speaker_segments.append(speaker_segment)
    return segments, speaker_segments
