"""Store-level tests for match_stored: link-only claiming (#185).

Sweep/re-ID matches CLAIM attribution but never modify the centroid —
historical embeddings cannot feed a polluted centroid back into itself.
"""

import json
from unittest.mock import AsyncMock

import pytest

from speaker_id.store import VoiceprintStore


class _FakeConn:
    def __init__(self, centroid_row, stored_rows):
        self.fetchrow = AsyncMock(return_value=centroid_row)
        self.fetch = AsyncMock(return_value=stored_rows)
        self.execute = AsyncMock()

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _make_store(centroid_row, stored_rows) -> VoiceprintStore:
    store = VoiceprintStore()
    store._pool = _FakePool(_FakeConn(centroid_row, stored_rows))
    return store


def _vec_text(vec) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


CENTROID = {
    "embedding": _vec_text([1.0, 0.0, 0.0, 0.0]),
    "weight": 1.0,
    "name": "Ada Ashford",
}


@pytest.mark.asyncio
async def test_match_stored_claims_all_without_touching_centroid():
    """Both matches (0.90 and 0.80 similarity) are claimed; the centroid is
    never rewritten — link-only (#185): even high-confidence history must not
    blend into the centroid, or a polluted centroid feeds itself."""
    stored = [
        {
            "recording_id": 100,
            "label_key": "0:SPEAKER_00",
            "embedding": _vec_text([0.9, 0.1, 0.0, 0.0]),
            "duration": 2.0,
            "similarity": "0.9000",
        },
        {
            "recording_id": 200,
            "label_key": "1:SPEAKER_00",
            "embedding": _vec_text([0.0, 1.0, 0.0, 0.0]),
            "duration": 5.0,
            "similarity": "0.8000",
        },
    ]
    store = _make_store(CENTROID, stored)

    matches = await store.match_stored(user_id=1, speaker_id=7)

    assert [m["recording_id"] for m in matches] == [100, 200]
    conn = store._pool._conn
    assert conn.execute.await_count == 1  # claim only — no voiceprints UPDATE
    claim_sql = conn.execute.await_args.args[0]
    assert "UPDATE recording_embeddings" in claim_sql
    assert "UPDATE voiceprints" not in claim_sql
    claim_ids = [m["recording_id"] for m in json.loads(conn.execute.await_args.args[3])]
    assert claim_ids == [100, 200]


@pytest.mark.asyncio
async def test_match_stored_dry_run_writes_nothing():
    stored = [
        {
            "recording_id": 100,
            "label_key": "0:SPEAKER_00",
            "embedding": _vec_text([0.9, 0.1, 0.0, 0.0]),
            "duration": 2.0,
            "similarity": "0.9000",
        }
    ]
    store = _make_store(CENTROID, stored)

    matches = await store.match_stored(user_id=1, speaker_id=7, dry_run=True)

    assert [m["recording_id"] for m in matches] == [100]
    conn = store._pool._conn
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_match_stored_no_centroid_returns_empty():
    store = _make_store(None, [])
    assert await store.match_stored(user_id=1, speaker_id=7) == []
