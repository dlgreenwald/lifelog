"""Mock integration tests for speaker and LLM pipeline clients."""

import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_resolve_speaker_client():
    """resolve_speaker() posts user_id + base64 audio to /resolve (#162 contract)."""
    from lifelog.pipeline.speaker_client import resolve_speaker

    mock_response = MagicMock()
    mock_response.json.return_value = {
        "matched": True,
        "created": False,
        "speaker_id": 7,
        "name": "Alice",
        "similarity": 0.9,
    }
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "lifelog.pipeline.speaker_client.httpx.AsyncClient",
        return_value=mock_client,
    ):
        result = await resolve_speaker(
            user_id=1,
            audio_b64=[
                base64.b64encode(b"audio-one").decode(),
                base64.b64encode(b"audio-two").decode(),
            ],
            weight=30.0,
            enroll_eligible=True,
        )

    url = mock_client.post.call_args.args[0]
    assert url.endswith("/resolve")
    request_json = mock_client.post.call_args.kwargs["json"]
    assert request_json["user_id"] == 1
    assert request_json["audio_b64"] == [
        base64.b64encode(b"audio-one").decode(),
        base64.b64encode(b"audio-two").decode(),
    ]
    assert request_json["weight"] == 30.0
    assert request_json["enroll_eligible"] is True
    assert result["speaker_id"] == 7
    assert result["matched"] is True


@pytest.mark.asyncio
async def test_resolve_speaker_400_maps_to_no_match():
    """A 400 (no valid audio) is a no-match, not an error (#161)."""
    from lifelog.pipeline.speaker_client import resolve_speaker

    mock_response = MagicMock()
    mock_response.status_code = 400
    mock_response.text = '{"detail":"no valid audio"}'
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "lifelog.pipeline.speaker_client.httpx.AsyncClient",
        return_value=mock_client,
    ):
        result = await resolve_speaker(
            user_id=1, audio_b64=["zzz"], weight=1.0, enroll_eligible=False
        )
    assert result == {"matched": False, "created": False}


def test_summarize():
    """summarize() formats transcript, calls OpenAI, returns parsed JSON."""
    from lifelog.pipeline.llm import summarize

    mock_choice = MagicMock()
    mock_choice.message.content = json.dumps(
        {
            "category": "work",
            "summary": "Test summary",
            "conversation_changes": [],
            "decisions": [
                {
                    "decision": "Go with plan A",
                    "made_by": "Alice",
                    "context": "Discussed options",
                }
            ],
            "todos": [
                {
                    "task": "Buy groceries",
                    "owner": "Bob",
                    "due": None,
                    "priority": "medium",
                }
            ],
            "calendar": [],
            "notes": ["Important note"],
        }
    )
    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = mock_response
    segments = [
        {"name": "Alice", "start": 0.0, "text": "Let's go with plan A"},
        {"name": "Bob", "start": 2.0, "text": "Sounds good, I'll buy groceries"},
    ]

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize(segments)

    assert result["category"] == "work"
    assert result["summary"] == "Test summary"
    assert len(result["decisions"]) == 1
    assert result["decisions"][0]["decision"] == "Go with plan A"
    assert len(result["todos"]) == 1
    assert result["todos"][0]["task"] == "Buy groceries"
    messages = mock_client.chat.completions.create.call_args.kwargs["messages"]
    user_msg = messages[1]["content"]
    assert "Alice" in user_msg


def test_summarize_injects_speech_density_marker():
    """The partition prompt carries real computed density evidence above the
    transcript (#159) — the Speech-density rule references it."""
    from lifelog.pipeline.llm import summarize

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=json.dumps(
                        {
                            "category": "personal",
                            "summary": "s",
                            "long_summary": "",
                            "decisions": [],
                            "todos": [],
                            "calendar": [],
                            "notes": [],
                            "conversation_changes": [],
                        }
                    )
                )
            )
        ]
    )
    # 10s of speech spread across a 400s span → 2.5%
    segments = [
        {"name": "A", "start": 0.0, "end": 5.0, "text": "hello"},
        {"name": "A", "start": 395.0, "end": 400.0, "text": "bye"},
    ]

    with patch("lifelog.pipeline.llm.client", mock_client):
        summarize(segments)

    user_msg = mock_client.chat.completions.create.call_args.kwargs["messages"][1][
        "content"
    ]
    assert (
        "[speech density: 10s of speech across a 400s span (2% of the time)]"
        in user_msg
    )
    assert user_msg.index("[speech density") < user_msg.index("hello")


