"""
Meilisearch client for full-text search across conversation content.

Searchable content types (kinds):
  - "transcript" — full transcript text for a recording (one doc per recording)
  - "summary"    — session/conversation summary (one doc per recording)
  - "decision"   — extracted decisions (one doc per decision)
  - "todo"       — extracted todos (one doc per todo)

Document shape (shared across all kinds):
  {
    "id": "u{user_id}_c{conversation_id}_transcript",  # unique doc id
    "conversation_id": int,
    "text": str,            # primary searchable text (transcript, summary, decision, todo)
    "title": str,           # conversation/session title; "" if unavailable
    "speaker": str,         # speaker name for transcript docs; "" for other kinds
    "kind": str,            # "transcript" | "summary" | "decision" | "todo"
    "date": "YYYY-MM-DD",  # date of the recording; "" for decisions/todos without dates
    "participants": [],      # list of speaker names for transcript/summary docs
    "status": str,          # "open" | "done" for todos; "" otherwise
    "topics": str,          # comma-separated topics for summary docs
  }

Typo tolerance: explicitly enabled — minWordSizeForTypos: { default: 4, prefix: 2 }
  → words ≥4 chars: up to 2 typos accepted
  → words <4 chars: up to 1 typo accepted
"""

import re

import meilisearch
from meilisearch.errors import MeilisearchApiError

from lifelog.config import settings

# ── Constants ────────────────────────────────────────────────────────

INDEX_NAME = "conversations"
KIND_TRANSCRIPT = "transcript"
KIND_SUMMARY = "summary"
KIND_NOTES = "notes"
KIND_DECISION = "decision"
KIND_TODO = "todo"

SEARCHABLE = [
    "text",
    "summary",
    "notes",
    "decision",
    "todo",
    "title",
    "topics",
]

FILTERABLE = [
    "kind",
    "status",
    "speaker",
    "conversation_id",
    "date",
    "participants",
    "user_id",
    "notes",
]
SORTABLE = ["date", "conversation_id"]

# Standard English stop words (NLTK/Snowball list) plus a spoken-language
# addendum: LifeLog indexes voice transcripts, where fillers like "like",
# "gonna" and "yeah" appear constantly and would otherwise dominate the
# `words` ranking rule's matched-term count.  Tradeoff: these words can no
# longer be matched as content terms (a quoted phrase doesn't help either —
# Meilisearch applies stop words to phrase queries too).
STOP_WORDS = [
    # NLTK English stop words
    "i",
    "me",
    "my",
    "myself",
    "we",
    "our",
    "ours",
    "ourselves",
    "you",
    "you're",
    "you've",
    "you'll",
    "you'd",
    "your",
    "yours",
    "yourself",
    "yourselves",
    "he",
    "him",
    "his",
    "himself",
    "she",
    "she's",
    "her",
    "hers",
    "herself",
    "it",
    "it's",
    "its",
    "itself",
    "they",
    "them",
    "their",
    "theirs",
    "themselves",
    "what",
    "which",
    "who",
    "whom",
    "this",
    "that",
    "that'll",
    "these",
    "those",
    "am",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "have",
    "has",
    "had",
    "having",
    "do",
    "does",
    "did",
    "doing",
    "a",
    "an",
    "the",
    "and",
    "but",
    "if",
    "or",
    "because",
    "as",
    "until",
    "while",
    "of",
    "at",
    "by",
    "for",
    "with",
    "about",
    "against",
    "between",
    "into",
    "through",
    "during",
    "before",
    "after",
    "above",
    "below",
    "to",
    "from",
    "up",
    "down",
    "in",
    "out",
    "on",
    "off",
    "over",
    "under",
    "again",
    "further",
    "then",
    "once",
    "here",
    "there",
    "when",
    "where",
    "why",
    "how",
    "all",
    "any",
    "both",
    "each",
    "few",
    "more",
    "most",
    "other",
    "some",
    "such",
    "no",
    "nor",
    "not",
    "only",
    "own",
    "same",
    "so",
    "than",
    "too",
    "very",
    "s",
    "t",
    "can",
    "will",
    "just",
    "don",
    "don't",
    "should",
    "should've",
    "now",
    "d",
    "ll",
    "m",
    "o",
    "re",
    "ve",
    "y",
    "ain",
    "aren",
    "aren't",
    "couldn",
    "couldn't",
    "didn",
    "didn't",
    "doesn",
    "doesn't",
    "hadn",
    "hadn't",
    "hasn",
    "hasn't",
    "haven",
    "haven't",
    "isn",
    "isn't",
    "ma",
    "mightn",
    "mightn't",
    "mustn",
    "mustn't",
    "needn",
    "needn't",
    "shan",
    "shan't",
    "shouldn",
    "shouldn't",
    "wasn",
    "wasn't",
    "weren",
    "weren't",
    "won",
    "won't",
    "wouldn",
    "wouldn't",
    # Spoken-language addendum
    "like",
    "really",
    "quite",
    "gonna",
    "wanna",
    "gotta",
    "kinda",
    "sorta",
    "yeah",
    "okay",
    "hmm",
    "basically",
    "actually",
    "literally",
    "honestly",
]

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def content_terms(q: str) -> list[str]:
    """Query tokens that survive stop-word removal (lowercased, alnum)."""
    return [t for t in _TOKEN_RE.findall(q.lower()) if t not in STOP_WORDS]


