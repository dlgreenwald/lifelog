"""S1-mini text normalization and the protected-token guard (full service).

S1-mini (superwhisper/s1-mini-GGUF) is an English-only 0.6B text normalizer
served by llama.cpp. Every request must carry the verbatim published system
prompt and a control line — skipping either garbles output — and always
greedy decoding (``temperature: 0``). Filler-only turns legitimately
normalize to an empty string, which is a valid result, not an error.

The guard protects against the normalizer dropping information: any
digit-bearing token, capitalized non-filler word, and negation from the raw
text must survive into the cleaned text, and the token-count ratio must
stay within the configured band; otherwise the raw text is kept. Firing
rate is logged so the eval week can quantify how often the guard engages.
"""

from __future__ import annotations

import re

import httpx
import structlog

from config import settings

logger = structlog.get_logger()

# Verbatim from the superwhisper/s1-mini model card. Do not reword: the
# system prompt and control line are part of the model's input format.
SYSTEM_PROMPT = (
    "You are a text normalizer for speech-to-text transcripts. The input "
    "begins with a control line specifying the styling, structure, and "
    "context settings; clean the transcript to match those settings and "
    "output only the cleaned text."
)

# Common spoken fillers (never count as protected content) and negations
# that must survive normalization.
FILLERS = frozenset(
    {"um", "uh", "er", "ah", "hmm", "hm", "like", "you", "know", "i", "well", "so"}
)
NEGATIONS = frozenset(
    {
        "no",
        "not",
        "never",
        "none",
        "nobody",
        "nothing",
        "nowhere",
        "neither",
        "nor",
        "cannot",
        "without",
    }
)

_TOKEN_RE = re.compile(r"\w+")


def control_line() -> str:
    """The fixed control line, built from the NORMALIZE_* settings."""
    return (
        f"[Styling: {settings.normalize_styling}] "
        f"[Structure: {settings.normalize_structure}] "
        f"[Context: {settings.normalize_context}]"
    )


def is_english(language: str | None) -> bool:
    """Language gate: normalize only English (or unknown/auto) input.

    Parakeet TDT 0.6B v3 auto-detects language and never reports it, so the
    full service only sees an explicit code when the job pinned one. For
    unknown/auto input we attempt normalization and rely on the guard's
    ratio band to fall back to raw text when the model mangles a
    non-English transcript.
    """
    if not language or language == "auto":
        return True
    return language.lower().startswith("en")


def _protected_tokens(raw_text: str) -> list[str]:
    """Tokens that must survive normalization, verbatim."""
    protected = []
    for token in raw_text.split():
        bare = re.sub(r"[^\w'\-]", "", token)
        if not bare:
            continue
        lowered = bare.lower().strip("'\u2019")
        if any(ch.isdigit() for ch in bare):
            protected.append(bare)
        elif lowered in NEGATIONS or lowered.endswith(("n't", "n\u2019t")):
            protected.append(lowered)
        elif bare[0].isupper() and lowered not in FILLERS:
            # Case-sensitive check: lowercasing a capitalized non-filler
            # word loses information the normalizer must preserve.
            protected.append(bare)
    return protected


def guard_passes(raw_text: str, cleaned: str) -> bool:
    """Protected-token survival plus the token-count ratio band."""
    raw_tokens = _TOKEN_RE.findall(raw_text)
    cleaned_tokens = _TOKEN_RE.findall(cleaned)
    if not raw_tokens:
        return True
    if not cleaned_tokens:
        # Empty output is valid exactly when nothing needed protecting:
        # filler-only turns legitimately normalize to "" (model-card
        # behaviour), but emptying a turn that carried digits/names/negations
        # is data loss.
        return not _protected_tokens(raw_text)
    ratio = len(cleaned_tokens) / len(raw_tokens)
    if not (settings.guard_ratio_min <= ratio <= settings.guard_ratio_max):
        return False
    cleaned_lower = cleaned.lower()
    cleaned_set = {t.lower() for t in cleaned_tokens}
    for token in _protected_tokens(raw_text):
        if token[0].isupper():
            # Preserve case for capitalized non-fillers.
            if token not in cleaned:
                return False
        elif token not in cleaned_lower and token not in cleaned_set:
            return False
    return True


class Normalizer:
    """S1-mini client with a content-keyed cache and raw-text fallback."""

    def __init__(self):
        self._cache: dict[str, str] = {}
        # Guard firing-rate accounting for the eval week (decision 9:
        # raw_text + guard logging retained so the trial is diagnosable).
        self._guard_checked = 0
        self._guard_fired = 0

    def _apply_guard(self, raw_text: str, cleaned: str) -> str:
        self._guard_checked += 1
        if guard_passes(raw_text, cleaned):
            return cleaned
        self._guard_fired += 1
        logger.info(
            "normalize_guard_fired",
            fired=self._guard_fired,
            checked=self._guard_checked,
            rate=round(self._guard_fired / self._guard_checked, 4),
            raw_text=raw_text[:200],
        )
        return raw_text

    def clean(self, raw_text: str, language: str | None = None) -> str:
        """Return the cleaned text for one turn, or the raw text whenever
        normalization is skipped, fails, or trips the guard."""
        if not is_english(language):
            return raw_text
        if not settings.s1mini_url:
            return raw_text
        cache_key = f"{control_line()}\n{raw_text}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return self._apply_guard(raw_text, cached)
        cleaned = self._request(cache_key)
        if cleaned is None:
            return raw_text  # timeout / HTTP / protocol failure
        result = self._apply_guard(raw_text, cleaned)
        if result == cleaned:
            self._cache[cache_key] = cleaned
        return result

    def _request(self, user_content: str) -> str | None:
        try:
            response = httpx.post(
                f"{settings.s1mini_url.rstrip('/')}/v1/chat/completions",
                json={
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_content},
                    ],
                    "temperature": 0,
                },
                timeout=settings.normalize_timeout_s,
            )
            response.raise_for_status()
            cleaned = response.json()["choices"][0]["message"]["content"]
            cleaned = str(cleaned).strip()
            # Empty output on filler-only turns is valid, not an error.
            return cleaned
        except Exception as exc:
            logger.warning(
                "s1mini_request_failed",
                error=f"{type(exc).__name__}: {exc}",
                fallback="raw",
            )
            return None
