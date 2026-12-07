"""Two-pass MEDIA/DIALOGUE classification (#159).

Pass A classifies ~90 s windows of a session as MEDIA (narrated,
entertainment or ambient content with no interlocutor) or DIALOGUE
(speech directed at another person who is present). Deterministic seam
refinement then re-classifies the two boundary windows of every
MEDIA<->DIALOGUE transition in ~20 s mechanical slices and snaps the
seam to an actual segment boundary. The split-hygiene boundary
machinery in ``worker.py`` runs on the dialogue-only stretches only
(Pass B), and media runs are merged back into the adjacent partition
afterwards — media never fragments a session into its own recordings
and never receives LLM topic splits.

Every classifier call is temperature 0 (a deliberate deviation from the
other stages, which rely on the provider default) because these labels
feed a deterministic seam cut. All failure paths fail open: a window or
slice that errors or returns garbage is DIALOGUE, so a broken classifier
degrades to exactly today's behaviour instead of hard-failing finalize.
"""

import json
import re

import structlog
from openai import OpenAI

from lifelog.config import settings

logger = structlog.get_logger("lifelog.media")

client = OpenAI(
    base_url=settings.openai_base_url,
    api_key=settings.openai_api_key,
)

MEDIA = "MEDIA"
DIALOGUE = "DIALOGUE"

# Pass A window target: greedy windows of consecutive segments close once
# their span reaches this. ~duration/90 windows per session (a 60-min session
# is ~40 one-shot calls — validated as acceptable for the local LLM).
WINDOW_TARGET_SECONDS = 90.0

# Seam refinement re-classifies the two boundary windows of a transition in
# slices of about this length.
SEAM_SLICE_TARGET_SECONDS = 20.0

# Inside a segment longer than the slice target, text is sub-sliced into
# sentence groups of at least this many characters.
SENTENCE_GROUP_MIN_CHARS = 40

MEDIA_DIALOGUE_PROMPT = """\
You are labeling a short stretch of a life-logging transcript.

QUESTION: in this stretch, is the speech a conversation between people who are \
present with each other — directed AT another person, expecting a response — \
or is it narrated / entertainment / ambient content with no interlocutor?

DIALOGUE — the speaker is talking to someone present:
- questions and answers between people ("What did you end up doing?" / "We \
went hiking on Sunday.")
- second-person address ("you should", "let me know what you think", "do you \
remember when...")
- shared reactions between participants: laughter answered with laughter, \
"that's hilarious", "no way"
- making plans with someone, negotiating, agreeing, assigning a task

MEDIA — narrated or one-way content with no interlocutor:
- audiobook or documentary narration ("In January of 1963, the president \
announced...")
- podcast storytelling delivered TO AN AUDIENCE, not to a co-host
- YouTube-style monologue ("hey everyone, welcome back to the channel, today \
we're looking at...")
- a quoted or one-sided reaction addressed to no one ("It was amazing for a \
month.")

Two cautions:
- The speaker names on the transcript lines are diarization artifacts and \
carry no weight. Two alternating "speakers" can still be one narrator or a \
scripted show. Judge only the text.
- A single exclamatory remark with no addressee ("It was amazing for a \
month.") is still MEDIA when it sits inside narrated content, and DIALOGUE \
when it sits inside a back-and-forth between people.

Answer with a JSON object with this exact key:
{{"label": "MEDIA"}} or {{"label": "DIALOGUE"}}

---
USER CONTEXT:
{llm_context}

---
TRANSCRIPT STRETCH:
{transcript}"""


def _display_name(segment: dict) -> str:
    return segment.get("name") or segment.get("speaker") or "Unknown"


def _format_stretch(segments: list[dict], indices: list[int]) -> str:
    """Format the given segment indices as a timestamped transcript stretch."""
    lines = []
    for idx in indices:
        seg = segments[idx]
        lines.append(
            f"[{float(seg.get('start', 0)):.1f}s] {_display_name(seg)}: "
            f"{seg.get('text', '')}"
        )
    return "\n".join(lines)


