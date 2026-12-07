"""Unit tests for the two-pass media/dialogue classification (#159).

Every classifier call goes through a scripted fake client — no LLM involved.
The fake clients answer by call order or by marker phrases in the transcript,
so each test controls exactly which stretches read as MEDIA vs DIALOGUE.
"""

import itertools
import json
from types import SimpleNamespace

from lifelog.pipeline import media as media_mod
from lifelog.worker import _named_from_segments


def seg(start, end, text, speaker="SPEAKER_00"):
    return {"speaker": speaker, "start": start, "end": end, "text": text}


class ScriptedClient:
    """Fake OpenAI client returning scripted labels in call order.

    Extra calls (beyond the script) default to DIALOGUE, mirroring the
    production fail-open.
    """

    def __init__(self, labels):
        self._labels = list(labels)
        self.calls = []

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        label = self._labels.pop(0) if self._labels else "DIALOGUE"
        content = json.dumps({"label": label})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self._create))


class ErrorClient:
    """Fake client whose completion call always raises."""

    def _create(self, **kwargs):
        raise RuntimeError("endpoint down")

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self._create))


class GarbledClient:
    """Fake client that returns unparsable JSON."""

    def _create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))]
        )

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self._create))


class KeywordClient:
    """Fake client labelling a stretch by marker phrases in its prompt text."""

    def __init__(self, media_markers, dialogue_markers=()):
        self.media_markers = list(media_markers)
        self.dialogue_markers = list(dialogue_markers)
        self.prompts = []

    def _create(self, **kwargs):
        content = kwargs["messages"][1]["content"]
        self.prompts.append(content)
        # Only judge the transcript section — the prompt boilerplate itself
        # contains marker phrases.
        text = content.split("TRANSCRIPT STRETCH:", 1)[-1].lower()
        if any(m in text for m in self.media_markers):
            label = "MEDIA"
        elif any(m in text for m in self.dialogue_markers):
            label = "DIALOGUE"
        else:
            label = "DIALOGUE"  # fail-open default
        content = json.dumps({"label": label})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self._create))


def keyword_client():
    """KeywordClient matching the MEDIA_TEXT fixture plus the mixed preamble."""
    return KeywordClient(
        media_markers=["in january of 1963", "welcome back to the channel"]
    )


MEDIA_TEXT = (
    "In January of 1963 the president announced the new reactor program. "
    "It made plutonium for the weapons complex, and its steam ran a public "
    "power plant next door that could pay for the whole operation. "
    "March of 1989 brought five choices, and each of them was worse. "
    "They buried each reactor where it stood, five meters deep. "
    "The total cleanup bill came to ninety three million dollars. "
    "Thank you, thank you. B3000 is one of the fastest AI chips on the planet."
)
DIALOGUE_TEXT = (
    "What did you end up doing last weekend? We went hiking up the ridge. "
    "That sounds amazing, how was the weather? It rained the whole time, "
    "but we loved it anyway. You should come with us next time. "
    "I would love that, let me know the plan."
)


def media_segments(n=3, start=0.0, gap=0.0):
    out = []
    t = start
    for _ in range(n):
        out.append(seg(t, t + 60.0, MEDIA_TEXT))
        t += 60.0 + gap
    return out


def dialogue_segments(n=3, start=0.0, gap=0.0):
    out = []
    t = start
    for _ in range(n):
        out.append(seg(t, t + 60.0, DIALOGUE_TEXT))
        t += 60.0 + gap
    return out


# ---------------------------------------------------------------------------
# build_windows
# ---------------------------------------------------------------------------


class TestBuildWindows:
    def test_closes_at_span_target(self):
        segments = [
            seg(0, 30, "a"),
            seg(35, 60, "b"),
            seg(65, 95, "c"),  # span 95 >= 90 -> window closes here
            seg(100, 130, "d"),
            seg(135, 160, "e"),
            seg(165, 200, "f"),  # span 100 -> closes
        ]
        assert media_mod.build_windows(segments) == [[0, 1, 2], [3, 4, 5]]

    def test_single_long_segment_is_its_own_window(self):
        assert media_mod.build_windows([seg(0, 300, "a")]) == [[0]]

    def test_never_empty_and_never_lost(self):
        segments = [seg(0, 10, "a"), seg(20, 25, "b"), seg(200, 205, "c")]
        windows = media_mod.build_windows(segments)
        assert windows
        assert sorted(idx for w in windows for idx in w) == [0, 1, 2]
        assert all(w for w in windows)

    def test_empty(self):
        assert media_mod.build_windows([]) == []


