# Repository Guidelines
## ⚠️ Agent Execution Rules
- Always use parallel subagents (task tool) for exploration, searching, test-running, and multi-file reading. Main agent should only receive summaries and make decisions/edits.
- Batch independent read-only investigation into one task[] call.
- **NEVER** run grep, find, or multi-file cat in the main thread.
- For ANY search, exploration, or codebase scan, you MUST use the `task` tool to spawn a subagent running on the cheap model tier.
- Main thread is strictly reserved for planning, final edits, and review.

## ⚠️ Commit Rule

**NEVER commit directly to `main`.** All changes must go through a pull request.

**NEVER commit changes without explicit user instruction.** Always ask before running `git commit`. The user decides when changes are ready to commit. **REMIND the user to commit** when a task appears to be working and changes are stable — don't let working changes sit uncommitted.

**NEVER perform a merge.** When a PR is ready (CI passing, all conflicts resolved, up to date with main), push the branch and report to the user — the human performs the merge via the GitHub UI or CLI. This avoids repeated CI cycles triggered by merge commit messages.
## ⚠️ Pull Request Check Rule

After **creating or updating** a PR (via `git push`), ALWAYS run `gh pr checks <number>` and verify all CI checks are passing before reporting completion. If a check fails, fix it in the same session — do not leave a PR with failing checks. Common failures:
- **server build**: ruff lint errors (`BLE001` blind exception catches), ruff format drift, pip-audit CVEs
- **CodeQL**: path-injection alerts in test utilities — dismiss via `gh api -XPATCH repos/<owner>/<repo>/code-scanning/alerts/<id> -f dismissed_reason="used in tests" -f state="dismissed"`
- **npm audit**: production dependency CVEs — resolve by updating the affected package or accepting the risk in `.ignoreVuln`

**Before opening a PR** (also applies when preparing a branch for review), verify PR scope:
1. `git log main..HEAD --oneline` — confirm every commit belongs in this PR; rebase/cherry-pick unrelated commits off if not.
2. `gh pr diff <number>` — skim-chunk the diff to confirm no unintended file changes (e.g., generated files, lockfiles, `.env`).

## ⚠️ Branch Rule

**Trunk-based development.** `main` is the single source of truth. All work happens on short-lived feature branches.

**Branch naming:** All work uses `feature/` branches with descriptive kebab-case names:
- `feature/user-disk-limits`
- `feature/speaker-identification-fix`
- `feature/update-deps`

**Before starting work:**
1. Ensure `main` is up to date: `git pull origin main`
2. Create a branch: `git checkout -b <branch-name>`
3. Work on the branch; commit frequently with clear messages

**Before opening a PR (or pushing a branch for review):**
Run `git log main..HEAD --oneline` and verify every listed commit belongs in this PR. If unrelated commits appear (e.g., from a branch that diverged before its prior PR was merged), rebase/cherry-pick them off onto a separate branch before opening this PR. Mixed-scope PRs are harder to review, delay merges, and complicate rollback.

