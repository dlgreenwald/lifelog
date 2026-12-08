"""
Search API routes.

GET  /api/v1/search           — full-text search with optional filters
GET  /api/v1/search/facets   — distinct facet values for filter dropdowns
POST /api/v1/search/reindex  — trigger a full re-index for the authenticated user
"""

import re

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query

from lifelog import ingest
from lifelog import search as search_module
from lifelog.auth import validate_oidc_token
from lifelog.database import count_photos_for_recordings

# Raw Meilisearch hits fetched per query before conversation dedup + slicing.
# Effectively the whole corpus for a personal life-log (observed: real queries
# return ~24 hits); deeper results would be rank-100+ noise anyway.
SEARCH_FETCH_WINDOW = 100

logger = structlog.get_logger()

router = APIRouter()


@router.get("/search")
async def search_route(
    q: str = Query(default="", max_length=500),
    kind: str | None = None,
    status: str | None = None,
    speaker: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    participants: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(validate_oidc_token),
) -> dict:
    """
    Full-text search across transcript turns, summaries, decisions, and todos.

    Results are deduplicated by conversation_id — multiple hits from the same
    recording (e.g. transcript + summary both match) are merged into a single
    result with all _matchesPosition combined.

    Ordering: conversations rank by their best Meilisearch hit position
    (words → typo → proximity → attribute → exactness), tie-broken on
    content-term match counts; conversations containing the full query as a
    contiguous phrase float above the rest. `_totalMatches` is a display
    badge only.

    Pagination: a fixed window of raw hits is fetched from Meilisearch,
    deduplicated, and sliced — `offset`/`limit` address the deduplicated
    conversation list, so a conversation never repeats across pages. A query
    consisting entirely of stop words returns zero hits (`allStopWords` flag
    set) rather than dumping the corpus.
    """
    # Filters count as part of the query: a filter-only search (no query
    # text — the participant deep link) must run, so the stop-word
    # short-circuit applies ONLY when nothing else narrows the result set.
    # A truly empty query with no filters is meaningless — reject it (422).
    # A typed query whose terms are ALL stop words still returns zero hits
    # + the allStopWords flag rather than dumping the corpus.
    has_filters = any((kind, status, speaker, date_from, date_to, participants))
    if not q.strip() and not has_filters:
        raise HTTPException(
            status_code=422,
            detail="Provide a search query or select at least one filter.",
        )
    if not search_module.content_terms(q) and not has_filters:
        return {
            "hits": [],
            "total": 0,
            "limit": limit,
            "offset": offset,
            "processingTimeMs": 0,
            "query": q,
            "allStopWords": True,
        }

    result = search_module.search(
        q=q,
        user_id=user["id"],
        kind=kind,
        status=status,
        speaker=speaker,
        date_from=date_from,
        date_to=date_to,
        participants=participants,
        # Fixed fetch window: deduplicated on the full head of the result set,
        # then sliced for pagination (issue #158).
        limit=SEARCH_FETCH_WINDOW,
        offset=0,
    )

    hits = _consolidate_by_conversation(
        result["hits"], phrase=q.strip().strip('"').strip("'")
    )
    await _enrich_with_photos(user["id"], hits)
    return {
        "hits": hits[offset : offset + limit],
        "total": len(hits),
        "limit": limit,
        "offset": offset,
        "processingTimeMs": result["processingTimeMs"],
        "query": q,
        "allStopWords": False,
    }


async def _enrich_with_photos(user_id: int, hits: list[dict]) -> None:
    """Attach ``has_photos``/``photo_count`` to hits whose recording has
    photos associated by the #151 captured_at-in-window rule (query-time,
    one set-based query — the Meili index carries no time-of-day data, and
    an index attribute would need reindex wiring on every photo
    upload/delete). Hits are mutated in place; the badge renders on every
    consolidated hit of a conversation, and the card's existing navigation
    to recording detail is where the photos are shown."""
    conversation_ids = sorted({h["conversation_id"] for h in hits})
    if not conversation_ids:
        return
    photo_counts = await count_photos_for_recordings(user_id, conversation_ids)
    if not photo_counts:
        return
    for hit in hits:
        count = photo_counts.get(hit["conversation_id"])
        if count:
            hit["has_photos"] = True
            hit["photo_count"] = count


def _count_matches(matches: dict | None) -> int:
    """Total character-offset match count across all fields."""
    if not matches:
        return 0
    return sum(len(v) for v in matches.values())


# Field of each doc kind that the phrase check runs against.
_PHRASE_FIELD = {
    "transcript": "text",
    "summary": "summary",
    "notes": "notes",
    "decision": "decision",
    "todo": "todo",
}


def _phrase_spans(value: str, phrase: str) -> list[tuple[int, int]]:
    """Match spans of `phrase` in `value`: case-insensitive, whitespace-
    flexible (any run of whitespace between words), plain substring
    semantics. Empty when the phrase doesn't occur."""
    words = phrase.split()
    if not words:
        return []
    pattern = r"\s+".join(re.escape(w) for w in words)
    return [(m.start(), m.end()) for m in re.finditer(pattern, value, re.IGNORECASE)]


