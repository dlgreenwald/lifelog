import json
import logging
import os
from datetime import UTC, datetime

import asyncpg

from lifelog.config import settings

logger = logging.getLogger("lifelog.database")

# ── Pure helpers ───────────────────────────────────────────────────


# ── Global connection pool
pool: asyncpg.Pool = None


async def _init_connection(conn):
    await conn.set_type_codec(
        "json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


async def init_pool():
    """Initialize PostgreSQL connection pool (migrations run separately via migrate.py)."""
    global pool
    pool = await asyncpg.create_pool(
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
        user=settings.postgres_user,
        password=settings.postgres_password,
        min_size=5,
        max_size=20,
        ssl=settings.postgres_ssl,
        init=_init_connection,
    )


async def init_db():
    """Initialize pool and run migrations (for backwards compat)."""
    await init_pool()

    from alembic.config import Config

    from alembic import command

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option(
        "sqlalchemy.url",
        f"postgresql+asyncpg://{settings.postgres_user}:{settings.postgres_password}"
        f"@{settings.postgres_host}:{settings.postgres_port}/{settings.postgres_db}",
    )

    import asyncio

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: command.upgrade(alembic_cfg, "head"))


# User operations
async def get_user_by_api_key(api_key: str) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, api_key, oidc_sub, name, encryption_secret, key_salt FROM users WHERE api_key = $1",
            api_key,
        )
        return dict(row) if row else None


async def get_user_by_oidc_sub(oidc_sub: str) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, api_key, oidc_sub, name, encryption_secret, key_salt FROM users WHERE oidc_sub = $1",
            oidc_sub,
        )
        return dict(row) if row else None


async def create_user(
    api_key: str | None = None, oidc_sub: str | None = None, name: str | None = None
) -> dict:
    import secrets

    encryption_secret = secrets.token_hex(32)
    key_salt = secrets.token_bytes(16)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO users (api_key, oidc_sub, name, encryption_secret, key_salt)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            api_key,
            oidc_sub,
            name,
            encryption_secret,
            key_salt,
        )
        return {
            "id": row["id"],
            "api_key": api_key,
            "oidc_sub": oidc_sub,
            "name": name,
            "encryption_secret": encryption_secret,
            "key_salt": key_salt,
        }


# Recording operations


async def save_offline_recording(
    user_id: int,
    audio_filename: str,
    session_id: int,
    recorded_at: datetime,
    voice_start_epoch: int | None = None,
    voice_end_epoch: int | None = None,
) -> int:
    """Insert a recording with an explicit backdated timestamp for offline sessions.

    Also inserts a session_utterances entry so the existing transcription pipeline
    (which reads from session_utterances) can process offline recordings.
    """
    async with pool.acquire() as conn:
        # Get next partition_index for this session (auto-increment per session)
        part_row = await conn.fetchrow(
            """
            SELECT COALESCE(MAX(partition_index), -1) + 1 AS next_index
            FROM recordings WHERE session_id = $1
            """,
            session_id,
        )
        next_index = part_row["next_index"]
        # Insert recording
        row = await conn.fetchrow(
            """
            INSERT INTO recordings (user_id, timestamp, session_id, category, audio_filename, partition_index)
            VALUES ($1, $2, $3, NULL, $4, $5)
            RETURNING id
            """,
            user_id,
            recorded_at.replace(tzinfo=None),
            session_id,
            audio_filename,
            next_index,
        )
        recording_id = row["id"]
        # Insert session_utterances entry so transcription pipeline can find this audio.
        # Uses recording_id as utterance_id; created_at = backdated recorded_at.
        # voice_start_epoch/voice_end_epoch (#223) carry the device-reported
        # VAD window for content-anchored audio placement in the job assembler.
        await conn.execute(
            """
            INSERT INTO session_utterances (session_id, utterance_id, audio_filename, transcript, named_segments, created_at, voice_start_epoch, voice_end_epoch)
            VALUES ($1, $2, $3, '{}', '{}', $4, $5, $6)
            """,
            session_id,
            recording_id,
            audio_filename,
            recorded_at.replace(tzinfo=None),
            voice_start_epoch,
            voice_end_epoch,
        )
        return recording_id


async def get_recordings_by_date(
    user_id: int, date: str, tz: str = "America/New_York", category: str | None = None
) -> list[dict]:
    """Get all recordings for a user on a specific date (YYYY-MM-DD, in the given timezone).

    If category is provided, filter to that category.
    If category is None, show work and personal (exclude not_meaningful).
    """
    from datetime import date as _date

    date_obj = _date.fromisoformat(date)
    async with pool.acquire() as conn:
        if category is not None:
            # "not_meaningful" acts as the catch-all "Other" filter: anything
            # outside the meaningful categories (work/personal), so the filter
            # agrees with the DayView orange styling by construction (#88).
            rows = await conn.fetch(
                """
                SELECT id, timestamp, summary, title, long_summary, todos, calendar, notes,
                       speaker_segments, category, session_id, partition_index,
                       audio_range_start, audio_range_end
                FROM recordings
                WHERE user_id = $1
                  AND DATE(timestamp AT TIME ZONE 'UTC' AT TIME ZONE $3) = $2
                  AND (($4 = 'not_meaningful'
                        AND (category IS NULL OR category NOT IN ('work', 'personal')))
                   OR ($4 <> 'not_meaningful' AND category = $4))
                ORDER BY timestamp DESC
            """,
                user_id,
                date_obj,
                tz,
                category,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, timestamp, summary, title, long_summary, todos, calendar, notes,
                       speaker_segments, category, session_id, partition_index,
                       audio_range_start, audio_range_end
                FROM recordings
                WHERE user_id = $1
                  AND DATE(timestamp AT TIME ZONE 'UTC' AT TIME ZONE $3) = $2
                  AND (category IS NULL OR category IN ('work', 'personal'))
                ORDER BY timestamp DESC
            """,
                user_id,
                date_obj,
                tz,
            )
        return [dict(row) for row in rows]


async def get_recording(user_id: int, recording_id: int) -> dict | None:
    """Get a specific recording (must belong to user).

    If the recording has a session_id, also return audio_filenames from session_utterances
    and a pending_reprocessing flag (stale if recording was created before session ended).
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT r.*, s.status AS session_status, s.ended_at AS session_ended_at
            FROM recordings r
            LEFT JOIN sessions s ON r.session_id = s.id
            WHERE r.id = $1 AND r.user_id = $2
        """,
            recording_id,
            user_id,
        )
        if not row:
            return None
        result = dict(row)

        # Staleness check: recording was created before session ended
        # (session reset for reprocessing but recording not yet regenerated)
        session_status = result.pop("session_status", None)
        session_ended_at = result.pop("session_ended_at", None)
        result["pending_reprocessing"] = (
            session_status == "ended"
            and session_ended_at is not None
            and result.get("created_at") is not None
            and result["created_at"] < session_ended_at
        )

        # Return speaker_segments as-is for audio playback. Parse JSON string if asyncpg
        # returned it as a string (JSONB columns are deserialized by asyncpg when possible,
        # but the column may still be a string on older rows).
        raw_segments = result.get("speaker_segments")
        if isinstance(raw_segments, str):
            result["speaker_segments"] = json.loads(raw_segments)
        # audio_filenames is no longer returned — speaker_segments[].audio_filename
        # is the source of audio for the dashboard player.
        return result


async def delete_recording(user_id: int, recording_id: int) -> bool:
    """Delete a recording. Returns True if deleted."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM recordings WHERE id = $1 AND user_id = $2",
            recording_id,
            user_id,
        )
        return result == "DELETE 1"