# ---------------------------------------------------------------------------
# media_dialogue_runs
# ---------------------------------------------------------------------------


class TestMediaDialogueRuns:
    def test_collapses_consecutive_labels(self):
        labels = ["MEDIA", "MEDIA", "DIALOGUE", "DIALOGUE", "MEDIA"]
        assert media_mod.media_dialogue_runs(labels) == [
            ("MEDIA", 0, 1),
            ("DIALOGUE", 2, 3),
            ("MEDIA", 4, 4),
        ]

    def test_empty(self):
        assert media_mod.media_dialogue_runs([]) == []


# ---------------------------------------------------------------------------
# classify_windows (Pass A)
# ---------------------------------------------------------------------------


class TestClassifyWindows:
    def test_one_call_per_window_scripted_labels(self, monkeypatch):
        fake = ScriptedClient(["MEDIA", "DIALOGUE", "MEDIA"])
        monkeypatch.setattr(media_mod, "client", fake)
        segments = media_segments(3) + dialogue_segments(3, start=200.0)
        labels = media_mod.classify_windows(segments)
        # 6 x 60s segments -> each window closes once its span reaches 90s
        assert len(fake.calls) == len(labels) > 0
        assert labels == ["MEDIA", "DIALOGUE", "MEDIA"][: len(labels)]
        # Determinism contract: every call is explicitly temperature 0.
        assert all(call["temperature"] == 0 for call in fake.calls)

    def test_fail_open_on_error(self, monkeypatch):
        monkeypatch.setattr(media_mod, "client", ErrorClient())
        segments = media_segments(2)
        labels = media_mod.classify_windows(segments)
        assert labels == ["DIALOGUE"] * len(media_mod.build_windows(segments))

    def test_fail_open_on_garbled_output(self, monkeypatch):
        monkeypatch.setattr(media_mod, "client", GarbledClient())
        assert media_mod.classify_windows(media_segments(1)) == ["DIALOGUE"]


# ---------------------------------------------------------------------------
# refine_seam
# ---------------------------------------------------------------------------


class TestRefineSeam:
    def _windows(self, segments):
        return media_mod.build_windows(segments)

    def test_consistent_flip_snaps_to_first_dialogue_segment(self, monkeypatch):
        fake = keyword_client()
        monkeypatch.setattr(media_mod, "client", fake)
        segments = media_segments(2) + dialogue_segments(2, start=130.0)
        windows = self._windows(segments)
        # window 0 = [0, 1] (media), window 1 = [2, 3] (dialogue)
        assert windows[0] == [0, 1] and windows[1] == [2, 3]
        earlier_end, cut = media_mod.refine_seam(
            segments, windows[0], windows[1], "MEDIA", "DIALOGUE"
        )
        # Seam snaps DOWN to the start of the first dialogue segment.
        assert cut == 130.0
        assert earlier_end <= 120.0

    def test_straddling_segment_majority_rule(self, monkeypatch):
        fake = keyword_client()
        monkeypatch.setattr(media_mod, "client", fake)
        # One long segment whose text is mostly dialogue with a small media
        # preamble: it belongs to the dialogue side, seam = its start.
        mixed = seg(
            100.0,
            205.0,
            "Welcome back to the channel, one quick word about our sponsor. "
            + DIALOGUE_TEXT,
        )
        segments = [seg(0.0, 95.0, MEDIA_TEXT), mixed]
        windows = self._windows(segments)
        assert windows == [[0], [1]]
        _, cut = media_mod.refine_seam(
            segments, windows[0], windows[1], "MEDIA", "DIALOGUE"
        )
        assert cut == 100.0

    def test_inconsistent_slices_snap_to_nearest_boundary(self, monkeypatch):
        # Slices classify MEDIA, DIALOGUE, MEDIA inside one transition ->
        # inconsistent -> snap to the segment boundary nearest the raw
        # window boundary instead of trusting the slices.
        segments = [
            seg(0.0, 95.0, MEDIA_TEXT),
            seg(100.0, 160.0, DIALOGUE_TEXT),
        ]
        windows = self._windows(segments)
        assert windows == [[0], [1]]
        slices = media_mod.build_slices(segments, [0, 1])
        n = len(slices)
        assert n >= 3
        fake = ScriptedClient(["MEDIA", "DIALOGUE", "MEDIA"] + ["DIALOGUE"] * n)
        monkeypatch.setattr(media_mod, "client", fake)
        _, cut = media_mod.refine_seam(
            segments, windows[0], windows[1], "MEDIA", "DIALOGUE"
        )
        # Raw boundary = (95 + 100) / 2 = 97.5 -> nearest segment start is 100.
        assert cut == 100.0

    def test_media_to_dialogue_pair_semantics(self, monkeypatch):
        fake = keyword_client()
        monkeypatch.setattr(media_mod, "client", fake)
        segments = media_segments(2) + dialogue_segments(1, start=130.0)
        windows = self._windows(segments)
        earlier_end, later_start = media_mod.refine_seam(
            segments, windows[0], windows[1], "MEDIA", "DIALOGUE"
        )
        # (media_end_time, dialogue_start_time)
        assert later_start == 130.0
        assert earlier_end < 130.0


