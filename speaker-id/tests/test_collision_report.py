"""Tests for the #185 collision-report CLI (pure math/format paths; no DB)."""

import numpy as np
import pytest

from speaker_id.collision_report import (
    Centroid,
    CrossClaim,
    find_collision_pairs,
    find_cross_claims,
    format_report,
)


def _centroid(speaker_id: int, name: str, vec, user_id: int = 1) -> Centroid:
    return Centroid(
        speaker_id=speaker_id,
        user_id=user_id,
        name=name,
        sample_count=3,
        recording_count=2,
        vec=np.asarray(vec, dtype=np.float32),
    )


def _unit(*dims: int, dim: int = 4) -> list[float]:
    v = [0.0] * dim
    for d in dims:
        v[d] = 1.0
    return v


def test_identical_centroids_land_in_merge_band():
    a = _centroid(1, "Twin A", _unit(0, 1))
    b = _centroid(2, "Twin B", _unit(0, 1))
    pairs = find_collision_pairs([a, b], merge_threshold=0.85, match_threshold=0.75)
    assert len(pairs) == 1
    assert pairs[0].similarity >= 0.85
    assert {pairs[0].a.speaker_id, pairs[0].b.speaker_id} == {1, 2}


def test_orthogonal_centroids_are_not_reported():
    a = _centroid(1, "A", _unit(0))
    b = _centroid(2, "B", _unit(1))
    assert find_collision_pairs([a, b], 0.85, 0.75) == []


def test_drift_band_pairs_reported_as_match_not_merge():
    # sim 0.8 (above the 0.75 match floor, below the 0.85 merge floor)
    a = _centroid(1, "A", _unit(0))
    b = _centroid(2, "B", [0.8, 0.6, 0.0, 0.0])
    pairs = find_collision_pairs([a, b], merge_threshold=0.85, match_threshold=0.75)
    assert len(pairs) == 1
    assert pairs[0].similarity == pytest.approx(0.80)


def test_cross_user_pairs_never_reported():
    a = _centroid(1, "A", _unit(0, 1), user_id=1)
    b = _centroid(2, "B", _unit(0, 1), user_id=2)
    assert find_collision_pairs([a, b], 0.85, 0.75) == []


def test_findings_sorted_by_similarity_desc():
    a = _centroid(1, "A", _unit(0, 1))
    b = _centroid(2, "B", _unit(0, 1))
    c = _centroid(3, "C", [0.6, 0.8, 0.0, 0.0])
    pairs = find_collision_pairs([a, b, c], 0.85, 0.75)
    sims = [p.similarity for p in pairs]
    assert sims == sorted(sims, reverse=True)


def test_cross_claims_flag_other_centroid_affinity():
    owner = _centroid(1, "Owner", _unit(0, 1))
    other = _centroid(2, "Other", _unit(2, 3))
    # claimed to Owner, but very close to Other
    claims = find_cross_claims(
        [owner, other],
        [(1, 1, "4142:chunk0", np.asarray(_unit(2, 3), dtype=np.float32))],
        match_threshold=0.75,
    )
    assert len(claims) == 1
    assert claims[0].owner.speaker_id == 1
    assert claims[0].other.speaker_id == 2
    assert claims[0].recording_id == 4142
    assert claims[0].similarity >= 0.75


def test_cross_claims_skip_owner_dominant_rows():
    owner = _centroid(1, "Owner", _unit(0, 1))
    other = _centroid(2, "Other", _unit(2, 3))
    claims = find_cross_claims(
        [owner, other],
        [(1, 1, "4142:chunk0", np.asarray(_unit(0, 1), dtype=np.float32))],
        match_threshold=0.75,
    )
    assert claims == []


def test_format_report_sections():
    a = _centroid(1, "A", _unit(0))
    b = _centroid(2, "B", _unit(0))
    # sim 0.8 to both a and b: drift band, below the 0.85 merge floor
    c = _centroid(3, "C", [0.8, 0.6, 0.0, 0.0])
    pairs = find_collision_pairs([a, b, c], 0.85, 0.75)
    report = format_report(pairs, [], merge_threshold=0.85, match_threshold=0.75)

    assert "== Centroid collision report ==" in report
    assert "-- WOULD MERGE (1) --" in report
    assert "-- WOULD MATCH, drift-band (2) --" in report
    assert "-- MISATTRIBUTED EMBEDDINGS (0) --" in report
    assert "(none)" in report


def test_format_report_truncates_long_cross_claim_lists():
    a = _centroid(1, "A", _unit(0, 1))
    b = _centroid(2, "B", _unit(2, 3))
    claims = [
        CrossClaim(
            user_id=1,
            owner=a,
            other=b,
            recording_id=1000 + i,
            label_key="k",
            similarity=0.9,
        )
        for i in range(60)
    ]
    report = format_report([], claims, 0.85, 0.75)
    assert "... and 10 more" in report
    assert report.count("recording 1") <= 50
