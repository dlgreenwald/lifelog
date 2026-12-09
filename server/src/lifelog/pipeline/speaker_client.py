"""Client for the speaker-id service's voiceprint store (post-#162 contract).

The service owns speaker data: matching, centroid absorption, enrollment,
and admin operations. Requests carry one candidate audio set + eligibility
metadata; no voiceprint data crosses the wire.
"""

import time

import httpx
import structlog

from lifelog.config import settings

logger = structlog.get_logger()


async def resolve_speaker(
    user_id: int,
    audio_b64: list[str],
    weight: float,
    enroll_eligible: bool,
    recording_id: int | None = None,
    label_key: str | None = None,
    duration: float = 0.0,
) -> dict:
    """Resolve one raw label's audio against the user's voiceprint store.

    When ``recording_id`` + ``label_key`` are provided the service persists
    the computed embedding keyed to the recording (#159) — in every outcome,
    so retro sweeps match stored vectors without re-decoding audio.

    Returns {matched, created, speaker_id, name, similarity}. A 400 (no
    decodable audio) is not an error — it maps to a no-match so the worker's
    pass structure continues.
    """
    start = time.monotonic()
    payload = {
        "user_id": user_id,
        "audio_b64": audio_b64,
        "weight": weight,
        "enroll_eligible": enroll_eligible,
    }
    if recording_id is not None and label_key:
        payload["recording_id"] = recording_id
        payload["label_key"] = label_key
        payload["duration"] = duration
    logger.info(
        "resolving_speaker",
        audio_count=len(audio_b64),
        weight=weight,
        enroll_eligible=enroll_eligible,
        user_id=user_id,
        payload_bytes=sum(len(a) for a in audio_b64) + 64,
    )
    async with httpx.AsyncClient(timeout=300) as client:
        response = await client.post(
            f"{settings.speaker_id_url}/resolve",
            json=payload,
        )
        if response.status_code == 400:
            logger.warning(
                "speaker_resolve_no_valid_audio", response_body=response.text
            )
            return {"matched": False, "created": False}
        response.raise_for_status()
        result = response.json()
    logger.info(
        "speaker_resolved",
        duration=round(time.monotonic() - start, 3),
        audio_count=len(audio_b64),
        matched=result.get("matched"),
        created=result.get("created"),
        similarity=result.get("similarity"),
    )
    return result


async def service_rename_speaker(user_id: int, speaker_id: int, name: str) -> bool:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{settings.speaker_id_url}/speakers/{speaker_id}/rename",
            json={"user_id": user_id, "name": name},
        )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


async def service_merge_speakers(user_id: int, source_id: int, target_id: int) -> bool:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{settings.speaker_id_url}/speakers/{target_id}/merge",
            json={"user_id": user_id, "source_id": source_id},
        )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


async def service_delete_speaker(user_id: int, speaker_id: int) -> bool:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.delete(
            f"{settings.speaker_id_url}/speakers/{speaker_id}",
            params={"user_id": user_id},
        )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


async def service_mark_self(user_id: int, speaker_id: int, is_self: bool) -> bool:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{settings.speaker_id_url}/speakers/{speaker_id}/mark-self",
            json={"user_id": user_id, "is_self": is_self},
        )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


async def match_stored_speaker(
    user_id: int, speaker_id: int, dry_run: bool = False
) -> dict:
    """Match a speaker's centroid against all stored recording embeddings.

    Pure vector math on the service side (no audio, no re-embedding, #159).
    With ``dry_run`` the service computes the candidate matches but claims
    nothing. Returns {"matches": [{recording_id, label_key, similarity, ...}],
    "count": n}.
    """
    async with httpx.AsyncClient(timeout=300) as client:
        response = await client.post(
            f"{settings.speaker_id_url}/match-stored",
            json={
                "user_id": user_id,
                "speaker_id": speaker_id,
                "dry_run": dry_run,
            },
        )
        response.raise_for_status()
        return response.json()