async def delete_session_recordings(session_id: int) -> int:
    """Delete all recordings for a session. Returns count of deleted rows."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM recordings WHERE session_id = $1",
            session_id,
        )
        # result is like "DELETE 5"
        if result == "DELETE 0":
            return 0
        return int(result.split()[-1])


async def get_session_recordings(session_id: int) -> list[dict]:
    """Recordings for a session, ordered by partition (#180 daily filter)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, category, partition_index, audio_range_start, audio_range_end
            FROM recordings WHERE session_id = $1
            ORDER BY partition_index
            """,
            session_id,
        )
    return [dict(row) for row in rows]


async def get_recording_session_date(recording_id: int):
    """date(session.started_at) for a recording, or None (#180 re-dirty)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.started_at
            FROM recordings r JOIN sessions s ON s.id = r.session_id
            WHERE r.id = $1
            """,
            recording_id,
        )
    return row["started_at"].date() if row else None


async def get_recording_dates(
    user_id: int, recording_ids: list[int]
) -> dict[int, object]:
    """recording_id -> session date for a batch, same derivation as
    get_recording_session_date (#210). Used to mark daily regens."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT r.id, s.started_at
            FROM recordings r
            LEFT JOIN sessions s ON s.id = r.session_id
            WHERE r.user_id = $1 AND r.id = ANY($2)
            """,
            user_id,
            recording_ids,
        )
    return {
        row["id"]: row["started_at"].date() if row["started_at"] else None
        for row in rows
    }


async def delete_stale_partition_recordings(session_id: int) -> int:
    """Delete leftover partition rows (partition_index >= 1) for a session.

    Used when a re-finalized session now produces a single partition: the
    session-level row keeps its stable id, but partition rows from a
    previous split must not survive the partition-count decrease.
    """
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM recordings WHERE session_id = $1 AND partition_index >= 1",
            session_id,
        )
        if result == "DELETE 0":
            return 0
        return int(result.split()[-1])


async def get_active_session_recording(user_id: int) -> dict | None:
    """Build a recording-like dict from the active session's utterances.

    Returns None if no active session or no utterances yet.
    With deferred transcription, transcripts are empty until batch reprocessing.
    """
    async with pool.acquire() as conn:
        session = await conn.fetchrow(
            """
            SELECT id, user_id, started_at
            FROM sessions
            WHERE user_id = $1 AND status = 'active'
            ORDER BY started_at DESC LIMIT 1
            """,
            user_id,
        )
        if not session:
            return None

        # Get all utterances in chronological order (including deferred ones)
        utterances = await conn.fetch(
            """
            SELECT utterance_id, audio_filename, transcript, named_segments, created_at
            FROM session_utterances
            WHERE session_id = $1
            ORDER BY created_at
            """,
            session["id"],
        )
        if not utterances:
            return None

        # Merge transcripts and speakers across all utterances
        import json as _json

        all_segments = []
        all_named = []
        for utt in utterances:
            transcript = utt["transcript"]
            if transcript is None:
                continue  # zero-audio/failed chunk in flight — nothing to merge
            if isinstance(transcript, str):
                transcript = _json.loads(transcript)
            all_segments.extend(transcript.get("segments", []))

            named = utt["named_segments"]
            if isinstance(named, str):
                named = _json.loads(named)
            all_named.extend(named)

        # Filter out Whisper segments that are too short to be meaningful speech.
        # These are typically false positives from ambient noise (car engine, wind,
        # radio) that Whisper transcribes as filler words. Segments under 300ms
        # are dropped regardless; segments under 1s that are single short words
        # (e.g. "thank you", "bye", "amen") are also dropped.
        MIN_DUR_S = 0.3  # absolute floor
        SHORT_WORD_DUR_S = 1.0  # single-word threshold
        SHORT_WORDS = frozenset(
            (
                "thank you",
                "thanks",
                "bye",
                "hi",
                "hello",
                "amen",
                "yes",
                "no",
                "oh",
                "uh",
                "um",
                "hmm",
                "mm-hmm",
                "mmhm",
                "yeah",
                "yep",
                "yup",
                "okay",
                "ok",
                "peace",
                "love you",
                "goodbye",
            )
        )

        def _is_junk_segment(seg: dict) -> bool:
            text = (seg.get("text") or "").strip().lower()
            start = float(seg.get("start") or 0)
            end = float(seg.get("end") or 0)
            dur = end - start
            if dur < MIN_DUR_S:
                return True
            if dur < SHORT_WORD_DUR_S:
                stripped = text.strip().rstrip(".,!?;:")
                if stripped in SHORT_WORDS or len(text.split()) == 1:
                    return True
            return False

        all_segments = [s for s in all_segments if not _is_junk_segment(s)]

        audio_files = [
            utt["audio_filename"] for utt in utterances if utt["audio_filename"]
        ]

        return {
            "id": f"active-{session['id']}",
            "session_id": session["id"],
            "timestamp": session["started_at"],
            "transcript": {"segments": all_segments},
            "speakers": all_named,
            "summary": None,
            "todos": [],
            "calendar": [],
            "notes": [],
            "conversation_changes": [],
            "audio_filename": audio_files[0] if audio_files else None,
            "audio_filenames": audio_files,
            "is_live": True,
        }


async def get_unknown_speakers(user_id: int) -> list[dict]:
    """Get recordings containing unresolved raw or Unknown speaker labels."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, timestamp, audio_filename, speaker_segments
            FROM recordings
            WHERE user_id = $1 AND (
                EXISTS (SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) e
                    WHERE (e->>'speaker' = 'Unknown'
                       OR e->>'speaker' LIKE 'SPEAKER_%')
                      -- Only unresolved segments long enough to ever resolve
                      -- (#161): sub-0.5 s raw labels are permanent — re-picking
                      -- their recordings re-ran the doomed resolve forever.
                      AND (COALESCE(NULLIF(e->>'end', '')::double precision, 0)
                         - COALESCE(NULLIF(e->>'start', '')::double precision, 0))
                          >= 0.5))
            """,
            user_id,
        )
        return [dict(row) for row in rows]


async def get_speaker_preview_recordings(user_id: int) -> dict[int, int]:
    """Map speaker_id -> most recent attributed recording id (audio preview).

    The recording_embeddings attribution is id-keyed and retention-proof, so
    this replaces the old name-keyed Python scan over every recording's
    speaker_segments (which was O(speakers x segments) per page load and
    mis-picked the preview for same-named speakers).
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT ON (re.speaker_id)
                   re.speaker_id, re.recording_id
            FROM recording_embeddings re
            WHERE re.user_id = $1 AND re.speaker_id IS NOT NULL
            ORDER BY re.speaker_id, re.recording_id DESC
            """,
            user_id,
        )
        return {row["speaker_id"]: row["recording_id"] for row in rows}


async def get_all_recordings_with_speakers(user_id: int) -> list[dict]:
    """Get all recordings with their speaker segments for a user (#121: speaker_segments is canonical)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, speaker_segments FROM recordings WHERE user_id = $1",
            user_id,
        )
        return [dict(row) for row in rows]


async def get_speakers(user_id: int) -> list[dict]:
    """List a user's speakers with their voiceprint sample counts (#162)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.id, s.name, s.is_self,
                   COALESCE(MAX(vp.sample_count), 0) AS sample_count,
                   COUNT(DISTINCT re.recording_id) AS recording_count
            FROM speakers s
            LEFT JOIN voiceprints vp ON vp.speaker_id = s.id
            LEFT JOIN recording_embeddings re ON re.speaker_id = s.id
            WHERE s.user_id = $1
            GROUP BY s.id, s.name, s.is_self
            ORDER BY s.name
        """,
            user_id,
        )
        return [dict(row) for row in rows]


async def rename_speaker(
    user_id: int, speaker_id: int, new_name: str
) -> list[int] | None:
    """Server-domain half of a speaker rename (#162 ownership split).

    Rewrites display names across recordings, todos, and decisions. The
    speakers row rename itself is owned by the speaker-id service.

    Returns the ids of recordings whose ``speaker_segments`` changed (they
    need a Meilisearch re-upsert so indexed transcript text and
    ``participants`` pick up the new name), or ``None`` when the speaker
    does not exist.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT name FROM speakers WHERE id = $2 AND user_id = $1",
            user_id,
            speaker_id,
        )
        if row is None:
            return None
        old_name = row["name"]
        # Id-first targeting (#210): duplicate names are legal, so an element
        # whose speaker_id matches is renamed even when another speaker with
        # the same name exists. Name matching fires only for legacy elements
        # with no speaker_id.
        affected = await conn.fetch(
            """
            SELECT id FROM recordings
            WHERE user_id = $1
              AND EXISTS (
                SELECT 1
                FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem
                WHERE (elem->>'speaker_id')::int = $3
                   OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
              )
            """,
            user_id,
            old_name,
            speaker_id,
        )
        await conn.execute(
            """
                UPDATE recordings SET
                  speaker_segments = (SELECT COALESCE(jsonb_agg(
                      CASE WHEN (elem->>'speaker_id')::int = $4
                                OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
                           THEN jsonb_set(elem, '{speaker}', $3::jsonb)
                           ELSE elem END), '[]'::jsonb)
                    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem)
                WHERE user_id = $1
                """,
            user_id,
            old_name,
            new_name,
            speaker_id,
        )
        await conn.execute(
            """
                UPDATE todos SET owner = $3
                WHERE user_id = $1
                  AND (speaker_id = $4 OR (speaker_id IS NULL AND owner = $2))
                """,
            user_id,
            old_name,
            new_name,
            speaker_id,
        )
        await conn.execute(
            """
                UPDATE decisions SET made_by = $3
                WHERE user_id = $1
                  AND (speaker_id = $4 OR (speaker_id IS NULL AND made_by = $2))
                """,
            user_id,
            old_name,
            new_name,
            speaker_id,
        )
        return [row["id"] for row in affected]


async def merge_speakers(
    user_id: int, source_id: int, target_id: int
) -> list[int] | None:
    """Server-domain half of a speaker merge (#162 ownership split).

    Rewrites recording display names, todos, and decisions from source to
    target. The VP centroid fold + source speaker deletion are owned by the
    speaker-id service.

    Returns the ids of recordings whose ``speaker_segments`` changed (they
    need a Meilisearch re-upsert so indexed transcript text and
    ``participants`` pick up the target name), or ``None`` when either
    speaker does not exist.
    """
    async with pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch(
            "SELECT id, name FROM speakers WHERE user_id = $1 AND id = ANY($2)",
            user_id,
            [source_id, target_id],
        )
        by_id = {row["id"]: row["name"] for row in rows}
        if len(by_id) != 2:
            return None
        source_name = by_id[source_id]
        target_name = by_id[target_id]
        affected = await conn.fetch(
            """
            SELECT id FROM recordings
            WHERE user_id = $1
              AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem
                WHERE (elem->>'speaker_id')::int = $3
                   OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
              )
            """,
            user_id,
            source_name,
            source_id,
        )
        await conn.execute(
            """
                UPDATE recordings SET
                  speaker_segments = (SELECT COALESCE(jsonb_agg(
                      CASE WHEN (elem->>'speaker_id')::int = $4
                                OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
                           THEN jsonb_set(
                           jsonb_set(elem, '{speaker}', $3::jsonb),
                           '{speaker_id}', to_jsonb($4::int))
                           ELSE elem END), '[]'::jsonb)
                    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem)
                WHERE user_id = $1
                """,
            user_id,
            source_name,
            target_name,
            target_id,
        )
        await conn.execute(
            "UPDATE todos SET speaker_id = $2 WHERE speaker_id = $1",
            source_id,
            target_id,
        )
        await conn.execute(
            "UPDATE decisions SET speaker_id = $2 WHERE speaker_id = $1",
            source_id,
            target_id,
        )
        return [row["id"] for row in affected]


async def delete_speaker(user_id: int, speaker_id: int) -> list[int] | None:
    """Server-domain half of a speaker delete (#162 ownership split).

    Recordings revert to raw labels for re-resolution; the VP row and speaker
    deletion are owned by the speaker-id service.

    Returns the ids of recordings whose ``speaker_segments`` changed (they
    need a Meilisearch re-upsert so indexed transcript text and
    ``participants`` drop the removed name), or ``None`` when the speaker
    does not exist.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT name FROM speakers WHERE id = $2 AND user_id = $1",
            user_id,
            speaker_id,
        )
        if row is None:
            return None
        name = row["name"]
        affected = await conn.fetch(
            """
            SELECT id FROM recordings
            WHERE user_id = $1
              AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem
                WHERE (elem->>'speaker_id')::int = $3
                   OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
              )
            """,
            user_id,
            name,
            speaker_id,
        )
        await conn.execute(
            """
                UPDATE recordings SET
                  speaker_segments = (SELECT COALESCE(jsonb_agg(
                      CASE WHEN (elem->>'speaker_id')::int = $3
                                OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $2)
                           THEN jsonb_set(
                           elem, '{speaker}',
                           CASE WHEN elem ? 'raw_speaker' AND elem->>'raw_speaker' != ''
                                THEN to_jsonb(elem->>'raw_speaker') ELSE 'null'::jsonb END) - 'speaker_id'
                           ELSE elem END), '[]'::jsonb)
                    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                         THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem)
                WHERE user_id = $1
                """,
            user_id,
            name,
            speaker_id,
        )
        return [row["id"] for row in affected]


async def get_todos(user_id: int) -> list[dict]:
    """Get all todos for a user, ordered by creation date."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT t.id, t.task, t.owner, t.due, t.priority, t.completed,
                   t.completed_at, t.created_at, t.recording_id,
                   COALESCE(r.timestamp, t.created_at) AS recording_timestamp
            FROM todos t
            LEFT JOIN recordings r ON r.id = t.recording_id
            WHERE t.user_id = $1
            ORDER BY t.created_at ASC
            """,
            user_id,
        )
        return [dict(row) for row in rows]


async def get_todos_for_date(
    user_id: int, date: str, tz: str = "America/New_York"
) -> list[dict]:
    """Get todos from recordings on a specific date (YYYY-MM-DD, in the given timezone)."""
    from datetime import date as _date

    parts = date.split("-")
    query_date = _date(int(parts[0]), int(parts[1]), int(parts[2]))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT t.id, t.task, t.owner, t.due, t.priority, t.completed,
                   t.completed_at, t.created_at, t.recording_id,
                   COALESCE(r.timestamp, t.created_at) AS recording_timestamp
            FROM todos t
            LEFT JOIN recordings r ON r.id = t.recording_id
            WHERE t.user_id = $1
              AND (t.recording_id IS NULL OR
                   DATE(r.timestamp AT TIME ZONE 'UTC' AT TIME ZONE $3) = $2)
            ORDER BY t.created_at ASC
            """,
            user_id,
            query_date,
            tz,
        )
        return [dict(row) for row in rows]


async def get_todos_for_recording(recording_id: int) -> list[dict]:
    """Get all todos for a specific recording."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, task, owner, due, priority, completed, completed_at, created_at
            FROM todos WHERE recording_id = $1
            ORDER BY created_at ASC
            """,
            recording_id,
        )
        return [dict(row) for row in rows]


async def save_todos(
    recording_id: int, user_id: int, todos: list[dict], speaker_id: int | None = None
):
    """Insert todos for a recording. Called only on first processing."""
    async with pool.acquire() as conn:
        for todo in todos:
            await conn.execute(
                """
                INSERT INTO todos (user_id, recording_id, task, owner, due, priority, speaker_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                user_id,
                recording_id,
                todo["task"],
                todo.get("owner") or "Unassigned",
                todo.get("due"),
                todo.get("priority", "medium"),
                todo.get("speaker_id") or speaker_id,
            )


async def create_todo(
    user_id: int,
    task: str,
    owner: str,
    due: str | None,
    priority: str,
    recording_id: int | None,
    speaker_id: int | None = None,
) -> int:
    """Create a single todo. recording_id is None for standalone todos."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO todos (user_id, recording_id, task, owner, due, priority, speaker_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id""",
            user_id,
            recording_id,
            task,
            owner,
            due,
            priority,
            speaker_id,
        )
        return row["id"]


