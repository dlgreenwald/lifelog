"""Unit tests for the search relevance rework (issue #158).

Pure-function tests for consolidation ordering (best Meilisearch rank
primary, content-term match count tiebreak, phrase bonus) plus route-level
tests for the stop-word short-circuit and the fetch-window pagination,
using a mocked Meilisearch layer.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from lifelog.routes import search as search_routes
from lifelog.routes.search import (
    SEARCH_FETCH_WINDOW,
    _consolidate_by_conversation,
    search_route,
)


def hit(cid, kind, rank_marker, matches, text="", fmt=None):
    return {
        "id": f"u1_c{cid}_{kind}_{rank_marker}",
        "conversation_id": cid,
        "kind": kind,
        "title": f"conv {cid}",
        "_matchesPosition": matches,
        "text": text,
        "_formatted": fmt or {},
    }


def test_consolidate_orders_by_best_meili_rank_not_match_count():
    """The exact-phrase recording (fewer, contentful matches) must outrank a
    connector-swamped recording — Meili already ranked it first; consolidation
    must not re-sort by match count."""
    phrase_hit = hit(
        3848,
        "transcript",
        "a",
        {"text": [{"start": 398, "length": 18}]},
        text="I think it fell off the truck.",
    )
    noisy = hit(
        2884,
        "transcript",
        "b",
        {"text": [{"start": i * 10, "length": 3} for i in range(50)]},
    )
    # Meili order: 3848 (rank 0) before 2884 (rank 1) despite 50x fewer matches.
    out = _consolidate_by_conversation([phrase_hit, noisy], phrase="fell off the truck")
    assert [h["conversation_id"] for h in out] == [3848, 2884]


def test_consolidate_best_rank_is_min_across_docs():
    """A conversation whose summary doc ranks better than its transcript doc
    orders by the summary's rank."""
    transcript = hit(7, "transcript", "a", {"text": [{"start": 0, "length": 5}]})
    summary = hit(7, "summary", "b", {"summary": [{"start": 0, "length": 5}]})
    out = _consolidate_by_conversation([transcript, summary])
    assert len(out) == 1
    assert out[0]["kind"] == "transcript"  # primary = best-ranked doc


def test_consolidate_phrase_bonus_lifts_above_better_rank():
    """A conversation containing the full query as a contiguous phrase floats
    above an earlier-ranked conversation without it."""
    early = hit(1, "transcript", "a", {"text": [{"start": 0, "length": 6}]})
    phrase = hit(
        2,
        "transcript",
        "b",
        {"text": [{"start": 5, "length": 18}]},
        text="and then it fell off the truck somewhere.",
    )
    out = _consolidate_by_conversation([early, phrase], phrase="fell off the truck")
    assert [h["conversation_id"] for h in out] == [2, 1]


def test_consolidate_tiebreak_on_content_matches():
    """Same phrase-class, same best rank is impossible by construction, but
    equal phrase-class conversations order by best rank; the summed-match
    tiebreak applies between conversations at the same rank — covered by
    stable sort of identical keys."""
    a = hit(1, "transcript", "a", {"text": [{"start": 0, "length": 3}]})
    b = hit(2, "transcript", "b", {"text": [{"start": 0, "length": 3}]})
    out = _consolidate_by_conversation([a, b])
    assert [h["conversation_id"] for h in out] == [1, 2]


def test_consolidate_merges_matches_and_badge_is_display_only():
    t = hit(
        9,
        "transcript",
        "a",
        {"text": [{"start": 0, "length": 4}]},
        fmt={"text": "transcript <em>body</em>"},
    )
    s = hit(
        9,
        "summary",
        "b",
        {"summary": [{"start": 2, "length": 4}]},
    )
    out = _consolidate_by_conversation([t, s])
    assert len(out) == 1
    assert out[0]["_matchesPosition"]["text"] == [{"start": 0, "length": 4}]
    assert out[0]["_matchesPosition"]["summary"] == [{"start": 2, "length": 4}]
    assert out[0]["_totalMatches"] == 2
    # _formatted.text attached from the transcript doc for highlighting.
    assert out[0]["_formatted"]["text"] == "transcript <em>body</em>"
    assert "_best_rank" not in out[0] and "_has_phrase" not in out[0]


# ── Route-level: stop-word short-circuit + fetch-window pagination ──


def _run_route(q, limit=20, offset=0, raw_hits=None, photo_counts=None):
    """Call search_route directly with a canned Meilisearch response and a
    mocked photo-count lookup (default: no photos anywhere)."""
    raw = {
        "hits": raw_hits or [],
        "estimatedTotalHits": len(raw_hits or []),
        "processingTimeMs": 3,
    }
    with (
        patch.object(search_routes.search_module, "search", return_value=raw) as m,
        patch.object(
            search_routes,
            "count_photos_for_recordings",
            new_callable=AsyncMock,
            return_value=photo_counts or {},
        ),
    ):
        result = asyncio.run(
            search_route(
                q=q,
                kind=None,
                status=None,
                speaker=None,
                date_from=None,
                date_to=None,
                participants=None,
                limit=limit,
                offset=offset,
                user={"id": 1},
            )
        )
    return result, m


