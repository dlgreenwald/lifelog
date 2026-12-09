import base64
import logging
import subprocess
import tempfile
import time

import asyncpg
import numpy as np
import torch
from fastapi import APIRouter, HTTPException

from speaker_id.embeddings import AudioTooShortError, encoder
from speaker_id.store import store

logger = logging.getLogger(__name__)

router = APIRouter()


def compute_centroid(embeddings: list[np.ndarray]) -> np.ndarray:
    """L2-normalize each embedding, take the mean, renormalize."""
    import torch.nn.functional as F

    emb = torch.tensor(np.stack(embeddings), dtype=torch.float32)
    emb = F.normalize(emb, p=2, dim=1)  # L2-normalize each
    centroid = F.normalize(emb.mean(dim=0), p=2, dim=0)  # renormalize the mean
    return centroid.cpu().numpy()


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def opus_to_wav(opus_bytes: bytes) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".opus", delete=False) as f:
        f.write(opus_bytes)
        opus_path = f.name
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        wav_path = f.name
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", opus_path, "-ar", "16000", "-ac", "1", wav_path],
            capture_output=True,
            check=True,
        )
        with open(wav_path, "rb") as f:
            return f.read()
    finally:
        import os

        os.unlink(opus_path)
        os.unlink(wav_path)


def _embed_audios(encoded_audios: list[str]) -> np.ndarray | None:
    """Decode + embed each chunk; None when no chunk produced a usable embedding."""
    embeddings: list[np.ndarray] = []
    for encoded in encoded_audios:
        try:
            audio_bytes = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            continue
        if audio_bytes.startswith(b"RIFF"):
            wav_bytes = audio_bytes
        else:
            wav_bytes = opus_to_wav(audio_bytes)
        try:
            embeddings.append(encoder.extract_embedding(wav_bytes))
        except AudioTooShortError as exc:
            # Guard in extract_embedding: segment is below minimum duration.
            # Log the actual ms so we can trace which segments are affected.
            logger.warning("segment_skipped_too_short error=%s", exc)
            continue
        except torch.OutOfMemoryError:
            # The CUDA caching allocator already retried internally before
            # raising; one more attempt after empty_cache can still fit when
            # driver memory frees between failures (a concurrent request
            # completing, or the transcription worker's post-job release).
            logger.warning("cuda_oom_retrying_segment")
            torch.cuda.empty_cache()
            try:
                embeddings.append(encoder.extract_embedding(wav_bytes))
            except (RuntimeError, OSError) as retry_exc:
                logger.warning("segment_skipped_after_oom_retry error=%s", retry_exc)
                continue
        except (RuntimeError, OSError) as exc:
            logger.warning("segment_skipped_embedding_failed error=%s", exc)
            continue
    if not embeddings:
        return None
    return compute_centroid(embeddings)