async def update_todo_completion(todo_id: int, completed: bool):
    """Mark a todo as completed or incomplete."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE todos
            SET completed = $1, completed_at = CASE WHEN $1 THEN NOW() ELSE NULL END
            WHERE id = $2
            """,
            completed,
            todo_id,
        )


async def delete_todo(todo_id: int):
    """Delete a todo."""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM todos WHERE id = $1", todo_id)


async def get_todo_owner(todo_id: int) -> int | None:
    """Get the user_id that owns a todo. Returns None if not found."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT user_id FROM todos WHERE id = $1", todo_id)
        return row["user_id"] if row else None


async def get_todo_recording_id(todo_id: int) -> int | None:
    """Get the recording_id for a todo. Returns None if not found."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT recording_id FROM todos WHERE id = $1", todo_id
        )
        return row["recording_id"] if row else None


async def get_decision_recording_id(decision_id: int) -> int | None:
    """Get the recording_id for a decision. Returns None if not found."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT recording_id FROM decisions WHERE id = $1", decision_id
        )
        return row["recording_id"] if row else None


async def save_decisions(
    recording_id: int,
    user_id: int,
    decisions: list[dict],
    speaker_id: int | None = None,
):
    """Insert decisions for a recording. Always overwrites existing decisions."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM decisions WHERE recording_id = $1", recording_id
        )
        for d in decisions:
            await conn.execute(
                """INSERT INTO decisions (user_id, recording_id, decision, made_by, context, reason, speaker_id)
                       VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                user_id,
                recording_id,
                d["decision"],
                d.get("made_by") or "Unknown",
                d.get("context"),
                d.get("reason"),
                d.get("speaker_id") or speaker_id,
            )


async def create_decision(
    user_id: int,
    decision: str,
    made_by: str,
    context: str | None,
    reason: str | None,
    recording_id: int | None,
    speaker_id: int | None = None,
) -> int:
    """Create a single decision. recording_id is None for standalone decisions."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO decisions (user_id, recording_id, decision, made_by, context, reason, speaker_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id""",
            user_id,
            recording_id,
            decision,
            made_by,
            context,
            reason,
            speaker_id,
        )
        return row["id"]


async def get_decisions(
    user_id: int, limit: int = 50, include_archived: bool = False
) -> list[dict]:
    """Get recent decisions across all recordings."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT d.id, d.decision, d.made_by, d.context, d.reason,
                   d.archived, d.created_at, d.recording_id,
                   COALESCE(r.timestamp, d.created_at) AS recording_timestamp
            FROM decisions d
            LEFT JOIN recordings r ON r.id = d.recording_id
            WHERE d.user_id = $1
              AND ($2 OR d.archived = FALSE)
            ORDER BY d.created_at DESC
            LIMIT $3
            """,
            user_id,
            include_archived,
            limit,
        )
        return [dict(row) for row in rows]


async def get_decisions_for_recording(recording_id: int) -> list[dict]:
    """Get all decisions for a specific recording."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, decision, made_by, context, reason, archived, created_at
            FROM decisions WHERE recording_id = $1
            ORDER BY created_at ASC
            """,
            recording_id,
        )
        return [dict(row) for row in rows]


async def update_decision_archive(decision_id: int, archived: bool) -> None:
    """Update the archived status of a decision."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE decisions SET archived = $1 WHERE id = $2", archived, decision_id
        )


async def delete_decision(decision_id: int) -> None:
    """Delete a decision."""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM decisions WHERE id = $1", decision_id)


async def get_decision_owner(decision_id: int) -> int | None:
    """Get the user_id that owns a decision. Returns None if not found."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id FROM decisions WHERE id = $1", decision_id
        )
        return row["user_id"] if row else None


async def save_utterance_chunk(
    user_id: int,
    utterance_id: int,
    chunk_index: int,
    audio_bytes: bytes,
    is_final: bool,
) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO utterance_chunks
               (user_id, utterance_id, chunk_index, audio_bytes, is_final)
               VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (user_id, utterance_id, chunk_index)
               DO UPDATE SET audio_bytes = $4, is_final = $5
               RETURNING id""",
            user_id,
            utterance_id,
            chunk_index,
            audio_bytes,
            is_final,
        )
        return row["id"]


async def get_utterance_chunks(user_id: int, utterance_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT chunk_index, audio_bytes, is_final
               FROM utterance_chunks
               WHERE user_id = $1 AND utterance_id = $2
               ORDER BY chunk_index""",
            user_id,
            utterance_id,
        )
        return [dict(row) for row in rows]


async def delete_utterance_chunks(user_id: int, utterance_id: int):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM utterance_chunks WHERE user_id = $1 AND utterance_id = $2",
            user_id,
            utterance_id,
        )


async def update_recording_speaker_data(
    recording_id: int, speaker_segments: list
) -> None:
    """Update speaker labels and encrypted segment metadata (#121: speaker_segments is the single source of truth)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET speaker_segments = $2::jsonb
            WHERE id = $1
            """,
            recording_id,
            speaker_segments,
        )


async def update_recording_category(recording_id: int, category: str):
    """Update the category classification for a recording."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET category = $1
            WHERE id = $2
        """,
            category,
            recording_id,
        )


async def update_recording_notes(recording_id: int, user_id: int, notes: str) -> None:
    """Update the notes field for a recording. Verifies ownership via user_id."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET notes = $1
            WHERE id = $2 AND user_id = $3
            """,
            notes,
            recording_id,
            user_id,
        )


async def update_recording_summary(
    recording_id: int, user_id: int, summary: str
) -> None:
    """Update the long_summary field for a recording. Verifies ownership via user_id.

    This is the user-edit path (PATCH /recording/{id}/summary), so it also
    marks the summary hand-edited (#210) — consumers skip regeneration for
    recordings with summary_edited set.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET long_summary = $1
            WHERE id = $2 AND user_id = $3
            """,
            summary,
            recording_id,
            user_id,
        )
    await mark_summary_edited(recording_id)


# ── Durable work queue (#210) ──────────────────────────────────────


async def enqueue_work(user_id: int, kind: str, payload: dict) -> None:
    """Insert a work-queue row; partial unique indexes dedup pending rows."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO work_queue (user_id, kind, payload)
            VALUES ($1, $2, $3)
            ON CONFLICT DO NOTHING
            """,
            user_id,
            kind,
            payload,
        )


async def claim_due_work(limit: int, lease_minutes: int) -> list[dict]:
    """Claim up to ``limit`` due rows with a lease.

    Pending rows and assigned rows whose lease expired are claimed atomically
    (FOR UPDATE SKIP LOCKED): status -> 'assigned', assigned_at -> now(),
    attempts incremented (attempts are counted at claim, not completion).
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH due AS (
                SELECT id FROM work_queue
                WHERE status = 'pending'
                   OR (status = 'assigned'
                       AND assigned_at < now() - make_interval(mins => $2::int))
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT $1
            )
            UPDATE work_queue w SET
                status = 'assigned',
                assigned_at = now(),
                attempts = attempts + 1
            FROM due
            WHERE w.id = due.id
            RETURNING w.id, w.user_id, w.kind, w.payload, w.attempts
            """,
            limit,
            lease_minutes,
        )
        return [dict(row) for row in rows]


