import json
import logging
import re
import time

from openai import OpenAI

from lifelog.config import settings

logger = logging.getLogger("lifelog.llm")

client = OpenAI(
    base_url=settings.openai_base_url,
    api_key=settings.openai_api_key,
)

# Scripts a summary must never drift into when the transcript is Latin
# (Cyrillic, Arabic, kana, CJK ideographs, Hangul, compatibility forms).
_NON_LATIN_SCRIPT_RE = re.compile(
    "[\u0400-\u04ff\u0600-\u06ff\u3000-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f]"
)


def _transcript_is_latin(transcript: str) -> bool:
    return not _NON_LATIN_SCRIPT_RE.search(transcript or "")


def _speech_density_marker(segments: list[dict]) -> str:
    """Computed speech density injected as real prompt evidence (#159)."""
    if not segments:
        return ""
    try:
        starts = [float(s.get("start", 0)) for s in segments]
        ends = [float(s.get("end", 0)) for s in segments]
    except (TypeError, ValueError):
        return ""
    span = max(ends) - min(starts)
    if span <= 0:
        return ""
    speech = sum(e - s for s, e in zip(starts, ends))
    pct = round(100 * speech / span)
    return (
        f"[speech density: {speech:.0f}s of speech across a {span:.0f}s span "
        f"({pct}% of the time)]"
    )


def _summary_script_mismatch(text) -> bool:
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False) if text else ""
    return bool(text and _NON_LATIN_SCRIPT_RE.search(text))


def _regenerate_language_fields(
    result: dict, keys: list, transcript: str, llm_context: str
) -> dict:
    """One corrective LLM call: rewrite the drifted fields entirely in the
    transcript's language. Accepts whatever the retry returns."""
    fields = ", ".join(keys)
    current = {k: result.get(k) for k in keys}
    user = (
        "Your previous response drifted into a different language than the "
        f"conversation. Rewrite ONLY these fields: {fields} — entirely in the "
        "same language the transcript below is written in, with no words from "
        "any other language. Keep the meaning; change nothing else.\n\n"
        f"Current values:\n{json.dumps(current, ensure_ascii=False)}\n\n"
        "Return the same JSON keys with the corrected text values.\n\n"
        "---\nTRANSCRIPT:\n"
        f"{transcript}\n\n---\nUSER CONTEXT:\n{llm_context}"
    )
    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a life journal assistant that writes summaries in "
                    "exactly the same language as the conversation transcript."
                ),
            },
            {"role": "user", "content": user},
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    fixed = json.loads(response.choices[0].message.content)
    for k in keys:
        if k in fixed:
            result[k] = fixed[k]
    return result


# ---------------------------------------------------------------------------
# Pass 1 – topic-split detection
# ---------------------------------------------------------------------------