**PR requirements:**
- Every PR targets `main`
- PR title must use [Conventional Commits](https://www.conventionalcommits.org/) format: `feat:`, `fix:`, `chore:`, `docs:`, `test:`, `refactor:` — this becomes the squash commit message
- **PR body must reference the closing issue** with one of: `Fixes #N` (closing PR), `Closes #N` (closing PR), or `Part of #N` (sub-PR of a parent issue). Listing only `Refs #N` is informational and does NOT auto-close the issue — match the keyword to the desired post-merge behaviour. Squash-merge only sees the body keywords; manual close of the issue is the workaround when the keyword is missed (do not rely on it as a habit).
- All CI checks must pass before merge
- Squash merge (no merge commits, no rebase merges)
- Delete branch after merge

## ⚠️ Docker & Environment Safety

**NEVER destroy Docker volumes.** `docker-compose down -v` or `docker volume rm` permanently destroys persisted data (postgres data, audio files). Use `docker-compose down` (without `-v`) to stop services while preserving volumes. If volume cleanup is genuinely needed, ask first.

**NEVER create or modify `.env` files without explicit instruction.** The `.env` contains secrets (database passwords, OIDC credentials, HF tokens). If an `.env` does not exist and is required for a task, ask the user to provide the values rather than generating defaults.

## ⚠️ Branch Rule

## ⚠️ Capture → Issue → PR Rule

Aspirational thoughts live in **one place**: the root `TODO.md` (untracked, gitignored by `.gitignore`'s "Personal in-tray files" section). Append as a one-line bullet under the appropriate area heading — fastest possible capture, no CI, no branch.

- **Capture:** append a bullet to `TODO.md`. No PR.
- **Commit (issue):** when you actually intend to do one, run `gh issue create --title "..." --label idea,priority/<x>,area/<y>,size/<z>` and remove the line from `TODO.md`. The issue becomes the unit of work.
- **Implement (PR):** branch off the chosen issue. PR body uses `Part of #N` for sub-PRs of a complex parent, or `Fixes #N` for the closing PR. Auto-close on squash-merge.

**Label taxonomy** (applied by `scripts/promote_todo_to_issues.sh` and manually on `gh issue create`):
- `area/<firmware|server|dashboard|transcription-worker|speaker-id|infra>` — surface owned by the issue.
- `priority/<high|medium|low>` and `size/<small|medium|large>` — independent ordinals.
- `idea` — every bucket item carries this; distinguishes aspirational from bug-driven issues.

**Migration**: `scripts/promote_todo_to_issues.sh` reads the un-tracked root `TODO.md`, classifies each aspirational item into the label taxonomy above, and previews a list of `gh issue create` invocations. Default is dry-run; pass `--apply` to actually call the API, and `--rewrite` to drop migrated bullets from `TODO.md`. Re-promote by re-running once new items accumulate.

**Project board**: <https://github.com/users/dlgreenwald/projects/1> (`lifelog-roadmap`). v2 board, owner = single maintainer. Every `idea`-labeled issue is added as a card under the default `Status` field (columns: `Todo`, `In Progress`, `Done`). Triage by `area/*` label filtering; `priority/*` and `size/*` travel with each card via inherited issue labels. **Views:** the project ships with an Overview (cards grouped by Status only). To get kanban-with-swimlanes, click the `+` next to the view tabs → New view → Board, then set Group by `Labels` and Sub-group by None. Each distinct label value becomes a horizontal row within each Status column. Filter the Board view to `area/*` and `idea` to see only the lifecycle lanes by area. Move a card to `Done` when its closing PR merges. New work: drop into `TODO.md` first, then run `scripts/promote_todo_to_issues.sh --apply --rewrite`. Never add cards directly via `gh project item-add` for fresh work — issue-then-card is the invariant.


**Never PR `TODO.md`.** It is not a code file. Items that graduate leave the file and become issues.

## ⚠️ Documentation Sync Rule

## Project Overview

LifeLog is a voice-activated life journal. A wearable recorder (XIAO ESP32-S3 + PDM mic) captures audio, compresses it with Opus, and uploads via HTTPS. A FastAPI orchestrator encrypts uploads, groups utterances into sessions, streams them to a live transcription service for instant display, and finalizes completed sessions with full transcription jobs before identifying speakers (ECAPA-TDNN), summarizing (local LLM via OpenAI-compatible API), and storing results in PostgreSQL. One merged GPU transcription service (#226) serves both surfaces: `transcription-live` hosts the instant WebSocket stream (Parakeet ASR) AND the full-job poller (Parakeet ASR + Nemotron-3 diarization + S1-mini transcript normalization through the internal job API) — a single Parakeet instance shared by both, halving the model's GPU residency. A React dashboard provides calendar browsing, recording playback with speaker segments, TODO/decision views, and speaker labeling with retroactive re-identification.

## Architecture & Data Flow

```mermaid
graph LR
    ESP32[Wearable<br/>ESP32-S3] -->|HTTPS + OAuth2 Bearer| ORCH[Orchestrator<br/>FastAPI :8443]
    ORCH -->|WS instant stream| LIVE[Transcription Live<br/>Parakeet GPU :9000]
    ORCH -->|Internal job API| TRANS[Transcription Full<br/>Parakeet + Nemotron-3 GPU]
    TRANS -->|per-turn cleanup| S1[S1-mini<br/>llama.cpp :8080]
    ORCH -->|HTTPS| SPK[Speaker ID<br/>ECAPA-TDNN GPU :8443]
    ORCH -->|OpenAI-compat API| LLM[Local LLM]
    ORCH -->|SSL| PG[(PostgreSQL)]
    DASH[Dashboard<br/>React :3000] -->|OIDC Bearer| ORCH
```

**Key architectural decisions:**

- **Asynchronous transcription**: the server owns encrypted audio, job state, session finalization, and persistence; the merged transcription service owns instant stream ASR (Parakeet) and batch ASR (Parakeet), diarization (Nemotron-3), S1-mini cleanup, and finalize payloads — one process, one Parakeet (#226)
- **Live/full flows**: live transcript display comes from the instant WS stream written to `session_utterances` (the quick job type was removed); ended sessions queue full jobs for diarization, speaker audio, and finalization; late-arriving utterances whose timestamp falls inside a finalized session window attach there and re-kick full after a debounce. **Uploaded conversations** (dashboard modal → `/upload/offline` with `duration_s`) create already-ended offline sessions (no active-recording window) and finalize through the SAME core pipeline with **nosplit** (`sessions.offline=true`: no media/dialogue pass, no splits — one recording per file, category/summary still applied); the core finalize writes full-job transcripts back to `session_utterances` for ALL sessions (instant-stream text upgraded to the final diarized/speaker-labeled transcript; offline uploads' empty utterance transcripts filled) — the daily summary's input source is uniform. The separate offline finalizer is retired (#184).
- **Background worker**: `worker.py` polls uploads, groups utterances into per-session ordered queues feeding the instant WS stream, queues full jobs at session end, and finalizes completed sessions. Finalize runs a two-pass media/dialogue classifier before boundary detection (#159): media stretches (audiobook/podcast/YouTube) are excluded from LLM splits and the mechanical ≥300s gap splitter, refined to segment-boundary seams, and become their own `not_meaningful` recordings at every media↔dialogue seam (runs under 30s merge into the neighbor; an all-media session is one junk recording per media run, LLM skipped entirely); boundaries are the union of LLM splits and ≥300s gaps with a 30s-span fragment guard, and every split's reason (including media seams) is persisted to `recordings.split_reason_before/after`. **Stage M** (`pipeline/meaningfulness.py`) then gates Pass 2: structured LLM feature counts (exchanges, uptake exchanges, information bits) + mechanical gates (speech <10s, density <15%, uptake/bits floors, LLM verdict) classify drifting ambient pickup as `not_meaningful` BEFORE a summarization call is spent. Speaker re-identification resolves only the current session's recordings and persists every group's embedding to `recording_embeddings`; the retroactive unknown-speaker sweep runs ONLY when a new voiceprint is enrolled, as a stored-vector match (`/match-stored`) — never an audio re-resolve of the corpus (the O(n²) trap). The known-speaker-partition density backstop (<40s speech AND <20% density → `not_meaningful`, audited in `recordings.notes`) is the final floor. **Audio retention is LIVE (#174/#201)**: the hourly `_cleanup_audio` sweep deletes audio files for sessions older than `audio_retention_days` (default 7, 0 = off), clears the DB refs (playback shows "audio expired"), drops purged sessions' `session_utterances` manifest rows in the same pass, and deletes unreferenced `.enc` files older than a 48h grace; `POST /recording/{id}/reprocess` returns 400 and the dashboard hides the button when the audio is purged.
- **Stateless GPU services**: Audio is passed in HTTP request bodies. Voiceprints live in a pgvector store in the shared postgres, owned by the speaker-id service (read/match/absorb/enroll + speaker-data writes); the server sends only candidate audio + eligibility metadata and receives identities (#162 — revised 2026-12-06: the original "voiceprints passed in HTTP bodies" decision was reversed when the 1-VP-per-person policy made every match a store write; the 4.2 MB per-resolve payload and write-rate inversion made service-side ownership the right trade). #159 addition: every keyed resolve also **persists the per-recording-label embedding** (`recording_embeddings` table, attribution column marks claimed rows) — retroactive sweeps are pure vector queries (`/match-stored`), never audio re-resolves, and retention-purge-proof (audio retention is LIVE since #174/#201: 7-day default `AUDIO_RETENTION_DAYS` + hourly dangling sweep, #174)
- **Per-user encryption**: Audio encrypted with Fernet keys derived via PBKDF2 from user-specific secrets
- **Independent auth**: Device uploads use OAuth2 device code flow; dashboard uses OIDC JWT. Both map to the same user row
- **DB isolation**: The orchestrator and the speaker-id service (voiceprint store + speakers data, #162) connect to PostgreSQL. Transcription worker and dashboard have zero DB access. speaker-id is internal-network only (no published port)
- **ESP32 dashboard**: RisalDash replaces ESPUI+WiFiManager — handles WiFi captive portal, credential storage, reconnection, OTA updates, and real-time web dashboard via WebSocket

## Key Directories

```
lifelog/
├── server/src/lifelog/    FastAPI orchestrator (Python)
│   ├── routes/            upload.py, dashboard.py, speakers.py, transcription.py, photos.py
│   ├── pipeline/          speaker_client.py, llm.py
│   ├── worker.py          Upload/session/job orchestrator
│   ├── models.py          Pydantic request/response models
│   ├── database.py        PostgreSQL (asyncpg, only DB-connected service)
│   ├── auth.py            API key + OIDC validation
│   ├── crypto.py          Per-user Fernet audio encryption
│   └── rate_limit.py      Shared rate limiter instance (slowapi)
├── transcription-worker/  Merged NeMo transcription service (Parakeet ASR; one Dockerfile, service.py)
├── speaker-id/src/        ECAPA-TDNN microservice (Python)
├── dashboard/src/         React SPA (TypeScript)
│   ├── components/        AudioPlayer, Calendar, DecisionsList, RecordingDetail, RecordingList, MergeSpeakerModal, RenameSpeakerModal, SpeakerLabel, TodoList, UploadModal
│   ├── auth/              AuthContext.tsx, ProtectedRoute.tsx (OIDC auth state)
│   ├── pages/             CallbackPage.tsx, LandingPage.tsx (route pages)
│   ├── styles/global.css  Global stylesheet (Tailwind CSS + CSS variables)
│   ├── hooks/             use-mobile.ts (responsive detection for Drawer)
│   ├── utils/format.ts    Shared formatting helpers
│   ├── components/ui/     shadcn/ui components (calendar, button, dialog, drawer, dropdown-menu, separator, spinner)
│   └── test/              Vitest + testing-library tests
├── firmware-ota/          ESP32-S3 OTA firmware (C++/Arduino)
│   ├── src/               main.cpp, audio.cpp, i2s_fe.cpp, writer.cpp, upload.cpp, oauth2_client.cpp + headers (audio.h, i2s_fe.h, writer.h, upload.h, oauth2_client.h, settings.h, config.h, afe_stubs.h)
│   ├── lib/               lifelog_core, oauth2_device_flow, taskman
│   └── test/              Unity native tests (112 tests)
├── device-sim/          Device simulator + integration tests
├── scripts/               generate-certs.sh (TLS cert generation)
├── docker-compose.yml     Orchestrates all services
└── AGENTS.md              This file
```

## Development Commands

### Server orchestrator

```bash
cd server
uv venv .venv
uv pip install -e ".[dev]"
.venv/bin/python -m pytest tests/ -v          # Run all tests
.venv/bin/python -m pytest tests/ --cov=src/lifelog --cov-report=term-missing  # With coverage
uvicorn lifelog.main:app --reload --host 0.0.0.0 --port 8443 \
  --ssl-keyfile=certs/server.key --ssl-certfile=certs/server.crt
```

### Transcription worker

```bash
cd transcription-worker
uv venv .venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest -q
uvicorn live:app --host 0.0.0.0 --port 9000   # instant WS service (CUDA, HF_TOKEN, model cache)
uvicorn full:app --host 0.0.0.0 --port 9001   # full-job poller (also needs S1MINI_URL when deployed)
```

Two services share one package: `live.py` serves the instant WebSocket stream (Parakeet single-pass ASR, unload-only idle lifecycle); `full.py` claims full jobs from the server's internal job API every five seconds by default and runs Parakeet ASR + Nemotron-3 diarization + S1-mini per-turn normalization.

### Speaker ID service

```bash
cd speaker-id
uv venv .venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest tests/ -v
uvicorn speaker_id.main:app --reload --host 0.0.0.0 --port 8443 \
  --ssl-keyfile=certs/server.key --ssl-certfile=certs/server.crt
```

### Dashboard

```bash
cd dashboard
npm install
npm run dev          # Vite dev server on :5173, proxies /api to server:8443
npm test             # Vitest run
npm run test:watch   # Vitest watch mode
npm run build        # Production build
```

### Firmware-OTA

```bash
cd firmware-ota
pio run                              # Build only
pio test -e test                     # Run native tests (112 tests)
pio device monitor                   # Serial monitor (115200 baud)

# OTA update (HTTP, not ArduinoOTA):
curl -X POST -F "firmware=@.pio/build/xiao_esp32s3/firmware.bin" \
  http://<device-ip>/update
```

**⚠️ XIAO ESP32-S3 Sense hardware gotchas:**

- Built-in mic is **PDM** (not I2S): `I2S_MODE_PDM` with CLK=42, DIN=41
- SD card CS pin is **GPIO 21** (not GPIO 3)
- I2S DMA and FSPI (SD) share internal bus — buffer audio in RAM, write after recording stops
- Arduino ESP32 core 3.x: use `driver/i2s_pdm.h` + `driver/i2s_common.h` (new channel API), not legacy `driver/i2s.h`
- SD SPI clock: 25MHz (`SD.begin(SD_CS_PIN, SPI, 25000000)`)
- Model partition: mmap'd binary, NOT SPIFFS. See `firmware-ota/AGENTS.md` for rebuild instructions

### Infrastructure

```bash
./scripts/generate-certs.sh   # Generate TLS certs for all services
docker-compose up -d           # Start all services
docker-compose ps              # Check status
docker-compose logs -f server  # Tail orchestrator logs
```

### All tests at once

```bash
# Python services (each in its own venv)
cd server && .venv/bin/python -m pytest tests/ -q        # ~300 tests (LLM smoke suites skip without LLM_SMOKE=1)

# LLM golden smoke suites (live Ollama, temperature 0; skip without the env var):
cd server && LLM_SMOKE=1 .venv/bin/python -m pytest tests/test_llm_smoke*.py -q
# Regenerate goldens after a prompt/model change (invariants gate the re-pin):
cd server && LLM_SMOKE=1 LLM_SMOKE_REGEN=1 .venv/bin/python -m pytest tests/test_llm_smoke*.py -q
cd speaker-id && .venv/bin/python -m pytest tests/ -q    # 19 tests
cd transcription-worker && python -m pytest -q           # 125 tests

# Dashboard (119 tests pass)
cd dashboard && npx vitest run                            # 119 tests
# Firmware-OTA
cd firmware-ota && pio test -e test                       # 112 tests
```

## Code Conventions & Common Patterns

### Python services (server, speaker-id)

**Async pattern**: All DB and HTTP operations use `async/await`. FastAPI routes are `async def`. Database access uses `asyncpg` with `async with pool.acquire() as conn:`.

**Background worker**: `worker.py` claims upload queue entries, encrypts and groups utterances into per-session ordered queues feeding the instant WS stream, queues full jobs at session end, and finalizes completed sessions. The merged transcription service (compose name `transcription-live`) serves the instant stream AND claims full GPU jobs, reporting ASR/diarization/cleanup results (#226). Dashboard uploads (`/upload/offline` + `duration_s`) create already-ended offline sessions and finalize through the same core pipeline with **nosplit** (one recording per uploaded file); the core finalize writes full transcripts back to `session_utterances` for all sessions. There is no separate offline finalizer (#184).

**Summary regeneration on speaker relabel (#210)**: every label-changing path — rename, merge, speaker delete, manual re-ID, and the retroactive sweep's `_apply_stored_labels` — funnels into one hook (`schedule_relabel_regen`) that enqueues affected recordings + their dates onto the durable `work_queue` (claim → lease → reschedule/drop with retry cap 3, `FOR UPDATE SKIP LOCKED`). The worker's `_work_queue_loop` regenerates recording summaries (persisting only `summary`/`long_summary`/`title`; LLM-returned todos/decisions/category are ignored on non-finalize passes) and daily summaries via `_daily_reprocess_user`. Hand-edited summaries (`recordings.summary_edited`) are never overwritten; `not_meaningful` recordings are skipped; category stays frozen. Daily dirty-marks (finalize, category route, regenerate endpoint) also route through the queue — `mark_daily_date_dirty` now enqueues, replacing the in-memory dirty set.

**Config**: `pydantic-settings` `BaseSettings` with `.env` file support. Settings are a module-level singleton:

```python
# config.py
from pydantic_settings import BaseSettings
class Settings(BaseSettings):
    some_value: str = "default"
    class Config:
        env_file = ".env"
settings = Settings()
```

**FastAPI dependency injection**: Routes use `Depends()` for auth. Tests use `app.dependency_overrides[original_func] = mock_func` rather than patching the module — this is critical because FastAPI captures the dependency reference at route registration time.

**Database mocking**: `pool.acquire()` returns an async context manager. Mock pattern:

```python
class MockPoolConnection:
    def __init__(self, conn): self._conn = conn
    async def __aenter__(self): return self._conn
    async def __aexit__(self, *args): return False

pool = MagicMock()
pool.acquire.return_value = MockPoolConnection(mock_conn)
```

**Heavy ML deps are never imported at module import time**: NeMo is lazy-imported inside the model-load functions so tests can inject fake model objects without the toolkit installed (`transcription-worker/models.py`); speaker-id mocks torch/speechbrain via `sys.modules` in `conftest.py` before any application imports:

```python
# conftest.py
import sys
from unittest.mock import MagicMock
for mod in ["torch", "speechbrain"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()
```

**Pydantic models**: Used for request/response validation (`SpeakerLabel`, `UploadResponse`). All fields use `Optional[str] = None` pattern.

**Type annotations**: All functions have return type annotations. `dict | None` union syntax (Python 3.10+). `list[dict]` generic syntax.

**Imports**: Standard library → third-party → local. `from __future__ import annotations` not used. Relative imports within packages.

### Dashboard (TypeScript/React)

**Type safety**: All types defined in `src/types.ts`. Components use `import type` for type-only imports. No `: any` — uses `unknown`, domain types, or generics.

**State management**: Local `useState` + `useEffect` per component. No global state library. API calls in `useEffect` with mock in tests.

**Routing**: `react-router-dom` v6 with `MemoryRouter` in tests. `useParams()` for route params.

**Testing**: Vitest + React Testing Library + `@testing-library/user-event`. Heavy components mocked via `vi.mock('../api/client')`. `screen.getAllByText()` for multiple matches. `container.querySelector()` for CSS class assertions.

**Component pattern**: Each component is a default export in its own file. Props interfaces defined inline or imported from `types.ts`. No HOCs or render props — functional components only.

**API client**: Single `fetchApi` wrapper with path-based routing. Methods return parsed JSON. Errors throw on non-ok responses.

**Auth**: OIDC integration via `oidc-client-ts` `UserManager`. `AuthContext` provides auth state to the app. `ProtectedRoute` wraps routes requiring authentication.

## Important Files

| File | Purpose |
|------|---------|
| `server/src/lifelog/routes/upload.py` | Chunked upload endpoint — receives audio chunks, creates utterance queue entries |
| `server/src/lifelog/routes/transcription.py` | Internal claim/audio/stage/complete/fail API for the GPU transcription worker |
| `server/src/lifelog/worker.py` | Upload/session/job orchestrator — instant WS stream feeding, full-session finalization, and the session-recovery sweep (bare-ended re-queue + refinalize debounce) |
| `server/src/lifelog/database.py` | All PostgreSQL queries, including transcription job state transitions |
| `server/src/lifelog/models.py` | Pydantic request/response models (UserCreate, RecordingResponse, etc.) |
| `server/src/lifelog/auth.py` | API key + OIDC validation with `Depends()` |
| `server/src/lifelog/crypto.py` | Per-user Fernet audio encryption (PBKDF2 key derivation) |
| `server/src/lifelog/validation.py` | Input validation and prompt injection defense for user-supplied LLM context |
|`server/src/lifelog/routes/speakers.py`|Speaker rename, merge, and delete endpoints|
|`server/src/lifelog/routes/photos.py`|Photo upload/list/serve endpoints — `POST /photos` (magic-byte sniff, sha256 dedup), `GET /photos?start=&end=`, `GET /photos/{id}` (ETag + private-cache)|
| `server/src/lifelog/pipeline/speaker_client.py` | Thin client for the speaker-id store (`POST /resolve` — keyed with recording_id/label_key so embeddings persist; `POST /match-stored` for retro vector-only matching; rename/merge/delete/mark-self) |
| `server/src/lifelog/pipeline/meaningfulness.py` | Stage M meaningfulness classifier (#159): structured LLM feature count (exchanges, uptake exchanges, information bits) + mechanical gates (total speech <10s, density <15%, uptake<2 AND bits<2, LLM verdict) — gates Pass 2, fail-open on LLM failure |
| `server/src/lifelog/pipeline/llm.py` | LLM prompts + calls: SPLIT_PROMPT (evidence-honesty cleaned), PARTITION_PROMPT (sparsity/hallucination guards), DAILY_PROMPT with map-reduce chunking (`DAILY_CHUNK_CHARS`) so busy days never overflow the model's 16k context |
| `server/src/lifelog/pipeline/media.py` | Pass A media/dialogue classification: 90s windows, per-window LLM label (temp 0, fail-open to DIALOGUE), deterministic seam refinement (text sub-slicing inside long segments, snap-to-segment-boundary on inconsistent slices), media-run attachment |
| `server/tests/test_llm_smoke.py` | Golden smoke suite for `summarize_partition` — 10 invariant-gated conversation fixtures; runs only with `LLM_SMOKE=1` |
| `server/tests/test_llm_smoke_splits.py` | Golden smoke suite for `detect_splits` — 5 fixtures (sign-off boundaries, mid-conversation closures that must NOT split) |
| `server/tests/test_llm_smoke_media.py` | Golden smoke suite for the media classifier — 5 fixtures incl. real session 3763 (seam at 2428s) |
| `transcription-worker/audio.py` | ffmpeg decoding and timestamp-aware waveform assembly |
| `transcription-worker/live.py` | Instant WS service (`WS /ws/instant/{session_id}`): Parakeet single-pass ASR, silence/short-chunk/zero-audio guards, per-session language cache, unload-only idle lifecycle (`LIVE_IDLE_GRACE_SECONDS`), `release_gpu_cache()` per chunk |
| `transcription-worker/full.py` | Full-job poller (claim/audio/stage/complete/fail against the internal API): concatenation → Parakeet `timestamps=True` + `ChunkingConfig(30.0, 2.0)` → Nemotron-3 diarization → word→speaker join → turn assembly → S1-mini per turn → guard → `JobResult` + per-speaker Opus audio extraction; keeps idle unload + self-restart insurance (`IDLE_PROCESS_RESTART_SECONDS`); `/health` reports `models_loaded` and `last_activity` |
| `transcription-worker/diarize.py` | Nemotron-3 speaker activity probs (`include_tensor_outputs=True`), frame-duration derivation from audio length, word→speaker argmax join with `>0.5×` overlap flag, turn assembly (`MAX_TURN_GAP_S`/`MAX_TURN_S`), `SPEAKER_00…` relabeling |
| `transcription-worker/normalize.py` | S1-mini per-turn normalization: verbatim published system prompt + fixed control line, temperature 0, content-keyed cache, timeout/error→raw fallback, English gating, protected-token guard (digits/capitalized non-fillers/negations survive; 0.45–1.2 token-ratio band) with firing-rate logging; `raw_text` always retained |
| `transcription-worker/asr.py` | Shared Parakeet transcription call; module docstring documents the timestamp convention (chunked word timestamps are absolute seconds, matching server `_shifted_segments`) |
| `transcription-worker/models.py` | Lazy NeMo imports (fakes injectable without the toolkit), model load/unload, `release_gpu_cache` |
| `transcription-worker/lifecycle.py` | Shared `ModelManager`: user accounting, watchdog idle unload, optional self-restart (full service only) |
| `transcription-worker/Dockerfile` | CUDA 12.8.1 + Python 3.12 image for the MERGED service (#226): `service:app` on :9000 — WS instant stream + job poller sharing one Parakeet; adds Nemotron-3 + ffmpeg and the three-model license NOTICE |
| `speaker-id/src/speaker_id/routes.py` | `POST /resolve` (match/absorb/enroll) + speakers CRUD endpoints (rename/merge/delete/mark-self) — the service owns speaker data (#162) |
| `speaker-id/src/speaker_id/store.py` | Voiceprint store: asyncpg + pgvector, one centroid row per speaker, duration-weighted rolling absorb (threshold 0.85); matching and the retroactive sweep via pgvector cosine-distance operator (`<=>`, exact scan — no ANN index); `merge_speakers` re-points `recording_embeddings` attribution to the target, `delete_speaker` clears it (unenrolled voices return to the sweepable pool) |
| `speaker-id/src/speaker_id/speaker_names.py` | Alliterative generated speaker names (`generate_speaker_name()`) |
| `speaker-id/src/speaker_id/embeddings.py` | ECAPA-TDNN `SpeakerEncoder` class |
| `dashboard/src/api/client.ts` | API client (all `fetchApi` calls, oidc-client-ts integration) |
| `dashboard/src/types.ts` | All TypeScript interfaces |
| `dashboard/src/auth/AuthContext.tsx` | OIDC auth context and UserManager integration |
| `dashboard/src/auth/ProtectedRoute.tsx` | Route guard for OIDC-authenticated pages |
| `dashboard/src/pages/CallbackPage.tsx` | OIDC callback handler page |
| `dashboard/src/pages/LandingPage.tsx` | Unauthenticated landing page |
| `dashboard/src/utils/format.ts` | Shared formatting helpers |
| `dashboard/src/components/Calendar.tsx` | shadcn Calendar with preset quick-selects (Today/Yesterday/This Week/Last Week), responsive Drawer, and DayView stack |
| `dashboard/src/components/DayView.tsx` | Scrollable 24-hour timeline with shadcn Separator grid lines; recording blocks as absolute children; live recording spinner via shadcn `Spinner` |
| `dashboard/src/components/theme-provider.tsx` | shadcn dark-mode: wraps `next-themes` `ThemeProvider` |
| `dashboard/src/components/mode-toggle.tsx` | shadcn dark-mode: DropdownMenu-based Light/Dark/System toggle using `useTheme` |
| `dashboard/src/hooks/use-mobile.ts` | `useIsMobile` hook (used by shadcn Drawer) |
| `dashboard/src/components/SpeakerLabel.tsx` | Speaker management UI — rename, merge, delete, voiceprint counts, audio preview |
| `dashboard/src/components/NotesPanel.tsx` | Recording notes — Wysimark editor (view/edit modes), react-markdown view |
| `dashboard/src/components/SummaryCard.tsx` | LLM summary display — react-markdown view with [[hilite]] highlight support; edit mode via Wysimark |
| `dashboard/src/components/Settings.tsx` | User settings UI including language preference, LLM context, and ModeToggle |
| `dashboard/src/components/SettingsForm.tsx` | Routed settings page (`/settings`) — stacked card sections incl. the Queue status tab (per-queue depth/progress/rate/ETA, 5s poll) |
| `dashboard/src/components/QueueStatusSection.tsx` | Queue status section: five queues (summary_regen/daily_regen/transcription/upload/refinalize), progress bar filling as depth drains (max-depth-since-mount), rate from `queue_stats` counter deltas, ETA/stalled/idle, `GET /dashboard/queue-status` |
| `scripts/generate-certs.sh` | TLS cert generation for all services |
| `server/entrypoint.sh` | Docker entrypoint — runs alembic migrations before starting server |
| `firmware-ota/src/main.cpp` | OTA firmware: WiFi, OTA, PDM mic, SD card, runtime log levels |
| `firmware-ota/src/audio.cpp` | Ring buffer + producer (audioInit, sdTake/sdGive) |
| `firmware-ota/src/i2s_fe.cpp` | I2S PDM driver, AFE init, feed/fetch tasks, processAfeResult |
| `firmware-ota/AGENTS.md` | Detailed firmware guide (architecture, build, model partition, tests) |
| `scripts/promote_todo_to_issues.sh` | Dry-run-first `TODO.md` → GitHub Issues migration tool. Heuristic per-bullet label assignment, `--apply` to actually create, `--rewrite` to drop migrated bullets. |
| `AGENTS.md` | This file — repository-wide guidance for agents and maintainers |
| `TODO.md` | **Untracked, gitignored.** Personal in-tray for aspirational thoughts. See the "Capture → Issue → PR Rule" above. Never PR. |
| `firmware-ota/src/writer.cpp` | Consumer: Opus/OGG encode, PSRAM-first buffering, SD fallback, upload queue |
| `firmware-ota/src/oauth2_client.cpp` | ESP32 OAuth2 client — wires device flow library to NVS storage |
| `firmware-ota/partitions/partitions_ota.csv` | Dual OTA partition table (3MB app slots + 1.9MB model) |
| `firmware-ota/platformio.ini` | OTA firmware build config |
| `firmware-ota/AGENTS.md` | Detailed firmware guide (architecture, build, model partition, tests) |
| `AGENTS.md` | This file — repository-wide guidance for agents and maintainers |
| `TODO.md` | **Untracked, gitignored.** Personal in-tray for aspirational thoughts. See the "Capture → Issue → PR Rule" above. Never PR. |
| `firmware-ota/ARCHITECTURE.md` | Firmware architecture deep-dive with PlantUML diagrams (tasks, cores, data flow, synchronization) |

## Database Migrations

Schema changes are managed by [Alembic](https://alembic.sqlalchemy.org/) in `server/alembic/`.

**⚠️ CRITICAL: Never modify a committed migration file.** Migration files in `server/alembic/versions/` are immutable once committed. If you need to change the schema, create a **new** migration file that applies the change via `ALTER TABLE`, `CREATE INDEX`, etc. Modifying an existing migration breaks anyone who already ran it.

**Workflow:**

1. Edit the model/schema in `database.py` or write raw SQL
2. Generate a new migration: `cd server && alembic revision --autogenerate -m "description"`
3. Review the generated migration in `alembic/versions/`
4. Test it: `alembic upgrade head`
5. Commit the new migration file

**Current migrations:**

- `001_initial_schema.py` — Creates users, recordings, voiceprints tables with indexes
- `002_utterance_chunks.py` — Adds utterance chunks table for chunked uploads
- `003_utterance_queue.py` — Adds utterance queue for background worker processing
- `004_session_grouping.py` — Adds session grouping and reprocessing support
- `005_daily_summaries.py` — Adds daily summaries table
- `006_drop_is_meaningful_add_category.py` — Drops is_meaningful column, adds category
- `007_todos_table.py` — Adds todos table
- `009_decisions_table.py` — Adds decisions table
- `010_nullable_recording_id.py` — Makes recording_id nullable
- `011_user_key_salt.py` — Adds user key salt for encryption
- `012_transcription_jobs.py` — Adds asynchronous transcription job state
- `013_transcription_job_retry.py` — Adds bounded transcription retries
- `014_cleanup_duplicate_transcription_jobs.py` — Cleans duplicate jobs
- `015_quick_transcription_job_type.py` — Distinguishes quick and full jobs
- `016_speaker_segments.py` — Adds encrypted speaker segment metadata to recordings
- `020_job_language.py` — Adds language column to transcription_jobs table
- `021_nullable_transcript_and_cleanup.py` — Nullable transcript + cleanup
- `022_session_retry_count.py` — Adds retry_count to sessions
- `023_speakers_table.py` — Creates speakers table; voiceprints become 1-many per speaker (backfilled from distinct (user_id, name))
- `032_recording_notes.py` — Adds `notes TEXT NULL` column to recordings
- `033_photos.py` — Adds photos table for device photo uploads (deduped on (user_id, sha256); no recording FK — association is by `captured_at` time window at read time)
- `034_refinalize_after.py` — Adds `refinalize_after` to sessions: late-arriving utterances attached to a finalized session schedule a debounced re-finalization (full jobs re-queue when due)
- `035_category_and_speaker_consolidation.py` — #88 normalizes drifted categories (`not_meanful` typo, historical `offline` backfill, legacy NULL) to `not_meaningful`; #121 backfills `speaker_segments` from the legacy `recordings.speakers` JSON for pre-016 rows and **drops the `speakers` column** (`speaker_segments` is the single source of truth); #64 adds `sessions.finalize_error_count` (bounded finalize-error backstop)
- `036_speaker_centroid_store.py` — #162 rebuilds `voiceprints` as **one centroid row per speaker** (`embedding vector(192)`, `sample_count`, `weight`; pgvector extension required — postgres image is `pgvector/pgvector:pg16`). Backfill collapses all prior prints per speaker into a centroid (L2-normalize → mean → renormalize); lossy downgrade. **Deploy requires a fresh-volume dump/restore**: the previous alpine/musl cluster's libc collations differ from the glibc image.
- `037_recording_embeddings.py` — #159 persists per-recording-label embeddings (`recording_embeddings`: `recording_id + label_key` unique, `embedding vector(192)`, `duration`). Written by every keyed `/resolve` regardless of match outcome; the permanent copy that lets retroactive speaker sweeps match without audio (survives audio retention — LIVE since #174/#201).
- `038_recording_embedding_attribution.py` — #159 adds `speaker_id`/`similarity`/`matched_at` to `recording_embeddings`. NULL = unclaimed (sweepable); a sweep claims rows it absorbs, so repeated sweeps never re-absorb the same history into a centroid.
- `042_drop_speakers_name_unique.py` — #210 drops `uq_speakers_user_name` (names are not unique in the human namespace); replaced by non-unique `idx_speakers_user_name`. Identity is `speakers.id` everywhere with an FK; `rename_speaker`'s segment rewrite is now **speaker_id-first** (name match only for legacy id-less elements), so duplicate display names are safe.
- `043_work_queue.py` — #210 durable work queue `work_queue` (`user_id`, `kind`: `summary_regen`/`daily_regen`, `payload` JSONB, `status` pending/assigned, `assigned_at` lease, `attempts`). Partial unique indexes dedup pending rows per recording/date. Claim is `FOR UPDATE SKIP LOCKED` with an expired-lease rescan; consumed by the worker's `_work_queue_loop` (retry cap 3 → drop + log). Replaces the in-memory daily dirty-set for summary regeneration.
- `044_summary_edited.py` — #210 adds `recordings.summary_edited` (set by the summary edit endpoint); the regen consumer never overwrites hand-edited summaries.
- `046_queue_stats_and_recorded_at.py` — #215/#216 adds `queue_stats` (per-kind `completed_count` + `last_completed_at`, bumped by `complete_work` — durable rate signal for the queue-status tab) and re-adds `utterance_queue.recorded_at`, whose original migration was deleted (fresh-volume uploads were broken; #216).

**Running migrations:**

- Automatically on server startup (via `init_db()` in `main.py` lifespan)
- Manually: `cd server && alembic upgrade head`
- Rollback: `cd server && alembic downgrade -1`

## Runtime/Tooling Preferences

| Component | Runtime | Package Manager | Build Tool |
|-----------|---------|----------------|------------|
| Server | Python 3.11+ | `uv` (preferred) / pip | hatchling |
| Speaker ID | Python 3.11+ | `uv` / pip | hatchling |
| Transcription services | Python 3.12+ | `uv` / pip | NeMo (NVIDIA-NeMo/Speech git pin) + CUDA Torch |
| Dashboard | Node.js 24+ | npm | Vite 5 |
| Firmware-OTA | PlatformIO | pio lib | Arduino framework (2.x) |
| Docker | Docker Compose v3.8 | — | Multi-stage builds |

**Constraints:**

- Python services use `uv` for venv creation and dependency management
- No Python lockfiles exist — builds use floating `>=` constraints
- Dashboard has `package-lock.json` for reproducible npm installs; uses **shadcn/ui** (Base UI) components with Tailwind CSS 3
- Docker images use CUDA runtime for GPU services; dashboard uses `node:24-alpine` → `nginx:alpine`
- GPU services require NVIDIA runtime with CUDA
- Transcription services: the WhisperX-era `ASR_COMPUTE_TYPE=int8` constraint is gone — the NeMo stack's residency (Parakeet fp16 ~1.3 GB per service, + Nemotron-3 ~0.4 GB in full) fits the 16 GiB card alongside speaker-id and the host Ollama. Both GPU transcription services and speaker-id set `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` to curb fragmentation growth, and the full service calls `release_gpu_cache()` after every job (returns workspace blocks to the driver without unloading models). Do not remove the post-job release: speaker-id hit repeated CUDA OOM against the retained peak on 2026-09-09 before it existed.
- NeMo pin: **no PyPI `nemo-toolkit` wheel loads both models** (3.0.0 rejects Nemotron-3's RoPE transformer encoder; 2.4.0 lacks `TransformerEncoder` entirely — verified 2026-12-04). Both load only on the `NVIDIA-NeMo/Speech` git build pinned at `7cf9190a1a6471c4dd1696e80b9755eb2c17a303` (`nemo-toolkit[asr] @ git+...`); requires Python ≥ 3.12 and torch ≥ 2.7.0.
- SSL certs are generated at compose level (command overrides), not baked into Dockerfiles

## Testing & QA

Each component has a `build.sh` that runs five gates when applicable. Failure of any gate exits non-zero and blocks the PR via the GitHub Actions job red status.

### Build gates (component `build.sh`)

| # | Gate | What it catches |
|---|------|-----------------|
| 1 | `python -m py_compile` (per `.py` file) | Syntax errors |
| 2 | `ruff check src/ tests/` | Style, bug-prone patterns (B008 excepted for FastAPI Depends) |
| 3 | `ruff format --check` | Format drift (run `ruff format` to fix) |
| 4 | `pip-audit` (frozen, excluding the local editable package; suppresses `[#4/5]` failures only for IDs listed in the repo-root `.ignoreVuln`) | Python dependency CVEs (PyPI advisory / OSV database) |
| 5 | `pytest -q` (server also runs `--cov --cov-report=term-missing`) | Failing behaviour; server additionally reports per-file coverage |

### Accepted vulnerability list — `.ignoreVuln`

The repo-root [`.ignoreVuln`](.ignoreVuln) is the **single source of truth** for CVE IDs accepted as residual risk. Each Python service `build.sh` reads it and passes every entry as a `--ignore-vuln ID` flag to pip-audit, so gate `[4/5]` reflects only what we consider blockers.

- One OSV / pip-audit vulnerability ID per line.
- `#`-prefixed lines and blank lines are ignored.
- Comments above each entry should cite the upstream fix reference (commit SHA, release tag) so the next maintainer knows exactly when to drop it.
- Adding an entry is a deliberate acceptance of risk; deleting one is a normal dependency-update step (delete the line, run the service `build.sh` to confirm the gate stays green, and pin the patched release floor in `pyproject.toml` if needed).
- Currently: `PYSEC-2026-3624` (lightning, transitive via pyannote.audio) — upstream fix committed (`d710d68`, 2026-07-14) but no PyPI release yet. Drop the entry when `lightning>=2.6.6` is available and pyannote.audio resolves to it.

For C++/TypeScript/Python alternatives: the **dashboard** build runs `npm ci` → `npm run test` (Vitest 119 tests) → `npx tsc --noEmit` (strict type-check) → bundle size check (340K cap). **firmware-ota** runs `pio test -e test` (112 Unity native tests).

### Failing the build

A failed build produces `conclusion: failure` for that component's job in `ci.yml`, marking the PR as failing the GitHub status check. Squashing the PR to `main` requires the check to pass if branch protection is configured. Without branch protection, the merge button stays clickable — enable "Require status checks to pass" in repository Settings → Branches to enforce.

### Test counts

Total: **~916 tests** across 5 components (435 server incl. 27 LLM-gated smoke skips + 39 speaker-id + 125 transcription-worker + 205 dashboard + 112 firmware-ota).

### LLM golden smoke suites (server)

`tests/test_llm_smoke*.py` evaluate real LLM behavior against the live Ollama endpoint (temperature 0) and are **skipped unless `LLM_SMOKE=1`**, so CI and offline runs stay green. Methodology (#159): each conversation is authored around planted decisions/todos/boundaries; responses are checked against alignment invariants (category, grounded todo/decision extraction, boundary presence/absence); only an invariant-passing response is pinned as the golden (`LLM_SMOKE_REGEN=1`). Known flakiness: temperature-0 output drifts at the wording level across Ollama model loads (llama.cpp batching) — re-pin goldens after model reloads; `completed_vs_future` has drifted on two separate loads.

### Python test framework

- **pytest** with `pytest-asyncio` (`asyncio_mode = "auto"`)
- **Coverage**: `pytest-cov` — server at 93%, speaker-id at 95%
- Tests run per-component in isolated venvs: `cd server && .venv/bin/python -m pytest tests/ -q`

### Dashboard test framework

- **Vitest** with `jsdom` environment, `@testing-library/react`, `@testing-library/user-event`
- Config: `vitest.config.ts` with `globals: true`, setup file at `src/test/setup.ts`, `@` alias resolution
- Run: `cd dashboard && npx vitest run`
- **shadcn/ui mocking**: Complex shadcn/ui components (Calendar, Drawer) are mocked in tests to avoid jsdom hanging. See `src/test/Calendar.test.tsx` for pattern. The shadcn Drawer from `@base-ui-components/react-drawer` requires `window.matchMedia` mock in `setup.ts`.
- **Calendar tests**: The shadcn Calendar (react-day-picker) is heavily integration-dependent and hangs in jsdom — these tests are excluded from the vitest run. Component correctness verified via TypeScript compilation and manual testing.

### What's tested

| Area | Coverage | Approach |
|------|----------|----------|
| Database CRUD | ~20 functions | Mock asyncpg pool with `MockPoolConnection` |
| Auth (API key + OIDC) | 2 functions | Real RSA key generation for OIDC tests |
| Crypto (encrypt/decrypt) | 4 methods | Full roundtrip with temp dirs |
| Pipeline clients | 3 functions | Mock httpx/LLM |
| LLM prompts & media classifier | 38+ tests | Fake OpenAI clients; partition sparsity/hallucination guards, split-boundary union + fragment guard + reason lookup, media windows/seams/attachment, chunked daily summary |
| LLM golden smoke suites | 20 tests | Live Ollama (temp 0), invariant-gated goldens; `LLM_SMOKE=1`-gated, skipped in CI |
| Route endpoints | 10+ routes | FastAPI `TestClient` + `dependency_overrides` |
| Dashboard components | 7 components | `vi.mock` API client, `render` + `screen` queries |
| API client | 8 methods | `vi.stubGlobal('fetch')` with mock responses |
| Transcription services | 125 tests | Injected fake NeMo models (lazy imports); deterministic unit tests for word→speaker join, turn assembly, S1-mini guard/fallback, WS guards, JobResult shape, merged-service invariants (#226), OOM breaker, triton SMEM pad-retry |
| Firmware-OTA | 112 tests | Native Unity tests with full ESP32/FreeRTOS mock layer |

### Key testing patterns

- **FastAPI routes**: Always use `app.dependency_overrides[validate_oidc_token]` (not `patch`) — FastAPI captures dependency references at import time
- **asyncpg pool**: `pool.acquire()` must return an async context manager (not a coroutine) — use `MockPoolConnection` class
- **Heavy ML imports**: Mock entire modules via `sys.modules` in `conftest.py` before any app imports
- **React components**: Wrap in `<MemoryRouter>` when component uses `<Link>` or `useParams()`
- **shadcn/ui components**: Complex components (Calendar, Drawer) must be mocked with `vi.mock()` — they use hooks/DOM APIs not available in jsdom
- **Audio elements**: jsdom doesn't implement `HTMLMediaElement.play()` — tests only verify button text toggles, not actual playback

### Linters and type checkers

| Service | Tool | Command |
|---------|------|---------|
| Server (Python) | ruff | `cd server && .venv/bin/ruff check src/ tests/` |
| Speaker ID (Python) | ruff | `cd speaker-id && .venv/bin/ruff check src/ tests/` |
| Transcription worker (Python) | ruff | `cd transcription-worker && ruff check .` |
| Dashboard (TypeScript) | tsc | `cd dashboard && npx tsc --noEmit` |
| Firmware-OTA (C++) | — | PlatformIO compiler warnings |

### Test-after-change rule

Every code change MUST be followed by running the relevant test suite before yielding. If tests fail, fix in the same pass — never deliver with broken tests.

### Defect → regression test rule

**Every defect fix MUST ship with a regression test in the repo suite that fails without the fix and passes with it.** The fix is not done until that test exists and runs green — no patch is accepted on tests alone; the test is what prevents the same defect from being re-introduced by a later refactor.

- **Pin the fixed behavior, not the bug.** Assert the post-fix contract (e.g. "the finalize selector selects ended sessions WITH full jobs"), so the test survives refactors rather than breaking on reworded internals.
- **Cover the consumer-visible failure path.** If the defect surfaced through a caller (e.g. a `None` return crashing `finalize`), test through the caller, not just the helper.
- **SQL/config contracts**: where the SQL *is* the behavior, follow the repo's mock-pool convention of asserting the SQL text sent to `conn.fetch` (precedent: `test_database.py` refinalize assertions).
- **Siblings**: if the defect class is architectural (a shared selector, a missing guard, a bare `return`), also add a test for the sibling code path with the same shape.
- **No scratch repro scripts in the suite.** The regression lives in the component's test directory, not a harness script.

Motivation: the 2026-12-07 corpus-reprocess incident (#175, #176, #178 regression) — three field defects patched back-to-back; each now has a pinned regression test.

- **Python services**: `cd <service> && .venv/bin/python -m pytest tests/ -q`
- **Transcription worker**: `cd transcription-worker && python -m pytest -q`
- **Dashboard**: `cd dashboard && npx vitest run`
- **Firmware-OTA**: `cd firmware-ota && pio test -e test`

**Bug fixes ship with a reproducing test** (adopted 2026-12-06 from PR #171): write the test that reproduces the found bug and verify it FAILS before the fix and PASSES after — before pushing. Watch for level-gated logging paths (pytest's default WARNING level hides bugs that only fire at INFO).

**Pre-merge smoke test of the built artifact** (adopted 2026-12-06): for changes whose behavior the test suite cannot fully cover (service contracts, runtime-only paths), smoke-test the built container via `docker compose exec` before declaring a PR merge-ready — not after it deploys. The #170 resolve_complete kwargs bug shipped because the smoke test ran post-merge.

### Pre-commit checklist (code complete)

Before merging any change:

0. **Build**: Run the component's `build.sh` (or `pio test -e test` for firmware) — this catches lint errors, format drift, pip-audit CVEs, and test failures before they reach CI. Never commit if `build.sh` reports any failures.
1. **Lint**: `ruff check src/ tests/` passes on all Python services (0 errors)
2. **Type check**: `npx tsc --noEmit` passes on dashboard (0 errors)
3. **Tests**: All ~593 tests pass across all 5 components
4. **No regressions**: Existing functionality not broken

Python services use these ruff rules (in `pyproject.toml`):

```toml
[tool.ruff]
target-version = "py311"

[tool.ruff.lint]
ignore = [
    "B008",   # FastAPI Depends() in function signatures — standard pattern
    "SIM117", # nested with — readability preference in tests
]

[tool.ruff.lint.per-file-ignores]
"tests/*" = ["S110", "BLE001"]  # try-except-pass in tests is intentional
```

### TypeScript strictness

Dashboard uses `strict: true` in `tsconfig.json`. No `: any` allowed — use `unknown`, domain types, or generics.

## Build Scripts

Each component has a `build.sh` that runs its full verification pipeline. The top-level `build.sh` runs all of them. Python-service scripts (`server/build.sh`, `speaker-id/build.sh`, `transcription-worker/build.sh`) bootstrap a `.venv` with `uv venv .venv && uv pip install -e ".[dev]"` if missing, then run ruff + pytest against it.

| Script | Steps |
|--------|-------|
| `build.sh` | Runs all component builds, reports pass/fail |
| `server/build.sh` | venv bootstrap (uv) → ruff lint → pytest (~435 tests) |
| `speaker-id/build.sh` | venv bootstrap (uv) → ruff lint → pytest (39 tests) |
| `dashboard/build.sh` | tsc type check → vite build → vitest (205 tests) → bundle size |
| `transcription-worker/build.sh` | venv bootstrap (uv) → py_compile → ruff lint → format check → pip-audit → pytest (125 tests) |

**Run everything:**

```bash
./build.sh           # Full build, all components
./server/build.sh    # Single component
```


## Continuous Integration

GitHub Actions runs the verification and publishing pipeline on every PR and on every push to `main`. **No third-party path-filter action is used** — selective execution is done entirely with GitHub's built-in `on.push.paths` filter (workflow-level scheduling). This avoids the loader-drop failure we hit on `dorny/paths-filter@v3`-heavy push workflows (see PR #9 and earlier) and keeps the dependency surface to first-party actions only.

### Workflow files (`.github/workflows/`)

- `ci.yml` — **PR only** trigger (`opened` / `synchronize` / `reopened`). Runs `detect-changes` (a `dorny/paths-filter@v3` job — safe on PR events) plus a matrix of `server`, `speaker-id`, `transcription-worker`, `dashboard`, `firmware` component jobs and a `security` job (CodeQL `init`/`analyze` for python,javascript + `npm audit --omit=dev --audit-level=critical` on the dashboard). The `ci-config` filter (`.github/workflows/**`, `AGENTS.md`, `README.md`) is OR'd into every downstream gate so a CI-file edit re-validates everything.
  ```
  detect-changes               (dorny/paths-filter@v3)
  ├── server
  ├── speaker-id
  ├── transcription-worker
  ├── dashboard
  ├── firmware
  └── security
  ```
  `detect-changes` is a single job that uses `dorny/paths-filter@v3` to emit bools by glob-matching the PR's changed paths. Downstream jobs declare `needs: detect-changes` and gate on the corresponding output (`if: needs.detect-changes.outputs.<x> == 'true'`). The action works for `pull_request` events successfully on this repo; it's only the `push` event combination with a long matrix that fails, so `ci.yml` keeps `dorny/paths-filter@v3` while the main-branch surface uses built-in filters instead.
- `pr-check.yml` — reusable workflow (`workflow_call`) accepting `inputs.component: string` (required). A single `build` job branches internally on the input value (`if: inputs.component == '<x>'`) and dispatches the right step (Python `build.sh`, dashboard `npm ci / test / tsc`, or firmware `pio test -e test`). Called by every per-component main-branch workflow listed below; the reusable keeps the test-command mapping in one place.
- `main-server.yml` — main-branch gate for the server image. Trigger: `on.push.branches: [main]` with `paths: [server/**, .github/workflows/**, AGENTS.md]`. Three in-tree jobs:
    1. `test` — `uses: ./.github/workflows/pr-check.yml` with `component: server` (uv venv, ruff, pytest with coverage).
    2. `publish` — `needs: test`; builds via `docker buildx` and pushes `ghcr.io/<owner>/lifelog-server:main-${short_sha}` (sha-pinned). Emits `outputs.image-tag: ${{ env.SOURCE_TAG }}`.
    3. `retag-latest` — `needs: publish`; pulls the `:main-${short_sha}` image emitted by `publish.outputs.image-tag`, retags as `:latest`, and pushes.
  The `retag-latest` step lives in the same workflow so the `:latest` write is synchronized with this service's actual `:main-${short_sha}` push. Each service workflow owns its OWN `:latest` write using its OWN publish output, so even if all four service workflows race on a multi-service merge, each pushes the image it just built (last-writer-wins on `:latest`, but every writer pushed its own just-built image, so convergence is always coherent).
- `main-speaker-id.yml` — main-branch gate for the speaker-id image. Same `test → publish → retag-latest` shape as `main-server.yml`, gated on `speaker-id/**` paths; pushes `lifelog-speaker-id:main-${short_sha}` then retags `:latest`.
- `main-transcription-worker.yml` — main-branch gate for the merged transcription image (#226). Same path gate (`transcription-worker/**`). One `test` job, then `publish` builds `Dockerfile` and pushes `ghcr.io/<owner>/lifelog-transcription-live:main-${short_sha}` (emitting `image-tag`), then `retag-latest` retags `:latest` from that output — the same synchronized-`:latest` contract as the single-service workflows.
- `main-dashboard.yml` — main-branch gate for the dashboard image. Same shape, gated on `dashboard/**` paths; pushes `lifelog-dashboard:main-${short_sha}` then retags `:latest`.
- `main-firmware.yml` — main-branch gate for firmware-ota. Same path-filter shape, gated on `firmware-ota/**` paths. Two in-tree jobs:
    1. `test` — `uses: ./.github/workflows/pr-check.yml` with `component: firmware` (runs `pio test -e test`).
    2. `build` — `needs: test`; runs `pio run -e xiao_esp32s3`, generates `SHA256SUMS`, and uploads `firmware.bin` + `bootloader.bin` + `partitions.bin` + `SHA256SUMS` as a 90-day Actions artifact named `firmware-main-${sha}`. PR builds intentionally don't get artifacts — the firmware production compile is a post-merge job only.
  **Not a container** — firmware is shipped via `release.yml` (no docker image, no `:latest`); per-merge CI artifacts are inspection-only and don't count as a release.
- `containers.yml` — release-only tag-push workflow. Trigger: `on.push.tags: ['v[0-9]*.[0-9]*']` (matches `vX.Y[.Z][-rcN]`). On a `vX.Y[.Z]` tag push, pulls `:latest` for the four service images (server, speaker-id, transcription-live, dashboard) and retags as `:X.Y.Z` and `<sha>` (plus `:rc-N` if the tag carries an `-rcN` suffix), then pushes. No rebuild — the merge-contract image set (`:main-${sha}` written by each `main-<service>.yml`) is the source of truth via `:latest`. Does NOT touch `:latest`. Older prefixes `containers-v*` and `firmware-v*` are deprecated; only `v*` is honored by this workflow going forward.
- `release.yml` — paired with `containers.yml`: same trigger tag, same `vX.Y[.Z][-rcN]` shape, fires the GitHub Release half of the same release contract. Preferred path: locate the `firmware-main-<sha>` artifact uploaded by `main-firmware.yml` via the Actions REST API (`actions/github-script@v8` + `curl` against `archive_download_url`) and unzip into `.pio-artifacts/`; if the artifact is absent or expired (90-day retention), fall back to `pio run -e xiao_esp32s3` and re-upload. Either way, `softprops/action-gh-release@v2` attaches `firmware.bin`, `bootloader.bin`, `partitions.bin`, and `SHA256SUMS` to the GitHub Release named after the tag (`contents: write` permission, plus `actions: read` for the artifact lookup). Two workflows, one trigger, single release artifact set.


Partial-build verification: a PR touching only `server/` shows `detect-changes` plus the `server` and `security` jobs (because server source is Python and CodeQL/npm-audit run on PRs touching Python or `dashboard/`). Dashboard / firmware / speaker-id / transcription-worker nodes are skipped via the output gate. The `ci-config` filter short-circuits this: a PR touching only `.github/workflows/**`, `AGENTS.md`, or `README.md` runs every job in the matrix — that's intentional, since a path-filter or workflow change should not go unverified. On push to main, the same path rules apply via workflow-level `on.push.paths` filters, so a fingerprint-edit-only merge (e.g., `AGENTS.md`) only triggers `main-{server,speaker-id,transcription-worker,dashboard,firmware}.yml` (each carries `.github/workflows/**` and `AGENTS.md` in its gate list). A pure-docs push fires the five component workflows because `.github/workflows/**` is in every paths list; this is deliberate — a workflow/AGENTS change must re-validate every merge contract.

Local validation: `actionlint .github/workflows/*.yml` runs against `.github/actionlint.yaml` (currently a no-op; workflow syntax is straightforward and actionlint's bundled grammar lags GitHub's).

**Action versions** are pinned to stable SemVer major releases on `node24` (clears the deprecation notices GitHub Actions started emitting in 2026 against `node20` actions):
`actions/checkout@v5`, `actions/setup-python@v6`, `actions/setup-node@v5`, `astral-sh/setup-uv@v7`, `actions/cache@v4`, `actions/upload-artifact@v4`, `dorny/paths-filter@v3` (PR-only, `ci.yml`), `docker/setup-buildx-action@v3`, `docker/login-action@v3`, `docker/build-push-action@v6`, `softprops/action-gh-release@v2`, `github/codeql-action/{init,analyze}@v4`.

**Docker publishing** uses GitHub Container Registry (`ghcr.io`) with the auto-provisioned `GITHUB_TOKEN`. No `DOCKER_USERNAME` / `DOCKER_PASSWORD` secrets are required. Each of `main-{server,speaker-id,transcription-worker,dashboard}.yml` runs three sequential jobs (`test → publish → retag-latest`) inside the same workflow file, so the `:latest` write is synchronized with that workflow's just-completed publish. `publish` emits `outputs.image-tag: ${{ env.SOURCE_TAG }}`; the `retag-latest` job reads `needs.publish.outputs.image-tag` as its source for `:latest`. On a `containers-vX.Y.Z` tag push, `containers.yml` pulls whatever `:latest` the post-merge surface has set and retags as `:X.Y.Z` (plus `<sha>`, `:rc-N` if applicable) without rebuilding. Tagged releases also push `:X.Y.Z` and `<sha>` tags. Packages are private by default; promote to public later from each package's settings if needed.

## Agent skills

### Issue tracker

Issues live in GitHub Issues. See `docs/agents/issue-tracker.md`.

### Triage labels

Five-role vocabulary with default label strings. See `docs/agents/triage-labels.md`.

### Domain docs

Multi-context: `CONTEXT-MAP.md` at root, per-context `CONTEXT.md` files. See `docs/agents/domain.md`.
