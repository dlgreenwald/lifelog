import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException

from lifelog import ingest
from lifelog.auth import validate_oidc_token
from lifelog.database import (
    delete_speaker,
    merge_speakers,
    rename_speaker,
)
from lifelog.models import SpeakerMerge, SpeakerRename
from lifelog.pipeline import speaker_client
from lifelog.worker import schedule_relabel_regen

logger = structlog.get_logger()

router = APIRouter()


def _service_error(exc: httpx.HTTPStatusError) -> HTTPException:
    """Translate speaker-id status codes into client-facing errors."""
    status = exc.response.status_code
    if status == 404:
        return HTTPException(status_code=404, detail="Speaker not found")
    if status == 409:
        return HTTPException(status_code=409, detail="Speaker name already exists")
    logger.error("speaker_id_service_error", status_code=status, body=exc.response.text)
    return HTTPException(status_code=502, detail="speaker-id service error")


def _service_unavailable(exc: Exception) -> HTTPException:
    """Connection-level failures to the internal service surface as 502."""
    logger.error("speaker_id_service_unreachable", error=str(exc))
    return HTTPException(status_code=502, detail="speaker-id service error")


async def _reindex_affected(user_id: int, recording_ids: list[int], event: str) -> None:
    """Re-upsert every recording the speaker mutation touched.

    Rename/merge/delete rewrite ``speaker_segments`` before the service call
    (and keep that rewrite even when the service call fails), so the index
    must follow the domain truth, not the service outcome: the indexed
    transcript text and ``participants`` would otherwise keep the old
    speaker name. Runs before the service call for the same reason — a
    retried rename no-ops in the domain and would skip the reindex
    otherwise.
    """
    for recording_id in recording_ids:
        await ingest.ingest_recording(user_id, recording_id)
    if recording_ids:
        logger.info(
            event,
            recordings_reindexed=len(recording_ids),
        )


@router.post("/rename")
async def rename_speaker_route(
    body: SpeakerRename, user: dict = Depends(validate_oidc_token)
):
    """Rename a speaker: server domain refs first, then the service row (#162 order).

    Domain halves read pre-mutation speakers rows (old name), so they must run
    before the service renames the row. On a service failure the domain refs
    are already applied; retrying with the same name converges (domain no-ops,
    service rename re-fires).
    """
    affected = await rename_speaker(user["id"], body.speaker_id, body.name)
    if affected is None:
        raise HTTPException(status_code=404, detail="Speaker not found")
    await _reindex_affected(user["id"], affected, "speaker_renamed")
    try:
        renamed = await speaker_client.service_rename_speaker(
            user["id"], body.speaker_id, body.name
        )
    except httpx.HTTPStatusError as exc:
        raise _service_error(exc) from exc
    except httpx.RequestError as exc:
        raise _service_unavailable(exc) from exc
    if not renamed:
        raise HTTPException(status_code=404, detail="Speaker not found")
    logger.info(
        "speaker_renamed",
        user_id=user["id"],
        speaker_id=body.speaker_id,
        name=body.name,
    )
    # Relabelled recordings' summaries + their dates' daily summaries are
    # stale — queue regeneration on the work queue (#210).
    await schedule_relabel_regen(user, affected)
    return {"ok": True, "speaker_id": body.speaker_id, "name": body.name}


@router.post("/merge")
async def merge_speakers_route(
    body: SpeakerMerge, user: dict = Depends(validate_oidc_token)
):
    """Merge one speaker into another (domain refs first — FK-safe order)."""
    if body.source_id == body.target_id:
        raise HTTPException(
            status_code=400, detail="Cannot merge a speaker into itself"
        )
    # Server domain half first: reassign todos/decisions refs so the service
    # can delete the source speaker without tripping its FKs.
    affected = await merge_speakers(user["id"], body.source_id, body.target_id)
    if affected is None:
        raise HTTPException(status_code=404, detail="Speaker not found")
    await _reindex_affected(user["id"], affected, "speakers_merged")
    try:
        merged = await speaker_client.service_merge_speakers(
            user["id"], body.source_id, body.target_id
        )
    except httpx.HTTPStatusError as exc:
        raise _service_error(exc) from exc
    except httpx.RequestError as exc:
        raise _service_unavailable(exc) from exc
    if not merged:
        raise HTTPException(status_code=404, detail="Speaker not found")
    logger.info(
        "speakers_merged",
        user_id=user["id"],
        source_id=body.source_id,
        target_id=body.target_id,
    )
    # Relabelled recordings' summaries + their dates' daily summaries are
    # stale — queue regeneration on the work queue (#210).
    await schedule_relabel_regen(user, affected)
    return {"ok": True, "speaker_id": body.target_id}


@router.post("/{speaker_id}/mark-as-self")
async def mark_self_route(speaker_id: int, user: dict = Depends(validate_oidc_token)):
    """Set is_self=True on a speaker to mark it as the owning user for transcript alignment."""
    try:
        updated = await speaker_client.service_mark_self(user["id"], speaker_id, True)
    except httpx.HTTPStatusError as exc:
        raise _service_error(exc) from exc
    except httpx.RequestError as exc:
        raise _service_unavailable(exc) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Speaker not found")
    logger.info("speaker_marked_self", user_id=user["id"], speaker_id=speaker_id)
    return {"ok": True, "speaker_id": speaker_id}


@router.delete("/{speaker_id}/mark-as-self")
async def unmark_self_route(speaker_id: int, user: dict = Depends(validate_oidc_token)):
    """Set is_self=False on a speaker."""
    try:
        updated = await speaker_client.service_mark_self(user["id"], speaker_id, False)
    except httpx.HTTPStatusError as exc:
        raise _service_error(exc) from exc
    except httpx.RequestError as exc:
        raise _service_unavailable(exc) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Speaker not found")
    logger.info("speaker_unmarked_self", user_id=user["id"], speaker_id=speaker_id)
    return {"ok": True, "speaker_id": speaker_id}


@router.delete("/{speaker_id}")
async def delete_speaker_route(
    speaker_id: int, user: dict = Depends(validate_oidc_token)
):
    """Delete an enrolled speaker; recordings revert to raw labels (domain first)."""
    # Server domain half first: revert recording labels (reads the speakers
    # name, which must exist before the service deletes the row).
    affected = await delete_speaker(user["id"], speaker_id)
    if affected is None:
        raise HTTPException(status_code=404, detail="Speaker not found")
    await _reindex_affected(user["id"], affected, "speaker_deleted")
    try:
        deleted = await speaker_client.service_delete_speaker(user["id"], speaker_id)
    except httpx.HTTPStatusError as exc:
        raise _service_error(exc) from exc
    except httpx.RequestError as exc:
        raise _service_unavailable(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Speaker not found")
    logger.info("speaker_deleted", user_id=user["id"], speaker_id=speaker_id)
    # Reverted recordings' summaries + their dates' daily summaries are
    # stale — queue regeneration on the work queue (#210).
    await schedule_relabel_regen(user, affected)
    return {"ok": True}