def _classify_stretch(transcript: str, llm_context: str = "") -> str:
    """One deterministic LLM call: MEDIA or DIALOGUE for a transcript stretch.

    Temperature is pinned to 0 explicitly (new-stage deviation, documented in
    the module docstring). On error or unparsable output the label defaults
    to DIALOGUE — fail-open, so splitting keeps working as before.
    """
    try:
        response = client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {
                    "role": "system",
                    "content": "You are a life journal assistant that labels transcript stretches as media or dialogue.",
                },
                {
                    "role": "user",
                    "content": MEDIA_DIALOGUE_PROMPT.format(
                        transcript=transcript, llm_context=llm_context
                    ),
                },
            ],
            response_format={"type": "json_object"},
            temperature=0,
        )
        result = json.loads(response.choices[0].message.content)
        label = str(result.get("label", "")).strip().upper()
        if label in (MEDIA, DIALOGUE):
            return label
        logger.warning("media_label_unparsable", label=label)
    except Exception:
        logger.warning("media_classification_call_failed", exc_info=True)
    return DIALOGUE


# ---------------------------------------------------------------------------
# Pass A — windowed classification
# ---------------------------------------------------------------------------


def build_windows(
    segments: list[dict], target_seconds: float = WINDOW_TARGET_SECONDS
) -> list[list[int]]:
    """Greedy windows of consecutive segment indices (pure, no LLM).

    A window closes when its span (last.end - first.start) reaches
    ``target_seconds``; a window is never empty, so a segment longer than the
    target forms its own window.
    """
    windows: list[list[int]] = []
    current: list[int] = []
    for idx, seg in enumerate(segments):
        current.append(idx)
        span = float(seg.get("end", 0)) - float(segments[current[0]].get("start", 0))
        if span >= target_seconds:
            windows.append(current)
            current = []
    if current:
        windows.append(current)
    return windows


def classify_windows(segments: list[dict], llm_context: str = "") -> list[str]:
    """Pass A: one deterministic LLM call per window -> one label per window."""
    return [
        _classify_stretch(_format_stretch(segments, window), llm_context)
        for window in build_windows(segments)
    ]


def media_dialogue_runs(labels: list[str]) -> list[tuple[str, int, int]]:
    """Collapse consecutive same-label entries into (label, start, end) runs.

    Indices are inclusive positions into ``labels`` (window indices for Pass A
    labels, segment indices for per-segment labels).
    """
    runs: list[tuple[str, int, int]] = []
    for i, label in enumerate(labels):
        if runs and runs[-1][0] == label:
            runs[-1] = (label, runs[-1][1], i)
        else:
            runs.append((label, i, i))
    return runs


# ---------------------------------------------------------------------------
# Seam refinement — deterministic slice construction + classification
# ---------------------------------------------------------------------------


def _sentence_groups(text: str) -> list[str]:
    """Split text into sentence groups of at least ~SENTENCE_GROUP_MIN_CHARS."""
    sentences = [s for s in re.split(r"(?<=[.!?…])\s+", text.strip()) if s]
    groups: list[str] = []
    buf = ""
    for sentence in sentences:
        buf = f"{buf} {sentence}".strip() if buf else sentence
        if len(buf) >= SENTENCE_GROUP_MIN_CHARS:
            groups.append(buf)
            buf = ""
    if buf:
        if groups:
            groups[-1] = f"{groups[-1]} {buf}"  # never drop the tail
        else:
            groups.append(buf)
    return groups


def _segment_pieces(seg: dict) -> list[tuple[str, float, float]]:
    """Time-slice one segment into (text, start, end) pieces.

    A segment at or under the slice target stays whole. A longer segment is
    sub-sliced BY TEXT — sentence groups, each allocated a span proportional
    to its character count within the segment's [start, end]. The LLM never
    chooses slice boundaries.
    """
    start = float(seg.get("start", 0))
    end = float(seg.get("end", 0))
    text = str(seg.get("text", "")).strip()
    if not text:
        return []
    groups = _sentence_groups(text)
    if len(groups) <= 1 or end - start <= SEAM_SLICE_TARGET_SECONDS:
        return [(text, start, end)]
    total_chars = sum(len(g) for g in groups)
    pieces: list[tuple[str, float, float]] = []
    cursor = start
    for i, group in enumerate(groups):
        if i + 1 < len(groups):
            piece_end = cursor + (end - start) * len(group) / total_chars
        else:
            piece_end = end
        pieces.append((group, cursor, piece_end))
        cursor = piece_end
    return pieces