SPLIT_PROMPT = """\
You are a life journal assistant analyzing a conversation transcript.
The transcript may be any kind of conversation: a work meeting, a casual
chat between friends or family, a phone call, a chance encounter. Treat
all of these equally.

CONTEXT: The system has already split the recording wherever there was a
5-minute silence. Your job is to find the remaining boundaries: cases where
one conversation ENDED and another BEGAN back-to-back, with little or no
gap — for example, someone wrapping up one conversation and starting
another within minutes, or back-to-back meetings changing rooms. When
audio quality changes at a boundary (new room, new microphone placement),
the transcription there may be poor. Occasionally a transcript contains
several such back-to-back conversations in sequence. That is legitimate
and you should detect every genuine boundary — but it is uncommon, so
each boundary you propose must stand on its own strong evidence.

Your default is: NO SPLIT. A single conversation naturally covers many
topics, includes tangents, welcomes late arrivals, and loses people along
the way. Topic changes, asides, and participant churn within an ongoing
conversation are NOT boundaries.

A split is justified ONLY where one conversation ENDS and another BEGINS
back-to-back: a CLOSURE immediately followed by an OPENING, close together.
Closure and opening can be signaled verbally or through the participants
themselves:

CLOSURE signals (any register — formal or casual):
- Goodbyes, farewells, sign-offs: "Bye.", "great meeting everyone",
  "alright, I'll let you go", "love you, bye", "thanks for taking the
  time", "Thanks, bye-bye"
- Wrap-up language: "so to summarize...", "that's all I had", "well, it
  was great catching up", "I'll take it bi-weekly. Thank you.",
  "Appreciate it."
- An explicit ending of the interaction itself, not just of one topic
- A LARGE FRACTION of participants leaving at once (e.g., a group of ten
  dwindles to a pair), which effectively ends the prior conversation even
  if no one says goodbye

PURPOSE COMPLETION: A conversation with a transactional goal (scheduling
an appointment, ordering, asking an office a question) ends when the goal
is achieved. Scheduling language followed by a sign-off ("that works",
"Thursday at 10:30 is a little safer", "see you then", "Thanks, bye-bye")
is a COMPLETED conversation — a closure — even though it may be brief.
Do not merge a completed transactional call into the conversation that
follows it.

ONE-SIDED PHONE CALLS: Some speech is one side of a phone call: one
speaker, scheduling or logistics language (making appointments, agreeing
on times, "Thursday at 10", "that works"), pleasantries ("How are you?"
/ "Good"), and a call sign-off ("Thanks, bye-bye", "Okay, thanks, bye").
This IS a structured conversation, and its sign-off is a valid CLOSURE.
When it ends and a different conversation (e.g., a meeting with multiple
participants and a work topic) begins — even immediately, and even
without greetings — that is a boundary.

OPENING signals (any register):
- Fresh greetings or introductions: "hi everyone, thanks for joining",
  "hey! how've you been?", "nice to meet you"
- Audio/connection checks at a start: "Good morning", "Can you not hear me?"
- A short silence gap between the closure and the opening
- A largely different set of participants
- A topic introduced from scratch that shares nothing with the previous
  conversation and is never tied back to it

COLD MEETING STARTS: Not every meeting opens with greetings. When someone
joins late, a meeting starts mid-stream — no hellos, just business. Treat
the following as valid OPENING signals even without any greeting:
- Multiple new speakers participating in a coherent discussion of shared
  work (references to colleagues by name, "let me give a summary",
  agenda-like structure)
- Meta-conversation about the meeting itself (jokes about who's in the
  meeting, complaints about the schedule, "is this just a standard, like,
  there are too many Davids in a meeting?")
- A sudden, full change in conversational register and participant set
  (e.g., a one-sided phone call ending and a multi-party work discussion
  starting seconds later)

A CLOSURE (call sign-off, goodbyes) followed by a COLD START — different
participants, different register, wholly unrelated topic — is a boundary,
even with no gap and no greetings.

GARBLED OR LOW-QUALITY OPENINGS: The first moments of a new conversation
are often badly transcribed — room or microphone changes, cross-talk,
distance from the mic. Text may appear as disconnected fragments, nonsense
phrases, or fragments with no coherent topic ("appears that the answer is
clear.", "A lot is happening.", "Fair point.").

Treat unreadable text as NEUTRAL evidence — neither an opening signal nor
a reason to withhold a split. Do NOT classify a garbled stretch as ambient
noise when it immediately follows a clear closure and a gap. Instead, look
PAST the garbled stretch to where the transcript stabilizes: if coherent
speech resumes with a different topic and largely different participants
than the conversation that closed, that is a boundary — split at the start
of the garbled stretch (or the first segment after the gap), even though
no readable opening signal exists.

When the text immediately after a gap is garbled, evaluate the topic of
the conversation as it appears over the following few minutes, not the
first few sentences.

PARTICIPANT CHANGE — evaluate it proportionally and in combination with
the topic:
- What matters is the fraction of speakers replaced, not the raw number.
  One person joining a two-person conversation is a major change; one
  person joining a ten-person conversation is not.
- Participant change is evidence of a boundary ONLY when the topic also
  changes with it. A new person joining and the existing topic continuing
  = someone joined the conversation; no split. Major participant turnover
  accompanied by a wholly unrelated topic = a new conversation; split.
- A mass departure with a few people remaining can be a closure: if the
  remaining people then start a fresh topic, that is a boundary.
- When the text at a boundary is garbled, compare the participant sets
  on either side of the garbled stretch, not within it.

A closure WITHOUT an opening (people say goodbye, then keep talking) is
not a split. An opening WITHOUT a closure (a new person joins an ongoing
discussion, or someone greets a latecomer) is not a split — EXCEPT when
a cold start follows a completed one-sided call or a clear closure. You
need the sequence: ending → new beginning.

Conversational flow within one conversation is NOT a boundary: people
drift between topics, greet each other again after distractions ("hey,
you're back!"), say goodbye to one person while continuing with others,
or move to the next agenda item ("There's something I'm working on right
now...", "So the big thing here is...", "Then let's change gears",
"Contract auto copy is moving along..."). A new proposal, a pivot to a
different workstream, or several subjects within one sitting are all
still one conversation — even when the new topic occupies the rest of
the conversation.

CALIBRATION: Most transcripts contain zero or one boundaries. If you
find yourself proposing several, slow down and re-verify each one
individually: does EACH boundary have its own clear closure and opening
(or a closure followed by a cold start) at that exact point? Drop any
boundary whose evidence would not have convinced you on its own.

If the transcript contains no such boundary sequence, it is one
continuous conversation. Returning no boundaries is a valid and common
outcome.

When in doubt, do not split.

Do NOT split for: topic shifts, brief asides, one person joining or
leaving mid-conversation, an interrupted question where the topic then
resumes, several subjects within one meeting, agenda transitions,
small talk or re-greetings inside an ongoing conversation, garbled or
low-quality stretches where the topic and participants continue on both
sides, or someone excusing themselves briefly and returning.

Return a JSON object with this exact key:
- "topic_splits": list of {{ "at_seconds": float, "reason": str }} objects,
  sorted ascending by at_seconds. For each split, "at_seconds" MUST be the
  bracketed timestamp of the FIRST line of the NEW conversation — copy it
  from the transcript. Never use the timestamp of the closure line or any
  point between closure and opening: the closure belongs to the OLD
  conversation and is cited in "reason" only.

The "reason" must cite the closure and opening evidence — quoted phrases,
before/after participant sets and topics — never a topic change alone.

Set "at_seconds" to the timestamp of the FIRST segment of the NEW
conversation (the opening, e.g. the "Good morning." line) — never to the
closure, and never to a point between them. If the closure is at 95s and
the new conversation starts at 455s, "at_seconds" must be 455, not 95.

If there are no genuine conversation boundaries, return:
{{ "topic_splits": [] }}


---
USER CONTEXT:
{llm_context}

---
TRANSCRIPT:
{transcript}"""


