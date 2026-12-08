import hashlib
import time
from datetime import UTC, datetime
from io import BytesIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pillow_heif
import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from PIL import Image, UnidentifiedImageError

from lifelog.auth import validate_oidc_token
from lifelog.crypto import photo_crypto
from lifelog.database import (
    get_photo,
    get_photo_by_hash,
    get_photos_in_range,
    get_user_settings,
    save_photo,
)
from lifelog.routes.upload import validate_upload_auth

logger = structlog.get_logger()

router = APIRouter()

# Maximum photo size: 10 MB (matches the audio chunk cap)
MAX_PHOTO_SIZE = 10 * 1024 * 1024

# Device/phone clock may run slightly ahead of the server; tolerate this much.
FUTURE_TOLERANCE_SECONDS = 300

# Private browser caching only — shared/proxy caches must not store (per-user
# encrypted content behind Authorization headers).
PHOTO_CACHE_CONTROL = "private, max-age=86400"

# HEIC is transcoded to JPEG at ingest so browsers can render it.
JPEG_TRANSCODE_QUALITY = 85

# EXIF capture time: DateTimeOriginal (36867, in the Exif IFD), falling back
# to DateTime (306, base IFD).  Format is the EXIF "TIFF" timestamp.
EXIF_IFD_POINTER = 0x8769
EXIF_TAG_DATETIME_ORIGINAL = 36867
EXIF_TAG_DATETIME = 306
EXIF_TIME_FORMAT = "%Y:%m:%d %H:%M:%S"

DEFAULT_TIMEZONE = "America/New_York"

pillow_heif.register_heif_opener()


def _current_epoch() -> int:
    """Current epoch seconds.  Mock this in tests."""
    return int(time.time())


def _epoch_to_naive_utc(epoch: int) -> datetime:
    """Convert epoch seconds to naive UTC, matching the recorded_at convention."""
    return datetime.fromtimestamp(epoch, tz=UTC).replace(tzinfo=None)


def _sniff_content_type(data: bytes) -> str | None:
    """Return the MIME type for supported image formats via magic bytes, else None."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
        if brand in (b"avif", b"avis"):
            return "image/avif"
    return None


def _validate_captured_at(captured_at: int) -> datetime:
    """Reject non-positive or far-future timestamps; accept the past permissively."""
    if captured_at <= 0:
        raise HTTPException(
            status_code=422, detail="captured_at must be a positive epoch"
        )
    if captured_at > _current_epoch() + FUTURE_TOLERANCE_SECONDS:
        raise HTTPException(status_code=422, detail="captured_at is in the future")
    return _epoch_to_naive_utc(captured_at)


def _user_timezone(name: str | None) -> ZoneInfo:
    """Resolve the user's timezone, falling back to the default on bad values."""
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def _exif_capture_epoch(data: bytes, tz: ZoneInfo) -> int | None:
    """Extract the EXIF capture time as epoch seconds, or None.

    Prefers DateTimeOriginal (36867), falls back to DateTime (306).  EXIF
    times are naive device-local, so they are interpreted in the user's
    timezone.  Unreadable images or unparseable timestamps yield None.
    """
    try:
        exif = Image.open(BytesIO(data)).getexif()
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    raw = exif.get_ifd(EXIF_IFD_POINTER).get(EXIF_TAG_DATETIME_ORIGINAL) or exif.get(
        EXIF_TAG_DATETIME
    )
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", "ignore")
    try:
        naive = datetime.strptime(raw.strip(), EXIF_TIME_FORMAT).replace(tzinfo=tz)
    except ValueError:
        return None
    return int(naive.timestamp())


async def _resolve_captured_at(
    captured_at: int | None, data: bytes, user_id: int
) -> datetime:
    """Resolve capture time: client value (explicit intent) → EXIF
    (user-timezone aware, for clients that omit it) → 422.

    An explicitly-provided ``captured_at`` WINS: a client that sends one is
    asserting intent (the upload modal stamps photos into the recording's
    window, maintainer directive 2026-12-08). EXIF remains the fallback for
    phone-direct uploads where upload time ≠ capture time.
    """
    if captured_at is not None:
        return _validate_captured_at(captured_at)
    settings = await get_user_settings(user_id)
    tz = _user_timezone(settings.get("timezone"))
    exif_epoch = _exif_capture_epoch(data, tz)
    if exif_epoch is not None:
        return _validate_captured_at(exif_epoch)
    raise HTTPException(status_code=422, detail="captured_at required")