# ---------------------------------------------------------------------------
# build_slices (mechanical, no LLM)
# ---------------------------------------------------------------------------


class TestBuildSlices:
    def test_short_segments_group_into_slices(self):
        segments = [
            seg(i * 10.0, i * 10.0 + 10.0, f"line {i} of the conversation here")
            for i in range(6)
        ]
        slices = media_mod.build_slices(segments, [0, 1, 2, 3, 4, 5])
        assert slices
        # contiguous coverage, no gaps or overlaps
        assert slices[0]["start"] == 0.0
        assert slices[-1]["end"] == 60.0
        for a, b in itertools.pairwise(slices):
            assert a["end"] <= b["start"] + 1e-9

    def test_long_segment_sub_sliced_by_text(self):
        text = (
            "The first reactor was built beside the river in the war years. "
            "It made plutonium, and its steam ran a public power plant. "
            "In 1989 the five choices were all worse than doing nothing. "
            "They buried each reactor where it stood, five meters deep. "
            "The bill came to ninety three million dollars in the end. "
            "Nobody who found them could have known what they were."
        )
        segments = [seg(0.0, 120.0, text)]
        slices = media_mod.build_slices(segments, [0])
        assert len(slices) >= 3
        # time proportional to character count within the segment span
        total_chars = sum(len(s["text"]) for s in slices)
        for s in slices:
            expected = 120.0 * len(s["text"]) / total_chars
            assert s["end"] - s["start"] <= expected * 1.05 + 0.5
        assert slices[0]["start"] == 0.0 and slices[-1]["end"] == 120.0

    def test_segments_attribute(self):
        segments = [seg(0, 60, MEDIA_TEXT), seg(65, 125, DIALOGUE_TEXT)]
        slices = media_mod.build_slices(segments, [0, 1])
        assert slices[0]["segments"] == [0]
        assert slices[-1]["segments"] == [1]


# ---------------------------------------------------------------------------
# classify_media_dialogue (Pass A + guard + seams)
# ---------------------------------------------------------------------------


