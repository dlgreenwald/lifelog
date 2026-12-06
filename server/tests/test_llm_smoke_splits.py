"""Golden smoke tests for ``detect_splits`` against the live LLM (#159 split hygiene).

Companion to ``test_llm_smoke.py`` (Pass 2 partition summaries); this suite
covers Pass 1 topic-boundary detection. Same methodology: fixtures are
authored around *planted* expectations — boundary times that must be detected
within ±10s, times where no split may land, and split-count bounds — and a
regeneration run may pin the golden only after the invariants pass, so a
hallucinated boundary list can never be checked in:

    LLM_SMOKE=1 LLM_SMOKE_REGEN=1 server/.venv/bin/python -m pytest tests/test_llm_smoke_splits.py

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

from lifelog.pipeline import llm as llm_mod

DATA_DIR = Path(__file__).parent / "data" / "llm_smoke_splits"
BASE_URL = os.environ.get("LLM_SMOKE_BASE_URL", "http://localhost:11434/v1")
MODEL = os.environ.get("LLM_SMOKE_MODEL", "qwen2.5:7b")
REGEN = os.environ.get("LLM_SMOKE_REGEN") == "1"

pytestmark = [
    pytest.mark.llm_smoke,
    pytest.mark.skipif(
        os.environ.get("LLM_SMOKE") != "1",
        reason="set LLM_SMOKE=1 to run LLM smoke tests",
    ),
]

# Time tolerance (seconds) for matching a planted boundary to a detected one.
BOUNDARY_TOLERANCE_SECONDS = 10.0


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
    monkeypatch.setattr(llm_mod, "client", _temp_zero_client(live_client))
    monkeypatch.setattr(llm_mod.settings, "openai_model", MODEL)
    return MODEL


def _fixtures() -> list[Path]:
    return sorted(DATA_DIR.glob("*.json"))


def _check_invariants(expect: dict, result: dict, name: str) -> None:
    """Alignment gate: detected boundaries must match what the transcript plants.

    A ``splits_at`` entry is either an exact expected time or a ``[lo, hi]``
    window (the closure→opening span) that a detected boundary must fall
    inside, padded by BOUNDARY_TOLERANCE_SECONDS on each end. The window form
    exists because the model anchors a genuine boundary to the closure or to
    the opening nondeterministically even at temperature 0; the count bounds
    and ``no_splits_near`` keep the gate strict on everything else.
    """
    splits = result["topic_splits"]
    times = [float(s["at_seconds"]) for s in splits]

    for planted in expect.get("splits_at", []):
        if isinstance(planted, (int, float)):
            lo = hi = float(planted)
        else:
            lo, hi = (float(x) for x in planted)
        assert any(
            lo - BOUNDARY_TOLERANCE_SECONDS <= t <= hi + BOUNDARY_TOLERANCE_SECONDS
            for t in times
        ), (
            f"{name}: no split within the planted window "
            f"[{lo}, {hi}] (±{BOUNDARY_TOLERANCE_SECONDS:.0f}s); got {times}"
        )
    for banned in expect.get("no_splits_near", []):
        offenders = [t for t in times if abs(t - banned) <= BOUNDARY_TOLERANCE_SECONDS]
        assert not offenders, f"{name}: split landed near banned {banned}: {offenders}"

    if "max_splits" in expect:
        assert len(splits) <= expect["max_splits"], (
            f"{name}: {len(splits)} splits > max {expect['max_splits']}: {times}"
        )
    if "min_splits" in expect:
        assert len(splits) >= expect["min_splits"], (
            f"{name}: {len(splits)} splits < min {expect['min_splits']}: {times}"
        )
    if expect.get("reasons_nonempty"):
        for split in splits:
            assert str(split.get("reason", "")).strip(), (
                f"{name}: empty reason in split {split}"
            )


# Even at temperature 0, llama.cpp occasionally diverges; retry a few times and
# pass on the first exact match. A persistent mismatch means the prompt or the
# model changed and the goldens must be regenerated.
MAX_ATTEMPTS = 3


@pytest.mark.parametrize("path", _fixtures(), ids=lambda p: p.stem)
def test_split_smoke(path: Path, patched_llm: str) -> None:
    data = json.loads(path.read_text())
    result = llm_mod.detect_splits(data["segments"])

    if REGEN:
        _check_invariants(data["expect"], result, path.stem)
        data["expected"] = result
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return

    for _ in range(MAX_ATTEMPTS - 1):
        if result == data["expected"]:
            break
        result = llm_mod.detect_splits(data["segments"])

    _check_invariants(data["expect"], result, path.stem)
    assert result == data["expected"], f"{path.stem}: response drifted from golden"
