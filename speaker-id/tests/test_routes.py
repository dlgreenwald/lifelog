"""Unit tests for speaker-id store logic and route integration (mocked encoder + store)."""

import asyncio
import base64
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import numpy as np
import pytest

# --- Unit tests for cosine_similarity ---


def test_cosine_similarity_identical():
    """Identical vectors have similarity of 1.0."""
    from speaker_id.routes import cosine_similarity

    a = np.array([1.0, 0.0, 0.0])
    b = np.array([1.0, 0.0, 0.0])
    assert abs(cosine_similarity(a, b) - 1.0) < 1e-6


def test_cosine_similarity_orthogonal():
    """Orthogonal vectors have similarity of 0.0."""
    from speaker_id.routes import cosine_similarity

    assert abs(cosine_similarity(np.array([1.0, 0.0]), np.array([0.0, 1.0]))) < 1e-6


def test_cosine_similarity_opposite():
    """Opposite vectors have similarity of -1.0."""
    from speaker_id.routes import cosine_similarity

    assert (
        abs(cosine_similarity(np.array([1.0, 0.0]), np.array([-1.0, 0.0])) + 1.0) < 1e-6
    )


def test_cosine_similarity_partial():
    """Partially aligned vectors fall between 0 and 1."""
    from speaker_id.routes import cosine_similarity

    score = cosine_similarity(np.array([1.0, 0.0]), np.array([1.0, 1.0]))
    assert 0.0 < score < 1.0


def test_compute_centroid_normalizes_before_and_after_mean():
    from speaker_id.routes import compute_centroid

    embeddings = [np.array([3.0, 0.0]), np.array([0.0, 5.0])]
    centroid = compute_centroid(embeddings)
    np.testing.assert_allclose(
        centroid, [1.0, 1.0] / np.linalg.norm([1.0, 1.0]), atol=1e-6
    )


# --- Store unit tests (mocked pool) ---


class _MockConn:
    def __init__(self, fetch=None, fetchrow=None):
        self._fetch = fetch
        self._fetchrow = fetchrow
        self.calls: list[tuple] = []

    def transaction(self):
        return self

    async def fetch(self, *args, **kwargs):
        self.calls.append(("fetch", args, kwargs))
        if self._fetch is None:
            return []
        return self._fetch

    async def fetchrow(self, *args, **kwargs):
        self.calls.append(("fetchrow", args, kwargs))
        if self._fetchrow is None:
            return None
        return self._fetchrow

    async def execute(self, *args, **kwargs):
        self.calls.append(("execute", args, kwargs))
        return "UPDATE 1"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _store_with(conn):
    from speaker_id.store import VoiceprintStore

    s = VoiceprintStore()
    pool = MagicMock()
    pool.acquire.return_value = conn
    s._pool = pool
    return s


@pytest.mark.asyncio
async def test_match_and_absorb_resolves_best_speaker():
    store = _store_with(
        _MockConn(
            fetchrow={"embedding": "[1.0, 0.0]", "weight": 2.0, "sample_count": 2}
        )
    )
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
            {
                "speaker_id": 8,
                "name": "Bob",
                "is_self": False,
                "embedding": "[0.0, 1.0]",
                "sample_count": 1,
                "weight": 1.0,
            },
        ]
        result = await store.match_and_absorb(1, [1.0, 0.0], weight=1.0)
    assert result["speaker_id"] == 7
    assert result["name"] == "Alice"
    assert result["similarity"] == 1.0


@pytest.mark.asyncio
async def test_match_and_absorb_below_match_threshold_returns_none():
    store = _store_with(_MockConn())
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
        ]
        # Orthogonal to the only print: below the 0.75 match threshold
        result = await store.match_and_absorb(1, [0.0, 1.0])
    assert result is None