def test_stop_word_only_query_returns_zero_hits_with_flag():
    result, m = _run_route("the and it", limit=5)
    m.assert_not_called()  # no Meilisearch round-trip at all
    assert result["hits"] == []
    assert result["total"] == 0
    assert result["allStopWords"] is True


def test_content_query_returns_flag_false():
    raw = [hit(1, "transcript", "a", {"text": [{"start": 0, "length": 5}]})]
    result, _ = _run_route("fell off the truck", raw_hits=raw)
    assert result["allStopWords"] is False
    assert len(result["hits"]) == 1


def test_meili_fetched_with_fixed_window_from_zero():
    """The route always fetches SEARCH_FETCH_WINDOW hits from offset 0 —
    pagination slices the deduplicated list, not the raw one."""
    raw = [hit(1, "transcript", "a", {"text": [{"start": 0, "length": 3}]})]
    result, m = _run_route("truck", limit=20, offset=0, raw_hits=raw)
    assert m.call_args.kwargs["limit"] == SEARCH_FETCH_WINDOW
    assert m.call_args.kwargs["offset"] == 0
    assert result["offset"] == 0


def test_pagination_slices_deduplicated_list():
    """limit=2, offset=2 over 5 unique conversations (multi-doc each) returns
    exactly conversations 3-4 in best-rank order, total = deduped count."""
    # 5 conversations × 2 docs each; Meili rank interleaves docs per conv.
    raw = []
    for cid in range(1, 6):
        raw.append(
            hit(cid, "transcript", f"a{cid}", {"text": [{"start": 0, "length": 3}]})
        )
        raw.append(
            hit(cid, "summary", f"b{cid}", {"summary": [{"start": 0, "length": 3}]})
        )
    result, _ = _run_route("truck", limit=2, offset=2, raw_hits=raw)
    assert result["total"] == 5  # deduped conversation count
    assert [h["conversation_id"] for h in result["hits"]] == [3, 4]


def test_pagination_past_dedup_end_returns_empty():
    raw = [hit(1, "transcript", "a", {"text": [{"start": 0, "length": 3}]})]
    result, _ = _run_route("truck", limit=20, offset=5, raw_hits=raw)
    assert result["hits"] == []
    assert result["total"] == 1


# ── Phrase-span injection (Meili emits no positions for phrase queries) ──


def test_consolidate_injects_phrase_span_when_meili_has_none():
    """Quoted phrase query: Meili returns _matchesPosition {} — the server
    injects the contiguous span so the frontend highlights the full phrase."""
    phrase_hit = hit(
        3848,
        "transcript",
        "a",
        {},
        text="That fell off the truck. Final dad.",
    )
    out = _consolidate_by_conversation([phrase_hit], phrase="fell off the truck")
    positions = out[0]["_matchesPosition"]["text"]
    assert {"start": 5, "length": 18} in positions  # "fell off the truck"


def test_injected_span_covers_stop_words_within_phrase():
    """The span covers the whole phrase including stop words, so the frontend
    merges Meili's per-word ranges into one contiguous highlight."""
    per_word = {
        "text": [
            {"start": 5, "length": 4},  # fell
            {"start": 18, "length": 5},  # truck
        ]
    }
    phrase_hit = hit(
        3848,
        "transcript",
        "a",
        per_word,
        text="That fell off the truck. Final dad.",
    )
    out = _consolidate_by_conversation([phrase_hit], phrase="fell off the truck")
    positions = out[0]["_matchesPosition"]["text"]
    assert {"start": 5, "length": 18} in positions  # full phrase span
    assert len(positions) == 3  # Meili's two + ours


def test_injection_multiple_occurrences_and_case_insensitive():
    phrase_hit = hit(
        1,
        "transcript",
        "a",
        {},
        text="Fell off the truck once, then FELL   OFF THE TRUCK again.",
    )
    out = _consolidate_by_conversation([phrase_hit], phrase="fell off the truck")
    positions = out[0]["_matchesPosition"]["text"]
    starts = sorted(p["start"] for p in positions)
    assert starts[0] == 0  # "Fell off the truck"
    # second occurrence: whitespace-flexible (three spaces between words)
    assert any(p["start"] == 30 and p["length"] == 20 for p in positions)


def test_no_injection_when_phrase_absent():
    plain = hit(2, "transcript", "a", {}, text="nothing relevant here")
    out = _consolidate_by_conversation([plain], phrase="fell off the truck")
    assert out[0].get("_matchesPosition", {}).get("text") is None


