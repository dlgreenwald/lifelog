"""Mock integration tests for speaker rename/merge/delete routes (#162: orchestrated with the speaker-id service)."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.auth import validate_oidc_token
from lifelog.routes.speakers import router


def _app_with_mocks(oidc_user=None):
    """Build a test app with dependency overrides."""
    app = FastAPI()
    app.include_router(router)

    async def fake_oidc(token=None):
        return oidc_user or {"id": 1, "name": "Test", "encryption_secret": "sec"}

    app.dependency_overrides[validate_oidc_token] = fake_oidc
    return app


def _mock_response(status_code):
    response = httpx.Response(
        status_code=status_code, request=httpx.Request("POST", "http://speaker-id/x")
    )
    return response


def _service_patch(name, status_code=200):
    """Patch a speaker_client.service_* helper to return ok/404/409 as specified."""
    if status_code in (404, 409):
        return patch(
            f"lifelog.pipeline.speaker_client.{name}",
            new_callable=AsyncMock,
            side_effect=httpx.HTTPStatusError(
                "err",
                request=httpx.Request("POST", "x"),
                response=_mock_response(status_code),
            ),
        )
    return patch(
        f"lifelog.pipeline.speaker_client.{name}",
        new_callable=AsyncMock,
        return_value=True,
    )


def _domain_patch(name, return_value=None):
    """Domain mock: None = speaker missing (route 404s); a list of recording
    ids = affected recordings (route reindexes each)."""
    return patch(
        f"lifelog.routes.speakers.{name}",
        new_callable=AsyncMock,
        return_value=return_value if return_value is not None else [7],
    )


def _reindex_patch():
    """Stub the Meilisearch re-upsert hook the routes call per affected
    recording."""
    return patch("lifelog.ingest.ingest_recording", new_callable=AsyncMock)


def _regen_patch():
    """Stub the #210 summary-regen enqueuer the routes call after success."""
    return patch(
        "lifelog.routes.speakers.schedule_relabel_regen", new_callable=AsyncMock
    )


@pytest.mark.asyncio
async def test_rename_speaker():
    """Rename orchestrates service + domain halves."""
    app = _app_with_mocks()

    with (
        _service_patch("service_rename_speaker", 200),
        _domain_patch("rename_speaker") as mock_domain,
        _reindex_patch(),
        _regen_patch() as mock_regen,
    ):
        client = TestClient(app)
        response = client.post(
            "/rename", json={"speaker_id": 9, "name": "Alice Ashford"}
        )

    assert response.status_code == 200
    data = response.json()
    assert data == {"ok": True, "speaker_id": 9, "name": "Alice Ashford"}
    mock_domain.assert_awaited_once_with(1, 9, "Alice Ashford")
    mock_regen.assert_awaited_once()


@pytest.mark.asyncio
async def test_rename_speaker_not_found():
    """Service 404 propagates."""
    app = _app_with_mocks()

    with (
        _service_patch("service_rename_speaker", 404),
        _domain_patch("rename_speaker") as mock_domain,
        _reindex_patch(),
    ):
        client = TestClient(app)
        response = client.post(
            "/rename", json={"speaker_id": 999, "name": "Alice Ashford"}
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Speaker not found"
    # Domain-first order: the domain half ran before the service 404'd
    mock_domain.assert_awaited_once()


@pytest.mark.asyncio
async def test_rename_speaker_duplicate_name():
    """Service 409 (unique name) propagates."""
    app = _app_with_mocks()

    with (
        _service_patch("service_rename_speaker", 409),
        _domain_patch("rename_speaker") as mock_domain,
        _reindex_patch(),
    ):
        client = TestClient(app)
        response = client.post(
            "/rename", json={"speaker_id": 9, "name": "Alice Ashford"}
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Speaker name already exists"
    mock_domain.assert_awaited_once()


@pytest.mark.asyncio
async def test_merge_speakers():
    """Merge orchestrates service + domain halves."""
    app = _app_with_mocks()

    with (
        _service_patch("service_merge_speakers", 200),
        _domain_patch("merge_speakers") as mock_domain,
        _reindex_patch(),
        _regen_patch() as mock_regen,
    ):
        client = TestClient(app)
        response = client.post("/merge", json={"source_id": 3, "target_id": 9})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "speaker_id": 9}
    mock_domain.assert_awaited_once_with(1, 3, 9)
    mock_regen.assert_awaited_once()


@pytest.mark.asyncio
async def test_merge_speakers_self_merge():
    """Merging a speaker into itself returns 400 before any call."""
    app = _app_with_mocks()

    with (
        _service_patch("service_merge_speakers", 200) as mock_service,
        _domain_patch("merge_speakers") as mock_domain,
        _reindex_patch(),
    ):
        client = TestClient(app)
        response = client.post("/merge", json={"source_id": 9, "target_id": 9})

    assert response.status_code == 400
    assert response.json()["detail"] == "Cannot merge a speaker into itself"
    mock_service.assert_not_called()
    mock_domain.assert_not_awaited()


@pytest.mark.asyncio
async def test_merge_speakers_not_found():
    """Service 404 propagates."""
    app = _app_with_mocks()

    with (
        _service_patch("service_merge_speakers", 404),
        _domain_patch("merge_speakers") as mock_domain,
        _reindex_patch(),
    ):
        client = TestClient(app)
        response = client.post("/merge", json={"source_id": 3, "target_id": 999})

    assert response.status_code == 404
    mock_domain.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_speaker():
    """Delete orchestrates service + domain halves."""
    app = _app_with_mocks()

    with (
        _service_patch("service_delete_speaker", 200),
        _domain_patch("delete_speaker") as mock_domain,
        _reindex_patch(),
        _regen_patch() as mock_regen,
    ):
        client = TestClient(app)
        response = client.delete("/9")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    mock_domain.assert_awaited_once_with(1, 9)
    mock_regen.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_speaker_not_found():
    """Service 404 propagates."""
    app = _app_with_mocks()

    with (
        _service_patch("service_delete_speaker", 404),
        _domain_patch("delete_speaker") as mock_domain,
        _reindex_patch(),
    ):
        client = TestClient(app)
        response = client.delete("/999")

    assert response.status_code == 404
    mock_domain.assert_awaited_once()
