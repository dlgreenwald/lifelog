"""Mock integration tests for photo upload/read routes."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lifelog.auth import validate_oidc_token
from lifelog.routes.photos import MAX_PHOTO_SIZE, router, validate_upload_auth

NOW = 1_700_000_000

JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-data"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-data"
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"fake-webp-data"
HEIC = b"\x00\x00\x00\x18ftypheic\x00" + b"fake-heic-data"
AVIF = b"\x00\x00\x00\x18ftypavif\x00" + b"fake-avif-data"


def _naive_utc(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC).replace(tzinfo=None)


def _app(user_id: int = 1):
    """Build a test app with both auth dependencies overridden."""
    app = FastAPI()
    app.include_router(router)

    async def fake_upload_auth():
        return {
            "id": user_id,
            "name": "Test",
            "encryption_secret": "secret-123",
            "key_salt": b"0123456789abcdef",
        }

    async def fake_oidc(token=None):
        return {
            "id": user_id,
            "name": "Test",
            "tz": "America/New_York",
            "encryption_secret": "secret-123",
            "key_salt": b"0123456789abcdef",
        }

    app.dependency_overrides[validate_upload_auth] = fake_upload_auth
    app.dependency_overrides[validate_oidc_token] = fake_oidc
    return app


@pytest.mark.asyncio
async def test_photo_upload_ok():
    """Valid JPEG upload encrypts, saves, and returns the photo id."""
    app = _app()

    with (
        patch("lifelog.routes.photos._current_epoch", return_value=NOW),
        patch(
            "lifelog.routes.photos.get_photo_by_hash", new_callable=AsyncMock
        ) as mock_hash,
        patch("lifelog.routes.photos.save_photo", new_callable=AsyncMock) as mock_save,
        patch(
            "lifelog.routes.photos.photo_crypto.encrypt_photo", return_value="uuid.enc"
        ),
    ):
        mock_hash.return_value = None
        mock_save.return_value = {"id": 42, "duplicate": False}
        client = TestClient(app)
        response = client.post(
            "/photos",
            files={"file": ("photo_1700000000.jpg", JPEG, "image/jpeg")},
            data={"captured_at": str(NOW)},
        )

    assert response.status_code == 200
    data = response.json()
    assert data == {"status": "ok", "photo_id": 42, "duplicate": False}
    save_kwargs = mock_save.call_args
    assert save_kwargs.args[1] == _naive_utc(NOW)
    assert save_kwargs.args[2] == "uuid.enc"
    assert save_kwargs.args[3] == "image/jpeg"


@pytest.mark.asyncio
async def test_photo_upload_rejects_non_image():
    """Non-image bytes are rejected with 415; nothing is stored."""
    app = _app()

    with (
        patch("lifelog.routes.photos._current_epoch", return_value=NOW),
        patch(
            "lifelog.routes.photos.photo_crypto.encrypt_photo", return_value="uuid.enc"
        ) as mock_encrypt,
    ):
        client = TestClient(app)
        response = client.post(
            "/photos",
            files={"file": ("note.txt", b"just some text", "text/plain")},
            data={"captured_at": str(NOW)},
        )

    assert response.status_code == 415
    mock_encrypt.assert_not_called()


@pytest.mark.asyncio
async def test_photo_upload_rejects_oversized():
    """Photos larger than MAX_PHOTO_SIZE are rejected with 413."""
    app = _app()
    big = b"\xff\xd8\xff" + b"x" * MAX_PHOTO_SIZE

    with patch("lifelog.routes.photos._current_epoch", return_value=NOW):
        client = TestClient(app)
        response = client.post(
            "/photos",
            files={"file": ("big.jpg", big, "image/jpeg")},
            data={"captured_at": str(NOW)},
        )

    assert response.status_code == 413


@pytest.mark.asyncio
async def test_photo_upload_rejects_invalid_captured_at():
    """captured_at must be positive and not in the far future."""
    app = _app()

    with patch("lifelog.routes.photos._current_epoch", return_value=NOW):
        client = TestClient(app)
        for bad in ("0", "-5", str(NOW + 10_000)):
            response = client.post(
                "/photos",
                files={"file": ("p.jpg", JPEG, "image/jpeg")},
                data={"captured_at": bad},
            )
            assert response.status_code == 422, f"captured_at={bad}"


@pytest.mark.asyncio
async def test_photo_upload_duplicate_skips_storage():
    """A photo whose sha256 already exists returns the existing id without re-storing."""
    app = _app()

    with (
        patch("lifelog.routes.photos._current_epoch", return_value=NOW),
        patch(
            "lifelog.routes.photos.get_photo_by_hash", new_callable=AsyncMock
        ) as mock_hash,
        patch("lifelog.routes.photos.save_photo", new_callable=AsyncMock) as mock_save,
        patch(
            "lifelog.routes.photos.photo_crypto.encrypt_photo", return_value="uuid.enc"
        ) as mock_encrypt,
    ):
        mock_hash.return_value = {"id": 7}
        client = TestClient(app)
        response = client.post(
            "/photos",
            files={"file": ("photo.jpg", JPEG, "image/jpeg")},
            data={"captured_at": str(NOW)},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "photo_id": 7, "duplicate": True}
    mock_encrypt.assert_not_called()
    mock_save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,expected_ct",
    [
        (JPEG, "image/jpeg"),
        (PNG, "image/png"),
        (WEBP, "image/webp"),
        (HEIC, "image/heic"),
        (AVIF, "image/avif"),
    ],
)
async def test_photo_upload_accepts_formats(payload, expected_ct):
    """JPEG, PNG, WebP, HEIC, and AVIF are all sniffed and accepted."""
    app = _app()

    with (
        patch("lifelog.routes.photos._current_epoch", return_value=NOW),
        patch(
            "lifelog.routes.photos.get_photo_by_hash", new_callable=AsyncMock
        ) as mock_hash,
        patch("lifelog.routes.photos.save_photo", new_callable=AsyncMock) as mock_save,
        patch(
            "lifelog.routes.photos.photo_crypto.encrypt_photo", return_value="uuid.enc"
        ),
    ):
        mock_hash.return_value = None
        mock_save.return_value = {"id": 1, "duplicate": False}
        client = TestClient(app)
        response = client.post(
            "/photos",
            files={"file": ("photo", payload, "application/octet-stream")},
            data={"captured_at": str(NOW)},
        )

    assert response.status_code == 200
    assert mock_save.call_args.args[3] == expected_ct


@pytest.mark.asyncio
async def test_list_photos():
    """GET /photos returns metadata with stable URIs for the [start, end) window."""
    app = _app()
    rows = [
        {
            "id": 5,
            "captured_at": datetime(2024, 1, 15, 10, 0, 0),
            "content_type": "image/jpeg",
            "sha256": "ab",
        }
    ]

    with patch(
        "lifelog.routes.photos.get_photos_in_range", new_callable=AsyncMock
    ) as mock_range:
        mock_range.return_value = rows
        client = TestClient(app)
        response = client.get("/photos?start=100&end=200")

    assert response.status_code == 200
    data = response.json()
    assert data["photos"] == [
        {
            "id": 5,
            "uri": "/api/v1/photos/5",
            "captured_at": "2024-01-15T10:00:00",
            "content_type": "image/jpeg",
        }
    ]
    mock_range.assert_awaited_once()
    assert mock_range.call_args.args[1] == _naive_utc(100)
    assert mock_range.call_args.args[2] == _naive_utc(200)


@pytest.mark.asyncio
async def test_list_photos_bad_range():
    """end <= start is rejected."""
    app = _app()
    client = TestClient(app)
    response = client.get("/photos?start=200&end=200")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_get_photo_bytes():
    """GET /photos/{id} streams decrypted bytes with private cache + ETag headers."""
    app = _app()
    photo = {
        "id": 5,
        "photo_filename": "uuid.enc",
        "content_type": "image/jpeg",
        "sha256": "deadbeef",
        "captured_at": datetime(2024, 1, 15, 10, 0, 0),
    }

    with (
        patch("lifelog.routes.photos.get_photo", new_callable=AsyncMock) as mock_gp,
        patch(
            "lifelog.routes.photos.photo_crypto.decrypt_photo", return_value=JPEG
        ) as mock_decrypt,
    ):
        mock_gp.return_value = photo
        client = TestClient(app)
        response = client.get("/photos/5")

    assert response.status_code == 200
    assert response.content == JPEG
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["etag"] == '"deadbeef"'
    assert response.headers["cache-control"] == "private, max-age=86400"
    mock_decrypt.assert_called_once_with("uuid.enc", "secret-123", b"0123456789abcdef")


@pytest.mark.asyncio
async def test_get_photo_bytes_304():
    """If-None-Match matching the stored sha256 returns 304 without decrypting."""
    app = _app()
    photo = {
        "id": 5,
        "photo_filename": "uuid.enc",
        "content_type": "image/jpeg",
        "sha256": "deadbeef",
        "captured_at": datetime(2024, 1, 15, 10, 0, 0),
    }

    with (
        patch("lifelog.routes.photos.get_photo", new_callable=AsyncMock) as mock_gp,
        patch(
            "lifelog.routes.photos.photo_crypto.decrypt_photo", return_value=JPEG
        ) as mock_decrypt,
    ):
        mock_gp.return_value = photo
        client = TestClient(app)
        response = client.get("/photos/5", headers={"If-None-Match": '"deadbeef"'})

    assert response.status_code == 304
    assert response.headers["etag"] == '"deadbeef"'
    mock_decrypt.assert_not_called()


@pytest.mark.asyncio
async def test_get_photo_bytes_wrong_owner():
    """A photo owned by another user is indistinguishable from missing."""
    app = _app(user_id=2)

    with patch("lifelog.routes.photos.get_photo", new_callable=AsyncMock) as mock_gp:
        mock_gp.return_value = None
        client = TestClient(app)
        response = client.get("/photos/5")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_photo_bytes_missing_file():
    """A DB row whose backing file vanished returns 404."""
    app = _app()
    photo = {
        "id": 5,
        "photo_filename": "uuid.enc",
        "content_type": "image/jpeg",
        "sha256": "deadbeef",
        "captured_at": datetime(2024, 1, 15, 10, 0, 0),
    }

    with (
        patch("lifelog.routes.photos.get_photo", new_callable=AsyncMock) as mock_gp,
        patch(
            "lifelog.routes.photos.photo_crypto.decrypt_photo",
            side_effect=OSError("no such file"),
        ),
    ):
        mock_gp.return_value = photo
        client = TestClient(app)
        response = client.get("/photos/5")

    assert response.status_code == 404