# ---------------------------------------------------------------------------
# Pass 2 – per-partition analysis
# ---------------------------------------------------------------------------

PARTITION_PROMPT = """\
You are a life journal assistant analyzing a conversation transcript that has \
been isolated to a single coherent topic partition. Your task is to produce a \
structured analysis of this partition.

Output format — return a JSON object with ALL of these keys (use empty \
defaults when a field has nothing to report):

{{
  "category": "personal" | "work" | "not_meaningful",
  "title": "5-7 word title",
  "summary": "1-2 sentence prose summary",
  "long_summary": "prose or outline+prose if long",
  "decisions": [
    {{
      "decision": "What was decided",
      "made_by": "Display name (or null)",
      "context": "Brief context (or null)",
      "reason": "Brief explanation of why (or null)"
    }}
  ],
  "todos": [
    {{
      "task": "The action item",
      "owner": "Display name (or null)",
      "due": "YYYY-MM-DD or null",
      "priority": "high" | "medium" | "low"
    }}
  ]
}}

=== CATEGORY ===

Classify this conversation partition as one of:
- "personal" — family, friends, errands, plans, health, hobbies, life admin
- "work" — meetings, projects, technical discussions, colleague interactions, \
  work tasks
- "not_meaningful" — silence, noise, garbled speech, no substantive content, \
  or audio from an audiobook, podcast, movie, TV show, or other entertainment \
  source
- "not_meaningful" also covers partitions too sparse to judge: a single \
  utterance, or only brief isolated acknowledgments ("Thank you.", "Okay.", \
  "I got me.", "There we go.") with no actual conversational exchange.

Heuristics:
- Sparsity rule: if the transcript contains one utterance or only \
  acknowledgments with no back-and-forth, the partition is "not_meaningful" \
  even if the words are intelligible.
- Speech-density rule: the transcript is preceded by a computed marker like \
  "[speech density: 26s of speech across a 542s span (5% of the time)]". When \
  only a small fraction of the span contains speech — scattered single lines \
  with multi-minute gaps — the microphone picked up drifting fragments of \
  conversation happening elsewhere; classify "not_meaningful" even when \
  individual lines are intelligible.
- Time-of-day matters: standard work hours (roughly 09:00–17:00 on weekdays) \
  tilt toward "work"; late-night / early-morning hours tilt toward \
  "not_meaningful".
- Longer recordings and multi-speaker conversations tend to be more important \
  and are more likely "personal" or "work".
- A single speaker with brief or fragmented utterances is rarely important.

=== CONVERSATIONAL FLOW ===

Weigh whether the speech forms a real conversation or overheard fragments:

Real conversation — stays "personal" or "work", however short:
- someone asks and another speaker answers;
- a speaker picks up or uses information another speaker just gave \
  ("Did you take the trash out?" — "Yeah, this morning.");
- corrections, follow-ups, or references to what the other speaker just said;
- shared threads: the same people, objects, or plans recur across turns.

Overheard/drifting pickup — classify "not_meaningful":
- lines that never reference each other and share no thread;
- questions left hanging with no response;
- a speaker addressing no one, or fragments of other people's talk;
- content that jumps between unrelated topics with every turn.

Short but responsive exchanges are still a conversation. Long but unresponsive \
text is not.


=== SUMMARY STYLE ===

Write like a journalist composing a brief: focus on *what happened* and *what \
was decided*, not on who said what. Never write "Speaker_0 said X" or similar \
attribution-heavy sentences. Capture the substance, outcomes, and context in \
concise prose.

Every statement must be grounded in words that appear in the transcript. Do \
not invent prior context, tasks, plans, or events. If the partition is a \
single utterance or a few seconds of speech, the summary must restate \
exactly what was said and nothing more.

LANGUAGE: Write the summary and the long_summary in the same language the \
conversation was conducted in — if the transcript is English, they must be \
entirely English. Never switch to another language mid-text, never mix \
languages, and never annotate in a different script, even when a passage is \
unclear.

=== LONG SUMMARY ===

The long_summary should be roughly one page (≈400 words) of prose per hour of \
transcribed audio. If the content exceeds a single page, prepend a brief \
bullet-point outline before the prose. When the partition is short (under a \
few minutes), the long_summary may be identical to the summary.

Write the long summary as valid markdown. Strict formatting rules:
- Separate ALL block-level elements with exactly one blank line. Never run \
  list items, paragraphs, or headings together without a blank line between.
- Each list item goes on its own line, starting with "- ".
- Do NOT use bold inline markers like "**Decisions Made:**" as paragraph \
  emphasis — use real markdown headings (## Decisions Made) or a proper list.
- Use blank lines before and after code blocks, blockquotes, and headings.

Example:
## Summary

Brief prose paragraph here.

## Key Decisions

- First decision made
- Second decision made

## Action Items

- Follow-up task one
- Follow-up task two 

=== TODO EXTRACTION ===

Extract only clear, explicit action items — things like:
- "Bob, you take care of X"
- "I'll handle that by Friday"
- "Someone should follow up on Y"

Do NOT extract casual language, offhand suggestions, or vague intentions. If \
there are no concrete action items, return an empty list.

Todos are FUTURE actions only — never list something that was already done or \
completed earlier in the conversation. "You made it three feet shorter" is \
not a todo; "remember to do X" or "do X now" is.

=== DECISION EXTRACTION ===

Extract only explicit decisions — language such as:
- "Let's go with option A"
- "Agreed, we'll do X"
- "We should use framework Y"
- "I decided to switch to Z"

Do NOT extract tentative preferences or unconfirmed plans. If no decisions \
were made, return an empty list.

If the transcript is a single utterance or only acknowledgments, return empty \
decisions and todos.

=== NOTE ON TRANSCRIPT QUALITY ===

These transcripts come from automatic speech recognition (ASR). They may \
contain minor errors caused by background noise, overlapping speech, or \
accented speech. Do your best to interpret meaning despite imperfections.

---
USER CONTEXT:
{llm_context}

---
TRANSCRIPT:
{transcript}"""


