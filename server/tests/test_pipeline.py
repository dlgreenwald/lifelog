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
    """Days over the context limit are map-reduced (#159): one call per chunk
    plus a reduce call; the reduce sees the per-part digests."""
    from lifelog.pipeline.llm import DAILY_CHUNK_CHARS, summarize_day

    mock_client = MagicMock()
    responses = [json.dumps({"daily_summary": f"digest {i}"}) for i in range(1, 4)] + [
        json.dumps({"daily_summary": "final day summary"})
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(1500)]
    transcripts = "\n".join(lines)
    assert len(transcripts) > 2 * DAILY_CHUNK_CHARS

    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day(transcripts)

    assert result == {"daily_summary": "final day summary"}
    assert mock_client.chat.completions.create.call_count == 4
    reduce_msg = mock_client.chat.completions.create.call_args_list[-1].kwargs[
        "messages"
    ][1]["content"]
    assert "digest 1" in reduce_msg and "digest 3" in reduce_msg
    assert "Part 1" in reduce_msg
    # every map call's prompt stays under the chunk budget
    for call in mock_client.chat.completions.create.call_args_list[:3]:
        assert len(call.kwargs["messages"][1]["content"]) <= DAILY_CHUNK_CHARS + 2000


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
    "Personal": …}); the chunked path must serialize, not crash (#159)."""
    from lifelog.pipeline.llm import DAILY_CHUNK_CHARS, summarize_day

    mock_client = MagicMock()
    responses = [
        json.dumps({"daily_summary": {"Work": "w", "Personal": "p"}}),
        json.dumps({"daily_summary": "digest 2"}),
        json.dumps({"daily_summary": "digest 3"}),
        json.dumps({"daily_summary": "final"}),
    ]
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[MagicMock(message=MagicMock(content=c))]) for c in responses
    ]
    lines = [f"[{i}.0s] Alice: line {i} " + "x" * 40 for i in range(1500)]
    with patch("lifelog.pipeline.llm.client", mock_client):
        result = summarize_day("\n".join(lines))

    assert result == {"daily_summary": "final"}
    reduce_msg = mock_client.chat.completions.create.call_args_list[-1].kwargs[
        "messages"
    ][1]["content"]
    assert '"Work": "w"' in reduce_msg and "digest 3" in reduce_msg
    assert (
        len(
            mock_client.chat.completions.create.call_args_list[-1].kwargs["messages"][
                1
            ]["content"]
        )
        <= DAILY_CHUNK_CHARS
    )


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