@pytest.mark.asyncio
async def test_match_only_group_above_absorb_threshold_never_touches_centroid():
    """Regression (2026-12-08): a group below the enrollment minimums
    (weight=None) that scores >= absorb_threshold must MATCH without
    absorbing — the absorb block previously entered with weight=None and
    crashed the resolve endpoint with a TypeError."""
    conn = _MockConn()
    store = _store_with(conn)
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
        ]
        # Identical to the print (similarity 1.0 >= absorb_threshold) but
        # weight=None: match-only, the centroid must be untouched.
        result = await store.match_and_absorb(1, [1.0, 0.0], weight=None)
    assert result["speaker_id"] == 7
    assert result["similarity"] == 1.0
    # No absorb transaction ran against the centroid
    assert not any(kind == "execute" for kind, _, _ in conn.calls)


@pytest.mark.asyncio
async def test_match_and_absorb_high_confidence_updates_centroid():
    """A match above absorb_threshold blends the centroid and bumps counts (#162)."""
    conn = _MockConn(
        fetchrow={"embedding": "[1.0, 0.0]", "weight": 2.0, "sample_count": 2}
    )
    store = _store_with(conn)
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
        ]
        result = await store.match_and_absorb(1, [1.0, 0.0], weight=1.0)
    assert result["speaker_id"] == 7
    # The centroid absorb must have run: blended UPDATE with the sample's
    # duration weight as the 4th bind parameter (#162 duration-weighted mean)
    update_sql, update_args = next(
        (args[0], args) for kind, args, _ in conn.calls if kind == "execute"
    )
    assert "weight = weight + $4" in update_sql
    assert "sample_count = sample_count + 1" in update_sql
    assert update_args[3] == 1.0
    assert "FOR UPDATE" in next(
        args[0] for kind, args, _ in conn.calls if kind == "fetchrow"
    )


@pytest.mark.asyncio
async def test_match_and_absorb_below_absorb_threshold_skips_update():
    """Match above 0.75 but below 0.85 resolves the label without touching the centroid."""
    conn = _MockConn()
    store = _store_with(conn)
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
        ]
        # ~0.893 similarity to [1,0] — above match (0.75), below absorb (0.85)? No:
        # pick a vector at ~0.8: [0.8, 0.6] normalized
        result = await store.match_and_absorb(1, [0.8, 0.6], weight=1.0)
    assert result["speaker_id"] == 7
    assert not any(kind == "execute" for kind, _, _ in conn.calls)


@pytest.mark.asyncio
async def test_match_without_weight_never_absorbs():
    """No weight (non-eligible group) → match-only: clips below the enrollment
    minimums may resolve a label but never enter the VP (#162 policy)."""
    conn = _MockConn()
    store = _store_with(conn)
    with patch.object(store, "fetch_user_speakers", new_callable=AsyncMock) as fetch:
        fetch.return_value = [
            {
                "speaker_id": 7,
                "name": "Alice",
                "is_self": False,
                "embedding": "[1.0, 0.0]",
                "sample_count": 2,
                "weight": 2.0,
            },
        ]
        result = await store.match_and_absorb(1, [1.0, 0.0], weight=None)
    assert result["speaker_id"] == 7
    assert result["similarity"] == 1.0
    assert not any(kind == "execute" for kind, _, _ in conn.calls)


@pytest.mark.asyncio
async def test_enroll_creates_speaker_and_print():
    from speaker_id.store import VoiceprintStore

    conn = _MockConn(
        fetch=[{"name": "Felix Freeman"}],
        fetchrow={"id": 42, "name": "Fiona Fletcher"},
    )
    store = VoiceprintStore()
    pool = MagicMock()
    pool.acquire.return_value = conn
    store._pool = pool

    speaker = await store.enroll(1, [0.6, 0.8], weight=30.0)
    assert speaker == {"id": 42, "name": "Fiona Fletcher"}
    speakers_sql = next(args[0] for kind, args, _ in conn.calls if kind == "fetchrow")
    vp_sql = next(args[0] for kind, args, _ in conn.calls if kind == "execute")
    assert "INSERT INTO speakers" in speakers_sql
    assert "INSERT INTO voiceprints" in vp_sql
    assert "::vector" in vp_sql