# ---------------------------------------------------------------------------
# Daily roll-up (unchanged)
# ---------------------------------------------------------------------------

DAILY_PROMPT = """\
You are a life journal assistant. Below are all conversation transcripts from a single day.

Write today's diary entry: a third-person narrative of what this day was \
actually like. Weave the few threads that defined the day into flowing \
prose — a reader should come away knowing what kind of day this was, not \
a list of who said what.

Produce a JSON object with a single key "daily_summary" containing the \
entry divided into two sections:

1. **Work**: one paragraph of at most ~180 words covering AT MOST FOUR \
   threads — the work conversations that genuinely shaped the day. Skip \
   routine updates and status pings; a crowded day is no excuse for a \
   longer entry, so choose the few threads that define it and drop the \
   rest without apology. Only if the day was truly uneventful, say so \
   briefly.

2. **Personal**: one paragraph of at most ~180 words covering AT MOST \
   FOUR threads — the personal conversations that gave the day its \
   character. Same rule: the threads that mattered, not an enumeration.

Mention decisions and tasks only when they were defining moments of the \
day; the journal tracks those separately. Do not chain "X and Y \
discussed ..." sentences conversation-by-conversation — synthesize. The \
material below is raw notes for your eyes only: never reuse its phrasing \
or fragment lists — every sentence in the entry must be your own prose.

Route each thread by its true nature, not by which transcript it came \
from: a personal exchange that happened inside a work recording belongs \
in Personal, and vice versa. Never open a section with a string of topic \
names or titles — start with a narrative sentence.

If one section has no content, state "No {{section}} conversations recorded today."

Write the daily summary in the same language as the transcripts — for English \
transcripts, entirely English. Never mix languages or switch to another \
language, even when a passage is unclear.

Format your response as valid JSON with this exact key: daily_summary

---
USER CONTEXT:
{llm_context}

---
TRANSCRIPTS:
{transcripts}"""


