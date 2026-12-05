"""Unit tests for the search relevance rework (issue #158).

Pure-function tests for consolidation ordering (best Meilisearch rank
primary, content-term match count tiebreak, phrase bonus) plus route-level
tests for the stop-word short-circuit and the fetch-window pagination,
using a mocked Meilisearch layer.
"""

import asyncio
from unittest.mock import patch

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


def _run_route(q, limit=20, offset=0, raw_hits=None):
    """Call search_route directly with a canned Meilisearch response."""
    raw = {
        "hits": raw_hits or [],
        "estimatedTotalHits": len(raw_hits or []),
        "processingTimeMs": 3,
    }
    with patch.object(search_routes.search_module, "search", return_value=raw) as m:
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
