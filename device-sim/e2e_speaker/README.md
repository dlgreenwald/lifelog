# E2E speaker test harness

Plays a scripted two-person conversation through the workstation's **default
speaker** so the live LifeLog wearable ingests it. Later, the resulting server
sessions/transcripts are diffed against the truth file recorded during
playback.

## Prerequisites

- **Piper TTS** (system package `piper-tts`, binary on PATH) with voices under
  `/usr/share/piper-voices/en/en_US/` — `joe/medium` for speaker A,
  `amy/medium` for speaker B (override per-script via the `voices` map).
- **ffmpeg** on PATH (per-line volume gain).
- **pw-play** (pipewire-alsa / PipeWire) on PATH — plays to the default sink in
  real time; falls back to `aplay` if pw-play is missing (`--player` overrides;
  note bare `aplay` may not finish in real time on this workstation). Set the
  speaker volume knob BEFORE starting; both script profiles assume the knob
  position is the same for A and B (the per-line gain, 0.9 vs 0.25 in the hard
  profile, provides the loudness difference).
- **lifelog stack running** (`docker compose up -d` at repo root) and the
  device streaming — everything played is uploaded by the device.
- Any Python ≥3.9, stdlib only. The repo's device-sim venv works:
  `device-sim/.venv/bin/python`.

## Files

- `script-easy.json` / `script-hard.json` — conversation scripts (contract:
  `{"profile", "runtime_minutes", "lines": [{"id","speaker","volume","text","pause_after_s"}]}`).
  Every line begins with the spoken marker `Marker <ID>.` for ASR alignment.
  Easy: both speakers at 1.0. Hard: A at 0.9, B (quiet voice) at 0.25.
  Two >30s pauses per script split the run into separate sessions; a dense
  burst of sub-1.5s exchanges stresses tight utterance grouping.
- `play.py` — synthesizes (cached), schedules, plays, and records truth.
- `runs/<profile>-<date>/` — outputs:
  - `truth-<profile>-<date>.jsonl` — one line per ACTUAL playback
    (`id, planned_start_s, actual_start_epoch, actual_end_epoch, volume, text`),
    flushed per line so a crash mid-run never loses the truth.
  - `report-<profile>-<date>.json` — planned-vs-actual drift per line + summary.
  - `tts-cache/` — synthesized WAVs, reused across runs (delete to re-synthesize).

## Running

1. Start the serial capture in one tmux window (keep it running the whole time):

   ```bash
   cd ~/Development/vibe/omp/lifelog
   python3 scripts/device-serial-log.py
   # logs to ~/lifelog/device-logs/device-YYYY-MM-DD.log
   ```

2. Dry-run (synthesizes nothing beyond the first ~60s of schedule; plays only
   the first few lines — the device WILL ingest these ~50s):

   ```bash
   cd device-sim/e2e_speaker
   ../.venv/bin/python play.py --script script-easy.json --duration-limit 60
   ```

3. Optional: pre-synthesize and preview planned runtime without playing:

   ```bash
   ../.venv/bin/python play.py --script script-easy.json --synth-only
   ```

4. Full run (your call — ~16 min of speech is ingested by the live device).
   The dry-run's truth lines append to the same truth file — delete
   `runs/<profile>-<date>/truth-*.jsonl` first if you want a clean truth.
   ```bash
   ../.venv/bin/python play.py --script script-easy.json
   ../.venv/bin/python play.py --script script-hard.json
   ```

   Wait for one run to finish (and its session to finalize) before starting
   the next, or the two profiles will interleave into the same sessions.

## Post-run wait expectations

- The session **idle-ends ~5 min after the last played line** (`ended` status).
- **Full transcription + finalize runs a few minutes later** (~10-15 min after
  the last line): session → `processed`, recordings get transcripts and the
  finalize pass writes `speaker_segments`.
- So: wait ~15 min after playback ends, then check
  `docker exec lifelog-postgres-1 psql -U lifelog -d lifelog -c
  "select id, started_at, ended_at, status from sessions order by id desc limit 5;"`.
- The two >30s pauses mean one script produces **3 separate sessions**.