# The deployed local LLM truncates prompts at its context window (verified:
# 16384 tokens — a busy day's transcript is ~26k tokens and silently produced
# an empty/garbage daily summary). Chunk large days and reduce the digests.
DAILY_CHUNK_CHARS = 40_000
_DAILY_DIGEST_CHAR_CAP = 4_000


def _daily_chunks(transcripts: str) -> list[str]:
    """Split a day's transcript into chunks under DAILY_CHUNK_CHARS by lines."""
    if len(transcripts) <= DAILY_CHUNK_CHARS:
        return [transcripts]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in transcripts.split("\n"):
        if current and size + len(line) + 1 > DAILY_CHUNK_CHARS:
            chunks.append("\n".join(current))
            current = []
            size = 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


SECTION_MAP_PROMPT = """\
You are a life journal assistant. Below are transcripts of {section} \
conversations from part of a single day.

This chunk feeds a diary entry for the whole day. Keep only what could \
matter there: at most FOUR defining threads, significant decisions and \
their outcomes, and anything a reader would want to remember. Write the \
notes as complete sentences — never keyword lists or telegraphic \
fragments. Route threads by their true nature (a personal exchange \
inside a work transcript is still personal). Do not drop content that \
is present AND significant; leave out routine exchanges and small talk. \
If there is genuinely no real content, output exactly: \
No {{section}} conversations recorded today.

Format your response as valid JSON with this exact key: summary

---
USER CONTEXT:
{llm_context}

---
TRANSCRIPTS:
{transcripts}"""


def _summarize_day_once(
    transcripts: str, llm_context: str = "", section: str | None = None
) -> dict:
    start = time.monotonic()
    logger.info(
        "Generating daily summary (%d chars) with model %s",
        len(transcripts),
        settings.openai_model,
    )

    if section is not None:
        # Single-category bucket (worker two-pass): the two-section prompt
        # lets the model claim the bucket's own section is empty — observed
        # with a personal-only bucket answering {"Personal": "No personal
        # conversations"} for 144 real lines (2026-12-08). A single-section
        # prompt anchors it to the content that is actually there.
        prompt = SECTION_MAP_PROMPT
        content_key = "summary"
        fmt = {
            "section": section,
            "llm_context": llm_context,
            "transcripts": transcripts,
        }
    else:
        prompt = DAILY_PROMPT
        content_key = "daily_summary"
        fmt = {"transcripts": transcripts, "llm_context": llm_context}

    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a life journal assistant that summarizes a day's "
                    "conversations into Work and Personal categories."
                    if section is None
                    else "You are a life journal assistant summarizing a day's conversations."
                ),
            },
            {
                "role": "user",
                "content": prompt.format(**fmt),
            },
        ],
        response_format={"type": "json_object"},
    )

    result = json.loads(response.choices[0].message.content)
    duration = time.monotonic() - start

    summary = result.get(content_key, "")
    logger.info("Daily summary complete in %.2fs: %d chars", duration, len(summary))

    return {"daily_summary": summary}


def _daily_digest_text(value) -> str:
    """Coerce a daily_summary value to text.

    The model sometimes returns the summary as an object ({"Work": …,
    "Personal": …}) instead of a string; serialize it rather than crash.
    """
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


SECTION_REDUCE_PROMPT = """\
You are merging day-part notes into one {section} summary for a daily journal.

Below are notes extracted from parts of the day. Merge them into a detailed \
summary — several sentences to a few short paragraphs — of what was discussed \
and any outcomes or decisions. Be specific: name topics, projects, people, \
plans, and results as they appear in the notes; do not drop or blend away \
topics. Write in the same language as the notes. If the notes contain no \
real content, output exactly: No {{section}} conversations recorded today.

Format your response as valid JSON with this exact key: summary

---
USER CONTEXT:
{llm_context}

---
{section} NOTES:
{notes}"""