async def complete_work(work_id: int) -> None:
    """Remove a finished work-queue row and bump its kind's queue stats.

    The stats upsert needs the row's kind, so it is fetched before the delete;
    a row that is already gone (double completion) skips the stats bump.
    """
    async with pool.acquire() as conn:
        kind = await conn.fetchval(
            "SELECT kind FROM work_queue WHERE id = $1",
            work_id,
        )
        if kind is None:
            await conn.execute(
                "DELETE FROM work_queue WHERE id = $1",
                work_id,
            )
            return
        await conn.execute(
            """
            INSERT INTO queue_stats (kind, completed_count, last_completed_at)
            VALUES ($1, 1, NOW())
            ON CONFLICT (kind) DO UPDATE SET
                completed_count = queue_stats.completed_count + 1,
                last_completed_at = NOW()
            """,
            kind,
        )
        await conn.execute(
            "DELETE FROM work_queue WHERE id = $1",
            work_id,
        )


async def reschedule_work(work_id: int) -> None:
    """Return a claimed row to pending for a later claim attempt.

    Attempts were already incremented at claim; NULLing assigned_at lets the
    claim scan pick the row up immediately on the next pass.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE work_queue
            SET status = 'pending', assigned_at = NULL
            WHERE id = $1
            """,
            work_id,
        )


async def drop_work(work_id: int) -> None:
    """Remove a work-queue row that exhausted its attempt cap (caller logs)."""
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM work_queue WHERE id = $1",
            work_id,
        )


_QUEUE_ORDER = ("summary_regen", "daily_regen", "transcription", "upload", "refinalize")


def _queue_entry(
    key: str,
    pending: int,
    assigned: int,
    completed_count: int,
    last_completed_at,
) -> dict:
    """One queue-status dict; timestamps normalize to ISO strings or None."""
    return {
        "key": key,
        "pending": pending,
        "assigned": assigned,
        "completed_count": completed_count,
        "last_completed_at": last_completed_at.isoformat()
        if last_completed_at
        else None,
    }


async def get_queue_status(user_id: int) -> dict:
    """Counters for the dashboard queue-status tab.

    All five queues are always present, in _QUEUE_ORDER, even at zero:
    summary_regen/daily_regen come from work_queue joined to the queue_stats
    counters complete_work bumps, transcription sums both job types by
    status, upload reads utterance_queue, and refinalize counts sessions
    waiting for their refinalize pass.
    """
    async with pool.acquire() as conn:
        work_counts = {
            row["kind"]: (row["pending"], row["assigned"])
            for row in await conn.fetch(
                """
                SELECT kind,
                       COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                       COUNT(*) FILTER (WHERE status = 'assigned') AS assigned
                FROM work_queue
                WHERE user_id = $1
                GROUP BY kind
                """,
                user_id,
            )
        }
        stats = {
            row["kind"]: (row["completed_count"], row["last_completed_at"])
            for row in await conn.fetch(
                "SELECT kind, completed_count, last_completed_at FROM queue_stats"
            )
        }
        transcription = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                COUNT(*) FILTER (WHERE status = 'processing') AS assigned,
                COUNT(*) FILTER (WHERE status = 'done') AS completed_count,
                MAX(completed_at) AS last_completed_at
            FROM transcription_jobs
            """
        )
        upload = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                COUNT(*) FILTER (WHERE status = 'processing') AS assigned,
                COUNT(*) FILTER (WHERE status = 'done') AS completed_count,
                MAX(completed_at) AS last_completed_at
            FROM utterance_queue
            WHERE user_id = $1
            """,
            user_id,
        )
        refinalize_pending = await conn.fetchval(
            """
            SELECT COUNT(*) FROM sessions
            WHERE user_id = $1 AND refinalize_after IS NOT NULL
            """,
            user_id,
        )

    entries = {}
    for kind in ("summary_regen", "daily_regen"):
        pending, assigned = work_counts.get(kind, (0, 0))
        completed, last = stats.get(kind, (0, None))
        entries[kind] = _queue_entry(kind, pending, assigned, completed, last)
    entries["transcription"] = _queue_entry("transcription", **transcription)
    entries["upload"] = _queue_entry("upload", **upload)
    entries["refinalize"] = _queue_entry(
        "refinalize", refinalize_pending or 0, 0, 0, None
    )
    return {"queues": [entries[kind] for kind in _QUEUE_ORDER]}


async def update_recording_summary_text(
    recording_id: int, summary: str, long_summary: str | None, title: str | None
) -> None:
    """Regeneration write path: overwrites only the three LLM summary fields.

    summary_edited and the user-edit long_summary path are deliberately left
    untouched.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET summary = $2, long_summary = $3, title = $4
            WHERE id = $1
            """,
            recording_id,
            summary,
            long_summary,
            title,
        )


async def mark_summary_edited(recording_id: int) -> None:
    """Flag a recording whose summary the user hand-edited (#210)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE recordings
            SET summary_edited = true
            WHERE id = $1
            """,
            recording_id,
        )


# ── Session operations ─────────────────────────────────────────────


async def get_active_session(user_id: int) -> dict | None:
    """Fetch the user's most recent active LIVE session.

    Excludes offline sessions: live device chunks must never attach to an
    offline session (a dashboard file upload would otherwise capture the
    device's live stream into it — observed 2026-12-08). Offline sessions
    are grouped and processed by the offline flow exclusively.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, started_at, ended_at, status, created_at
            FROM sessions
            WHERE user_id = $1 AND status = 'active' AND offline = false
            ORDER BY started_at DESC
            LIMIT 1
            """,
            user_id,
        )
        return dict(row) if row else None


async def create_session(user_id: int, started_at: datetime) -> int:
    """Insert a new active session; return its id."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO sessions (user_id, started_at, status)
            VALUES ($1, $2, 'active')
            RETURNING id
            """,
            user_id,
            started_at.replace(tzinfo=None),
        )
        return row["id"]


async def end_session(session_id: int):
    """Mark a session as ended (idempotent: already-ended sessions keep their ended_at)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE sessions
            SET ended_at = NOW(), status = 'ended'
            WHERE id = $1 AND status = 'active'
            """,
            session_id,
        )


# ── Offline session operations ──────────────────────────────────────


async def create_offline_session(user_id: int, recorded_at: datetime) -> int:
    """Insert a new active offline session; return its id."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO sessions (user_id, started_at, status, offline)
            VALUES ($1, $2, 'active', true)
            RETURNING id
            """,
            user_id,
            recorded_at.replace(tzinfo=None),
        )
        return row["id"]


async def get_active_offline_session(user_id: int) -> dict | None:
    """Fetch most recent active offline session for a user, or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, started_at, ended_at, offline
            FROM sessions
            WHERE user_id = $1 AND status = 'active' AND offline = true
            LIMIT 1
            """,
            user_id,
        )
        return dict(row) if row else None


async def get_last_offline_recording_time(session_id: int) -> datetime | None:
    """Get the timestamp of the most recent recording in an offline session."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT timestamp FROM recordings
            WHERE session_id = $1
            ORDER BY timestamp DESC
            LIMIT 1
            """,
            session_id,
        )
        return row["timestamp"] if row else None


async def update_offline_session_range(session_id: int, recorded_at: datetime) -> None:
    """Extend offline session started_at backward if recorded_at is earlier."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE sessions
            SET started_at = LEAST(started_at, $2::timestamp)
            WHERE id = $1 AND offline = true
            """,
            session_id,
            recorded_at.replace(tzinfo=None),
        )


async def end_offline_session(session_id: int, ended_at: datetime) -> None:
    """Mark an offline session as ended with a specific ended_at time."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE sessions
            SET status = 'ended', ended_at = $2, offline = true
            WHERE id = $1
            """,
            session_id,
            ended_at.replace(tzinfo=None),
        )


async def check_and_end_inactive_session(session_id: int) -> bool:
    """End session if last utterance with text is older than session_gap_minutes. Returns True if ended."""
    last_time = await get_last_utterance_with_text_time(session_id)
    if last_time is None:
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    gap_minutes = (now - last_time.replace(tzinfo=None)).total_seconds() / 60
    if gap_minutes > settings.session_gap_minutes:
        await end_session(session_id)
        return True
    return False


async def get_idle_active_sessions(max_idle_minutes: float) -> list[dict]:
    """Find active sessions whose last activity is older than max_idle_minutes.

    Activity = latest session_utterance.created_at, or session.started_at if none.
    Returns session dicts ready for reprocessing.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.id, s.user_id, s.started_at, s.ended_at
            FROM sessions s
            WHERE s.status = 'active'
              AND (
                  SELECT COALESCE(MAX(su.created_at), s.started_at)
                  FROM session_utterances su
                  WHERE su.session_id = s.id
              ) < NOW() - make_interval(mins => $1)
            ORDER BY s.started_at
            """,
            max_idle_minutes,
        )
        return [dict(row) for row in rows]


async def get_session_containing_time(user_id: int, ts: datetime) -> dict | None:
    """Find the user's most recent ended/processed session whose window contains ts.

    The window is ``started_at..ended_at``; when ``ended_at`` is NULL it falls
    back to the session's recording ``audio_range_start..audio_range_end``.
    Used for late-arrival containment of out-of-order utterances.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.id, s.user_id, s.started_at, s.ended_at, s.status
            FROM sessions s
            WHERE s.user_id = $1
              AND s.status IN ('ended', 'processed')
              AND $2 >= s.started_at
              AND (
                  (s.ended_at IS NOT NULL AND $2 <= s.ended_at)
                  OR (
                      s.ended_at IS NULL
                      AND EXISTS (
                          SELECT 1 FROM recordings r
                          WHERE r.session_id = s.id
                            AND r.audio_range_start IS NOT NULL
                            AND r.audio_range_end IS NOT NULL
                            AND $2 >= r.audio_range_start
                            AND $2 <= r.audio_range_end
                      )
                  )
              )
            ORDER BY s.started_at DESC
            LIMIT 1
            """,
            user_id,
            ts.replace(tzinfo=None),
        )
        return dict(row) if row else None