# --- Route integration tests (encoder + store mocked) ---


def _resolve_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from speaker_id.routes import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _patch_route_store(matched=None, created_speaker=None):
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        store_mock = MagicMock()
        store_mock.match_and_absorb = AsyncMock(return_value=matched)
        store_mock.enroll = AsyncMock(return_value=created_speaker)
        store_mock.save_recording_embedding = AsyncMock()
        store_mock.match_stored = AsyncMock(return_value=[])
        with patch("speaker_id.routes.store", store_mock):
            yield store_mock

    return _ctx()


def test_resolve_matched():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([3.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(
            matched={"speaker_id": 7, "name": "Alice", "similarity": 0.95}
        ) as store_mock,
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "weight": 30.0,
                "enroll_eligible": False,
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data["matched"] is True
    assert data["created"] is False
    assert data["speaker_id"] == 7
    assert data["name"] == "Alice"
    # Non-eligible group: absorb disabled (weight=None → match-only)
    store_mock.match_and_absorb.assert_awaited_once_with(1, ANY, None)


def test_resolve_enrolls_when_eligible_and_no_match():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([0.0, 5.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(
            matched=None, created_speaker={"id": 42, "name": "Fiona Fletcher"}
        ),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "weight": 30.0,
                "enroll_eligible": True,
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data["matched"] is False
    assert data["created"] is True
    assert data["speaker_id"] == 42


def test_resolve_no_match_not_eligible_skips():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([0.0, 5.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(matched=None, created_speaker=None),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "weight": 3.0,
                "enroll_eligible": False,
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data == {"matched": False, "created": False}


def test_resolve_requires_user_id():
    with patch(
        "speaker_id.routes.encoder.extract_embedding", return_value=np.array([1.0])
    ):
        response = _resolve_client().post(
            "/resolve",
            json={"audio_b64": [base64.b64encode(b"fake-opus").decode()]},
        )
    assert response.status_code == 422


def test_resolve_riff_passthrough_skips_opus_conversion():
    wav = b"RIFF" + b"\x00" * 32
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([1.0, 0.0]),
        ) as embed,
        patch("speaker_id.routes.opus_to_wav") as convert,
        _patch_route_store(matched=None, created_speaker=None),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(wav).decode()],
            },
        )
    assert response.status_code == 200
    convert.assert_not_called()
    embed.assert_called_once_with(wav)


def test_resolve_no_valid_audio_400():
    """No decodable audio returns 400."""
    with patch("speaker_id.routes.encoder.extract_embedding") as embed:
        response = _resolve_client().post(
            "/resolve",
            json={"user_id": 1, "audio_b64": ["not-base64!!"]},
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "no valid audio"
    embed.assert_not_called()


# --- CUDA OOM retry behavior ---


def _oom():
    import torch

    return torch.OutOfMemoryError("CUDA out of memory")


def test_resolve_oom_retry_recovers_segment():
    """A segment that OOMs once is retried after empty_cache and counted."""
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            side_effect=[_oom(), np.array([2.0, 0.0])],
        ) as embed,
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        patch("speaker_id.routes.torch.cuda.empty_cache") as empty_cache,
        _patch_route_store(matched=None, created_speaker=None),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
            },
        )
    assert response.status_code == 200
    assert embed.call_count == 2
    empty_cache.assert_called_once_with()


def test_resolve_oom_retry_exhausted_skips_segment_but_keeps_others(caplog):
    """Persistent OOM drops only that segment — with a logged warning."""
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            side_effect=[_oom(), _oom(), np.array([0.0, 3.0])],
        ) as embed,
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(matched=None, created_speaker=None),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [
                    base64.b64encode(b"fake-opus").decode(),
                    base64.b64encode(b"fake-opus").decode(),
                ],
            },
        )
    assert response.status_code == 200
    assert embed.call_count == 3
    assert "segment_skipped_after_oom_retry" in caplog.text