def test_summarize_with_context():
    """summarize() includes llm_context in the prompt sent to the LLM."""
    from lifelog.pipeline.llm import summarize

    mock_choice = MagicMock()
    mock_choice.message.content = json.dumps(
        {
            "category": "work",
            "summary": "Test summary",
            "conversation_changes": [],
            "decisions": [],
            "todos": [],
            "calendar": [],
            "notes": [],
        }
    )
    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = mock_response
    segments = [
        {"name": "Alice", "start": 0.0, "text": "Let's discuss the project."},
    ]
    llm_context = "I work as a developer and my colleague is Alice."

    with patch("lifelog.pipeline.llm.client", mock_client):
        summarize(segments, llm_context=llm_context)

    messages = mock_client.chat.completions.create.call_args.kwargs["messages"]
    user_msg = messages[1]["content"]
    assert "USER CONTEXT:" in user_msg
    assert llm_context in user_msg
    assert "Alice" in user_msg
    assert "[0.0s]" in user_msg


def test_format_transcript_missing_keys():
    """Malformed segments don't raise KeyError (#113)."""
    from lifelog.pipeline.llm import _format_transcript

    out = _format_transcript(
        [
            {"text": "hello", "start": 0.0},
            {"name": "Alice", "start": 1.0},
            {},
        ]
    )
    assert "hello" in out
    assert "Alice" in out


def test_summarize_day_single_call_under_chunk_limit():
    """Small days hit the LLM exactly once."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(message=MagicMock(content=json.dumps({"daily_summary": "day"})))
        ]
    )
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("[0.0s] Alice: hello")

    assert result == {"daily_summary": "day"}
    assert mock_client.chat.completions.create.call_count == 1


def test_summarize_day_chunks_large_input():
    """Days over the context limit are map-reduced (#159): one call per chunk,
    then one focused reduce call PER SECTION — the Work reduce sees only Work
    notes, so one section's content cannot be dropped by a mixed reduce."""
    from lifelog.pipeline.llm import DAILY_CHUNK_CHARS, summarize_day

    mock_client = MagicMock()
    map_responses = [
        json.dumps(
            {
                "daily_summary": {
                    "Work": "work digest 1",
                    "Personal": "No personal conversations recorded today.",
                }
            }
        ),
        json.dumps(
            {
                "daily_summary": {
                    "Work": "No work conversations recorded today.",
                    "Personal": "personal digest 2",
                }
            }
        ),
    ]
    section_responses = [
        json.dumps({"summary": "merged work summary"}),
        json.dumps({"summary": "merged personal summary"}),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))])
        for c in map_responses + section_responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(1150)]
    transcripts = "\n".join(lines)
    assert len(transcripts) > DAILY_CHUNK_CHARS  # forces >1 chunk

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day(transcripts)

    # map calls (one per chunk) + one reduce per section
    assert mock_client.chat.completions.create.call_count == 4
    assert result["daily_summary"]["Work"] == "merged work summary"
    assert result["daily_summary"]["Personal"] == "merged personal summary"

    work_msg = mock_client.chat.completions.create.call_args_list[2].kwargs["messages"][
        1
    ]["content"]
    personal_msg = mock_client.chat.completions.create.call_args_list[3].kwargs[
        "messages"
    ][1]["content"]
    # Work reduce sees only work notes — personal noise excluded and vice versa
    assert "work digest 1" in work_msg
    assert "personal digest" not in work_msg
    assert "personal digest 2" in personal_msg and "work digest" not in personal_msg
    # placeholder "No X conversations recorded today" notes are excluded
    assert "No personal conversations recorded today." not in work_msg
    assert "No work conversations recorded today." not in personal_msg
    # every map call's prompt stays under the chunk budget
    for call in mock_client.chat.completions.create.call_args_list[:2]:
        assert len(call.kwargs["messages"][1]["content"]) <= DAILY_CHUNK_CHARS + 2000


