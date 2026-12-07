"""Stage M: meaningfulness classifier (#159).

Decides whether a partition's speech is a real conversation or drifting
ambient pickup, BEFORE Pass 2 spends a summarization call on it. Calibrated
against user verdicts on the Dec 6/7 corpus (scripts/meaningfulness_harness.py
is the prototype workflow).

The verdict is NOT a vibes score: the LLM counts conservatively-defined
features (exchanges, uptake exchanges, new information bits) and mechanical
gates combine them with computed speech density. Classification is fully
reversible — the transcript and audio stay on the recording regardless.

Mechanical gates (evaluated even when the LLM call fails):
1. total speech < AMBIENT_MIN_TOTAL_SPEECH_SECONDS
2. speech density < AMBIENT_MAX_DENSITY (drifting pickup)
3. uptake_exchanges < 2 AND new_information_bits < 2 (LLM features)
4. LLM verdict "not_meaningful"

Fail-open: an LLM error or malformed output skips gates 3-4 (data-preserving);
gates 1-2 still apply.
"""

import json
import logging

from lifelog.pipeline.llm import _speech_density_marker, client, settings

logger = logging.getLogger("lifelog.meaningfulness")

STAGE_M_PROMPT = """\
You are a life journal assistant deciding whether a recorded audio partition \
contains a real, meaningful conversation or merely drifting ambient pickup. \
Judge ONLY what the transcript shows — never assume context from outside it.

Above the transcript you are given a computed marker: "[speech density: Xs of \
speech across a Ys span (Z% of the time)]". It is measured evidence of how \
much of the recording actually contains speech; use it, do not re-estimate it.

=== DEFINITIONS (count conservatively) ===

- An EXCHANGE is a turn that follows a different speaker's turn AND relates to \
  it — answers it, responds to it, or continues its specific point. Turns that \
  merely co-occur without any visible relation are NOT an exchange.
- An UPTAKE EXCHANGE is an exchange where the responding turn demonstrably \
  uses information from the previous turn: answers a "when/what/who/why", \
  confirms or denies a claim, corrects it, or continues its specific topic \
  with new words. Generic backchannels ("Okay.", "Yeah.", "Thank you.") are \
  never uptake.
- A NEW INFORMATION BIT is a distinct fact, plan, decision, name, place, time, \
  or request actually stated in the transcript. Greetings, fillers, \
  backchannels, and repetitions do not count. If a statement is too garbled to \
  recover its content, it is not a bit.
- ONE-SIDED means a single speaker addressing no one in particular.

If you cannot point to the specific words that connect two turns, it is not \
an exchange.

=== VERDICT ===

Answer "not_meaningful" when ANY of these hold:
- fewer than 2 uptake exchanges AND fewer than 2 new information bits;
- the flow is "disconnected";
- the density marker shows the recording is mostly silence (under ~15% of the \
  time contains speech);
- the content is one-sided remarks addressed to no one, or fragments of other \
  people's conversations drifting in and out.

Answer "meaningful" when ANY of these hold:
- at least 2 uptake exchanges between speakers;
- a multi-turn exchange between two speakers where the responses use what was \
  said;
- a single speaker developing one topic across several statements with at \
  least 2 new information bits (a journal note or dictation).

=== OUTPUT ===

Return JSON with exactly these keys:

{
  "participants": 0,
  "exchanges": 0,
  "uptake_exchanges": 0,
  "new_information_bits": 0,
  "flow": "responsive",
  "verdict": "meaningful",
  "reason": "one sentence citing specific transcript words"
}

---
SPEECH DENSITY:
{density}

---
TRANSCRIPT:
{transcript}"""

# Mechanical gates — calibrated on the Dec 6/7 labeled corpus (2026-12-07).
AMBIENT_MIN_TOTAL_SPEECH_SECONDS = 10.0
AMBIENT_MAX_DENSITY = 0.15
MIN_UPTAKE_EXCHANGES = 2
MIN_INFORMATION_BITS = 2


def _format_transcript(segments: list[dict]) -> str:
    return "\n".join(
        f"[{float(s.get('start', 0)):.1f}s] {s.get('name', s.get('speaker', ''))}: "
        f"{s.get('text', '')}"
        for s in segments
    )


def score_meaningfulness(segments: list[dict], llm_context: str = "") -> dict:
    """LLM feature extraction for Stage M. Fail-open: on any error the
    features come back unknown and only the mechanical gates decide."""
    starts = [float(s.get("start", 0)) for s in segments]
    ends = [float(s.get("end", 0)) for s in segments]
    span = max(ends) - min(starts) if segments else 0.0
    speech = sum(e - s for s, e in zip(starts, ends))
    density = speech / span if span > 0 else 0.0
    marker = _speech_density_marker(segments)
    prompt = STAGE_M_PROMPT.replace("{density}", marker).replace(
        "{transcript}", _format_transcript(segments)
    )
    if llm_context:
        prompt += f"\n\n---\nUSER CONTEXT:\n{llm_context}"
    try:
        response = client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You classify whether recorded speech is a real "
                        "conversation or ambient pickup. Count conservatively "
                        "and cite transcript words."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
            temperature=0,
        )
        out = json.loads(response.choices[0].message.content)
    except Exception:
        logger.exception("meaningfulness_scoring_failed")
        out = {}
    return {
        "exchanges": _as_int(out.get("exchanges")),
        "uptake_exchanges": _as_int(out.get("uptake_exchanges")),
        "new_information_bits": _as_int(out.get("new_information_bits")),
        "flow": out.get("flow") if isinstance(out.get("flow"), str) else None,
        "verdict": out.get("verdict") if isinstance(out.get("verdict"), str) else None,
        "reason": out.get("reason") if isinstance(out.get("reason"), str) else None,
        "speech_seconds": speech,
        "span_seconds": span,
        "density": density,
    }


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def classify_meaningfulness(segments: list[dict], llm_context: str = "") -> dict:
    """Stage M decision: mechanical gates + LLM verdict.

    Returns ``{"meaningful": bool, "gates": [fired gate reasons], ...features}``.
    """
    features = score_meaningfulness(segments, llm_context)
    gates: list[str] = []
    if features["speech_seconds"] < AMBIENT_MIN_TOTAL_SPEECH_SECONDS:
        gates.append("total_speech_under_10s")
    if features["span_seconds"] > 0 and features["density"] < AMBIENT_MAX_DENSITY:
        gates.append("speech_density_under_15pct")
    uptake = features["uptake_exchanges"]
    bits = features["new_information_bits"]
    if (
        uptake is not None
        and bits is not None
        and uptake < MIN_UPTAKE_EXCHANGES
        and bits < MIN_INFORMATION_BITS
    ):
        gates.append("uptake_and_bits_under_2")
    if features["verdict"] == "not_meaningful":
        gates.append("stage_m_verdict_not_meaningful")
    features["gates"] = gates
    features["meaningful"] = not gates
    return features