def test_resolve_oom_exhausted_all_segments_returns_400():
    """Zero embeddings after exhausted retries is a 400, not a 500."""
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            side_effect=[_oom(), _oom()],
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "no valid audio"


def test_resolve_non_oom_runtime_error_skips_without_retry():
    """Non-OOM RuntimeErrors skip immediately — one attempt, no retry."""
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            side_effect=[RuntimeError("decode failed")],
        ) as embed,
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
            },
        )
    assert response.status_code == 400
    assert embed.call_count == 1


def test_resolve_succeeds_after_resolve_complete_log(caplog):
    """Regression (#171): the resolve_complete log used structlog-style kwargs
    with stdlib logging — every successful resolve 500'd at the final log line,
    AFTER the store transaction committed, so the worker saw a 500 and dropped
    every resolved label. Asserts the response is 200 end-to-end.

    caplog.at_level(INFO) is required: pytest's default WARNING level gates the
    buggy logger.info call *before* kwargs validation, hiding the bug."""
    import logging

    with (
        caplog.at_level(logging.INFO, logger="speaker_id.routes"),
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([1.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(
            matched={"speaker_id": 7, "name": "Alice", "similarity": 0.95}
        ),
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "weight": 30.0,
                "enroll_eligible": True,
            },
        )
    assert response.status_code == 200
    assert response.json()["matched"] is True


# --- VP persistence (#159): keyed resolve persists; /match-stored vector math ---


def test_resolve_persists_embedding_when_keyed():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([3.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(
            matched={"speaker_id": 7, "name": "Alice", "similarity": 0.95}
        ) as store_mock,
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "weight": 30.0,
                "enroll_eligible": True,
                "recording_id": 99,
                "label_key": "0:SPEAKER_00",
                "duration": 45.0,
            },
        )
    assert response.status_code == 200
    store_mock.save_recording_embedding.assert_awaited_once_with(
        1,
        99,
        "0:SPEAKER_00",
        store_mock.save_recording_embedding.call_args.args[3],
        45.0,
        matched_speaker_id=7,
        similarity=0.95,
    )


def test_resolve_skips_persist_when_unkeyed():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([3.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store() as store_mock,
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
            },
        )
    assert response.status_code == 200
    store_mock.save_recording_embedding.assert_not_awaited()


def test_resolve_persists_even_when_unmatched():
    """Unmatched vectors are the raw material retro sweeps match against."""
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([3.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store(matched=None) as store_mock,
    ):
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "recording_id": 99,
                "label_key": "0:SPEAKER_00",
                "duration": 12.0,
            },
        )
    assert response.status_code == 200
    assert response.json()["matched"] is False
    store_mock.save_recording_embedding.assert_awaited_once()
    call = store_mock.save_recording_embedding.await_args
    assert call.kwargs["matched_speaker_id"] is None  # unmatched stays claimable


def test_resolve_persist_failure_does_not_fail_resolve():
    with (
        patch(
            "speaker_id.routes.encoder.extract_embedding",
            return_value=np.array([3.0, 0.0]),
        ),
        patch("speaker_id.routes.opus_to_wav", return_value=b"wav"),
        _patch_route_store() as store_mock,
    ):
        store_mock.save_recording_embedding = AsyncMock(
            side_effect=RuntimeError("pg down")
        )
        response = _resolve_client().post(
            "/resolve",
            json={
                "user_id": 1,
                "audio_b64": [base64.b64encode(b"fake-opus").decode()],
                "recording_id": 99,
                "label_key": "0:SPEAKER_00",
            },
        )
    assert response.status_code == 200
    assert response.json()["matched"] is False