def build_slices(
    segments: list[dict],
    indices: list[int],
    target_seconds: float = SEAM_SLICE_TARGET_SECONDS,
) -> list[dict]:
    """Mechanical ~``target_seconds`` slices over the given segment indices.

    Slices are built at segment boundaries: pieces (whole short segments or
    text sub-slices of long ones) accumulate into a slice until its span
    reaches the target. Every slice records which segment indices contributed
    text and how many characters each contributed, so the seam can snap back
    to real segment boundaries afterwards.
    """
    slices: list[dict] = []
    current: dict | None = None
    for idx in indices:
        for text, piece_start, piece_end in _segment_pieces(segments[idx]):
            if current is None:
                current = {
                    "start": piece_start,
                    "end": piece_end,
                    "text": text,
                    "segment_chars": {idx: len(text)},
                }
            else:
                current["end"] = piece_end
                current["text"] += " " + text
                current["segment_chars"][idx] = current["segment_chars"].get(
                    idx, 0
                ) + len(text)
            if current["end"] - current["start"] >= target_seconds:
                current["segments"] = sorted(current["segment_chars"])
                slices.append(current)
                current = None
    if current is not None:
        current["segments"] = sorted(current["segment_chars"])
        slices.append(current)
    return slices


def _slice_prompt_text(slice_: dict) -> str:
    """Slice text with its time range prefixed, so a classifier sees the same
    ``[N s]`` temporal cue window stretches carry."""
    return f"[{slice_['start']:.1f}s-{slice_['end']:.1f}s] {slice_['text']}"


def _per_segment_votes(
    slices: list[dict], labels: list[str]
) -> dict[int, dict[str, float]]:
    """Character votes per (segment, label): each slice's label votes with the
    exact number of characters it was built from, attributed per segment."""
    votes: dict[int, dict[str, float]] = {}
    for slice_, label in zip(slices, labels):
        for seg_idx, chars in slice_["segment_chars"].items():
            per_label = votes.setdefault(seg_idx, {})
            per_label[label] = per_label.get(label, 0.0) + chars
    return votes


def refine_seam(
    segments: list[dict],
    prev_window: list[int],
    next_window: list[int],
    prev_label: str,
    next_label: str,
    llm_context: str = "",
) -> tuple[float, float]:
    """Deterministic seam refinement at a MEDIA<->DIALOGUE run transition.

    Both boundary windows are re-classified in ~20s mechanical slices. Returns
    ``(earlier_end_time, later_start_time)`` — for a MEDIA->DIALOGUE seam that
    is ``(media_end_time, dialogue_start_time)``. The second value is the cut:
    the start of the first segment whose text belongs to the later run (the
    seam snaps DOWN to that segment start; a segment straddling the seam
    belongs to the earlier run's side when the majority of its text does).

    Determinism rule: with temperature 0 the classifier still flakes
    occasionally (llama.cpp batching). If the slices classify inconsistently
    — anything but a single prev->next flip — the seam snaps to the segment
    boundary nearest the raw window boundary instead of trusting the slices,
    and that is logged.
    """
    indices = list(prev_window) + list(next_window)
    raw_boundary = (
        float(segments[prev_window[-1]].get("end", 0))
        + float(segments[next_window[0]].get("start", 0))
    ) / 2

    slices = build_slices(segments, indices)
    labels = [_classify_stretch(_slice_prompt_text(s), llm_context) for s in slices]
    votes = _per_segment_votes(slices, labels)

    first_flip = next(
        (i for i, label in enumerate(labels) if label == next_label), None
    )
    # A single prev->next flip is trusted. Degenerate outputs are not: no
    # flip at all, or a flip at slice 0 (no prev-label slice — the refinement
    # contradicts Pass A outright) both count as inconsistency.
    consistent = (
        first_flip is not None
        and first_flip > 0
        and all(
            label == (prev_label if i < first_flip else next_label)
            for i, label in enumerate(labels)
        )
    )

    if consistent:
        cut = None
        for idx in indices:
            seg_votes = votes.get(idx, {})
            if seg_votes.get(next_label, 0.0) > seg_votes.get(prev_label, 0.0):
                cut = float(segments[idx].get("start", 0))
                break
        if cut is None:  # no segment carries a next-label majority
            consistent = False

    if not consistent:
        # Snap to the nearest segment boundary of the transition region
        # (ties -> the earlier boundary) and log the distrust.
        cut = min(
            (float(segments[i].get("start", 0)) for i in indices),
            key=lambda t: (abs(t - raw_boundary), t),
        )
        logger.info(
            "media_seam_snapped",
            raw_boundary=round(raw_boundary, 3),
            snapped_to=round(cut, 3),
            slice_labels=labels,
        )

    earlier_end = max(
        (float(s["end"]) for s, label in zip(slices, labels) if label == prev_label),
        default=raw_boundary,
    )
    return earlier_end, cut


