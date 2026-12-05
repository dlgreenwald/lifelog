"""S1-mini client: request shape, cache, fallbacks, and the guard."""

from unittest.mock import Mock

import httpx
import pytest

import normalize as normalize_mod
from config import settings
from normalize import SYSTEM_PROMPT, Normalizer, control_line, guard_passes, is_english


@pytest.fixture(autouse=True)
def _reset_settings(monkeypatch):
    monkeypatch.setattr(settings, "s1mini_url", "http://s1mini:8080")
    monkeypatch.setattr(settings, "normalize_styling", "semi-formal")
    monkeypatch.setattr(settings, "normalize_structure", "prose")
    monkeypatch.setattr(settings, "normalize_context", "general")
    monkeypatch.setattr(settings, "normalize_timeout_s", 0.5)
    monkeypatch.setattr(settings, "guard_ratio_min", 0.45)
    monkeypatch.setattr(settings, "guard_ratio_max", 1.2)


def _post_ok(content):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
        request=httpx.Request("POST", "http://s1mini:8080/v1/chat/completions"),
    )


# ---------- language gate + URL gate ----------


def test_is_english_allows_auto_and_unknown():
    assert is_english(None) is True
    assert is_english("auto") is True
    assert is_english("en") is True
    assert is_english("en-US") is True


def test_is_english_blocks_explicit_non_english():
    assert is_english("de") is False
    assert is_english("fr") is False


def test_clean_bypasses_for_non_english(monkeypatch):
    post = Mock(side_effect=AssertionError("must not POST"))
    monkeypatch.setattr(normalize_mod.httpx, "post", post)
    assert Normalizer().clean("hallo welt", "de") == "hallo welt"


def test_clean_bypasses_when_s1mini_disabled(monkeypatch):
    monkeypatch.setattr(settings, "s1mini_url", "")
    post = Mock(side_effect=AssertionError("must not POST"))
    monkeypatch.setattr(normalize_mod.httpx, "post", post)
    assert Normalizer().clean("hello world", "en") == "hello world"


# ---------- request shape ----------


def test_clean_sends_verbatim_prompt_control_line_and_temperature(monkeypatch):
    captured = {}

    def fake_post(url, json, timeout):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return _post_ok("Hello world.")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    result = Normalizer().clean("hello world", "en")
    assert result == "Hello world."
    assert captured["url"] == "http://s1mini:8080/v1/chat/completions"
    assert captured["timeout"] == 0.5
    messages = captured["json"]["messages"]
    assert messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert SYSTEM_PROMPT == (
        "You are a text normalizer for speech-to-text transcripts. The input begins "
        "with a control line specifying the styling, structure, and context settings; "
        "clean the transcript to match those settings and output only the cleaned text."
    )
    assert messages[1]["content"] == (
        "[Styling: semi-formal] [Structure: prose] [Context: general]\nhello world"
    )
    assert captured["json"]["temperature"] == 0


def test_control_line_follows_settings():
    assert (
        control_line() == "[Styling: semi-formal] [Structure: prose] [Context: general]"
    )


# ---------- cache + fallbacks ----------


def test_clean_is_content_keyed_cached(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append(json)
        raw = json["messages"][1]["content"].split("\n", 1)[1]
        return _post_ok(raw.title() + ".")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    normalizer = Normalizer()
    assert normalizer.clean("hello world", "en") == "Hello World."
    assert normalizer.clean("hello world", "en") == "Hello World."
    assert len(calls) == 1
    # Different content is a different cache key.
    assert normalizer.clean("other text", "en") == "Other Text."
    assert len(calls) == 2


def test_clean_falls_back_to_raw_on_timeout(monkeypatch):
    def fake_post(url, json, timeout):
        raise httpx.TimeoutException("timed out")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    assert Normalizer().clean("hello world", "en") == "hello world"


def test_clean_falls_back_to_raw_on_http_error(monkeypatch):
    def fake_post(url, json, timeout):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    assert Normalizer().clean("hello world", "en") == "hello world"


def test_clean_falls_back_to_raw_on_http_status_error(monkeypatch):
    def fake_post(url, json, timeout):
        return httpx.Response(
            500,
            json={"error": "boom"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    assert Normalizer().clean("hello world", "en") == "hello world"


def test_empty_output_is_valid_for_filler_only_turn(monkeypatch):
    monkeypatch.setattr(
        normalize_mod.httpx, "post", lambda url, json, timeout: _post_ok("")
    )
    assert Normalizer().clean("um uh um", "en") == ""


# ---------- guard: protected tokens ----------


def test_guard_fails_when_digit_token_dropped():
    assert guard_passes("call me at 3 pm", "call me at pm") is False


def test_guard_passes_when_digits_survive():
    assert guard_passes("call me at 3 pm", "Call me at 3 pm") is True


def test_guard_fails_when_capitalized_non_filler_lowercased():
    assert guard_passes("meet Sarah tomorrow", "meet sarah tomorrow") is False


def test_guard_passes_when_capitalized_non_filler_kept():
    assert guard_passes("meet Sarah tomorrow", "Meet Sarah tomorrow") is True


def test_guard_ignores_capitalized_fillers():
    assert guard_passes("Um hello there", "um hello there") is True


def test_guard_fails_when_negation_dropped():
    assert guard_passes("i do not like it", "i do like it") is False


def test_guard_fails_when_contraction_negation_dropped():
    assert guard_passes("i can't come", "i can come") is False


def test_guard_passes_when_negations_survive():
    assert guard_passes("i can't come", "I can't come.") is True


def test_guard_ratio_band():
    # ratio 0.5/8 ≈ 0.06 < 0.45 → fail
    assert guard_passes("one two three four five six seven eight", "one") is False
    # ratio 9/8 > 1.2 → fail (over-expansion)
    assert (
        guard_passes("hello world", "hello there big wide wonderful world today yes")
        is False
    )
    # ratio 2/2 = 1.0 → pass
    assert guard_passes("hello world", "Hello, world!") is True


def test_guard_empty_raw_always_passes():
    assert guard_passes("", "") is True


def test_guard_empty_cleaned_with_protected_content_fails():
    assert guard_passes("send 3 reports", "") is False


def test_guard_empty_cleaned_without_protected_content_passes():
    assert guard_passes("um uh", "") is True


# ---------- guard firing-rate accounting ----------


def test_guard_firing_rate_is_logged(monkeypatch):
    events = []

    def fake_post(url, json, timeout):
        # Drops the digit every time → guard fires.
        return _post_ok("call me at pm")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    monkeypatch.setattr(
        normalize_mod.logger, "info", lambda event, **kw: events.append((event, kw))
    )
    normalizer = Normalizer()
    assert normalizer.clean("call me at 3", "en") == "call me at 3"
    assert normalizer.clean("call me at 4", "en") == "call me at 4"
    assert len(events) == 2
    event, payload = events[-1]
    assert event == "normalize_guard_fired"
    assert payload["fired"] == 2
    assert payload["checked"] == 2
    assert payload["rate"] == 1.0


def test_guard_pass_cleaned_text_is_cached(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append(json)
        return _post_ok("Call me at 3 pm")

    monkeypatch.setattr(normalize_mod.httpx, "post", fake_post)
    normalizer = Normalizer()
    assert normalizer.clean("call me at 3 pm", "en") == "Call me at 3 pm"
    assert normalizer.clean("call me at 3 pm", "en") == "Call me at 3 pm"
    assert len(calls) == 1