def _transcode_heic(data: bytes) -> bytes:
    """Decode a HEIC image and re-encode it as JPEG so browsers can render it."""
    try:
        with Image.open(BytesIO(data)) as img:
            if img.mode != "RGB":
                img = img.convert("RGB")
            out = BytesIO()
            img.save(out, format="JPEG", quality=JPEG_TRANSCODE_QUALITY)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Unable to decode HEIC image"
        ) from exc
    return out.getvalue()


def _etag_matches(header_value: str | None, etag: str) -> bool:
    """RFC 7232 If-None-Match comparison against a strong ETag."""
    if not header_value:
        return False
    for candidate in header_value.split(","):
        candidate = candidate.strip().removeprefix("W/")
        if candidate.strip('"') == etag:
            return True
    return False


@router.post("/photos")
async def upload_photo(
    file: UploadFile,
    captured_at: int | None = Form(None),
    user: dict = Depends(validate_upload_auth),
):
    """Accept an image captured by the device (or a phone client).

    Photos are stored encrypted, deduplicated on content hash, and are
    associated with recordings at read time by ``captured_at`` falling
    inside a recording's time window — no worker involvement.

    ``captured_at`` is optional when the image carries an EXIF capture time;
    EXIF times are naive device-local and are interpreted in the user's
    timezone.  HEIC uploads are transcoded to JPEG before storage.
    """
    data = await file.read()
    if len(data) > MAX_PHOTO_SIZE:
        raise HTTPException(status_code=413, detail="Photo too large")

    content_type = _sniff_content_type(data)
    if content_type is None:
        raise HTTPException(status_code=415, detail="Unsupported image format")

    user_id = user["id"]
    captured = await _resolve_captured_at(captured_at, data, user_id)
    sha256_hex = hashlib.sha256(data).hexdigest()

    logger.info(
        "photo_upload",
        user_id=user_id,
        size_bytes=len(data),
        content_type=content_type,
        captured_at=captured.isoformat(),
    )

    # Skip the encrypt/file write when this exact photo already exists
    existing = await get_photo_by_hash(user_id, sha256_hex)
    if existing:
        return {
            "status": "ok",
            "photo_id": existing["id"],
            "duplicate": True,
        }

    if content_type == "image/heic":
        data = _transcode_heic(data)
        content_type = "image/jpeg"

    filename = photo_crypto.encrypt_photo(
        data, user["encryption_secret"], bytes(user["key_salt"])
    )
    result = await save_photo(user_id, captured, filename, content_type, sha256_hex)
    return {
        "status": "ok",
        "photo_id": result["id"],
        "duplicate": result["duplicate"],
    }


@router.get("/photos")
async def list_photos(
    start: int,
    end: int,
    user: dict = Depends(validate_oidc_token),
):
    """List photo metadata for photos captured in [start, end) epoch seconds."""
    if end <= start:
        raise HTTPException(status_code=422, detail="end must be after start")
    photos = await get_photos_in_range(
        user["id"], _epoch_to_naive_utc(start), _epoch_to_naive_utc(end)
    )
    return {
        "photos": [
            {
                "id": p["id"],
                "uri": f"/api/v1/photos/{p['id']}",
                "captured_at": p["captured_at"].isoformat(),
                "content_type": p["content_type"],
            }
            for p in photos
        ]
    }


@router.get("/photos/{photo_id}")
async def get_photo_bytes(
    photo_id: int,
    request: Request,
    user: dict = Depends(validate_oidc_token),
):
    """Stream a decrypted photo, with private-cache headers and ETag revalidation."""
    photo = await get_photo(user["id"], photo_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    etag = photo["sha256"]
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(
            status_code=304,
            headers={"ETag": f'"{etag}"', "Cache-Control": PHOTO_CACHE_CONTROL},
        )

    try:
        data = photo_crypto.decrypt_photo(
            photo["photo_filename"], user["encryption_secret"], bytes(user["key_salt"])
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid photo filename")
    except OSError:
        raise HTTPException(status_code=404, detail="Photo file missing")

    return StreamingResponse(
        iter([data]),
        media_type=photo["content_type"],
        headers={
            "Content-Disposition": f'inline; filename="photo-{photo_id}"',
            "Cache-Control": PHOTO_CACHE_CONTROL,
            "ETag": f'"{etag}"',
        },
    )