async def schedule_session_refinalize(session_id: int, due_at: datetime) -> None:
    """Schedule a session for re-finalization once ``due_at`` has passed.

    Each late-attached utterance pushes the deadline out, so a burst of late
    arrivals is debounced into a single re-finalization pass.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE sessions SET refinalize_after = $2 WHERE id = $1",
            session_id,
            due_at.replace(tzinfo=None),
        )


async def get_sessions_due_for_refinalize() -> list[dict]:
    """Return sessions whose refinalize debounce has expired."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, started_at, refinalize_after
            FROM sessions
            WHERE refinalize_after IS NOT NULL AND refinalize_after <= NOW()
            ORDER BY started_at
            """
        )
        return [dict(row) for row in rows]


async def mark_session_processed(session_id: int):
    """Mark a session as processed (after LLM summarization)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE sessions
            SET status = 'processed', session_processed_at = NOW(),
                finalize_error_count = 0
            WHERE id = $1
            """,
            session_id,
        )


async def increment_session_finalize_error(session_id: int) -> int:
    """Count a finalize-time failure for the #64 backstop; return the new total."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE sessions
            SET finalize_error_count = finalize_error_count + 1
            WHERE id = $1
            RETURNING finalize_error_count
            """,
            session_id,
        )
        return row["finalize_error_count"] if row else 0


async def reset_session_for_reprocessing(session_id: int) -> bool:
    """Reset a session so the hourly reprocess loop picks it up.

    Deletes existing recordings for the session (required because the
    ``recordings_session_partition_idx`` unique constraint prevents
    re-inserting partitions that already exist), then sets status back
    to 'ended' so the hourly loop regenerates them.

    Also increments retry_count so we can bound retries.

    Returns True if a session was reset, False if session not found.
    """
    async with pool.acquire() as conn:
        # Verify session exists and get current retry_count
        session = await conn.fetchrow(
            "SELECT id, status, retry_count FROM sessions WHERE id = $1",
            session_id,
        )
        if not session:
            return False

        # Increment retry count
        new_count = (session.get("retry_count") or 0) + 1

        # Delete existing recordings and transcription jobs so they can be regenerated fresh
        await conn.execute(
            "DELETE FROM recordings WHERE session_id = $1",
            session_id,
        )
        await conn.execute(
            "DELETE FROM transcription_jobs WHERE session_id = $1",
            session_id,
        )

        # Reset status to 'ended' and increment retry count so hourly loop picks
        # it up; clear refinalize_after so a due deadline does not re-fire.
        await conn.execute(
            """
            UPDATE sessions
            SET status = 'ended', retry_count = $2, refinalize_after = NULL
            WHERE id = $1
            """,
            session_id,
            new_count,
        )

        logger.info(
            "Session %d reset for reprocessing (was %s, retry_count=%d)",
            session_id,
            session["status"],
            new_count,
        )
        return True


async def insert_live_utterance(
    session_id: int,
    utterance_id: int,
    audio_filename: str,
    transcript: dict,
    utterance_timestamp: datetime | None = None,
    voice_start_epoch: int | None = None,
    voice_end_epoch: int | None = None,
) -> int:
    """Live path: one row per chunk — audio manifest AND that chunk's own
    transcript.

    The device uploads per-utterance delta chunks and the live service is
    stateless per chunk (decode → transcribe the received bytes only), so
    each row's transcript is unique delta text and the dashboard's live merge
    accumulates the session from the rows. Every row keeps its transcript.

    The only duplication case is a device jam re-sending the SAME delta
    (#198 — session 3936 held 88 byte-identical 16.5 KB transcripts): when
    the incoming transcript is byte-identical to the newest stored row's,
    older rows are demoted to manifest-only (newest-row-wins) to keep that
    case O(1) in transcript bytes. The rows always survive — the full-job
    audio assembly reads their ``audio_filename`` in time order
    (get_job_audio).

    Returns the new row id.
    """
    async with pool.acquire() as conn, conn.transaction():
        prev = await conn.fetchrow(
            """
                SELECT transcript::text AS t FROM session_utterances
                WHERE session_id = $1 AND transcript IS NOT NULL
                ORDER BY id DESC LIMIT 1
                """,
            session_id,
        )
        duplicate = prev is not None and prev["t"] == json.dumps(transcript)
        row = await conn.fetchrow(
            """
                INSERT INTO session_utterances
                    (session_id, utterance_id, audio_filename, transcript,
                     named_segments, created_at, voice_start_epoch, voice_end_epoch)
                VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, COALESCE($6, NOW()), $7, $8)
                RETURNING id
                """,
            session_id,
            utterance_id,
            audio_filename,
            json.dumps(transcript),
            json.dumps([]),
            utterance_timestamp,
            voice_start_epoch,
            voice_end_epoch,
        )
        if duplicate:
            await conn.execute(
                """
                UPDATE session_utterances
                SET transcript = NULL
                WHERE session_id = $1
                  AND id <> $2
                  AND transcript IS NOT NULL
                """,
                session_id,
                row["id"],
            )
        return row["id"]


async def append_session_utterance(
    session_id: int,
    utterance_id: int,
    audio_filename: str,
    transcript: dict,
    named_segments: list,
    utterance_timestamp: datetime | None = None,
    voice_start_epoch: int | None = None,
    voice_end_epoch: int | None = None,
):
    """Store an utterance within a session.

    If utterance_timestamp is provided, it's used as created_at instead of NOW().
    This preserves the original timestamp from when the device sent the audio.
    voice_start_epoch / voice_end_epoch (#223) carry the device-reported VAD
    window when known.
    """
    async with pool.acquire() as conn:
        if utterance_timestamp is not None:
            await conn.execute(
                """
                INSERT INTO session_utterances
                    (session_id, utterance_id, audio_filename, transcript,
                     named_segments, created_at, voice_start_epoch, voice_end_epoch)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                session_id,
                utterance_id,
                audio_filename,
                transcript,
                named_segments,
                utterance_timestamp.replace(tzinfo=None),
                voice_start_epoch,
                voice_end_epoch,
            )
        else:
            await conn.execute(
                """
                INSERT INTO session_utterances
                    (session_id, utterance_id, audio_filename, transcript,
                     named_segments, voice_start_epoch, voice_end_epoch)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                session_id,
                utterance_id,
                audio_filename,
                transcript,
                named_segments,
                voice_start_epoch,
                voice_end_epoch,
            )


async def update_session_utterance(
    session_id: int,
    utterance_id: int,
    transcript: dict,
    named_segments: list,
):
    """Update transcript and named_segments for a session utterance."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE session_utterances
            SET transcript = $3, named_segments = $4
            WHERE session_id = $1 AND utterance_id = $2
            """,
            session_id,
            utterance_id,
            transcript,
            named_segments,
        )


async def get_session_all_utterances(session_id: int) -> list[dict]:
    """Fetch all session_utterances, ordered by created_at."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT utterance_id, audio_filename, transcript, named_segments,
                   created_at
            FROM session_utterances
            WHERE session_id = $1
            ORDER BY created_at
            """,
            session_id,
        )
        return [dict(row) for row in rows]


async def get_last_utterance_time(session_id: int) -> datetime | None:
    """Get the created_at of the last utterance in a session."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT created_at
            FROM session_utterances
            WHERE session_id = $1
            ORDER BY created_at DESC
            LIMIT 1
            """,
            session_id,
        )
        return row["created_at"] if row else None


async def get_last_utterance_with_text_time(session_id: int) -> datetime | None:
    """Return the created_at of the last session_utterance with non-empty transcript segments."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT su.created_at
            FROM session_utterances su
            WHERE su.session_id = $1
              AND jsonb_path_exists(su.transcript, '$.segments[0]')
              AND jsonb_array_length(su.transcript->'segments') > 0
            ORDER BY su.created_at DESC
            LIMIT 1
            """,
            session_id,
        )
        return row["created_at"] if row else None


async def get_session_utterances_in_range(
    session_id: int, start_time: datetime, end_time: datetime
) -> list[dict]:
    """Fetch utterances in a session within a time range, ordered by created_at.

    Includes the device-reported voice window (#223) so the job assembler can
    place each segment by content start when present.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT utterance_id, audio_filename, transcript, named_segments,
                   created_at, voice_start_epoch, voice_end_epoch
            FROM session_utterances
            WHERE session_id = $1
              AND created_at >= $2
              AND created_at <= $3
            ORDER BY created_at
            """,
            session_id,
            start_time,
            end_time,
        )
        return [dict(row) for row in rows]


async def get_active_sessions_with_utterances() -> list[dict]:
    """Find active sessions that have at least one utterance."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT s.id, s.user_id, s.started_at, s.ended_at
            FROM sessions s
            JOIN session_utterances su ON su.session_id = s.id
            WHERE s.status = 'active'
            ORDER BY s.started_at
            """,
        )
        return [dict(row) for row in rows]


async def get_utterance_queue_entry(user_id: int, utterance_id: int) -> dict | None:
    """Fetch utterance queue entry to get its timestamp (and, when known,
    the device-reported voice window #223 for content-anchored placement)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT user_id, utterance_id, status, created_at, recorded_at,
                   voice_start_epoch, voice_end_epoch
            FROM utterance_queue
            WHERE user_id = $1 AND utterance_id = $2
            """,
            user_id,
            utterance_id,
        )
        return dict(row) if row else None


async def create_transcription_job(
    session_id: int,
    window_start: datetime,
    window_end: datetime,
    chunk_index: int,
    language: str = "auto",
) -> int:
    """Queue one full transcription job for a session window."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO transcription_jobs
                (session_id, window_start, window_end, chunk_index, status, stage, job_type, language)
            VALUES ($1, $2, $3, $4, 'pending', 'queued', 'full', $5)
            RETURNING id
            """,
            session_id,
            window_start.replace(tzinfo=None),
            window_end.replace(tzinfo=None),
            chunk_index,
            language,
        )
        return row["id"]


async def get_session_user_id(session_id: int) -> int | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id FROM sessions WHERE id = $1",
            session_id,
        )
        return row["user_id"] if row else None


async def get_transcription_jobs(session_id: int) -> list[dict]:
    """Return all transcription jobs for a session in chunk order."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, session_id, window_start, window_end, chunk_index,
                   status, stage, job_type, result, error, failed_count,
                   created_at, started_at, completed_at
            FROM transcription_jobs
            WHERE session_id = $1
            ORDER BY chunk_index NULLS LAST, id
            """,
            session_id,
        )
        return [dict(row) for row in rows]


async def claim_transcription_job(
    stale_processing_minutes: int = 30,
) -> dict | None:
    """Atomically claim one claimable transcription job.

    Claimable = ``pending``, or ``processing`` whose lease has expired
    (``started_at`` older than ``stale_processing_minutes``). The lease
    recovers rows orphaned by worker death between claim and completion
    (crash, OOM, deploy recreate, lost complete/fail response) — issue #64.
    Each lease reclaim counts as one failure attempt so a row that keeps
    getting orphaned still reaches the terminal-failure path instead of
    looping forever.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """
            SELECT id, session_id, window_start, window_end, chunk_index,
                   status, stage, job_type, result, error, failed_count,
                   created_at, started_at, completed_at
            FROM transcription_jobs
            WHERE status = 'pending'
               OR (status = 'processing'
                   AND started_at < NOW() - make_interval(mins => $1))
            ORDER BY created_at, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """,
            stale_processing_minutes,
        )
        if not row:
            return None
        if row["status"] == "processing":
            await conn.execute(
                """
                UPDATE transcription_jobs
                SET status = 'processing', started_at = NOW(),
                    failed_count = failed_count + 1
                WHERE id = $1
                """,
                row["id"],
            )
        else:
            await conn.execute(
                "UPDATE transcription_jobs SET status = 'processing', started_at = NOW() WHERE id = $1",
                row["id"],
            )
        claimed = dict(row)
        claimed["status"] = "processing"
        return claimed


async def get_transcription_job(job_id: int) -> dict | None:
    """Fetch one transcription job."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, session_id, window_start, window_end, chunk_index,
                   status, stage, job_type, result, error, failed_count,
                   created_at, started_at, completed_at
            FROM transcription_jobs WHERE id = $1
            """,
            job_id,
        )
        return dict(row) if row else None


async def update_job_stage(job_id: int, stage: str) -> None:
    """Persist worker progress for a claimed job."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE transcription_jobs SET stage = $2 WHERE id = $1",
            job_id,
            stage,
        )


async def complete_transcription_job(job_id: int, result: dict) -> bool:
    """Persist a completed transcription result.

    Only transitions a ``processing`` job; returns False when the job is in
    any other state so the route can decide idempotency (#64 Option B).
    """
    async with pool.acquire() as conn:
        status = await conn.execute(
            """
            UPDATE transcription_jobs
            SET result = $2::jsonb, status = 'done', stage = 'done', completed_at = NOW()
            WHERE id = $1 AND status = 'processing'
            """,
            job_id,
            result,
        )
        return status.endswith("1")


async def fail_transcription_job(job_id: int, error: str) -> bool:
    """Retry a failed job at most twice; leave the third failure terminal.

    Only valid from ``processing`` — a late duplicate fail for an already-done
    job must not resurrect it (#64 Option B). Returns False when the job is
    not in the processing state.
    """
    async with pool.acquire() as conn:
        status = await conn.execute(
            """
            UPDATE transcription_jobs
            SET failed_count = failed_count + 1,
                error = $2,
                status = CASE WHEN failed_count + 1 >= 3 THEN 'failed' ELSE 'pending' END,
                stage = CASE WHEN failed_count + 1 >= 3 THEN 'failed' ELSE 'queued' END,
                completed_at = CASE WHEN failed_count + 1 >= 3 THEN NOW() ELSE NULL END
            WHERE id = $1 AND status = 'processing'
            """,
            job_id,
            error,
        )
        return status.endswith("1")


async def update_session_utterances_transcript_by_session(
    session_id: int, transcript: dict
) -> None:
    """Write the final transcript to the session's LATEST row; demote older
    rows to manifest-only (transcript NULL).

    Older rows must survive as the audio manifest (get_job_audio reads their
    ``audio_filename`` in time order), and storing the full final transcript
    on every row re-inflates the storage the live-path demotion just fixed
    (#198)."""
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """
                UPDATE session_utterances SET transcript = $2::jsonb
                WHERE id = (
                    SELECT id FROM session_utterances
                    WHERE session_id = $1
                    ORDER BY created_at DESC
                    LIMIT 1
                )
                RETURNING id
                """,
            session_id,
            json.dumps(transcript),
        )
        if row is not None:
            await conn.execute(
                """
                    UPDATE session_utterances
                    SET transcript = NULL
                    WHERE session_id = $1
                      AND id <> $2
                      AND transcript IS NOT NULL
                    """,
                session_id,
                row["id"],
            )


async def get_speaker_segments_for_recording(recording_id: int) -> list[dict]:
    """Return persisted speaker segments, tolerating legacy null values."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT speaker_segments FROM recordings WHERE id = $1",
            recording_id,
        )
        if not row:
            return []
        segments = row.get("speaker_segments")
        if isinstance(segments, str):
            import json

            segments = json.loads(segments)
        return segments if isinstance(segments, list) else []


async def save_session_recording(
    user_id: int,
    session_id: int,
    transcript: dict,
    result: dict,
    audio_filename: str,
    session_timestamp: datetime | None = None,
    category: str | None = None,
    speaker_segments: list | None = None,
    audio_range_start: datetime | None = None,
    audio_range_end: datetime | None = None,
    created_at: datetime | None = None,
    title: str | None = None,
    long_summary: str | None = None,
    partition_index: int = -1,
    split_reason_before: str | None = None,
    split_reason_after: str | None = None,
) -> int:
    """Create or update a session-level recording (partition_index=-1).

    partition_index=-1 distinguishes session-level rows from partition rows
    (partition_index>=0), preventing unique constraint collisions on
    (session_id, partition_index).
    """
    ts = session_timestamp.replace(tzinfo=None) if session_timestamp else None
    stored_segments = speaker_segments or []
    # Derive audio range from segments if not provided
    if audio_range_start is None and stored_segments:
        try:
            first = stored_segments[0]
            start_offset = float(first.get("start", 0))
            if ts is not None:
                from datetime import timedelta

                audio_range_start = ts + timedelta(seconds=start_offset)
        except (ValueError, TypeError):
            pass
    if audio_range_end is None and stored_segments:
        try:
            last = stored_segments[-1]
            end_offset = float(last.get("end", 0))
            if ts is not None:
                from datetime import timedelta

                audio_range_end = ts + timedelta(seconds=end_offset)
        except (ValueError, TypeError):
            pass
    async with pool.acquire() as conn:
        # Session-level rows use partition_index=-1 to distinguish from partitions (0+)
        existing = await conn.fetchrow(
            "SELECT id FROM recordings WHERE session_id = $1 AND partition_index = $2",
            session_id,
            partition_index,
        )
        if existing:
            if ts is not None:
                await conn.execute(
                    """
                    UPDATE recordings
                    SET transcript = $1, summary = $2, todos = $3::json,
                        calendar = $4::json, notes = $5, conversation_changes = $6::json,
                        audio_filename = $7, speaker_segments = $8::json, timestamp = $9,
                        category = $10, partition_index = $17,
                        audio_range_start = $11, audio_range_end = $12,
                        created_at = $13, title = $14, long_summary = $15,
                        split_reason_before = $18, split_reason_after = $19
                    WHERE id = $16 AND partition_index = $17
                    """,
                    transcript,
                    result.get("summary", ""),
                    result.get("todos", []),
                    result.get("calendar", []),
                    result.get("notes", ""),
                    json.dumps(result.get("conversation_changes", [])),
                    audio_filename,
                    stored_segments,
                    ts,
                    category,
                    audio_range_start,
                    audio_range_end,
                    created_at,
                    title,
                    json.dumps(long_summary)
                    if isinstance(long_summary, list)
                    else long_summary,
                    existing["id"],
                    partition_index,
                    split_reason_before,
                    split_reason_after,
                )
                row = existing
            else:
                await conn.execute(
                    """
                    UPDATE recordings
                    SET transcript = $1, summary = $2, todos = $3::json,
                        calendar = $4::json, notes = $5, conversation_changes = $6::json,
                        audio_filename = $7, speaker_segments = $8::json,
                        timestamp = NOW(), category = $9, partition_index = $16,
                        audio_range_start = $10, audio_range_end = $11,
                        created_at = $12, title = $13, long_summary = $14,
                        split_reason_before = $17, split_reason_after = $18
                    WHERE id = $15 AND partition_index = $16
                    """,
                    transcript,
                    result.get("summary", ""),
                    result.get("todos", []),
                    result.get("calendar", []),
                    result.get("notes", ""),
                    json.dumps(result.get("conversation_changes", [])),
                    audio_filename,
                    stored_segments,
                    category,
                    audio_range_start,
                    audio_range_end,
                    created_at,
                    title,
                    json.dumps(long_summary)
                    if isinstance(long_summary, list)
                    else long_summary,
                    existing["id"],
                    partition_index,
                    split_reason_before,
                    split_reason_after,
                )
                row = existing
        else:
            if ts is not None:
                row = await conn.fetchrow(
                    """
                    INSERT INTO recordings
                        (user_id, session_id, partition_index, timestamp, transcript,
                         summary, todos, calendar, notes, conversation_changes,
                         audio_filename, speaker_segments, category,
                         audio_range_start, audio_range_end, created_at,
                         title, long_summary, split_reason_before, split_reason_after)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::json, $13, $14, $15, $16, $17, $18, $19, $20)
                    RETURNING id
                    """,
                    user_id,
                    session_id,
                    partition_index,
                    ts,
                    transcript,
                    result.get("summary", ""),
                    result.get("todos", []),
                    result.get("calendar", []),
                    result.get("notes", ""),
                    json.dumps(result.get("conversation_changes", [])),
                    audio_filename,
                    stored_segments,
                    category,
                    audio_range_start,
                    audio_range_end,
                    created_at,
                    title,
                    json.dumps(long_summary)
                    if isinstance(long_summary, list)
                    else long_summary,
                    split_reason_before,
                    split_reason_after,
                )
            else:
                row = await conn.fetchrow(
                    """
                    INSERT INTO recordings
                        (user_id, session_id, partition_index, timestamp, transcript,
                         summary, todos, calendar, notes, conversation_changes,
                         audio_filename, speaker_segments, category,
                         audio_range_start, audio_range_end, created_at,
                         title, long_summary, split_reason_before, split_reason_after)
                    VALUES ($1, $2, $3, NOW(), $4, $5, $6, $7, $8, $9, $10, $11::json, $12, $13, $14, $15, $16, $17, $18, $19)
                    RETURNING id
                    """,
                    user_id,
                    session_id,
                    partition_index,
                    transcript,
                    result.get("summary", ""),
                    result.get("todos", []),
                    result.get("calendar", []),
                    result.get("notes", ""),
                    json.dumps(result.get("conversation_changes", [])),
                    audio_filename,
                    stored_segments,
                    category,
                    audio_range_start,
                    audio_range_end,
                    created_at,
                    title,
                    json.dumps(long_summary)
                    if isinstance(long_summary, list)
                    else long_summary,
                    split_reason_before,
                    split_reason_after,
                )
        return row["id"]


async def save_partition_recording(
    user_id: int,
    session_id: int,
    partition_index: int,
    transcript: dict,
    result: dict,
    audio_filename: str,
    stored_segments: list,
    partition_start: datetime,
    partition_end: datetime,
    category: str | None = None,
    title: str | None = None,
    long_summary: str | None = None,
    split_reason_before: str | None = None,
    split_reason_after: str | None = None,
) -> int:
    """Insert a new partition recording for an existing session (gap-split path).

    Does NOT update an existing recording — always inserts. partition_index
    must be >= 1 (partition 0 is created by save_session_recording).
    """
    import json

    stored_segments_json = json.dumps(stored_segments)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO recordings
                (user_id, session_id, partition_index, timestamp, transcript,
                 summary, todos, calendar, notes, conversation_changes,
                 audio_filename, speaker_segments, category,
                 audio_range_start, audio_range_end, title, long_summary,
                 split_reason_before, split_reason_after)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::json, $13,
                    $14, $15, $16, $17, $18, $19)
            ON CONFLICT (session_id, partition_index)
                WHERE session_id IS NOT NULL AND partition_index IS NOT NULL
                DO UPDATE SET
                    timestamp = EXCLUDED.timestamp,
                    transcript = EXCLUDED.transcript,
                    summary = EXCLUDED.summary,
                    todos = EXCLUDED.todos,
                    calendar = EXCLUDED.calendar,
                    notes = EXCLUDED.notes,
                    conversation_changes = EXCLUDED.conversation_changes,
                    audio_filename = EXCLUDED.audio_filename,
                    speaker_segments = EXCLUDED.speaker_segments,
                    category = EXCLUDED.category,
                    audio_range_start = EXCLUDED.audio_range_start,
                    audio_range_end = EXCLUDED.audio_range_end,
                    title = EXCLUDED.title,
                    long_summary = EXCLUDED.long_summary,
                    split_reason_before = EXCLUDED.split_reason_before,
                    split_reason_after = EXCLUDED.split_reason_after
            RETURNING id
            """,
            user_id,
            session_id,
            partition_index,
            partition_start,
            transcript,
            result.get("summary", ""),
            result.get("todos", []),
            result.get("calendar", []),
            result.get("notes", ""),
            json.dumps(result.get("conversation_changes", [])),
            audio_filename,
            stored_segments_json,
            category,
            partition_start,
            partition_end,
            title,
            json.dumps(long_summary)
            if isinstance(long_summary, list)
            else long_summary,
            split_reason_before,
            split_reason_after,
        )
        return row["id"]


async def get_sessions_for_reprocessing(user_id: int | None = None) -> list[dict]:
    """Ended sessions with no full transcription jobs.

    Post-refactor (#157) this is a crash-recovery net only: sessions marked
    'ended' before their full jobs were created (server died between
    ended-marking and job creation), sessions reset for a manual dashboard
    reprocess, and empty sessions awaiting the mark-processed guard inside
    ``_reprocess_session``. Sessions WITH full jobs are owned by the finalize
    path (retry resets, error caps) and are deliberately not selected. The
    quick-era ``recordings.created_at < ended_at`` clause is gone — quick
    jobs no longer exist and recordings are only created during finalize.
    """
    async with pool.acquire() as conn:
        if user_id is not None:
            rows = await conn.fetch(
                """
                SELECT s.id, s.user_id, s.started_at, s.ended_at, s.retry_count,
                       s.finalize_error_count
                FROM sessions s
                WHERE s.status = 'ended'
                  AND s.user_id = $1
                  AND NOT EXISTS (
                      SELECT 1 FROM transcription_jobs j
                      WHERE j.session_id = s.id
                        AND (j.job_type = 'full' OR j.job_type IS NULL)
                  )
                ORDER BY s.started_at
                """,
                user_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT s.id, s.user_id, s.started_at, s.ended_at, s.retry_count,
                       s.finalize_error_count, s.offline
                FROM sessions s
                WHERE s.status = 'ended'
                  AND NOT EXISTS (
                      SELECT 1 FROM transcription_jobs j
                      WHERE j.session_id = s.id
                        AND (j.job_type = 'full' OR j.job_type IS NULL)
                  )
                ORDER BY s.started_at
                """
            )
        return [dict(row) for row in rows]


async def get_sessions_for_finalization(user_id: int | None = None) -> list[dict]:
    """Ended sessions that HAVE full transcription jobs.

    The finalize loop's select: jobs may be pending/processing (finalize waits),
    failed (retry logic) or done (persist). Sessions WITHOUT full jobs are the
    recovery sweep's business (`get_sessions_for_reprocessing`) — never selected
    here (#178 regression: the finalize loop previously shared the sweep's
    selector and the bare-ended filter excluded every session awaiting
    finalization).
    """
    async with pool.acquire() as conn:
        if user_id is not None:
            rows = await conn.fetch(
                """
                SELECT s.id, s.user_id, s.started_at, s.ended_at, s.retry_count,
                       s.finalize_error_count, s.offline
                FROM sessions s
                WHERE s.status = 'ended'
                  AND s.user_id = $1
                  AND EXISTS (
                      SELECT 1 FROM transcription_jobs j
                      WHERE j.session_id = s.id
                        AND (j.job_type = 'full' OR j.job_type IS NULL)
                  )
                ORDER BY s.started_at
                """,
                user_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT s.id, s.user_id, s.started_at, s.ended_at, s.retry_count,
                       s.finalize_error_count, s.offline
                FROM sessions s
                WHERE s.status = 'ended'
                  AND EXISTS (
                      SELECT 1 FROM transcription_jobs j
                      WHERE j.session_id = s.id
                        AND (j.job_type = 'full' OR j.job_type IS NULL)
                  )
                ORDER BY s.started_at
                """
            )
        return [dict(row) for row in rows]


async def get_sessions_by_date_range(
    user_id: int, start: datetime, end: datetime
) -> list[dict]:
    """Fetch sessions in a time range."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, started_at, ended_at, status
            FROM sessions
            WHERE user_id = $1
              AND started_at >= $2
              AND started_at < $3
              AND status != 'active'
            ORDER BY started_at
            """,
            user_id,
            start.replace(tzinfo=None),
            end.replace(tzinfo=None),
        )
        return [dict(row) for row in rows]