# ── Client ─────────────────────────────────────────────────────────


def get_client() -> meilisearch.Client:
    """Return a Meilisearch client from env vars."""
    return meilisearch.Client(
        settings.meili_host or "http://localhost:7700",
        settings.meili_master_key or None,
    )


# ── Index management ────────────────────────────────────────────────


def build_index() -> None:
    """Create (or update) the index with correct filterable/sortable attributes and typo tolerance.

    Typo tolerance is explicitly configured:
      - minWordSizeForTypos.default = 4  (words ≥4 chars: up to 2 typos)
      - minWordSizeForTypos.prefix  = 2  (words <4 chars: up to 1 typo)
    """
    client = get_client()
    try:
        client.create_index(INDEX_NAME, {"primaryKey": "id"})
    except MeilisearchApiError:
        pass  # index already exists

    index = client.index(INDEX_NAME)

    # Set filterable and sortable attributes
    index.update_filterable_attributes(FILTERABLE)
    index.update_sortable_attributes(SORTABLE)
    # Each kind uses its own text field so _matchesPosition positions are
    # naturally isolated per section when hits are merged by conversation_id.
    index.update_searchable_attributes(SEARCHABLE)
    # Stop words keep the `words` ranking rule counting content terms only.
    index.update_stop_words(STOP_WORDS)

    # Explicit typo tolerance config (v1.12 API)
    index.update_typo_tolerance(
        {
            "enabled": True,
            "minWordSizeForTypos": {
                "oneTypo": 4,  # words >= 4 chars: up to 1 typo
                "twoTypos": 8,  # words >= 8 chars: up to 2 typos
            },
        }
    )


def apply_search_settings() -> None:
    """Push index settings to the existing Meilisearch index, idempotently.

    Called at server startup so a deployed index self-heals to whatever the
    code declares — `build_index()` settings only apply at index creation,
    and an already-created index keeps stale settings otherwise (observed:
    searchableAttributes had drifted to ["*"]).  Cheap no-op when already
    correct; failures are raised to the caller (startup logs and continues —
    search still works with slightly stale settings).
    """
    index = get_client().index(INDEX_NAME)
    index.update_searchable_attributes(SEARCHABLE)
    index.update_stop_words(STOP_WORDS)
    index.update_typo_tolerance(
        {
            "enabled": True,
            "minWordSizeForTypos": {
                "oneTypo": 4,  # words >= 4 chars: up to 1 typo
                "twoTypos": 8,  # words >= 8 chars: up to 2 typos
            },
        }
    )