def test_summarize_day_section_reduce_fails_open():
    """A section reduce failure concatenates that section's notes rather than
    dropping the section (observed defect: personal content vanished)."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    map_responses = [
        json.dumps(
            {"daily_summary": {"Work": "work notes", "Personal": "personal notes"}}
        ),
        json.dumps(
            {"daily_summary": {"Work": "more work", "Personal": "more personal"}}
        ),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))])
        for c in map_responses
    ] + [
        Exception("llm down"),
        MagicMock(
            choices=[
                MagicMock(message=MagicMock(content='{"summary": "merged personal"}'))
            ]
        ),
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(1150)]

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("\n".join(lines))

    assert result["daily_summary"]["Work"] == "work notes more work"
    assert result["daily_summary"]["Personal"] == "merged personal"


def test_daily_chunks_respects_line_boundaries():
    from lifelog.pipeline.llm import DAILY_CHUNK_CHARS, _daily_chunks

    line = "a" * 100
    transcripts = "\n".join([line] * 1000)
    chunks = _daily_chunks(transcripts)
    assert len(chunks) > 1
    for chunk in chunks:
        assert (
            len(chunk) <= DAILY_CHUNK_CHARS + 101
        )  # one line over is impossible; allow the last
    assert "\n".join(chunks) == transcripts  # lossless


def test_summarize_day_tolerates_object_digests():
    """The model sometimes returns daily_summary as an object ({"Work": …,
    "Personal": …}); the chunked path must serialize, not crash (#159), and
    the per-section reduce must still merge that content."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    responses = [
        json.dumps({"daily_summary": {"Work": "w", "Personal": "p"}}),
        json.dumps({"daily_summary": {"Work": "w2", "Personal": "p2"}}),
        json.dumps({"summary": "merged w"}),
        json.dumps({"summary": "merged p"}),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(1150)]
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("\n".join(lines))

    assert result["daily_summary"]["Work"] == "merged w"
    assert result["daily_summary"]["Personal"] == "merged p"
    work_msg = mock_client.chat.completions.create.call_args_list[2].kwargs["messages"][
        1
    ]["content"]
    # the Work reduce sees the Work VALUES from both object digests
    assert "w" in work_msg.split("NOTES:")[1] and "w2" in work_msg.split("NOTES:")[1]
    assert "Personal NOTES" not in work_msg


def test_summarize_day_object_daily_summary_single_chunk_passthrough():
    """A single-chunk day keeps whatever shape the model returned."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(content=json.dumps({"daily_summary": {"Work": "w"}}))
            )
        ]
    )
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("[0.0s] Alice: hello")

    assert result == {"daily_summary": {"Work": "w"}}


def test_language_guard_retries_mixed_script_summary():
    """A Latin transcript whose summary drifted into another script gets ONE
    corrective retry; the clean retry is the result (#159 follow-up)."""
    from lifelog.pipeline.llm import summarize

    mock_client = MagicMock()
    responses = [
        json.dumps(
            {
                "category": "personal",
                "summary": "They argue about privacy泄露了.",
                "long_summary": "",
                "decisions": [],
                "todos": [],
                "calendar": [],
                "notes": [],
                "conversation_changes": [],
            }
        ),
        json.dumps(
            {
                "summary": "They argue about privacy.",
                "long_summary": "A short argument about privacy.",
            }
        ),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    segments = [{"name": "A", "start": 0.0, "end": 3.0, "text": "We have your number."}]

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize(segments)

    assert result["summary"] == "They argue about privacy."
    assert "泄露" not in json.dumps(result, ensure_ascii=False)
    assert mock_client.chat.completions.create.call_count == 2
    retry_msg = mock_client.chat.completions.create.call_args_list[1].kwargs[
        "messages"
    ][1]["content"]
    assert "same language" in retry_msg and "summary" in retry_msg


def test_language_guard_skips_clean_summary():
    """A clean summary triggers no corrective call."""
    from lifelog.pipeline.llm import summarize

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=json.dumps(
                        {
                            "category": "personal",
                            "summary": "They argue about privacy.",
                            "long_summary": "",
                            "decisions": [],
                            "todos": [],
                            "calendar": [],
                            "notes": [],
                            "conversation_changes": [],
                        }
                    )
                )
            )
        ]
    )
    segments = [{"name": "A", "start": 0.0, "end": 3.0, "text": "We have your number."}]

    with patch("lifelog.pipeline.llm.client", mock_client):
        summarize(segments)

    assert mock_client.chat.completions.create.call_count == 1