class TestClassifyMediaDialogue:
    @staticmethod
    def _time_majority_classifier(boundary=195.0):
        """Deterministic _classify_stretch stand-in: label a stretch by which
        side of ``boundary`` most of its transcript time comes from."""

        def classify(transcript, llm_context=""):
            import re

            media_chars = dialogue_chars = 0
            for line in transcript.splitlines():
                match = re.match(r"\[(\d+(?:\.\d+)?)s", line)
                ts = float(match.group(1)) if match else 0.0
                if ts < boundary:
                    media_chars += len(line)
                else:
                    dialogue_chars += len(line)
            return "MEDIA" if media_chars > dialogue_chars else "DIALOGUE"

        return classify

    def test_media_then_dialogue(self, monkeypatch):
        monkeypatch.setattr(
            media_mod, "_classify_stretch", self._time_majority_classifier()
        )
        segments = media_segments(3) + dialogue_segments(3, start=200.0)
        result = media_mod.classify_media_dialogue(segments)
        assert [r["label"] for r in result["runs"]] == ["MEDIA", "DIALOGUE"]
        assert len(result["media_runs"]) == 1
        assert len(result["media_segments"]) == 3
        assert len(result["dialogue_segments"]) == 3
        assert result["seams"]
        seam = next(s for s in result["seams"] if s["to"] == "DIALOGUE")
        assert 190.0 <= seam["at_seconds"] <= 200.0

    def test_all_dialogue(self, monkeypatch):
        fake = KeywordClient(media_markers=["never-present-marker"])
        monkeypatch.setattr(media_mod, "client", fake)
        segments = dialogue_segments(4)
        result = media_mod.classify_media_dialogue(segments)
        assert [r["label"] for r in result["runs"]] == ["DIALOGUE"]
        assert result["media_runs"] == []
        assert result["media_segments"] == []
        assert result["dialogue_segments"] == segments
        assert result["seams"] == []

    def test_fail_open_defaults_session_to_dialogue(self, monkeypatch):
        monkeypatch.setattr(media_mod, "client", ErrorClient())
        segments = media_segments(2) + dialogue_segments(2, start=130.0)
        result = media_mod.classify_media_dialogue(segments)
        assert result["dialogue_segments"] == segments
        assert result["media_segments"] == []
        assert result["media_runs"] == []
        assert [r["label"] for r in result["runs"]] == ["DIALOGUE"]

    def test_isolated_dialogue_window_guard_reframes(self, monkeypatch):
        # Window labels MEDIA, DIALOGUE, MEDIA with the isolated middle
        # window re-examined at slice level and found to be MEDIA.
        fake = ScriptedClient(["MEDIA", "DIALOGUE", "MEDIA", "MEDIA"])
        monkeypatch.setattr(media_mod, "client", fake)
        segments = (
            media_segments(2)  # window 0
            + [seg(120.0, 230.0, "What did you do?")]  # window 1 (isolated)
            + media_segments(2, start=240.0)  # window 2
        )
        result = media_mod.classify_media_dialogue(segments)
        assert [r["label"] for r in result["runs"]] == ["MEDIA"]
        assert len(result["media_segments"]) == 5

    def test_isolated_dialogue_window_guard_keeps_dialogue(self, monkeypatch):
        # Same shape, but the slice re-examination confirms DIALOGUE.
        fake = ScriptedClient(["MEDIA", "DIALOGUE", "MEDIA", "DIALOGUE"])
        monkeypatch.setattr(media_mod, "client", fake)
        segments = (
            media_segments(2)
            + [seg(120.0, 230.0, "What did you do?")]
            + media_segments(2, start=240.0)
        )
        result = media_mod.classify_media_dialogue(segments)
        assert [r["label"] for r in result["runs"]] == ["MEDIA", "DIALOGUE", "MEDIA"]
        assert len(result["media_segments"]) == 4
        assert len(result["dialogue_segments"]) == 1

    def test_empty(self):
        result = media_mod.classify_media_dialogue([])
        assert result["dialogue_segments"] == []
        assert result["runs"] == []


# ---------------------------------------------------------------------------
# attach_media_runs (Pass B re-attachment)
# ---------------------------------------------------------------------------