async def get_recording_audio_filenames(session_id: int) -> list[str]:
    """Get all audio filenames for a session (for audio concatenation)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT audio_filename
            FROM session_utterances
            WHERE session_id = $1
            ORDER BY created_at
            """,
            session_id,
        )
        return [row["audio_filename"] for row in rows]


async def get_oldest_session_recordings(user_id: int) -> list[dict]:
    """Oldest recordings first for quota enforcement."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT r.id, r.session_id, r.created_at FROM recordings r "
            "WHERE r.user_id = $1 AND r.session_id IS NOT NULL "
            "ORDER BY r.created_at ASC",
            user_id,
        )


async def get_audio_files_for_session(session_id: int) -> list[str]:
    """All .enc filenames for a session (utterances + per-segment refs).

    Speaker segment audio refs live in the recordings.speaker_segments JSONB
    column — a `speaker_segments` TABLE does not exist in the schema, and the
    old query referencing one made this function raise (it never ran: its
    caller, the 24h purge, was unreachable — #174)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT audio_filename FROM session_utterances "
            "WHERE session_id = $1 AND audio_filename != ''",
            session_id,
        )
        seg_rows = await conn.fetch(
            """
            SELECT seg->>'audio_filename' AS audio_filename
            FROM recordings r,
                 jsonb_array_elements(
                     CASE WHEN jsonb_typeof(r.speaker_segments::jsonb) = 'array'
                          THEN r.speaker_segments::jsonb ELSE '[]'::jsonb END
                 ) seg
            WHERE r.session_id = $1
              AND seg->>'audio_filename' IS NOT NULL
              AND seg->>'audio_filename' <> ''
            """,
            session_id,
        )
    names = {r["audio_filename"] for r in rows} | {
        r["audio_filename"] for r in seg_rows
    }
    return list(names)


