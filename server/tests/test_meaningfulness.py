"""Stage M meaningfulness classifier tests (#159)."""

import json
from unittest.mock import MagicMock, patch

from lifelog.pipeline import meaningfulness as m


def _client_mock(responses):
    """responses: list of JSON strings OR Exception instances, consumed in order."""
    mock = MagicMock()
    effects = []
    for r in responses:
        if isinstance(r, Exception):
            effects.append(r)
        else:
            effects.append(MagicMock(choices=[MagicMock(message=MagicMock(content=r))]))
    mock.chat.completions.create.side_effect = effects
    return mock


def _segs(pairs):
    return [{"name": "A", "start": s, "end": e, "text": f"line {s}"} for s, e in pairs]


_MEANINGFUL_JSON = json.dumps(
    {
        "participants": 2,
        "exchanges": 6,
        "uptake_exchanges": 3,
        "new_information_bits": 4,
        "flow": "responsive",
        "verdict": "meaningful",
        "reason": "answers and follow-ups",
    }
)


def test_gate_total_speech_floor():
    """5s of speech across any span: junk even when the LLM is unreachable."""
    client = _client_mock([ConnectionError("ollama down")])
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 3.0), (200.0, 202.0)]))
    assert out["meaningful"] is False
    assert "total_speech_under_10s" in out["gates"]
    assert out["uptake_exchanges"] is None  # fail-open: LLM features unknown


def test_gate_density_floor():
    """20s of speech across a 200s span (10%) is drifting pickup even when
    the LLM counts uptake."""
    client = _client_mock([_MEANINGFUL_JSON])
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 10.0), (190.0, 200.0)]))
    assert out["meaningful"] is False
    assert "speech_density_under_15pct" in out["gates"]


def test_gate_uptake_and_bits_floor():
    """One exchange, no uptake, one bit: junk regardless of density."""
    client = _client_mock(
        [
            json.dumps(
                {
                    "participants": 2,
                    "exchanges": 1,
                    "uptake_exchanges": 1,
                    "new_information_bits": 1,
                    "flow": "one_sided",
                    "verdict": "meaningful",
                    "reason": "one statement",
                }
            )
        ]
    )
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 30.0), (30.0, 60.0)]))
    assert out["meaningful"] is False
    assert "uptake_and_bits_under_2" in out["gates"]


def test_gate_llm_verdict():
    """The LLM's not_meaningful verdict junk on its own."""
    client = _client_mock(
        [
            json.dumps(
                {
                    "participants": 2,
                    "exchanges": 6,
                    "uptake_exchanges": 3,
                    "new_information_bits": 4,
                    "flow": "responsive",
                    "verdict": "not_meaningful",
                    "reason": "no thread",
                }
            )
        ]
    )
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 60.0)]))
    assert out["meaningful"] is False
    assert "stage_m_verdict_not_meaningful" in out["gates"]


def test_meaningful_passes_all_gates():
    client = _client_mock([_MEANINGFUL_JSON])
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 60.0)]))
    assert out["meaningful"] is True
    assert out["gates"] == []
    assert out["uptake_exchanges"] == 3 and out["new_information_bits"] == 4


def test_fail_open_on_llm_error_keeps_dense_content():
    """LLM down + dense content: no mechanical gate fires, data is kept."""
    client = _client_mock([ConnectionError("ollama down")])
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 60.0)]))
    assert out["meaningful"] is True
    assert out["gates"] == []


def test_prompt_includes_density_marker_and_transcript():
    client = _client_mock([_MEANINGFUL_JSON])
    with patch.object(m, "client", client) as mock:
        m.classify_meaningfulness(_segs([(0.0, 5.0), (195.0, 200.0)]))
    user_msg = mock.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert (
        "[speech density: 10s of speech across a 200s span (5% of the time)]"
        in user_msg
    )
    assert "line 0" in user_msg and "line 195" in user_msg
    assert user_msg.index("[speech density") < user_msg.index("line 0")


def test_malformed_llm_output_fails_open():
    client = _client_mock(["not json at all"])
    with patch.object(m, "client", client):
        out = m.classify_meaningfulness(_segs([(0.0, 60.0)]))
    # dense content survives; gates 3-4 skipped on unknown features
    assert out["meaningful"] is True
    assert out["uptake_exchanges"] is None