@router.post("/resolve")
async def resolve_speaker(data: dict):
    """Embed one raw label's segment audio; match, absorb, or enroll (store-side).

    #162 contract: the caller sends user_id + audio; the service owns the
    voiceprint store. Match ≥ similarity_threshold resolves the identity;
    matches ≥ absorb_threshold also update the stored centroid (high
    confidence only). No match + enroll_eligible creates a new speaker and
    its first centroid atomically.
    """
    user_id = data.get("user_id")
    if not isinstance(user_id, int):
        raise HTTPException(status_code=422, detail="user_id is required")
    encoded_audios = data.get("audio_b64", [])
    weight = float(data.get("weight", 1.0))
    enroll_eligible = bool(data.get("enroll_eligible", False))
    recording_id = data.get("recording_id")
    label_key = data.get("label_key")
    duration_s = float(data.get("duration", 0.0))

    start = time.monotonic()
    centroid = _embed_audios(encoded_audios)
    if centroid is None:
        raise HTTPException(status_code=400, detail="no valid audio")
    vec = centroid.tolist()

    matched = await store.match_and_absorb(
        user_id, vec, weight if enroll_eligible else None
    )
    result: dict = {}
    if matched:
        result = {
            "matched": True,
            "created": False,
            "speaker_id": matched["speaker_id"],
            "name": matched["name"],
            "similarity": matched["similarity"],
        }
    elif enroll_eligible:
        speaker = await store.enroll(user_id, vec, weight)
        result = {
            "matched": False,
            "created": True,
            "speaker_id": speaker["id"],
            "name": speaker["name"],
            "similarity": None,
        }
    else:
        result = {"matched": False, "created": False}

    # Persist the computed embedding keyed to the recording — in EVERY
    # outcome (#159): unmatched vectors are the raw material retroactive
    # sweeps match against, without ever re-decoding audio. Attribution
    # reflects the latest resolve outcome (match/enroll claims the row).
    matched_speaker_id = None
    similarity = None
    if result.get("matched") or result.get("created"):
        matched_speaker_id = result.get("speaker_id")
        similarity = result.get("similarity")
    if isinstance(recording_id, int) and isinstance(label_key, str) and label_key:
        try:
            await store.save_recording_embedding(
                user_id,
                recording_id,
                label_key,
                vec,
                duration_s,
                matched_speaker_id=matched_speaker_id,
                similarity=similarity,
            )
        except Exception:
            logger.exception(
                "recording_embedding_persist_failed recording_id=%s label_key_length=%s",
                recording_id,
                len(label_key),
            )

    duration = time.monotonic() - start
    # stdlib logging: kwargs belong to structlog (server-side) — use %-args here
    logger.info(
        "resolve_complete user_id=%s chunks=%s weight=%s matched=%s created=%s "
        "speaker_id=%s similarity=%s duration=%.3f",
        user_id,
        len(encoded_audios),
        weight,
        result["matched"],
        result["created"],
        result.get("speaker_id"),
        result.get("similarity"),
        duration,
    )
    return result


@router.post("/speakers/{speaker_id}/rename")
async def rename_speaker(speaker_id: int, data: dict):
    user_id = data.get("user_id")
    new_name = data.get("name")
    if not isinstance(user_id, int) or not new_name:
        raise HTTPException(status_code=422, detail="user_id and name are required")
    try:
        renamed = await store.rename_speaker(user_id, speaker_id, new_name)
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=409, detail="Speaker name already exists")
    if not renamed:
        raise HTTPException(status_code=404, detail="Speaker not found")
    return {"ok": True}


@router.post("/speakers/{speaker_id}/merge")
async def merge_speakers(speaker_id: int, data: dict):
    """Fold source into target (target_id is the URL speaker)."""
    user_id = data.get("user_id")
    source_id = data.get("source_id")
    if not isinstance(user_id, int) or not isinstance(source_id, int):
        raise HTTPException(
            status_code=422, detail="user_id and source_id are required"
        )
    if source_id == speaker_id:
        raise HTTPException(
            status_code=400, detail="Cannot merge a speaker into itself"
        )
    merged = await store.merge_speakers(user_id, source_id, speaker_id)
    if not merged:
        raise HTTPException(status_code=404, detail="Speakers not found")
    return {"ok": True}


@router.delete("/speakers/{speaker_id}")
async def delete_speaker(speaker_id: int, user_id: int):
    deleted = await store.delete_speaker(user_id, speaker_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Speaker not found")
    return {"ok": True}


@router.post("/speakers/{speaker_id}/mark-self")
async def mark_self(speaker_id: int, data: dict):
    user_id = data.get("user_id")
    if not isinstance(user_id, int):
        raise HTTPException(status_code=422, detail="user_id is required")
    updated = await store.set_mark_self(
        user_id, speaker_id, bool(data.get("is_self", True))
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Speaker not found")
    return {"ok": True}


@router.post("/match-stored")
async def match_stored(data: dict):
    """Match a speaker's centroid against ALL stored recording embeddings.

    Pure vector math — no audio, no re-embedding (#159). The server relabels
    the returned (recording_id, label_key) pairs onto its recording segments.
    """
    user_id = data.get("user_id")
    if not isinstance(user_id, int):
        raise HTTPException(status_code=422, detail="user_id is required")
    speaker_id = data.get("speaker_id")
    if not isinstance(speaker_id, int):
        raise HTTPException(status_code=422, detail="speaker_id is required")

    dry_run = bool(data.get("dry_run", False))
    matches = await store.match_stored(user_id, speaker_id, dry_run=dry_run)
    return {"matches": matches, "count": len(matches), "dry_run": dry_run}
