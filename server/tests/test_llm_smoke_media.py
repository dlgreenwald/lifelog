"""Golden smoke tests for the two-pass media/dialogue classifier (#159).

Companion to ``test_llm_smoke.py`` (Pass 2 summaries) and
``test_llm_smoke_splits.py`` (Pass 1 boundaries); this suite covers Pass A:
the windowed MEDIA/DIALOGUE classification plus deterministic seam
refinement. Fixtures are authored around *planted* expectations — the
expected media/dialogue run labels in order, and seam times that must land
within ±30s — and a regeneration run may pin the golden (exact window labels
+ seam times at temperature 0) only after the invariants pass:

    LLM_SMOKE=1 LLM_SMOKE_REGEN=1 server/.venv/bin/python -m pytest tests/test_llm_smoke_media.py

Environment:
    LLM_SMOKE=1            enable the suite (otherwise skipped)
    LLM_SMOKE_REGEN=1      re-validate invariants and rewrite goldens
    LLM_SMOKE_BASE_URL     OpenAI-compatible endpoint (default http://localhost:11434/v1)
    LLM_SMOKE_MODEL        model id (default qwen2.5:7b — the production model)
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from openai import OpenAI

from lifelog.pipeline import media as media_mod

DATA_DIR = Path(__file__).parent / "data" / "llm_smoke_media"
BASE_URL = os.environ.get("LLM_SMOKE_BASE_URL", "http://localhost:11434/v1")
MODEL = os.environ.get("LLM_SMOKE_MODEL", "qwen2.5:7b")
REGEN = os.environ.get("LLM_SMOKE_REGEN") == "1"

# Time tolerance (seconds) for a refined seam vs the planted seam time.
SEAM_TOLERANCE_SECONDS = 30.0

pytestmark = [
    pytest.mark.llm_smoke,
    pytest.mark.skipif(
        os.environ.get("LLM_SMOKE") != "1",
        reason="set LLM_SMOKE=1 to run LLM smoke tests",
    ),
]


def _temp_zero_client(inner: OpenAI) -> SimpleNamespace:
    """Wrap the real client so every call is temperature 0 (deterministic)."""

    def create(**kwargs):
        kwargs["temperature"] = 0
        return inner.chat.completions.create(**kwargs)

    completions = SimpleNamespace(create=create)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


@pytest.fixture(scope="module")
def live_client() -> OpenAI:
    client = OpenAI(base_url=BASE_URL, api_key="ollama", timeout=300)
    try:
        client.models.list()
    except Exception as exc:  # endpoint down -> skip, never fail the suite
        pytest.skip(f"LLM endpoint unreachable at {BASE_URL}: {exc}")
    return client


@pytest.fixture
def patched_llm(live_client, monkeypatch):
    monkeypatch.setattr(media_mod, "client", _temp_zero_client(live_client))
    monkeypatch.setattr(media_mod.settings, "openai_model", MODEL)
    return MODEL


def _fixtures() -> list[Path]:
    return sorted(DATA_DIR.glob("*.json"))


def _observed(result: dict) -> dict:
    """Comparable golden: post-guard window labels + refined seam times."""
    return {
        "window_labels": result["window_labels"],
        "seams": result["seams"],
    }


def _check_invariants(expect: dict, result: dict, name: str) -> None:
    """Alignment gate: the classification must match what the fixture plants."""
    runs = result["runs"]
    labels = [run["label"] for run in runs]

    if "runs" in expect:
        assert labels == expect["runs"], (
            f"{name}: runs {labels} != expected {expect['runs']}"
        )

    for planted in expect.get("seam_within", []):
        at = (
            float(planted["at_seconds"])
            if isinstance(planted, dict)
            else float(planted)
        )
        candidates = result["seams"]
        if isinstance(planted, dict):
            candidates = [
                s
                for s in candidates
                if (planted.get("from") is None or s["from"] == planted["from"])
                and (planted.get("to") is None or s["to"] == planted["to"])
            ]
        assert candidates, f"{name}: no seam matching {planted}: {result['seams']}"
        assert any(
            abs(float(s["at_seconds"]) - at) <= SEAM_TOLERANCE_SECONDS
            for s in candidates
        ), (
            f"{name}: no seam within ±{SEAM_TOLERANCE_SECONDS:.0f}s of {at}: "
            f"{[s['at_seconds'] for s in candidates]}"
        )

    if expect.get("no_media_runs_inside_dialogue"):
        assert all(label == "DIALOGUE" for label in labels), (
            f"{name}: false media run: {runs}"
        )

    # Seam audit sanity: every seam sits at an actual segment start time.
    starts = {float(s["start"]) for s in result["dialogue_segments"]}
    starts |= {float(s["start"]) for s in result["media_segments"]}
    for seam in result["seams"]:
        assert float(seam["at_seconds"]) in starts, (
            f"{name}: seam {seam} is not a segment boundary"
        )


# Even at temperature 0, llama.cpp occasionally diverges (batching-level
# nondeterminism). Retry a few times and pass on the first exact match; a
# persistent mismatch means the prompt or model changed and the goldens must
# be regenerated.
MAX_ATTEMPTS = 3


@pytest.mark.parametrize("path", _fixtures(), ids=lambda p: p.stem)
def test_media_smoke(path: Path, patched_llm: str) -> None:
    data = json.loads(path.read_text())
    result = media_mod.classify_media_dialogue(data["segments"], llm_context="")
    observed = _observed(result)

    if REGEN:
        _check_invariants(data["expect"], result, path.stem)
        data["expected"] = observed
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return

    for _ in range(MAX_ATTEMPTS - 1):
        if observed == data["expected"]:
            break
        result = media_mod.classify_media_dialogue(data["segments"], llm_context="")
        observed = _observed(result)

    _check_invariants(data["expect"], result, path.stem)
    assert observed == data["expected"], f"{path.stem}: response drifted from golden"
