"""Live-database regression tests for the #210 param-typing bugs.

The mock-pool SQL-contract tests (test_database.py) assert the SQL text sent
to ``conn.fetch`` but never execute it, so they cannot catch asyncpg
parameter-typing/counting bugs. These tests execute the real functions
against the live postgres and are skipped unless ``DB_SMOKE=1``:

    DB_SMOKE=1 server/.venv/bin/python -m pytest tests/test_db_smoke.py

Connection config comes from the usual POSTGRES_* settings (.env), so the
easiest red/green run is inside the server container:

    docker exec lifelog-server-1 python3 -m pytest /app/test_db_smoke.py

**Cleanup contract**: every test snapshots the rows it will touch and
restores them in a ``finally`` block — the database is left exactly as it
was found, whether the test passes or fails.

Red history (2026-12-09, PR #211): ``rename_speaker`` referenced ``$4`` while
passing three args (IndeterminateDatatypeError on the unused ``$3``) and
``claim_due_work`` passed a Python int for a ``$2::text`` interval operand
(DataError). Both bugs shipped because the mock-pool suite cannot execute SQL.
"""

import json
import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("DB_SMOKE") != "1",
    reason="executes against a live postgres; enable with DB_SMOKE=1",
)

# Speaker used for the rename exercise. The rename is a same-name no-op on
# data, but the test still snapshots + restores every row the statements
# touch (see cleanup contract above).
RENAME_SPEAKER_ID = 870  # Fiona Fletcher


@pytest.fixture
async def live_db():
    from lifelog import database as db

    await db.init_pool()
    yield db
    await db.pool.close()


async def test_claim_due_work_accepts_int_lease(live_db):
    """claim_due_work(lease_minutes: int) must not raise DataError.

    Red before the fix: SQL used ``($2::text || ' minutes')::interval`` while
    asyncpg encodes the Python int for $2 against the text codec.
    """
    before = await live_db.pool.fetch(
        "SELECT id, status, assigned_at, attempts FROM work_queue"
    )
    try:
        rows = await live_db.claim_due_work(limit=5, lease_minutes=10)
        assert isinstance(rows, list)
    finally:
        # Restore claimed rows to their pre-claim state so the worker's
        # scheduling is untouched by this test.
        for row in before:
            await live_db.pool.execute(
                "UPDATE work_queue SET status = $2, assigned_at = $3, attempts = $4 "
                "WHERE id = $1",
                row["id"],
                row["status"],
                row["assigned_at"],
                row["attempts"],
            )


async def test_rename_speaker_executes_all_statements(live_db):
    """rename_speaker must run end-to-end (affected lookup included).

    Red before the fix: the affected-ids lookup referenced ``$4::text`` but
    was passed three arguments, so asyncpg could not infer the unused ``$3``.
    Uses a same-name rename (no-op on data) against a known speaker, with
    full snapshot/restore of every row the statements touch.
    """
    speaker_row = await live_db.pool.fetchrow(
        "SELECT id, user_id, name FROM speakers WHERE id = $1", RENAME_SPEAKER_ID
    )
    if speaker_row is None:
        pytest.skip(f"speaker {RENAME_SPEAKER_ID} not present in this database")
    user_id = speaker_row["user_id"]
    old_name = speaker_row["name"]

    affected = await live_db.pool.fetch(
        """
        SELECT id, speaker_segments FROM recordings
        WHERE user_id = $1
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(
                CASE WHEN jsonb_typeof(speaker_segments::jsonb) = 'array'
                     THEN speaker_segments::jsonb ELSE '[]'::jsonb END) elem
            WHERE (elem->>'speaker_id')::int = $2
               OR (elem->>'speaker_id' IS NULL AND elem->>'speaker' = $3)
          )
        """,
        user_id,
        RENAME_SPEAKER_ID,
        old_name,
    )
    todos_before = await live_db.pool.fetch(
        "SELECT id, owner, speaker_id FROM todos WHERE user_id = $1 AND "
        "(speaker_id = $2 OR (speaker_id IS NULL AND owner = $3))",
        user_id,
        RENAME_SPEAKER_ID,
        old_name,
    )
    decisions_before = await live_db.pool.fetch(
        "SELECT id, made_by, speaker_id FROM decisions WHERE user_id = $1 AND "
        "(speaker_id = $2 OR (speaker_id IS NULL AND made_by = $3))",
        user_id,
        RENAME_SPEAKER_ID,
        old_name,
    )

    try:
        result = await live_db.rename_speaker(user_id, RENAME_SPEAKER_ID, old_name)
        assert isinstance(result, list)
        assert set(result) == {row["id"] for row in affected}
    finally:
        for row in affected:
            await live_db.pool.execute(
                "UPDATE recordings SET speaker_segments = $2 WHERE id = $1",
                row["id"],
                json.dumps(row["speaker_segments"])
                if not isinstance(row["speaker_segments"], str)
                else row["speaker_segments"],
            )
        for row in todos_before:
            await live_db.pool.execute(
                "UPDATE todos SET owner = $2, speaker_id = $3 WHERE id = $1",
                row["id"],
                row["owner"],
                row["speaker_id"],
            )
        for row in decisions_before:
            await live_db.pool.execute(
                "UPDATE decisions SET made_by = $2, speaker_id = $3 WHERE id = $1",
                row["id"],
                row["made_by"],
                row["speaker_id"],
            )


async def test_merge_speakers_executes_all_statements(live_db):
    """merge_speakers must run end-to-end (JSONB rewrite included).

    Red before the fix (#212): the rewrite used ``$4::text::jsonb`` and
    asyncpg refused the Python int target_id (TypeError: expected str, got
    int). Runs against a throwaway speaker pair created here and fully
    removed in the finally block — no pre-existing data is touched.
    """
    uid = await live_db.pool.fetchval("SELECT id FROM users ORDER BY id LIMIT 1")
    source_id = target_id = None
    try:
        source_id = await live_db.pool.fetchval(
            "INSERT INTO speakers (user_id, name) VALUES ($1, 'SmokeMergeSource') "
            "RETURNING id",
            uid,
        )
        target_id = await live_db.pool.fetchval(
            "INSERT INTO speakers (user_id, name) VALUES ($1, 'SmokeMergeTarget') "
            "RETURNING id",
            uid,
        )

        # The domain half runs its unconditional recordings UPDATE (the #212
        # crash site: $4::text::jsonb refused the int target_id) plus the
        # todos/decisions reassigns. Voiceprint fold + embedding re-point +
        # source deletion are the service half and are not asserted here.
        affected = await live_db.merge_speakers(uid, source_id, target_id)
        assert isinstance(affected, list)
    finally:
        for sid in (source_id, target_id):
            if sid is not None:
                await live_db.pool.execute(
                    "DELETE FROM voiceprints WHERE speaker_id = $1 AND user_id = $2",
                    sid,
                    uid,
                )
                await live_db.pool.execute(
                    "DELETE FROM speakers WHERE id = $1 AND user_id = $2",
                    sid,
                    uid,
                )


async def test_users_enumeration_query_prepares(live_db):
    """#213 read-only regression: _cleanup_audio's user enumeration must
    prepare against the real schema (the old "SELECT DISTINCT user_id FROM
    users" died at asyncpg prepare time — users' key column is id)."""
    rows = await live_db.pool.fetch("SELECT DISTINCT id AS user_id FROM users")
    assert isinstance(rows, list)