def test_match_stored():
    with _patch_route_store() as store_mock:
        store_mock.match_stored = AsyncMock(
            return_value=[
                {
                    "recording_id": 555,
                    "label_key": "0:SPEAKER_03",
                    "similarity": 0.91,
                    "speaker_id": 7,
                    "name": "Alice",
                }
            ]
        )
        response = _resolve_client().post(
            "/match-stored", json={"user_id": 1, "speaker_id": 7}
        )
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["matches"][0]["recording_id"] == 555


def test_match_stored_requires_ids():
    response = _resolve_client().post("/match-stored", json={})
    assert response.status_code == 422


# --- Store-level tests for the recording_embeddings table (mock conn) ---


class TestRecordingEmbeddingStore:
    def test_save_recording_embedding_upsert(self):
        from speaker_id.store import VoiceprintStore

        conn = _MockConn()
        s = VoiceprintStore()
        pool = MagicMock()
        pool.acquire.return_value = conn
        s._pool = pool
        asyncio.run(s.save_recording_embedding(1, 99, "0:SPEAKER_00", [1.0, 0.0], 45.0))
        sql = next(c for c in conn.calls if c[0] == "execute")[1][0]
        assert "INSERT INTO recording_embeddings" in sql
        assert "ON CONFLICT (recording_id, label_key)" in sql
        assert "speaker_id = EXCLUDED.speaker_id" in sql  # attribution follows resolve

    def test_match_stored_absorbs_and_returns_matches(self):
        from speaker_id.store import VoiceprintStore

        conn = _MockConn()
        s = VoiceprintStore()
        pool = MagicMock()
        pool.acquire.return_value = conn
        s._pool = pool

        centroid = "[" + ",".join("1.0" for _ in range(192)) + "]"
        same = "[" + ",".join("0.99" for _ in range(192)) + "]"
        far = "[" + ",".join("-1.0" for _ in range(192)) + "]"

        async def fetchrow(query, *args, **kwargs):
            assert "voiceprints" in query
            return {"embedding": centroid, "weight": 10.0, "name": "Alice"}

        async def fetch(query, *args, **kwargs):
            assert "recording_embeddings" in query
            assert "speaker_id IS NULL" in query  # only claimable rows
            return [
                {
                    "recording_id": 555,
                    "label_key": "0:S1",
                    "embedding": same,
                    "duration": 30.0,
                },
                {
                    "recording_id": 556,
                    "label_key": "1:S2",
                    "embedding": far,
                    "duration": 30.0,
                },
            ]

        conn.fetchrow = fetchrow
        conn.fetch = fetch

        matches = asyncio.run(s.match_stored(1, 7))
        assert [m["recording_id"] for m in matches] == [555]
        assert matches[0]["similarity"] > 0.9
        assert matches[0]["speaker_id"] == 7
        executes = [c[1][0] for c in conn.calls if c[0] == "execute"]
        assert "UPDATE voiceprints" in executes[-2]
        # matched rows are CLAIMED so future sweeps never re-absorb them
        assert "UPDATE recording_embeddings" in executes[-1]
        assert "speaker_id = $1" in executes[-1]
        assert "speaker_id IS NULL" in executes[-1]


def test_match_stored_does_not_absorb_twice():
    """Second sweep run: previously claimed rows are filtered out server-side,
    so the store never re-absorbs the same history into the centroid."""
    from speaker_id.store import VoiceprintStore

    conn = _MockConn()
    s = VoiceprintStore()
    pool = MagicMock()
    pool.acquire.return_value = conn
    s._pool = pool

    async def fetchrow(query, *args, **kwargs):
        return {
            "embedding": "[" + ",".join("1.0" for _ in range(192)) + "]",
            "weight": 10.0,
            "name": "Alice",
        }

    async def fetch(query, *args, **kwargs):
        # the SQL itself filters claimed rows — nothing comes back twice
        return []

    conn.fetchrow = fetchrow
    conn.fetch = fetch

    matches = asyncio.run(s.match_stored(1, 7))
    assert matches == []