def delete_index() -> None:
    """Delete the entire index. Use with caution."""
    client = get_client()
    try:
        client.delete_index(INDEX_NAME)
    except MeilisearchApiError:
        pass


# ── Document upserts ────────────────────────────────────────────────


def upsert_recording(
    user_id: int,
    conversation_id: int,
    full_text: str,
    title: str = "",
    date: str = "",
    participants: list[str] | None = None,
) -> None:
    """Upsert a single document for a recording's full transcript."""
    if not full_text.strip():
        return
    doc = {
        "id": f"u{user_id}_c{conversation_id}_transcript",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "text": full_text,
        "title": title,
        "speaker": "",
        "kind": KIND_TRANSCRIPT,
        "date": date[:10] if date else "",
        "participants": participants or [],
        "status": "",
        "topics": "",
    }
    get_client().index(INDEX_NAME).add_documents([doc])


def upsert_summary(
    user_id: int,
    conversation_id: int,
    text: str,
    participants: list[str],
    date: str,
    title: str = "",
    topics: str = "",
) -> None:
    """Upsert a session/conversation summary document."""
    doc = {
        "id": f"u{user_id}_c{conversation_id}_summary",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "summary": text,
        "title": title,
        "speaker": "",
        "kind": KIND_SUMMARY,
        "date": date[:10] if date else "",
        "participants": participants,
        "status": "",
        "topics": topics,
    }
    get_client().index(INDEX_NAME).add_documents([doc])


def upsert_notes(
    user_id: int,
    conversation_id: int,
    text: str,
    participants: list[str],
    date: str,
    title: str = "",
) -> None:
    """Upsert a notes document for a recording."""
    if not text.strip():
        return
    doc = {
        "id": f"u{user_id}_c{conversation_id}_notes",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "notes": text,
        "title": title,
        "speaker": "",
        "kind": KIND_NOTES,
        "date": date[:10] if date else "",
        "participants": participants,
        "status": "",
        "topics": "",
    }
    get_client().index(INDEX_NAME).add_documents([doc])


def upsert_decision(
    user_id: int,
    conversation_id: int,
    idx: int,
    text: str,
    title: str = "",
) -> None:
    """Upsert a decision document."""
    doc = {
        "id": f"u{user_id}_c{conversation_id}_decision_{idx}",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "decision": text,
        "title": title,
        "speaker": "",
        "kind": KIND_DECISION,
        "date": "",
        "participants": [],
        "status": "",
        "topics": "",
    }
    get_client().index(INDEX_NAME).add_documents([doc])


def upsert_todo(
    user_id: int,
    conversation_id: int,
    idx: int,
    text: str,
    status: str,
    title: str = "",
) -> None:
    """Upsert a todo document."""
    doc = {
        "id": f"u{user_id}_c{conversation_id}_todo_{idx}",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "todo": text,
        "title": title,
        "speaker": "",
        "kind": KIND_TODO,
        "date": "",
        "participants": [],
        "status": status,
        "topics": "",
    }
    get_client().index(INDEX_NAME).add_documents([doc])


# ── Bulk operations ─────────────────────────────────────────────────


def delete_conversation(user_id: int, conversation_id: int) -> None:
    """Remove all documents for one conversation (recording/session)."""
    filter_expr = f"user_id = {user_id} AND conversation_id = {conversation_id}"
    # meilisearch client >=0.31: filter-based deletion moved to
    # delete_documents(filter=...); delete_documents_by_filter no longer
    # exists (and was silently broken in the deployed stack — caught when
    # the bulk reprocess cleanup ran, 2026-12-08).
    get_client().index(INDEX_NAME).delete_documents(filter=filter_expr)