async def get_audio_files_for_user(user_id: int) -> list[tuple[str, int]]:
    """All .enc filenames with sizes for a user."""
    files = []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT s.id FROM sessions s WHERE s.user_id = $1", user_id
        )
    for row in rows:
        session_files = await get_audio_files_for_session(row["id"])
        for fname in session_files:
            fpath = os.path.join(settings.audio_storage_path, fname)
            try:
                size = os.path.getsize(fpath)
            except OSError:
                size = 0
            files.append((fname, size))
    return files


async def get_session_processed_at(session_id: int) -> datetime | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT session_processed_at FROM sessions WHERE id = $1"
        )
    return row["session_processed_at"] if row else None


async def get_all_referenced_audio_filenames() -> set[str]:
    """Every .enc filename the DB still references, for the dangling-file
    sweep (#174): recordings, session utterances, and per-segment refs in
    the recordings.speaker_segments JSONB."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT audio_filename FROM recordings WHERE audio_filename != ''
            UNION
            SELECT audio_filename FROM session_utterances WHERE audio_filename != ''
            UNION
            SELECT seg->>'audio_filename' AS audio_filename
            FROM recordings r,
                 jsonb_array_elements(
                     CASE WHEN jsonb_typeof(r.speaker_segments::jsonb) = 'array'
                          THEN r.speaker_segments::jsonb ELSE '[]'::jsonb END
                 ) seg
            WHERE seg->>'audio_filename' IS NOT NULL
              AND seg->>'audio_filename' <> ''
            """
        )
    return {r["audio_filename"] for r in rows}


