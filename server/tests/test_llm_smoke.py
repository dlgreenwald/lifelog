"""Golden smoke tests for ``summarize_partition`` against the live LLM (#159).

These tests call the real Ollama endpoint (temperature 0, deterministic) and
compare the full normalized response against a checked-in golden. They are
skipped unless ``LLM_SMOKE=1`` so CI and offline runs stay green.

Fixture methodology (#159): each conversation is authored around a set of
*expected* decisions/todos — the transcript is generated to contain explicit
decision and action language — plus alignment invariants (``expect``). On a
golden-regeneration run the response is accepted as the new ``expected`` only
after the invariants pass, so a hallucinated response can never be pinned:

    LLM_SMOKE=1 LLM_SMOKE_REGEN=1 server/.venv/bin/python -m pytest tests/test_llm_smoke.py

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

DATA_DIR = Path(__file__).parent / "data" / "llm_smoke"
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
    """Alignment gate: the response must match what the conversation planted."""
    if "category" in expect:
        assert result["category"] == expect["category"], (
            f"{name}: category {result['category']!r}"
        )

    summary = result["summary"].lower()
    for frag in expect.get("summary_mentions", []):
        assert frag in summary, (
            f"{name}: summary missing {frag!r}: {result['summary']!r}"
        )
    for frag in expect.get("summary_avoids", []):
        assert frag not in summary, (
            f"{name}: summary hallucinated {frag!r}: {result['summary']!r}"
        )

    todo_tasks = [t.get("task", "").lower() for t in result["todos"]]
    decision_texts = [d.get("decision", "").lower() for d in result["decisions"]]

    for frag in expect.get("todos_contain", []):
        assert any(frag in t for t in todo_tasks), (
            f"{name}: todos missing {frag!r}: {todo_tasks}"
        )
    for frag in expect.get("todos_avoid", []):
        assert all(frag not in t for t in todo_tasks), (
            f"{name}: hallucinated todo {frag!r}: {todo_tasks}"
        )
    for frag in expect.get("decisions_contain", []):
        assert any(frag in d for d in decision_texts), (
            f"{name}: decisions missing {frag!r}: {decision_texts}"
        )
    for frag in expect.get("decisions_avoid", []):
        assert all(frag not in d for d in decision_texts), (
            f"{name}: hallucinated decision {frag!r}: {decision_texts}"
        )

    if "max_todos" in expect:
        assert len(result["todos"]) <= expect["max_todos"], f"{name}: too many todos"
    if "max_decisions" in expect:
        assert len(result["decisions"]) <= expect["max_decisions"], (
            f"{name}: too many decisions"
        )


# Even at temperature 0, llama.cpp occasionally diverges (batching-level
# nondeterminism, observed ~1 run in 3 on one fixture). Retry a few times and
# pass on the first exact match; a persistent mismatch means the prompt or
# model changed and the goldens must be regenerated.
MAX_ATTEMPTS = 3


@pytest.mark.parametrize("path", _fixtures(), ids=lambda p: p.stem)
def test_partition_smoke(path: Path, patched_llm: str) -> None:
    data = json.loads(path.read_text())
    result = llm_mod.summarize_partition(data["segments"], llm_context="")

    if REGEN:
        _check_invariants(data["expect"], result, path.stem)
        data["expected"] = result
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return

    for _ in range(MAX_ATTEMPTS - 1):
        if result == data["expected"]:
            break
        result = llm_mod.summarize_partition(data["segments"], llm_context="")

    _check_invariants(data["expect"], result, path.stem)
    assert result == data["expected"], f"{path.stem}: response drifted from golden"