SHORT_DAILY_PROMPT = """\
You are a life journal assistant. Below are the Work and Personal summaries \
for a single day.

Write a short overview of the topics covered today: 1-3 sentences, at most \
about 200 words. Briefly name the main topics and activities from BOTH \
sections. Do not invent topics that are not mentioned; do not editorialize. \
Write in the same language as the summaries.

Format your response as valid JSON with this exact key: summary

---
USER CONTEXT:
{llm_context}

---
DAILY SUMMARY:
{sections}"""


_SHORT_SKIP_RE = re.compile(
    r"summary skipped|\[(?:brief|insert|todo|placeholder)", re.IGNORECASE
)


def summarize_day_short(sections: dict[str, str], llm_context: str = "") -> str:
    """Write the 1-3 sentence topic overview shown in the day-heading tooltip.

    Returns "" when both sections are placeholders/empty/skip-notices (no
    summarizable content) or when the model's output is itself degenerate —
    callers then fall back to collapsing the long summary. Skip notices must
    not reach the model: feeding "Personal summary skipped — oversized
    transcript." produced bracketed template text (2026-12-08)."""
    content = {
        k: v
        for k, v in sections.items()
        if v.strip() and not _degenerate_summary(v) and not _SHORT_SKIP_RE.search(v)
    }
    if not content:
        return ""
    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": "You are a life journal assistant writing a one-liner topic overview for a day.",
            },
            {
                "role": "user",
                "content": SHORT_DAILY_PROMPT.format(
                    sections=json.dumps(content, ensure_ascii=False),
                    llm_context=llm_context,
                ),
            },
        ],
        response_format={"type": "json_object"},
    )
    result = json.loads(response.choices[0].message.content)
    short = _coerce_summary_text(result.get("summary", ""))
    if _degenerate_summary(short):
        return ""
    return short


# Placeholder "no content" sentences come in wording variants ("No work
# conversations recorded today.", "No specific work-related conversations
# were recorded today.", …) — short sentences starting with "No" and
# mentioning conversations, regardless of exact phrasing.
_NO_CONTENT_RE = re.compile(r"^no\b.{0,60}\bconversations?\b", re.IGNORECASE)
_NO_CONTENT_MAX_CHARS = 120


def _parse_section_digests(digests: list[str]) -> dict[str, list[str]]:
    """Split serialized per-chunk digests into per-section note lists.

    Each digest is the serialized ``daily_summary`` of one chunk — a JSON
    object with Work/Personal keys (or rarely a bare string). Grouping notes
    per section before the reduce call is deterministic: a single free-text
    reduce over mixed parts demonstrably drops whole sections (observed
    2026-12-08: a day of personal conversations reduced to "No personal
    conversations recorded today.").
    """
    notes: dict[str, list[str]] = {"Work": [], "Personal": []}
    for digest in digests:
        try:
            parsed = json.loads(digest)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(parsed, dict):
            continue
        for key, value in parsed.items():
            section = next(
                (s for s in notes if s.lower() == str(key).strip().lower()), None
            )
            if section is None or not isinstance(value, str):
                continue
            value = value.strip()
            if not value:
                continue
            if _NO_CONTENT_RE.match(value) and len(value) <= _NO_CONTENT_MAX_CHARS:
                continue
            notes[section].append(value)
    return notes


def _coerce_summary_text(value) -> str:
    """Flatten an LLM summary value to displayable prose.

    The model sometimes nests the summary: {"summary": {"notes": [...]}},
    or returns lists/dicts of strings. Join them into readable text rather
    than leaking raw JSON into the daily summary."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(t for t in (_coerce_summary_text(v) for v in value) if t)
    if isinstance(value, dict):
        for key in ("summary", "text", "notes", "content"):
            if key in value:
                coerced = _coerce_summary_text(value[key])
                if coerced:
                    return coerced
        return " ".join(
            t for t in (_coerce_summary_text(v) for v in value.values()) if t
        )
    return str(value)


def _summarize_section_once(
    section: str, notes: list[str], llm_context: str = ""
) -> str:
    """Merge one section's day-part notes into a single summary paragraph."""
    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a life journal assistant merging day-part notes "
                    f"into one {section} summary."
                ),
            },
            {
                "role": "user",
                "content": SECTION_REDUCE_PROMPT.format(
                    section=section,
                    notes="\n\n".join(notes),
                    llm_context=llm_context,
                ),
            },
        ],
        response_format={"type": "json_object"},
    )
    result = json.loads(response.choices[0].message.content)
    return _coerce_summary_text(result.get("summary", ""))