def test_language_guard_fails_open_on_non_latin_transcript():
    """A CJK transcript with a CJK summary is judged in its own script — no
    retry, so non-English conversations need no special handling."""
    from lifelog.pipeline.llm import summarize

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=json.dumps(
                        {
                            "category": "personal",
                            "summary": "他们讨论了隐私问题。",
                            "long_summary": "",
                            "decisions": [],
                            "todos": [],
                            "calendar": [],
                            "notes": [],
                            "conversation_changes": [],
                        }
                    )
                )
            )
        ]
    )
    segments = [{"name": "A", "start": 0.0, "end": 3.0, "text": "我们讨论了隐私。"}]

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize(segments)

    assert result["summary"] == "他们讨论了隐私问题。"
    assert mock_client.chat.completions.create.call_count == 1


def test_language_guard_retries_mixed_daily_summary():
    """The daily roll-up has the same guard."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    responses = [
        json.dumps(
            {
                "daily_summary": {
                    "Work": "No work conversations.",
                    "Personal": "家庭活动讨论了 privacy 泄露了。",
                }
            }
        ),
        json.dumps(
            {
                "daily_summary": {
                    "Work": "No work conversations.",
                    "Personal": "Family activities discussed.",
                }
            }
        ),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("[0.0s] A: hello there friend")

    assert "泄露" not in json.dumps(result, ensure_ascii=False)
    assert mock_client.chat.completions.create.call_count == 2


def test_normalize_category_coerces_enum_drift():
    """LLM category output is whitelisted; typos map to not_meaningful (#88)."""
    from lifelog.worker import _normalize_category

    assert _normalize_category("Work") == "work"
    assert _normalize_category(" personal ") == "personal"
    assert _normalize_category("not_meaningful") == "not_meaningful"
    assert _normalize_category("transcription_failed") == "transcription_failed"
    # The historical pollution: LLM typo stored verbatim before validation
    assert _normalize_category("not_meanful") == "not_meaningful"
    assert _normalize_category("OffLine") == "not_meaningful"
    assert _normalize_category(None) == "not_meaningful"
    assert _normalize_category(["work"]) == "work"


def test_normalise_summary_validates_category():
    from lifelog.worker import _normalise_summary

    result = _normalise_summary({"summary": "s", "category": "not_meanful"})
    assert result["category"] == "not_meaningful"


def test_parse_section_digests_filters_placeholder_wording_variants():
    """Placeholder sentences arrive in wording variants ("No work
    conversations recorded today.", "No specific work-related conversations
    were recorded today."); all of them must be excluded from reduce notes,
    while real content passes through."""
    import json as _json

    from lifelog.pipeline.llm import _parse_section_digests

    digests = [
        _json.dumps(
            {
                "Work": "No specific work-related conversations were recorded today.",
                "Personal": "family dinner",
            }
        ),
        _json.dumps(
            {
                "Work": "database access discussion",
                "Personal": "No personal conversations recorded today.",
            }
        ),
        _json.dumps(
            {
                "Work": "migration planning",
                "Personal": "No {section} conversations recorded today.",
            }
        ),
    ]
    notes = _parse_section_digests(digests)
    assert notes["Work"] == ["database access discussion", "migration planning"]
    assert notes["Personal"] == ["family dinner"]


def test_section_reduce_coerces_nested_summary_shapes():
    """The model sometimes nests the summary ({"summary": {"notes": [...]}})
    — the section reduce must emit prose, not raw JSON."""
    from lifelog.pipeline.llm import _coerce_summary_text

    assert (
        _coerce_summary_text({"notes": ["note one", "note two"]}) == "note one note two"
    )
    assert _coerce_summary_text({"summary": "plain text"}) == "plain text"
    assert _coerce_summary_text(["a", {"text": "b"}]) == "a b"
    assert _coerce_summary_text("already prose") == "already prose"
    assert _coerce_summary_text(None) == ""


def test_summarize_day_section_hint_rescues_unparseable_digests():
    """Single-category bucket (worker two-pass): hinted buckets ALWAYS run
    the chunked path (a one-shot call over the bucket produced degenerate
    output), and when map digests don't parse into per-section notes the
    hint attributes ALL usable digests to that section instead of writing a
    misleading placeholder."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    responses = [
        json.dumps({"summary": "No conversations"}),  # map 1: degenerate
        json.dumps({"summary": "evening notes"}),  # map 2: real content
        json.dumps({"summary": "merged personal"}),  # section reduce
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(550)]
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("\n".join(lines), section_hint="personal")

    # 1-chunk bucket forced into 2 half-chunks: 2 maps + 1 section reduce
    assert mock_client.chat.completions.create.call_count == 3
    assert result["daily_summary"]["Work"] == "No Work conversations recorded today."
    assert result["daily_summary"]["Personal"] == "merged personal"


def test_summarize_day_degenerate_reduce_fails_open_to_notes():
    """A degenerate reduce ("No conversations" despite 30k of notes) is
    replaced with the notes themselves."""
    from lifelog.pipeline.llm import summarize_day

    mock_client = MagicMock()
    responses = [
        json.dumps({"summary": "medical appointments all afternoon"}),
        json.dumps({"summary": "No conversations"}),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(550)]
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("\n".join(lines), section_hint="personal")

    assert result["daily_summary"]["Personal"] == "medical appointments all afternoon"


def test_degenerate_summary_detector():
    from lifelog.pipeline.llm import _degenerate_summary

    assert _degenerate_summary("No conversations")
    assert _degenerate_summary("No summary available")
    assert _degenerate_summary("Nothing to report")
    assert _degenerate_summary("")  # empty reduce with real notes = failed
    # terse-but-real merges are NOT degenerate
    assert not _degenerate_summary("merged personal")
    assert not _degenerate_summary("A full paragraph of real content about the day.")


def test_summarize_day_short_generates_topic_overview():
    from lifelog.pipeline.llm import summarize_day_short

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=json.dumps(
                        {
                            "summary": "Roadmap planning at work; family health discussions and tree decorating at home."
                        }
                    )
                )
            )
        ]
    )
    with patch("lifelog.pipeline.llm.client", mock_client):
        short = summarize_day_short(
            {"Work": "roadmap planning", "Personal": "family health, tree decorating"}
        )
    assert "Roadmap planning" in short
    # the prompt carries both sections and the 1-3 sentence / 200-word goal
    prompt = mock_client.chat.completions.create.call_args.kwargs["messages"][1][
        "content"
    ]
    assert "1-3 sentences" in prompt and "200 words" in prompt
    assert "roadmap planning" in prompt and "family health" in prompt


def test_summarize_day_short_skips_llm_when_no_content():
    """All-placeholder sections → no LLM call, empty short (tooltip falls
    back to its no-summary text)."""
    from lifelog.pipeline.llm import summarize_day_short

    mock_client = MagicMock()
    with patch("lifelog.pipeline.llm.client", mock_client):
        short = summarize_day_short(
            {
                "Work": "No Work conversations recorded today.",
                "Personal": "No personal conversations recorded today.",
            }
        )
    assert short == ""
    mock_client.chat.completions.create.assert_not_called()


def test_summarize_day_short_degenerate_output_returns_empty():
    from lifelog.pipeline.llm import summarize_day_short

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(content=json.dumps({"summary": "No conversations"}))
            )
        ]
    )
    with patch("lifelog.pipeline.llm.client", mock_client):
        short = summarize_day_short({"Work": "real work content"})
    assert short == ""


def test_summarize_day_short_ignores_skip_notices():
    """Skip notices ("Personal summary skipped — oversized transcript.") are
    not summarizable content — feeding them to the model produced bracketed
    template text (2026-12-08)."""
    from lifelog.pipeline.llm import summarize_day_short

    mock_client = MagicMock()
    with patch("lifelog.pipeline.llm.client", mock_client):
        short = summarize_day_short(
            {
                "Work": "No Work conversations recorded today.",
                "Personal": "Personal summary skipped — oversized transcript.",
            }
        )
    assert short == ""
    mock_client.chat.completions.create.assert_not_called()
