"""Tests for the #185 targeted re-ID CLI (orchestration with mocked pipeline)."""

from unittest.mock import AsyncMock, patch

import pytest

from lifelog.reidentify import _resolve_speaker_ids, reidentify_speakers

SPEAKERS = [
    {"id": 1996, "name": "Jennifer Greenwald", "is_self": False, "sample_count": 5},
    {"id": 1727, "name": "Summer Greenwald", "is_self": False, "sample_count": 9},
    {"id": 848, "name": "Felix Freeman", "is_self": False, "sample_count": 2},
]

MATCHES = [
    {"recording_id": 4142, "label_key": "0:SPEAKER_00", "similarity": 0.91},
    {"recording_id": 4141, "label_key": "1:SPEAKER_01", "similarity": 0.88},
    {"recording_id": 4141, "label_key": "0:SPEAKER_00", "similarity": 0.86},
]


def _mock_pipeline(match_result: dict | None = None):
    match_result = match_result or {"matches": MATCHES, "count": len(MATCHES)}
    return (
        patch(
            "lifelog.reidentify.get_speakers",
            new_callable=AsyncMock,
            return_value=SPEAKERS,
        ),
        patch(
            "lifelog.reidentify.match_stored_speaker",
            new_callable=AsyncMock,
            return_value=match_result,
        ),
        patch("lifelog.reidentify._apply_stored_labels", new_callable=AsyncMock),
        patch("lifelog.reidentify.ingest_recording", new_callable=AsyncMock),
        patch("lifelog.reidentify.schedule_relabel_regen", new_callable=AsyncMock),
    )


def test_resolve_speaker_ids_exact_case_insensitive():
    resolved, misses = _resolve_speaker_ids(
        SPEAKERS, ["  summer greenwald ", "Jennifer Greenwald"]
    )
    assert resolved == {
        "  summer greenwald ": 1727,
        "Jennifer Greenwald": 1996,
    }
    assert misses == []


def test_resolve_speaker_ids_requires_exact_name():
    # substring matches must NOT resolve — apply hooks labels permanently
    resolved, misses = _resolve_speaker_ids(SPEAKERS, ["Greenwald"])
    assert resolved == {}
    assert misses == ["Greenwald"]


@pytest.mark.asyncio
async def test_dry_run_makes_no_writes():
    """--dry-run: read-only preview. No claim, relabel, reindex, or regen."""
    get_sp, match, apply, ingest, regen = _mock_pipeline()
    with get_sp, match as m, apply as a, ingest as i, regen as r:
        report = await reidentify_speakers(1, ["Jennifer Greenwald"], dry_run=True)

    # preview ran as a store dry-run (no claim/absorb server-side)
    m.assert_awaited_once_with(1, 1996, dry_run=True)
    a.assert_not_awaited()
    i.assert_not_awaited()
    r.assert_not_awaited()
    assert "(dry run — no database changes were made)" in report
    assert "3 unclaimed embedding(s) in 2 recording(s) would be claimed" in report
    assert "(similarity 0.860..0.910)" in report


@pytest.mark.asyncio
async def test_apply_requires_confirmation():
    """Interactive decline: preview only, zero writes."""
    get_sp, match, apply, ingest, regen = _mock_pipeline()
    with (
        get_sp,
        match as m,
        apply as a,
        ingest as i,
        regen as r,
        patch("builtins.input", return_value="n"),
    ):
        report = await reidentify_speakers(1, ["Jennifer Greenwald"])

    assert "Aborted — no database changes were made." in report
    # the preview matched twice (dry_run + none after decline)
    assert m.await_count == 1
    a.assert_not_awaited()
    i.assert_not_awaited()
    r.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_confirmed_runs_claim_relabel_reindex_regen():
    get_sp, match, apply, ingest, regen = _mock_pipeline()
    with (
        get_sp,
        match as m,
        apply as mock_apply,
        ingest as mock_ingest,
        regen as mock_regen,
    ):
        mock_apply.return_value = 2
        with patch("builtins.input", return_value="y"):
            report = await reidentify_speakers(1, ["Jennifer Greenwald"])

    # preview (read-only) then the real claim
    assert m.await_args_list[0].kwargs == {"dry_run": True}
    assert m.await_args_list[1].kwargs == {"dry_run": False}
    mock_apply.assert_awaited_once_with({"id": 1}, 1996, MATCHES)
    # distinct recordings reindexed; duplicates collapsed
    assert sorted(await_args.args for await_args in mock_ingest.await_args_list) == [
        (1, 4141),
        (1, 4142),
    ]
    assert sorted(mock_regen.await_args.args[1]) == [4141, 4142]
    assert (
        "'Jennifer Greenwald' (#1996): 3 embedding(s) claimed, 2 recording(s) relabeled"
        in report
    )


@pytest.mark.asyncio
async def test_yes_flag_skips_prompt():
    get_sp, match, apply, ingest, regen = _mock_pipeline()
    with (
        get_sp,
        match,
        apply as mock_apply,
        ingest,
        regen,
        patch("builtins.input") as mock_input,
    ):
        mock_apply.return_value = 1
        await reidentify_speakers(1, ["Jennifer Greenwald"], assume_yes=True)

    mock_input.assert_not_called()  # scripted runs never prompt
    mock_apply.assert_awaited_once()


@pytest.mark.asyncio
async def test_nothing_to_apply_skips_confirmation():
    get_sp, match, apply, ingest, regen = _mock_pipeline({"matches": [], "count": 0})
    with (
        get_sp,
        match,
        apply as mock_apply,
        ingest,
        regen as mock_regen,
        patch("builtins.input") as mock_input,
    ):
        report = await reidentify_speakers(1, ["Felix Freeman"])

    assert "Nothing to apply." in report
    mock_input.assert_not_called()
    mock_apply.assert_not_awaited()
    mock_regen.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_names_skipped_but_known_still_run():
    get_sp, match, apply, ingest, regen = _mock_pipeline()
    with (
        get_sp,
        match as m,
        apply,
        ingest,
        regen,
        patch("builtins.input", return_value="y"),
    ):
        report = await reidentify_speakers(1, ["Summer Greenwald", "Fionna Fletcher"])

    assert "SKIP (no enrolled speaker with that name): Fionna Fletcher" in report
    assert m.await_args_list[0].args[1] == 1727  # only the known name ran
    assert m.await_args_list[0].kwargs == {"dry_run": True}  # preview only