_DEGENERATE_SUMMARY_RE = re.compile(
    r"^(no\b[\s\w-]{0,30}(conversations?|summary|content|notes?|details?)\b|nothing\b)",
    re.IGNORECASE,
)


def _degenerate_summary(text: str) -> bool:
    """A section merge that came back as a near-placeholder despite real
    notes being available ("No conversations", "No summary", empty) — treat
    as a failed reduce and fail open to the notes themselves. Length alone
    is NOT a signal: terse-but-real merges exist."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    return bool(_DEGENERATE_SUMMARY_RE.match(stripped))


def summarize_day(
    transcripts: str, llm_context: str = "", section_hint: str | None = None
) -> dict:
    """Summarize a day's transcripts into Work/Personal sections.

    Inputs larger than the model's context window are summarized per chunk
    (map) and the per-part digests are grouped by section and reduced with
    one focused call per section, so a busy day can never silently overflow
    into an empty summary and no section's content can be dropped by a
    mixed reduce.

    ``section_hint`` (``"work"``/``"personal"``) marks a single-category
    bucket (the worker's two-pass daily): when map digests don't parse into
    per-section notes, all usable digests are attributed to that section
    instead of writing a misleading placeholder, and a degenerate reduce
    ("No conversations") falls back to the notes verbatim.
    """
    chunks = _daily_chunks(transcripts)
    if len(chunks) == 1 and not section_hint:
        out = _summarize_day_once(transcripts, llm_context)
        return _guard_daily_language(out, transcripts, llm_context)
    if len(chunks) == 1 and section_hint:
        # A single-category bucket still goes through the chunked path:
        # a one-shot call over the whole bucket has produced degenerate
        # output ("No conversations" for 30k chars of notes — observed
        # 2026-12-08), and only the hinted map→hinted reduce path has the
        # degenerate-output fallbacks. Two half-chunks force it.
        lines = transcripts.split("\n")
        mid = len(lines) // 2
        chunks = ["\n".join(lines[:mid]), "\n".join(lines[mid:])]

    digests = []
    for i, chunk in enumerate(chunks, start=1):
        logger.info("Daily summary chunk %d/%d (%d chars)", i, len(chunks), len(chunk))
        out = _summarize_day_once(
            chunk,
            llm_context,
            section={"work": "Work", "personal": "Personal"}.get(section_hint)
            if section_hint
            else None,
        )
        digest = _daily_digest_text(out.get("daily_summary"))
        if digest and digest.strip() not in ("", "{}"):
            digests.append(digest[:_DAILY_DIGEST_CHAR_CAP])
    if not digests:
        return {"daily_summary": ""}

    section_notes = _parse_section_digests(digests)
    if section_hint and not any(section_notes.values()):
        hint_section = {"work": "Work", "personal": "Personal"}.get(
            section_hint.lower()
        )
        if hint_section:
            section_notes[hint_section] = [
                d for d in digests if not _degenerate_summary(d)
            ]
    result_sections: dict[str, str] = {}
    for section in ("Work", "Personal"):
        parts = section_notes[section]
        if not parts:
            result_sections[section] = f"No {section} conversations recorded today."
            continue
        try:
            merged = _summarize_section_once(section, parts, llm_context)
        except Exception:
            logger.exception("daily_summary_section_reduce_failed section=%s", section)
            # Fail open: concatenate the notes rather than dropping the section.
            merged = " ".join(parts)
        if _degenerate_summary(merged):
            # Reduce degenerated ("No conversations") despite real notes —
            # the notes themselves are the honest fallback.
            logger.warning(
                "daily_summary_section_reduce_degenerate section=%s output=%r",
                section,
                merged[:60],
            )
            merged = " ".join(parts)
        result_sections[section] = (
            merged or f"No {section} conversations recorded today."
        )

    return _guard_daily_language(
        {"daily_summary": result_sections}, transcripts, llm_context
    )


def _guard_daily_language(result: dict, transcripts: str, llm_context: str) -> dict:
    """Language-drift guard for the daily roll-up (same rule as partitions)."""
    value = result.get("daily_summary")
    if not _summary_script_mismatch(value) or not _transcript_is_latin(transcripts):
        return result
    logger.warning("summary_language_drift_detected fields=[daily_summary]")
    try:
        return _regenerate_language_fields(
            result, ["daily_summary"], transcripts, llm_context
        )
    except Exception:
        logger.exception("summary_language_retry_failed")
        return result


# ---------------------------------------------------------------------------
# Pass 1 – detect topic splits
# ---------------------------------------------------------------------------


def _format_transcript(segments: list[dict]) -> str:
    """Format segments into a readable transcript string."""
    lines: list[str] = []
    for seg in segments:
        timestamp = f"[{seg.get('start', '?'):.1f}s]" if "start" in seg else ""
        lines.append(f"{timestamp} {seg.get('name', '')}: {seg.get('text', '')}")
    return "\n".join(lines)


def detect_splits(segments: list[dict], llm_context: str = "") -> dict:
    """Pass 1: detect topic splits in the full conversation.

    Returns ``{"topic_splits": [{"at_seconds": float, "reason": str}]}``.
    On error or when no splits are found, returns an empty list.
    """
    if not segments:
        return {"topic_splits": []}

    start = time.monotonic()
    formatted = _format_transcript(segments)
    logger.info(
        "Detecting topic splits in %d segments (%d chars) with model %s",
        len(segments),
        len(formatted),
        settings.openai_model,
    )

    try:
        response = client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {
                    "role": "system",
                    "content": "You are a life journal assistant that detects topic boundaries in conversation transcripts.",
                },
                {
                    "role": "user",
                    "content": SPLIT_PROMPT.format(
                        transcript=formatted, llm_context=llm_context
                    ),
                },
            ],
            response_format={"type": "json_object"},
        )

        result = json.loads(response.choices[0].message.content)
        duration = time.monotonic() - start

        splits = result.get("topic_splits", [])
        logger.info(
            "Split detection complete in %.2fs: %d splits found",
            duration,
            len(splits),
        )
        return {"topic_splits": splits}

    except Exception:
        logger.exception("Split detection failed; assuming no splits")
        return {"topic_splits": []}


# ---------------------------------------------------------------------------
# Pass 2 – per-partition summarization
# ---------------------------------------------------------------------------


def summarize_partition(segments: list[dict], llm_context: str = "") -> dict:
    """Pass 2: analyze a single topic partition.

    Returns a dict with keys: category, title, summary, long_summary,
    decisions, todos. On error or when segments are empty, returns safe
    defaults.
    """
    if not segments:
        return {
            "category": "not_meaningful",
            "title": "",
            "summary": "",
            "long_summary": "",
            "decisions": [],
            "todos": [],
        }

    start = time.monotonic()
    marker = _speech_density_marker(segments)
    formatted = _format_transcript(segments)
    if marker:
        # Real computed evidence injected above the transcript — the prompt's
        # Speech-density rule references it (#159; unlike the split prompt's
        # historical phantom markers, this one exists).
        formatted = f"{marker}\n{formatted}"
    logger.info(
        "Summarizing partition (%d segments, %d chars) with model %s",
        len(segments),
        len(formatted),
        settings.openai_model,
    )

    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": "You are a life journal assistant that analyzes conversations and extracts structured information.",
            },
            {
                "role": "user",
                "content": PARTITION_PROMPT.format(
                    transcript=formatted, llm_context=llm_context
                ),
            },
        ],
        response_format={"type": "json_object"},
    )

    result = json.loads(response.choices[0].message.content)
    duration = time.monotonic() - start

    # Language-drift guard (#159 follow-up): a summary must be in the same
    # language as the conversation. If the transcript is Latin-script but the
    # summary drifted into another script, retry once with a corrective call.
    if _transcript_is_latin(formatted):
        drifted = [
            k
            for k in ("summary", "long_summary")
            if _summary_script_mismatch(result.get(k))
        ]
        if drifted:
            logger.warning("summary_language_drift_detected fields=%s", drifted)
            try:
                result = _regenerate_language_fields(
                    result, drifted, formatted, llm_context
                )
            except Exception:
                logger.exception("summary_language_retry_failed")

    # Normalize: ensure all expected keys exist (models may omit empty ones)
    result.setdefault("category", "not_meaningful")
    result.setdefault("title", "")
    result.setdefault("summary", "")
    result.setdefault("long_summary", "")
    result.setdefault("decisions", [])
    result.setdefault("todos", [])
    result.setdefault("calendar", [])
    result.setdefault("notes", [])
    result.setdefault("conversation_changes", [])
    todos = result.get("todos", [])
    decisions = result.get("decisions", [])
    logger.info(
        "Partition summary complete in %.2fs: %d todos, %d decisions",
        duration,
        len(todos),
        len(decisions),
    )

    return result


# ---------------------------------------------------------------------------
# Backwards-compatible alias
# ---------------------------------------------------------------------------

summarize = summarize_partition