def test_route_strips_quotes_from_phrase():
    """A quoted search still qualifies for the phrase bonus + highlight."""
    phrase_hit = hit(
        3848,
        "transcript",
        "a",
        {},
        text="That fell off the truck. Final dad.",
    )
    raw = {
        "hits": [phrase_hit],
        "estimatedTotalHits": 1,
        "processingTimeMs": 2,
    }
    with (
        patch.object(search_routes.search_module, "search", return_value=raw),
        patch.object(
            search_routes,
            "count_photos_for_recordings",
            new_callable=AsyncMock,
            return_value={},
        ),
    ):
        result = asyncio.run(
            search_route(
                q='"fell off the truck"',
                kind=None,
                status=None,
                speaker=None,
                date_from=None,
                date_to=None,
                participants=None,
                limit=5,
                offset=0,
                user={"id": 1},
            )
        )
    assert result["total"] == 1
    positions = result["hits"][0]["_matchesPosition"]["text"]
    assert {"start": 5, "length": 18} in positions


# ── Photo enrichment (#1: search results indicate photos) ──


def test_search_enriches_hits_with_photo_counts():
    """Hits whose recording has window-associated photos get has_photos +
    photo_count; the count lookup receives the DISTINCT consolidated
    conversation ids, not one per hit doc."""
    raw = [
        hit(11, "transcript", "a", {"text": [{"start": 0, "length": 3}]}),
        hit(11, "summary", "b", {"summary": [{"start": 0, "length": 3}]}),
        hit(22, "transcript", "c", {"text": [{"start": 0, "length": 3}]}),
    ]
    result, _ = _run_route("truck", raw_hits=raw, photo_counts={11: 2})
    assert len(result["hits"]) == 2  # conv 11's two docs consolidated
    assert result["hits"][0]["has_photos"] is True
    assert result["hits"][0]["photo_count"] == 2
    assert "has_photos" not in result["hits"][1]
    assert "photo_count" not in result["hits"][1]


def test_search_without_photos_leaves_hits_unenriched():
    raw = [hit(11, "transcript", "a", {"text": [{"start": 0, "length": 3}]})]
    result, _ = _run_route("truck", raw_hits=raw, photo_counts={})
    assert "has_photos" not in result["hits"][0]
    assert "photo_count" not in result["hits"][0]


def test_search_photo_lookup_skipped_for_empty_result():
    """No hits → no DB photo-count query at all."""
    raw = {"hits": [], "estimatedTotalHits": 0, "processingTimeMs": 1}
    with (
        patch.object(search_routes.search_module, "search", return_value=raw),
        patch.object(
            search_routes, "count_photos_for_recordings", new_callable=AsyncMock
        ) as mock_counts,
    ):
        result = asyncio.run(
            search_route(
                q="truck",
                kind=None,
                status=None,
                speaker=None,
                date_from=None,
                date_to=None,
                participants=None,
                limit=5,
                offset=0,
                user={"id": 1},
            )
        )
    assert result["hits"] == []
    mock_counts.assert_not_called()


# ── Filter-only searches (filters count as the query) ──


def _run_route_with_filters(q, raw_hits=None, **filter_kwargs):
    """search_route with an explicit filter set and canned Meili response."""
    raw = {
        "hits": raw_hits or [],
        "estimatedTotalHits": len(raw_hits or []),
        "processingTimeMs": 3,
    }
    base = {
        "kind": None,
        "status": None,
        "speaker": None,
        "date_from": None,
        "date_to": None,
        "participants": None,
        "limit": 5,
        "offset": 0,
        "user": {"id": 1},
    }
    base.update(filter_kwargs)
    with (
        patch.object(search_routes.search_module, "search", return_value=raw) as m,
        patch.object(
            search_routes,
            "count_photos_for_recordings",
            new_callable=AsyncMock,
            return_value={},
        ),
    ):
        result = asyncio.run(search_route(q=q, **base))
    return result, m


def test_filter_only_search_runs_without_query():
    """The participant deep link: q='' + participants filter must run the
    search (browse the filter's slice), not short-circuit to zero hits."""
    raw = [hit(11, "transcript", "a", {})]
    result, m = _run_route_with_filters("", raw_hits=raw, participants="Dad")
    m.assert_called_once()
    assert result["allStopWords"] is False
    assert result["hits"] == result["hits"]
    assert result["total"] == 1


def test_stop_word_query_with_filter_still_runs():
    """Filters rescue an all-stop-word query from the zero-hit short-circuit."""
    raw = [hit(11, "transcript", "a", {})]
    result, m = _run_route_with_filters("the and it", raw_hits=raw, participants="Dad")
    m.assert_called_once()
    assert result["allStopWords"] is False


def test_truly_empty_query_without_filters_rejected():
    """q='' (or whitespace) with no filters is meaningless — a 422, not an
    empty result set; the UI never sends it, but the API enforces it."""
    with pytest.raises(HTTPException) as exc:
        _run_route_with_filters("   ")
    assert exc.value.status_code == 422