def _contains_phrase(hit: dict, phrase: str | None) -> bool:
    """Does the hit's own raw field contain the phrase? (Definitionally
    aligned with _inject_phrase_spans — same spans, bonus == highlight.)"""
    if not phrase:
        return False
    field = _PHRASE_FIELD.get(hit.get("kind", ""), "text")
    value = str(hit.get(field) or "")
    return bool(_phrase_spans(value, phrase))


def _inject_phrase_spans(docs: list[dict], phrase: str | None) -> None:
    """Add the phrase's character spans to each doc's `_matchesPosition`.

    Meilisearch does not emit match positions for phrase queries (and
    highlights unquoted phrases only word-by-word, stop words removed), so
    we compute the contiguous span ourselves. The frontend merges these
    ranges with Meili's per-word ranges into a single contiguous highlight.
    """
    if not phrase:
        return
    for doc in docs:
        field = _PHRASE_FIELD.get(doc.get("kind", ""), "text")
        value = str(doc.get(field) or "")
        spans = _phrase_spans(value, phrase)
        if not spans:
            continue
        positions = doc.setdefault("_matchesPosition", {}).setdefault(field, [])
        existing = {(p["start"], p["length"]) for p in positions}
        for start, end in spans:
            if (start, end - start) not in existing:
                positions.append({"start": start, "length": end - start})


def _merge_matches(all: list[dict]) -> dict:
    """Merge _matchesPosition dicts from multiple hits, deduplicating by field."""
    merged: dict[str, list[dict]] = {}
    for item in all:
        for field, positions in item.items():
            merged.setdefault(field, []).extend(positions)
    # Deduplicate within each field by (start, length)
    for field, positions in merged.items():
        seen: set[tuple[int, int]] = set()
        unique = []
        for pos in positions:
            key = (pos["start"], pos["length"])
            if key not in seen:
                seen.add(key)
                unique.append(pos)
        merged[field] = unique
    return merged


def _consolidate_by_conversation(
    hits: list[dict], phrase: str | None = None
) -> list[dict]:
    """
    Merge hits sharing the same conversation_id into a single result.

    Ordering (issue #158): conversations are ranked by the **best Meilisearch
    rank** among their docs (position in the raw hit list) — Meili's ordering
    already encodes words/typo/proximity/exactness. Ties break on summed
    content-term match counts, and conversations containing the query as a
    contiguous phrase float above the rest. `_totalMatches` is a display
    badge only and never influences ordering.

    The primary hit is the one with the best rank.
    """
    by_cid: dict[int, dict] = {}
    for rank, hit in enumerate(hits):
        cid = hit.get("conversation_id")
        if cid is None:
            continue
        group = by_cid.setdefault(cid, {"rank": rank, "docs": []})
        group["docs"].append((rank, hit))

    consolidated = []
    for cid, group in by_cid.items():
        ranked_docs = group["docs"]
        best_rank = group["rank"]  # first-seen = best (hits arrive rank-ordered)
        primary = min(ranked_docs, key=lambda pair: pair[0])[1]

        has_phrase = any(_contains_phrase(h, phrase) for _, h in ranked_docs)
        if has_phrase:
            _inject_phrase_spans([h for _, h in ranked_docs], phrase)

        if len(ranked_docs) == 1:
            hit = ranked_docs[0][1]
            # Add _totalMatches even for single-hit results so the frontend is consistent
            total = _count_matches(hit.get("_matchesPosition"))
            hit = {**hit, "_totalMatches": total}
            consolidated.append(
                {**hit, "_best_rank": best_rank, "_has_phrase": has_phrase}
            )
            continue

        docs = [h for _, h in ranked_docs]
        all_matches = _merge_matches([h.get("_matchesPosition", {}) for h in docs])
        total = _count_matches(all_matches)

        consolidated_hit = {
            **primary,
            "_matchesPosition": all_matches,
            "_totalMatches": total,
            "_best_rank": best_rank,
            "_has_phrase": has_phrase,
        }

        # If the primary hit's _formatted doesn't have 'text' but some other hit
        # in the group has _matchesPosition['text'] matches, attach that hit's
        # _formatted.text so the frontend can highlight transcript segments.
        primary_fmt = consolidated_hit.get("_formatted") or {}
        if "text" not in primary_fmt:
            for h in docs:
                h_fmt = h.get("_formatted") or {}
                if h_fmt.get("text"):
                    # Found a hit with _formatted.text (e.g. transcript doc)
                    consolidated_hit["_formatted"] = {
                        **primary_fmt,
                        "text": h_fmt["text"],
                    }
                    break
        consolidated.append(consolidated_hit)

    consolidated.sort(
        key=lambda h: (
            0 if h.get("_has_phrase") else 1,
            h["_best_rank"],
            -_count_matches(h.get("_matchesPosition")),
        )
    )
    for hit in consolidated:
        # Internal ordering fields — strip before returning.
        hit.pop("_best_rank", None)
        hit.pop("_has_phrase", None)
    return consolidated


@router.get("/search/facets")
async def facets_route(
    user: dict = Depends(validate_oidc_token),
) -> dict:
    """Return distinct facet values for the current user's index."""
    return search_module.get_facets(user_id=user["id"])


@router.post("/search/reindex")
async def reindex_route(
    user: dict = Depends(validate_oidc_token),
) -> dict:
    """Trigger a full re-index of all recordings for the authenticated user."""
    count = await ingest.ingest_all(user["id"])
    logger.info("reindex_done", user_id=user["id"], doc_count=count)
    return {"count": count}
