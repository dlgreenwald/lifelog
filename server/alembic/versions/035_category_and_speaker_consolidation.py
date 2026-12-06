"""Category normalization + speaker field consolidation + finalize backstop.

Three repairs tracked in #88, #121, and #64:

1. (#88) Category vocabulary drift: normalize the LLM-typo category
   ``not_meanful`` and the historical one-time ``offline`` backfill, plus the
   single legacy NULL, to ``not_meaningful`` so every recording is reachable
   by the calendar's "Other" filter. Write sites now validate against the
   canonical enum (see worker._normalize_category), so drift cannot re-enter.
2. (#121) Drop the duplicate ``recordings.speakers`` JSONB column.
   ``speaker_segments`` (migration 016) is the single source of truth: it
   carries the same per-segment speaker/start/end/text plus audio metadata.
   Rows that pre-date 016 (speakers populated, speaker_segments empty) are
   backfilled first so list end-times, speaker counts, the search
   participants facet, and /speakers/all previews survive the drop.
3. (#64) Add ``sessions.finalize_error_count`` so finalize-time exceptions
   (which leave job status ``done`` and never engage the job retry backstop)
   are bounded instead of re-firing LLM calls every poll cycle.
4. Strip stored speaker segments shorter than 0.5 s. These are the rows that
   caused the speaker-id service's 400 ``AudioTooShortError`` responses: the
   runtime guards (``MIN_RESOLVE_AUDIO_SECONDS``, ``AudioTooShortError``)
   skip them on every retro-ID pass, but the flawed rows persisted — 847
   entries across 501 recordings at migration time — silently keeping their
   raw labels and re-skipping forever. Threshold matches the runtime guard.

Revision ID: 035
Revises: 034
Create Date: 2026-12-06
"""

from alembic import op

revision = "035"
down_revision = "034"
branch_labels = None
depends_on = None

# (#88) Backfill: typos and the historical offline tag -> not_meaningful.
_CATEGORY_BACKFILL = """
UPDATE recordings
SET category = 'not_meaningful'
WHERE category IS NULL OR category IN ('not_meanful', 'offline')
"""

# (#121) Build speaker_segments from the legacy speakers column for rows that
# pre-date migration 016 (speaker_segments NULL or not a non-empty array).
_SEGMENT_BACKFILL = """
UPDATE recordings
SET speaker_segments = (
    SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'speaker', e->>'name',
        'start', COALESCE(NULLIF(e->>'start', '')::double precision, 0),
        'end', COALESCE(NULLIF(e->>'end', '')::double precision, 0),
        'text', COALESCE(e->>'text', '')
    )), '[]'::jsonb)
    FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(speakers) = 'array' THEN speakers
             ELSE '[]'::jsonb END
    ) e
)
WHERE (speaker_segments IS NULL
       OR jsonb_typeof(speaker_segments::jsonb) != 'array'
       OR jsonb_array_length(speaker_segments::jsonb) = 0)
  AND jsonb_typeof(speakers) = 'array'
  AND jsonb_array_length(speakers) > 0
"""

# Sub-0.5 s speaker segments: unusable by the speaker-id service (ECAPA minimum)
# and skipped on every resolve pass; strip them from stored data.
_STRIP_SHORT_SEGMENTS = """
UPDATE recordings
SET speaker_segments = (
    SELECT COALESCE(jsonb_agg(seg), '[]'::jsonb)
    FROM jsonb_array_elements(speaker_segments::jsonb) seg
    WHERE (COALESCE(NULLIF(seg->>'end', '')::double precision, 0)
         - COALESCE(NULLIF(seg->>'start', '')::double precision, 0)) >= 0.5
)
WHERE jsonb_typeof(speaker_segments::jsonb) = 'array'
  AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(speaker_segments::jsonb) seg
      WHERE (COALESCE(NULLIF(seg->>'end', '')::double precision, 0)
           - COALESCE(NULLIF(seg->>'start', '')::double precision, 0)) < 0.5
  )
"""


def upgrade() -> None:
    op.execute(_CATEGORY_BACKFILL)
    op.execute(_SEGMENT_BACKFILL)
    op.execute(_STRIP_SHORT_SEGMENTS)
    op.execute("ALTER TABLE recordings DROP COLUMN speakers")
    op.execute(
        "ALTER TABLE sessions ADD COLUMN finalize_error_count INTEGER NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE sessions DROP COLUMN finalize_error_count")
    op.execute("ALTER TABLE recordings ADD COLUMN speakers JSONB")
    # Best-effort restore: name/start/end survive; the legacy per-entry keys
    # (raw_speaker, speaker_id, id) do not.
    op.execute(
        """
        UPDATE recordings
        SET speakers = (
            SELECT COALESCE(jsonb_agg(jsonb_build_object(
                'name', e->>'speaker',
                'start', e->'start',
                'end', e->'end',
                'text', e->>'text'
            )), '[]'::jsonb)
            FROM jsonb_array_elements(
                CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                     THEN speaker_segments::jsonb ELSE '[]'::jsonb END
            ) e
        )
        WHERE speaker_segments IS NOT NULL
          AND jsonb_typeof(speaker_segments::jsonb) = 'array'
        """
    )
    # (#88) Category backfill is lossy on downgrade: original per-row values
    # ('not_meanful'/'offline'/NULL) cannot be distinguished from rows that
    # were already 'not_meaningful'. The sub-0.5 s segment strip is likewise
    # lossy by design — those entries were unusable by the speaker-id service.