def delete_document(doc_id: str) -> None:
    """Remove a single document by its ID."""
    get_client().index(INDEX_NAME).delete_document(doc_id)


def search(
    q: str,
    user_id: int | None = None,
    kind: str | None = None,
    status: str | None = None,
    speaker: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    participants: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """Execute a search with optional filters.

    Args:
        q: Free-text search query.
        user_id: If provided, restrict to this user's documents.
        kind: "transcript" | "summary" | "notes" | "decision" | "todo"
        status: "open" | "done" (applies to todos)
        speaker: speaker name
        date_from: "YYYY-MM-DD"
        date_to: "YYYY-MM-DD"
        participants: comma-separated speaker names
        limit: max results to return
        offset: pagination offset

    Returns:
        Meilisearch search result dict with hits, estimatedTotalHits, processingTimeMs.
    """
    filters = _build_filters(
        kind, status, speaker, date_from, date_to, participants, user_id
    )
    index = get_client().index(INDEX_NAME)
    return index.search(
        q,
        {
            "filter": filters if filters else None,
            "limit": limit,
            "offset": offset,
            "attributesToRetrieve": [
                "id",
                "conversation_id",
                "user_id",
                "text",
                "summary",
                "notes",
                "decision",
                "todo",
                "title",
                "speaker",
                "kind",
                "date",
                "status",
                "_formatted",
            ],
            # Request formatted text with highlight tags so the frontend can
            # parse [[hilite]]...[[/hilite]] spans and highlight segments exactly.
            "attributesToHighlight": ["text", "summary", "decision", "todo"],
            "highlightPreTag": "[[hilite]]",
            "highlightPostTag": "[[/hilite]]",
            "showMatchesPosition": True,
        },
    )


def _build_filters(
    kind: str | None,
    status: str | None,
    speaker: str | None,
    date_from: str | None,
    date_to: str | None,
    participants: str | None,
    user_id: int | None = None,
) -> str | None:
    """Build a Meilisearch filter string from query parameters."""
    parts = []

    if kind:
        parts.append(f'kind = "{kind}"')

    if status:
        parts.append(f'status = "{status}"')

    if speaker:
        parts.append(f'speaker = "{speaker}"')

    if date_from:
        parts.append(f"date >= '{date_from}'")

    if date_to:
        parts.append(f"date <= '{date_to}'")

    if participants:
        for name in participants.split(","):
            name = name.strip()
            if name:
                parts.append(f'participants = "{name}"')

    if user_id is not None:
        parts.append(f"user_id = {user_id}")

    return " AND ".join(parts) if parts else None


def get_facets(user_id: int | None = None) -> dict:
    """Return distinct facet values for the current user's index.

    Returns:
        { "kinds": [...], "speakers": [...], "statuses": [...], "participants": [...] }
    """
    index = get_client().index(INDEX_NAME)
    result = index.search(
        "",
        {
            "filter": f"user_id = {user_id}" if user_id is not None else None,
            "facets": ["kind", "speaker", "status", "participants"],
            "limit": 0,
        },
    )
    facet_distribution: dict = result.get("facetDistribution", {})

    def flatten(values: dict) -> list[str]:
        """Extract facet labels from a Meilisearch facetDistribution dict.

        Meilisearch returns { "kind": { "summary": 246, "turn": 5234 } }
        where keys are labels and values are counts.  We want the labels.
        """
        out = []
        for k, v in values.items():
            if isinstance(v, dict):
                out.extend(flatten(v))
            elif isinstance(v, list):
                out.extend(str(x) for x in v)
            else:
                # v is a count (int) — k is the facet label
                out.append(str(k))
        return sorted(set(out))

    return {
        "kinds": flatten(facet_distribution.get("kind", {})),
        "speakers": flatten(facet_distribution.get("speaker", {})),
        "statuses": flatten(facet_distribution.get("status", {})),
        "participants": flatten(facet_distribution.get("participants", {})),
    }