class TestAttachMediaRuns:
    def test_middle_run_becomes_own_partition(self):
        """#159: a media run splits off as its own recording at the seam."""
        p0 = dialogue_segments(1, start=0.0)
        p1 = dialogue_segments(1, start=300.0)
        run = {"segments": media_segments(2, start=120.0)}
        parts, media_idx = media_mod.attach_media_runs([p0, p1], [run])
        assert parts == [p0, run["segments"], p1]
        assert media_idx == {1}

    def test_leading_run_is_first_partition(self):
        run = {"segments": media_segments(2, start=0.0)}
        p0 = dialogue_segments(1, start=200.0)
        parts, media_idx = media_mod.attach_media_runs([p0], [run])
        assert parts == [run["segments"], p0]
        assert media_idx == {0}

    def test_trailing_run_is_last_partition(self):
        p0 = dialogue_segments(1, start=0.0)
        run = {"segments": media_segments(1, start=300.0)}
        parts, media_idx = media_mod.attach_media_runs([p0], [run])
        assert parts == [p0, run["segments"]]
        assert media_idx == {1}

    def test_all_media_session(self):
        run = {"segments": media_segments(3, start=0.0)}
        parts, media_idx = media_mod.attach_media_runs([], [run])
        assert parts == [run["segments"]]
        assert media_idx == {0}

    def test_all_media_multiple_runs(self):
        r0 = {"segments": media_segments(2, start=0.0)}
        r1 = {"segments": media_segments(2, start=300.0)}
        parts, media_idx = media_mod.attach_media_runs([], [r0, r1])
        assert parts == [r0["segments"], r1["segments"]]
        assert media_idx == {0, 1}

    def test_all_media_via_empty_partition_element(self):
        """Regression: _apply_topic_splits([], []) returns [[]] for an
        all-media session — the empty element must be dropped, not scanned
        (IndexError on part[-1]) nor treated as an existing partition."""
        run = {"segments": media_segments(3, start=0.0)}
        parts, media_idx = media_mod.attach_media_runs([[]], [run])
        assert parts == [run["segments"]]
        assert media_idx == {0}

    def test_empty_partition_element_dropped_with_dialogue(self):
        p0 = dialogue_segments(1, start=0.0)
        p1 = dialogue_segments(1, start=300.0)
        run = {"segments": media_segments(2, start=120.0)}
        parts, media_idx = media_mod.attach_media_runs([p0, [], p1], [run])
        assert parts == [p0, run["segments"], p1]
        assert media_idx == {1}

    def test_all_dialogue_session(self):
        p0 = dialogue_segments(1, start=0.0)
        p1 = dialogue_segments(1, start=300.0)
        parts, media_idx = media_mod.attach_media_runs([p0, p1], [])
        assert parts == [p0, p1]
        assert media_idx == set()

    def test_small_run_merges_into_larger_dialogue_neighbor(self):
        """Fragment-guard semantics: a few seconds of media inside a
        conversation is not its own recording."""
        p0 = dialogue_segments(1, start=0.0)  # 60s speech
        p1 = dialogue_segments(1, start=300.0)  # 60s speech
        tiny = [{"start": 120.0, "end": 125.0, "text": MEDIA_TEXT}]  # 5s span
        parts, media_idx = media_mod.attach_media_runs([p0, p1], [{"segments": tiny}])
        assert parts == [p0 + tiny, p1]
        assert media_idx == set()

    def test_small_leading_run_merges_forward(self):
        tiny = [{"start": 0.0, "end": 5.0, "text": MEDIA_TEXT}]
        p0 = dialogue_segments(1, start=200.0)
        parts, media_idx = media_mod.attach_media_runs([p0], [{"segments": tiny}])
        assert parts == [tiny + p0]
        assert media_idx == set()

    def test_small_run_without_dialogue_stands_alone(self):
        tiny = [{"start": 0.0, "end": 5.0, "text": MEDIA_TEXT}]
        parts, media_idx = media_mod.attach_media_runs([], [{"segments": tiny}])
        assert parts == [tiny]
        assert media_idx == {0}

    def test_large_runs_not_merged_even_adjacent_to_tiny(self):
        p0 = dialogue_segments(1, start=0.0)
        big = [
            {"start": 100.0, "end": 160.0, "text": MEDIA_TEXT},
            {"start": 160.0, "end": 220.0, "text": MEDIA_TEXT},
        ]
        tiny = [{"start": 220.0, "end": 224.0, "text": MEDIA_TEXT}]
        parts, media_idx = media_mod.attach_media_runs(
            [p0], [{"segments": big}, {"segments": tiny}]
        )
        # big run (120s span) is its own partition; the tiny run merges into
        # it (media neighbor with more speech) — the result stays one media
        # partition, and the dialogue partition is untouched.
        assert len(parts) == 2
        assert parts[0] == p0
        assert parts[1] == big + tiny
        assert media_idx == {1}


# ---------------------------------------------------------------------------
# Worker-side helper
# ---------------------------------------------------------------------------


def test_named_from_segments_filters_and_renames():
    segments = [
        seg(0.0, 0.3, "too short"),
        {"speaker": "Dana", "start": 1.0, "end": 5.0, "text": "hello there"},
    ]
    named = _named_from_segments(segments)
    assert named == [{"name": "Dana", "start": 1.0, "end": 5.0, "text": "hello there"}]