async def clear_session_audio_refs(session_id: int) -> None:
    """Clear a session's audio file references after its files are purged
    (retention #174) so playback degrades explicitly instead of 404ing on
    missing files."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE recordings SET audio_filename = '' WHERE session_id = $1 "
            "AND audio_filename != ''",
            session_id,
        )
        await conn.execute(
            "UPDATE session_utterances SET audio_filename = '' WHERE session_id = $1 "
            "AND audio_filename != ''",
            session_id,
        )


async def get_untranscribed_live_utterances(session_id: int) -> list[dict]:
    """Live rows whose transcript is still NULL — the manifest rows stored
    untranscribed while instant transcription was down (deploy race / model
    crash). Their audio files survive; catch-up replay feeds them back
    through the reopened WS to backfill their transcripts live."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, utterance_id, audio_filename
            FROM session_utterances
            WHERE session_id = $1
              AND transcript IS NULL
              AND audio_filename != ''
            ORDER BY id
            """,
            session_id,
        )
        return [dict(r) for r in rows]


async def update_live_utterance_transcript(row_id: int, transcript: dict) -> None:
    """Backfill a manifest-only live row with its transcript (catch-up
    replay). Guarded to transcript IS NULL so finalize write-backs and the
    newest-row-wins demotion are never clobbered."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE session_utterances
            SET transcript = $2::jsonb
            WHERE id = $1 AND transcript IS NULL
            """,
            row_id,
            json.dumps(transcript),
        )


async def delete_session_utterances(session_id: int) -> None:
    """Drop the session's `session_utterances` rows (the per-chunk audio
    manifest) once its audio files are purged (retention #174).

    The dashboard's conversation record lives entirely on the recordings row
    (title, summaries, transcript via speaker_segments, todos, decisions), so
    these rows are dead weight after the files are gone. Anything that later
    needs the session's audio (a reprocess) is already impossible with the
    files purged — the recordings' cleared refs make that explicit."""
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM session_utterances WHERE session_id = $1",
            session_id,
        )


# ── Daily summaries ────────────────────────────────────────────────


async def save_daily_summary(user_id: int, date, summary: dict):
    """Insert or update a daily summary for a user and date."""
    from datetime import date as _date

    if isinstance(date, str):
        date_obj = _date.fromisoformat(date)
    else:
        date_obj = date
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO daily_summaries (user_id, date, summary)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, date) DO UPDATE SET summary = $3
            """,
            user_id,
            date_obj,
            summary,
        )


async def get_daily_summary(user_id: int, date_str: str) -> dict | None:
    """Get the daily summary for a user on a specific date (YYYY-MM-DD)."""
    from datetime import date as _date

    date_obj = _date.fromisoformat(date_str)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT summary
            FROM daily_summaries
            WHERE user_id = $1 AND date = $2
            """,
            user_id,
            date_obj,
        )
        return dict(row)["summary"] if row else None


async def get_users_with_sessions_previous_day() -> list[int]:
    """Get distinct user_ids that had sessions yesterday."""
    from datetime import timedelta

    now = datetime.now(UTC)
    yesterday = (now - timedelta(days=1)).date()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT user_id
            FROM sessions
            WHERE DATE(started_at AT TIME ZONE 'UTC' AT TIME ZONE 'America/New_York') = $1
            """,
            yesterday,
        )
        return [r["user_id"] for r in rows]


# ── User settings ──────────────────────────────────────────────────


async def get_user_settings(user_id: int) -> dict:
    """Get user settings. Returns defaults if no row exists."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT language, llm_context, timezone, start_of_week FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if row:
            return dict(row)
        return {
            "language": "auto",
            "llm_context": "",
            "timezone": "America/New_York",
            "start_of_week": "sunday",
        }


async def save_user_settings(
    user_id: int, language: str, llm_context: str, timezone: str, start_of_week: str
) -> None:
    """Upsert user settings row."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO user_settings (user_id, language, llm_context, timezone, start_of_week, updated_at)
            VALUES ($1, $2, $3, $4, $5, NOW())
            ON CONFLICT (user_id) DO UPDATE
                SET language = EXCLUDED.language,
                    llm_context = EXCLUDED.llm_context,
                    timezone = EXCLUDED.timezone,
                    start_of_week = EXCLUDED.start_of_week,
                    updated_at = EXCLUDED.updated_at
            """,
            user_id,
            language,
            llm_context,
            timezone,
            start_of_week,
        )


async def get_user_timezone(user_id: int) -> str:
    """Return the user's configured timezone, or the default if no settings row exists."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT timezone FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if row:
            return row["timezone"]
        return "America/New_York"


async def save_photo(
    user_id: int,
    captured_at,
    photo_filename: str,
    content_type: str,
    sha256_hex: str,
) -> dict:
    """Insert a photo, deduplicating on (user_id, sha256).

    Returns {"id": int, "duplicate": bool} — duplicate=True means an
    identical photo already existed and no new row/file was needed.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM photos WHERE user_id = $1 AND sha256 = $2",
            user_id,
            sha256_hex,
        )
        if row:
            return {"id": row["id"], "duplicate": True}
        row = await conn.fetchrow(
            """INSERT INTO photos
               (user_id, captured_at, photo_filename, content_type, sha256)
               VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (user_id, sha256) DO NOTHING
               RETURNING id""",
            user_id,
            captured_at,
            photo_filename,
            content_type,
            sha256_hex,
        )
        if row:
            return {"id": row["id"], "duplicate": False}
        # Lost a race with a concurrent identical upload
        row = await conn.fetchrow(
            "SELECT id FROM photos WHERE user_id = $1 AND sha256 = $2",
            user_id,
            sha256_hex,
        )
        return {"id": row["id"], "duplicate": True}


async def get_photos_in_range(user_id: int, start, end) -> list[dict]:
    """Get photo metadata for photos captured in [start, end)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, captured_at, content_type, sha256
               FROM photos
               WHERE user_id = $1 AND captured_at >= $2 AND captured_at < $3
               ORDER BY captured_at""",
            user_id,
            start,
            end,
        )
        return [dict(row) for row in rows]


async def get_photo(user_id: int, photo_id: int) -> dict | None:
    """Get one photo's storage metadata. Returns None if not owned by user."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT id, photo_filename, content_type, sha256, captured_at
               FROM photos
               WHERE user_id = $1 AND id = $2""",
            user_id,
            photo_id,
        )
        return dict(row) if row else None


async def get_photo_by_hash(user_id: int, sha256_hex: str) -> dict | None:
    """Find a photo by content hash. Returns None if no identical photo exists."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM photos WHERE user_id = $1 AND sha256 = $2",
            user_id,
            sha256_hex,
        )
        return dict(row) if row else None


async def get_photos_for_recording(
    user_id: int,
    recording_id: int,
    session_id: int | None,
    window_start,
    window_end,
) -> list[dict]:
    """Get photos captured inside a recording's time window.

    ``window_start``/``window_end`` come from the recording's audio range
    (falling back to the recording timestamp / session end).  When the
    recording belongs to a session, photos already claimed by sibling
    partitions of the same session are excluded so a photo never appears
    on two recordings.
    """
    async with pool.acquire() as conn:
        if session_id is not None:
            rows = await conn.fetch(
                """SELECT p.id, p.captured_at, p.content_type
                   FROM photos p
                   WHERE p.user_id = $1
                     AND p.captured_at >= $2 AND p.captured_at < $3
                     AND NOT EXISTS (
                         SELECT 1 FROM recordings r2
                         WHERE r2.session_id = $4 AND r2.id <> $5
                           AND r2.audio_range_start IS NOT NULL
                           AND p.captured_at >= r2.audio_range_start
                           AND p.captured_at < COALESCE(r2.audio_range_end, $3)
                     )
                   ORDER BY p.captured_at""",
                user_id,
                window_start,
                window_end,
                session_id,
                recording_id,
            )
        else:
            rows = await conn.fetch(
                """SELECT id, captured_at, content_type
                   FROM photos
                   WHERE user_id = $1 AND captured_at >= $2 AND captured_at < $3
                   ORDER BY captured_at""",
                user_id,
                window_start,
                window_end,
            )
        return [dict(row) for row in rows]


async def count_photos_for_recordings(
    user_id: int, recording_ids: list[int]
) -> dict[int, int]:
    """Photo counts per recording, using the SAME time-window association as
    :func:`get_photos_for_recording` (audio range with timestamp / session-end
    fallbacks, plus the sibling-partition exclusion guard) — set-based so
    search-result enrichment is one query instead of one per hit.

    Returns ``{recording_id: photo_count}`` for recordings that have at least
    one associated photo; recordings with no photos (or no resolvable window)
    are absent from the mapping.
    """
    if not recording_ids:
        return {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """WITH rec AS (
                   SELECT r.id,
                          COALESCE(r.audio_range_start, r.timestamp) AS ws,
                          COALESCE(r.audio_range_end, s.ended_at,
                                   COALESCE(r.audio_range_start, r.timestamp)
                                   + interval '1 hour') AS we,
                          r.session_id
                   FROM recordings r
                   LEFT JOIN sessions s ON s.id = r.session_id
                   WHERE r.user_id = $1 AND r.id = ANY($2::int[])
               )
               SELECT rec.id AS recording_id, COUNT(p.id) AS photo_count
               FROM rec
               LEFT JOIN photos p
                      ON p.user_id = $1
                     AND p.captured_at >= rec.ws AND p.captured_at < rec.we
                     AND NOT EXISTS (
                         SELECT 1 FROM recordings r2
                         WHERE r2.session_id = rec.session_id AND r2.id <> rec.id
                           AND r2.audio_range_start IS NOT NULL
                           AND p.captured_at >= r2.audio_range_start
                           AND p.captured_at < COALESCE(r2.audio_range_end, rec.we)
                     )
               WHERE rec.ws IS NOT NULL AND rec.we IS NOT NULL
               GROUP BY rec.id
               HAVING COUNT(p.id) > 0""",
            user_id,
            recording_ids,
        )
        return {row["recording_id"]: row["photo_count"] for row in rows}