# ---------------------------------------------------------------------------
# Neighbor-consistency guard
# ---------------------------------------------------------------------------


def _reexamine_isolated_window(
    segments: list[dict], window: list[int], llm_context: str = ""
) -> str:
    """Re-examine an isolated DIALOGUE window between MEDIA runs with the same
    text-level sub-slicing before trusting it. Majority of characters wins;
    ties keep DIALOGUE (fail-open)."""
    slices = build_slices(segments, window)
    if not slices:
        return DIALOGUE
    media_chars = 0
    dialogue_chars = 0
    for slice_ in slices:
        if _classify_stretch(_slice_prompt_text(slice_), llm_context) == MEDIA:
            media_chars += len(slice_["text"])
        else:
            dialogue_chars += len(slice_["text"])
    return MEDIA if media_chars > dialogue_chars else DIALOGUE


# ---------------------------------------------------------------------------
# Pass B re-attachment
# ---------------------------------------------------------------------------


def attach_media_runs(
    dialogue_partitions: list[list[dict]],
    media_runs: list[dict],
    min_media_span_seconds: float = 30.0,
) -> tuple[list[list[dict]], set[int]]:
    """Split at every media<->dialogue seam.

    Media runs at or above ``min_media_span_seconds`` become their OWN
    partitions — the caller records them as ``not_meaningful`` without LLM
    extraction (an all-media session therefore yields one junk recording per
    media run). Runs below the threshold merge into the adjacent partition
    with the larger speech duration (ties → previous), matching the
    fragment-guard philosophy: a few seconds of media inside a conversation
    is not its own recording. When there is no dialogue partition at all,
    even a short run stands alone rather than being dropped.

    Returns the time-ordered partitions plus the indices of media partitions
    (empty dialogue partitions are dropped: ``_apply_topic_splits([], [])``
    returns ``[[]]`` for an all-media session, and an empty element would
    crash ``part[-1]`` scans while blocking the all-media path).
    """

    def _speech(part: list[dict]) -> float:
        return sum(float(s.get("end", 0)) - float(s.get("start", 0)) for s in part)

    def _span(part: list[dict]) -> float:
        return float(part[-1].get("end", 0)) - float(part[0].get("start", 0))

    items: list[list] = []  # [segments, is_media]
    for part in dialogue_partitions:
        if part:
            items.append([list(part), False])
    for run in media_runs:
        run_segments = run.get("segments") or []
        if run_segments:
            items.append([list(run_segments), True])
    items.sort(key=lambda item: float(item[0][0].get("start", 0)))

    # Small media runs merge into the adjacent partition with more speech
    # (ties → previous); adjacent media items combine.
    changed = True
    while changed and len(items) >= 2:
        changed = False
        for i, (part, is_media) in enumerate(items):
            if not is_media or _span(part) >= min_media_span_seconds:
                continue
            prev = items[i - 1] if i > 0 else None
            nxt = items[i + 1] if i + 1 < len(items) else None
            if prev is not None and (
                nxt is None or _speech(prev[0]) >= _speech(nxt[0])
            ):
                items[i - 1][0] = prev[0] + part
            else:
                items[i + 1][0] = part + nxt[0]
            del items[i]
            changed = True
            break

    partitions = [item[0] for item in items]
    media_indices = {i for i, item in enumerate(items) if item[1]}
    return partitions, media_indices


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _classify_media_dialogue(segments: list[dict], llm_context: str) -> dict:
    windows = build_windows(segments)
    labels = [
        _classify_stretch(_format_stretch(segments, window), llm_context)
        for window in windows
    ]

    # Neighbor-consistency guard: an isolated DIALOGUE window between MEDIA
    # runs is re-examined with the same text-level sub-slicing before trusted.
    for i, window in enumerate(windows):
        if labels[i] != DIALOGUE:
            continue
        prev_label = labels[i - 1] if i > 0 else None
        next_label = labels[i + 1] if i + 1 < len(windows) else None
        if prev_label == MEDIA and next_label == MEDIA:
            trusted = _reexamine_isolated_window(segments, window, llm_context)
            if trusted != labels[i]:
                logger.info(
                    "media_isolated_dialogue_window_reframed",
                    window=i,
                    was=labels[i],
                    now=trusted,
                )
                labels[i] = trusted

    window_of: dict[int, int] = {}
    for window_idx, window in enumerate(windows):
        for idx in window:
            window_of[idx] = window_idx
    seg_labels = [labels[window_of[idx]] for idx in range(len(segments))]

    runs = media_dialogue_runs(labels)
    seams: list[dict] = []
    for r in range(len(runs) - 1):
        label_a, _, a_end = runs[r]
        label_b, b_start, _ = runs[r + 1]
        earlier_end, cut = refine_seam(
            segments,
            windows[a_end],
            windows[b_start],
            label_a,
            label_b,
            llm_context,
        )
        seams.append(
            {
                "from": label_a,
                "to": label_b,
                "at_seconds": round(cut, 3),
                "earlier_end": round(earlier_end, 3),
            }
        )
        # Re-cut the two boundary windows at the seam: segments from the cut
        # onward belong to the later run's label, earlier ones keep theirs.
        for idx in range(windows[a_end][0], windows[b_start][-1] + 1):
            seg_labels[idx] = (
                label_b if float(segments[idx].get("start", 0)) >= cut else label_a
            )

    final_runs = media_dialogue_runs(seg_labels)
    run_audit = [
        {
            "label": label,
            "start_time": round(float(segments[i0].get("start", 0)), 3),
            "end_time": round(float(segments[i1].get("end", 0)), 3),
            "segments": i1 - i0 + 1,
        }
        for label, i0, i1 in final_runs
    ]
    media_runs = [
        {
            "label": label,
            "start_time": round(float(segments[i0].get("start", 0)), 3),
            "end_time": round(float(segments[i1].get("end", 0)), 3),
            "segments": segments[i0 : i1 + 1],
        }
        for label, i0, i1 in final_runs
        if label == MEDIA
    ]
    return {
        "window_labels": labels,
        "runs": run_audit,
        "seams": seams,
        "media_runs": media_runs,
        "dialogue_segments": [
            seg for seg, label in zip(segments, seg_labels) if label == DIALOGUE
        ],
        "media_segments": [
            seg for seg, label in zip(segments, seg_labels) if label == MEDIA
        ],
    }


def classify_media_dialogue(segments: list[dict], llm_context: str = "") -> dict:
    """Pass A + seam refinement for one session. Never raises.

    On any unexpected failure the whole session defaults to DIALOGUE —
    exactly today's behaviour — and Pass B runs unchanged.
    """
    try:
        return _classify_media_dialogue(segments, llm_context)
    except Exception:
        logger.exception(
            "media_dialogue_classification_failed; defaulting session to DIALOGUE"
        )
        return {
            "window_labels": [],
            "runs": [],
            "seams": [],
            "media_runs": [],
            "dialogue_segments": list(segments),
            "media_segments": [],
        }
