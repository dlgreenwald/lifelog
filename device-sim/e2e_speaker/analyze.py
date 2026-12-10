#!/usr/bin/env python3
"""Phase 3 e2e speaker-test analyzer.

Cross-references three evidence sources for a scripted playback run:

  * the truth jsonl (what the player actually played: per-line actual
    start/end epochs, volume, text),
  * the device serial log (Voice started/ended, Upload start/done, ENERGY
    telemetry, warn markers),
  * the server DB (quick session_utterances rows and post-finalize
    recordings.speaker_segments), accessed via `docker exec ... psql`.

Emits a per-line fate matrix (printed table) and
``e2e-report-<profile>-<date>.json`` with the same data plus a class
summary and fate-x-volume counts.

Fates:
  PASS           line delivered end to end (full speaker segment matches)
  VAD_MISS       no Voice started, no upload (device never detected speech)
  DEVICE_DROP    Voice started but no Upload done, or device warn nearby
  SERVER_DROP    Upload done but no quick transcript row
  FULL_LOSS      quick row matched but no full speaker segment
  MEDIA_MISROUTE content landed in a recording split off as media
  GARBLED        present somewhere but poor text match
"""

from __future__ import annotations

import argparse
import calendar
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_DB_CONTAINER = "lifelog-postgres-1"
DEFAULT_DEVICE_LOG_DIR = Path.home() / "lifelog" / "device-logs"

# text match quality
MATCH_GOOD = 0.6  # token-overlap ratio >= this counts as a real match

# windows (seconds, relative to the line's actual start/end)
VOICE_WIN = (-2.0, 5.0)  # Voice started/ended around the spoken window
ENERGY_WIN = (-2.0, 2.0)  # ENERGY telemetry per contract
UPLOAD_WIN = (-3.0, 45.0)  # uploads complete up to ~45s after voice end
QUICK_WIN = (-3.0, 45.0)  # quick rows: created_at epoch inside this
FULL_WIN = (-2.0, 45.0)  # full segments must overlap this window
WARN_WIN = (-10.0, 10.0)  # warn markers within +/-10s of the line

TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s+([DIWEV])\s+"
    r"\[(\d+)\]\[([^\]]*)\]\s?(.*)$"
)
KV_RE = re.compile(r"(\w+)=(-?\d+(?:\.\d+)?)")
WARN_RE = re.compile(
    r"(ring overflow|upload queue full|upload failed|wifi)", re.IGNORECASE
)
REC_EPOCH_RE = re.compile(r"rec_(\d+)(?:_\d+)?\.opus")
VOICE_WINDOW_RE = re.compile(r"voice=(\d+)-(\d+)ms")
VOL_RE = re.compile(r"vol=(-?\d+(?:\.\d+)?)")
UTTERANCE_N_RE = re.compile(r"utterance (\d+)")
TOKEN_RE = re.compile(r"[a-z0-9]+")


class DBAccessError(RuntimeError):
    """Raised when the server DB cannot be queried (never silently empty)."""


# ---------------------------------------------------------------- log parsing


def parse_device_log(path: Path) -> list[dict]:
    """Parse serial-log lines into raw events with naive-UTC epochs.

    Device log timestamps are HOST-LOCAL wall clock; ``naive_epoch`` here is
    that wall clock interpreted as UTC (i.e. not yet corrected). Correction
    happens in :func:`extract_events` once the offset is estimated.
    """
    events = []
    with open(path, "r", errors="replace") as fh:
        for raw in fh:
            m = TS_RE.match(raw.rstrip("\n"))
            if not m:
                continue
            date_s, time_s, frac_s, level, millis_s, tag, msg = m.groups()
            # host wall clock; parsed naive-UTC here, corrected by the
            # estimated tz offset in extract_events
            dt = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=UTC
            )
            frac = float("0." + frac_s) if frac_s else 0.0
            events.append(
                {
                    "naive_epoch": calendar.timegm(dt.timetuple()) + frac,
                    "millis": int(millis_s),
                    "level": level,
                    "tag": tag,
                    "msg": msg,
                }
            )
    return events


def estimate_tz_offset(events: list[dict]) -> int:
    """Estimate log-timezone offset (local = UTC + offset, seconds) from uploads.

    Each ``Upload done`` line carries ``rec_<epoch>_N.opus`` (file epoch in
    real UTC) and a device voice window in millis; the host wall-clock ts of
    that line interpreted as UTC minus the file epoch minus the voice
    duration is ~0 for a UTC-stamped log and ~tz offset otherwise. Rounds to
    30-minute quanta (host ts has 1s resolution; voice durations are small).
    """
    diffs = []
    for ev in events:
        msg = ev["msg"]
        if "Upload done" not in msg:
            continue
        mrec = REC_EPOCH_RE.search(msg)
        mvw = VOICE_WINDOW_RE.search(msg)
        if not mrec:
            continue
        rec_epoch = int(mrec.group(1))
        voice_dur = 0.0
        if mvw:
            voice_dur = (int(mvw.group(2)) - int(mvw.group(1))) / 1000.0
        diffs.append(ev["naive_epoch"] - rec_epoch - voice_dur)
    if not diffs:
        return 0
    diffs.sort()
    median = diffs[len(diffs) // 2]
    return round(median / 1800.0) * 1800


def extract_events(events: list[dict], tz_offset: int) -> dict:
    """Convert raw events to typed lists with corrected absolute UTC epochs."""
    typed = {
        "voice_started": [],  # {epoch, vol_dbfs, utterance_n}
        "voice_ended": [],  # {epoch}
        "upload_start": [],  # {epoch, file}
        "upload_done": [],  # {epoch, file, rec_epoch, voice_start_epoch, voice_end_epoch}
        "upload_failed": [],  # {epoch}
        "energy": [],  # {epoch, kv...}
        "warns": [],  # {epoch, marker}
    }
    for ev in events:
        epoch = ev["naive_epoch"] - tz_offset
        msg = ev["msg"]
        if "Voice started" in msg:
            item = {"epoch": epoch}
            mv = VOL_RE.search(msg)
            item["vol_dbfs"] = float(mv.group(1)) if mv else None
            mu = UTTERANCE_N_RE.search(msg)
            item["utterance_n"] = int(mu.group(1)) if mu else None
            typed["voice_started"].append(item)
        if "Voice ended" in msg:
            typed["voice_ended"].append({"epoch": epoch})
        if "Upload start:" in msg:
            file_s = msg.split("Upload start:", 1)[1].strip().split()[0]
            typed["upload_start"].append({"epoch": epoch, "file": file_s})
        if "Upload done:" in msg:
            file_s = msg.split("Upload done:", 1)[1].strip().split()[0]
            item = {"epoch": epoch, "file": file_s}
            mrec = REC_EPOCH_RE.search(file_s)
            if mrec:
                rec_epoch = int(mrec.group(1))
                item["rec_epoch"] = rec_epoch
                mvw = VOICE_WINDOW_RE.search(msg)
                if mvw:
                    v0, v1 = int(mvw.group(1)), int(mvw.group(2))
                    item["voice_dur_s"] = (v1 - v0) / 1000.0
                    # the file epoch is ~the upload completion / receive time,
                    # so the captured voice window ends there
                    item["voice_start_epoch"] = rec_epoch - item["voice_dur_s"]
                    item["voice_end_epoch"] = float(rec_epoch)
            typed["upload_done"].append(item)
        if "Upload failed" in msg:
            typed["upload_failed"].append({"epoch": epoch})
            typed["warns"].append({"epoch": epoch, "marker": "upload failed"})
        if "ENERGY" in msg or ("rms=" in msg and "dbfs=" in msg):
            item = {"epoch": epoch}
            for k, v in KV_RE.findall(msg):
                try:
                    item[k] = float(v)
                except ValueError:
                    pass
            typed["energy"].append(item)
        wm = WARN_RE.search(msg)
        if wm:
            marker = wm.group(1).lower()
            # avoid double-counting Upload failed (added above)
            if not ("Upload failed" in msg and marker == "upload failed"):
                typed["warns"].append({"epoch": epoch, "marker": marker})
    for lst in typed.values():
        lst.sort(key=lambda x: x["epoch"])
    return typed


# ------------------------------------------------------------------- truth


def load_truth(path: Path) -> dict:
    """Load truth jsonl: {"profile","lines":[{id,actual_start_epoch,...}]}."""
    meta = {"profile": "unknown", "date": None}
    m = re.match(r"truth-(\w+)-(\d{4}-\d{2}-\d{2})\.jsonl$", path.name)
    if m:
        meta["profile"], meta["date"] = m.group(1), m.group(2)
    lines = []
    with open(path) as fh:
        for ln, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            row = json.loads(raw)
            for field in ("id", "actual_start_epoch", "actual_end_epoch", "text"):
                if field not in row:
                    raise SystemExit(f"{path}:{ln}: truth row missing '{field}'")
            row.setdefault("volume", 1.0)
            lines.append(row)
    if not lines:
        raise SystemExit(f"{path}: no truth rows")
    lines.sort(key=lambda r: r["actual_start_epoch"])
    meta["lines"] = lines
    return meta


# ---------------------------------------------------------------- text match


def normalize_tokens(text: str) -> set[str]:
    return set(TOKEN_RE.findall(text.lower()))


def overlap_ratio(truth_text: str, ref_text: str) -> float:
    """Fraction of the truth's normalized tokens present in the reference.

    The spoken ``Marker <ID>.`` tokens are included naturally, so a matched
    marker both aligns and scores.
    """
    t_tokens = normalize_tokens(truth_text)
    if not t_tokens:
        return 0.0
    r_tokens = normalize_tokens(ref_text)
    return len(t_tokens & r_tokens) / len(t_tokens)


def segments_from_json(obj) -> list[dict]:
    """Accept speaker_segments/transcript in list or {"segments": [...]} shape."""
    if obj is None:
        return []
    # the DB stores some of these as double-encoded JSON strings
    for _ in range(3):
        if not isinstance(obj, str):
            break
        try:
            obj = json.loads(obj)
        except json.JSONDecodeError:
            return []
    if isinstance(obj, dict):
        obj = obj.get("segments", [])
    if not isinstance(obj, list):
        return []
    return [s for s in obj if isinstance(s, dict) and s.get("text")]


def epoch_of_naive(dt_str: str) -> float:
    """Naive-UTC timestamp string (as Postgres returns it) -> epoch seconds."""
    dt = datetime.fromisoformat(dt_str)
    return calendar.timegm(dt.timetuple()) + dt.microsecond / 1e6


def fmt_naive(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------- DB


def run_psql(sql: str, container: str = DEFAULT_DB_CONTAINER, timeout: int = 60) -> str:
    cmd = [
        "docker",
        "exec",
        container,
        "psql",
        "-U",
        "lifelog",
        "-d",
        "lifelog",
        "-At",
        "-F",
        "|",
        "-c",
        sql,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise DBAccessError(f"cannot run docker: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise DBAccessError(f"psql timed out after {timeout}s") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise DBAccessError(f"psql exited {proc.returncode}: {detail}")
    return proc.stdout


def parse_psql_rows(stdout: str) -> list[dict]:
    rows = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def fetch_db(win_lo: float, win_hi: float, container: str) -> dict:
    """Fetch sessions, quick utterances and finalized recordings for the window.

    All timestamps in the DB are naive UTC; win_lo/win_hi are epochs.
    Raises DBAccessError on any query failure.
    """
    # sessions may have started earlier and idle-ended after the window
    s_lo, s_hi = fmt_naive(win_lo - 12 * 3600), fmt_naive(win_hi + 3600)
    q_sessions = (
        "select row_to_json(t) from (select id, user_id, started_at, ended_at, status "
        f"from sessions where started_at >= '{s_lo}' and started_at <= '{s_hi}') t"
    )
    u_lo, u_hi = fmt_naive(win_lo - 3600), fmt_naive(win_hi + 7200)
    q_utts = (
        "select row_to_json(t) from (select session_id, utterance_id, created_at, transcript "
        f"from session_utterances where created_at >= '{u_lo}' and created_at <= '{u_hi}' "
        "order by created_at) t"
    )
    r_lo, r_hi = fmt_naive(win_lo - 7200), fmt_naive(win_hi + 7200)
    q_recs = (
        "select row_to_json(t) from (select id, session_id, timestamp, category, "
        "split_reason_before, split_reason_after, speaker_segments, transcript "
        f"from recordings where timestamp >= '{r_lo}' and timestamp <= '{r_hi}' "
        "order by timestamp) t"
    )

    sessions = []
    for row in parse_psql_rows(run_psql(q_sessions, container)):
        started = epoch_of_naive(row["started_at"])
        ended = epoch_of_naive(row["ended_at"]) if row.get("ended_at") else None
        # keep sessions overlapping [win_lo - 600, win_hi] (idle-end lag)
        if started > win_hi + 600:
            continue
        if ended is not None and ended < win_lo - 600:
            continue
        row["_started_epoch"], row["_ended_epoch"] = started, ended
        sessions.append(row)

    utterances = []
    for row in parse_psql_rows(run_psql(q_utts, container)):
        row["_created_epoch"] = epoch_of_naive(row["created_at"])
        utterances.append(row)

    recordings = []
    for row in parse_psql_rows(run_psql(q_recs, container)):
        row["_rec_epoch"] = epoch_of_naive(row["timestamp"])
        reasons = " ".join(
            str(row.get(k) or "") for k in ("split_reason_before", "split_reason_after")
        ).lower()
        row["_is_media"] = (
            row.get("category") or ""
        ).lower() == "media" or "media" in reasons
        recordings.append(row)

    return {
        "sessions": sessions,
        "utterances": utterances,
        "recordings": recordings,
        "container": container,
    }


# ------------------------------------------------------------------ evidence


def _in_window(epoch: float, a0: float, a1: float, pad: tuple[float, float]) -> bool:
    return (a0 + pad[0]) <= epoch <= (a1 + pad[1])


def device_evidence(typed: dict, line: dict) -> dict:
    a0, a1 = line["actual_start_epoch"], line["actual_end_epoch"]
    ev = {
        "voice_started": [
            v
            for v in typed["voice_started"]
            if _in_window(v["epoch"], a0, a1, VOICE_WIN)
        ],
        "voice_ended": [
            v for v in typed["voice_ended"] if _in_window(v["epoch"], a0, a1, VOICE_WIN)
        ],
        "upload_start": [
            u
            for u in typed["upload_start"]
            if _in_window(u["epoch"], a0, a1, UPLOAD_WIN)
        ],
        "upload_done": [
            u
            for u in typed["upload_done"]
            if _in_window(u["epoch"], a0, a1, UPLOAD_WIN)
            or (
                u.get("voice_start_epoch") is not None
                and u["voice_start_epoch"] <= (a1 + UPLOAD_WIN[1])
                and u["voice_end_epoch"] >= (a0 + UPLOAD_WIN[0])
            )
        ],
        "energy": [
            e for e in typed["energy"] if _in_window(e["epoch"], a0, a1, ENERGY_WIN)
        ],
        "warns": [
            w for w in typed["warns"] if _in_window(w["epoch"], a0, a1, WARN_WIN)
        ],
        "upload_failed": [
            f
            for f in typed["upload_failed"]
            if _in_window(f["epoch"], a0, a1, WARN_WIN)
        ],
    }
    rms = [e["rms"] for e in ev["energy"] if "rms" in e]
    dbfs = [e["dbfs"] for e in ev["energy"] if "dbfs" in e]
    ev["energy_stats"] = {
        "n": len(ev["energy"]),
        "rms_min": min(rms) if rms else None,
        "rms_mean": sum(rms) / len(rms) if rms else None,
        "dbfs_min": min(dbfs) if dbfs else None,
        "dbfs_mean": sum(dbfs) / len(dbfs) if dbfs else None,
    }
    return ev


def quick_matches(utterances: list[dict], line: dict) -> list[dict]:
    """session_utterances rows inside QUICK_WIN with fuzzy text match."""
    a0, a1 = line["actual_start_epoch"], line["actual_end_epoch"]
    matches = []
    for u in utterances:
        if not _in_window(u["_created_epoch"], a0, a1, QUICK_WIN):
            continue
        text = " ".join(
            s.get("text", "") for s in segments_from_json(u.get("transcript"))
        )
        ratio = overlap_ratio(line["text"], text)
        if ratio > 0:
            matches.append(
                {
                    "utterance_id": u.get("utterance_id"),
                    "session_id": u.get("session_id"),
                    "created_at": u.get("created_at"),
                    "created_epoch": u["_created_epoch"],
                    "text": text,
                    "ratio": round(ratio, 3),
                }
            )
    matches.sort(key=lambda m: -m["ratio"])
    return matches


def full_matches(recordings: list[dict], line: dict) -> tuple[list[dict], list[dict]]:
    """Matched speaker segments overlapping the line window.

    Returns (dialogue_matches, media_matches). Segment start/end are offsets
    in seconds from the recording's timestamp (naive-UTC -> epoch).
    """
    a0, a1 = line["actual_start_epoch"], line["actual_end_epoch"]
    dlg, media = [], []
    for rec in recordings:
        rec_epoch = rec["_rec_epoch"]
        for seg in segments_from_json(rec.get("speaker_segments")) + segments_from_json(
            rec.get("transcript")
        ):
            start = rec_epoch + float(seg.get("start", 0.0))
            end = rec_epoch + float(seg.get("end", 60.0))
            if end < (a0 + FULL_WIN[0]) or start > (a1 + FULL_WIN[1]):
                continue
            ratio = overlap_ratio(line["text"], seg.get("text", ""))
            if ratio <= 0:
                continue
            match = {
                "recording_id": rec.get("id"),
                "category": rec.get("category"),
                "speaker": seg.get("speaker"),
                "start_epoch": start,
                "end_epoch": end,
                "text": seg.get("text", ""),
                "ratio": round(ratio, 3),
            }
            (media if rec["_is_media"] else dlg).append(match)
    dlg.sort(key=lambda m: -m["ratio"])
    media.sort(key=lambda m: -m["ratio"])
    return dlg, media


# ------------------------------------------------------------- classification


def classify(
    device: dict, quick: list[dict], full_dlg: list[dict], full_media: list[dict]
) -> tuple[str, list[str]]:
    """Assign a fate from the collected evidence."""
    notes: list[str] = []
    q_best = max((m["ratio"] for m in quick), default=0.0)
    d_best = max((m["ratio"] for m in full_dlg), default=0.0)
    m_best = max((m["ratio"] for m in full_media), default=0.0)
    warns = device["warns"]
    warn_s = ",".join(sorted({w["marker"] for w in warns})) if warns else None

    if d_best >= MATCH_GOOD:
        fate = "PASS"
        if warn_s:
            notes.append(f"delivered despite device warns: {warn_s}")
    elif m_best >= MATCH_GOOD:
        fate = "MEDIA_MISROUTE"
    elif q_best >= MATCH_GOOD:
        poor_full = any(0 < m["ratio"] < MATCH_GOOD for m in full_dlg + full_media)
        fate = "GARBLED" if poor_full else "FULL_LOSS"
    elif q_best > 0 or d_best > 0 or m_best > 0:
        fate = "GARBLED"
        notes.append(f"best ratio {max(q_best, d_best, m_best):.2f} < {MATCH_GOOD}")
    elif device["upload_done"]:
        fate = "DEVICE_DROP" if warn_s else "SERVER_DROP"
        if warn_s:
            notes.append(f"upload done but warns nearby: {warn_s}")
    elif device["voice_started"]:
        fate = "DEVICE_DROP"
        if device["upload_failed"]:
            notes.append("upload failed")
    else:
        fate = "VAD_MISS"
        dbfs = device["energy_stats"]["dbfs_mean"]
        if dbfs is not None:
            notes.append(f"no VAD, mean dbfs={dbfs:.1f}")
        else:
            notes.append("no VAD event; ENERGY telemetry absent (INFO-level log?)")
    return fate, notes


def evidence_summary(
    device: dict, quick: list[dict], full_dlg: list[dict], full_media: list[dict]
) -> str:
    vs = len(device["voice_started"])
    ve = len(device["voice_ended"])
    us, ud = len(device["upload_start"]), len(device["upload_done"])
    q_best = max((m["ratio"] for m in quick), default=0.0)
    d_best = max((m["ratio"] for m in full_dlg), default=0.0)
    m_best = max((m["ratio"] for m in full_media), default=0.0)
    stats = device["energy_stats"]
    parts = [f"V{vs}/{ve}", f"U{us}/{ud}", f"Q{q_best:.2f}", f"F{d_best:.2f}"]
    if m_best:
        parts.append(f"M{m_best:.2f}")
    if stats["dbfs_mean"] is not None:
        parts.append(f"rms={stats['dbfs_min']:.0f}/{stats['dbfs_mean']:.0f}dB")
    if device["warns"]:
        parts.append("W:" + ",".join(sorted({w["marker"] for w in device["warns"]})))
    return " ".join(parts)


# ------------------------------------------------------------------- report


def vol_key(volume: float) -> str:
    return f"{volume:.2f}"


def build_report(
    meta: dict, device_log: Path, db: dict | None, rows: list[dict]
) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["fate"]] = counts.get(row["fate"], 0) + 1
    by_volume: dict[str, dict[str, int]] = {}
    fate_lines: dict[str, list[str]] = {}
    for row in rows:
        by_volume.setdefault(row["fate"], {}).setdefault(vol_key(row["volume"]), 0)
        by_volume[row["fate"]][vol_key(row["volume"])] += 1
        fate_lines.setdefault(row["fate"], []).append(row["id"])

    db_meta = None
    if db is not None:
        db_meta = {
            "container": db["container"],
            "sessions_in_window": [
                {
                    "id": s.get("id"),
                    "started_at": s.get("started_at"),
                    "ended_at": s.get("ended_at"),
                    "status": s.get("status"),
                }
                for s in db["sessions"]
            ],
            "utterances_fetched": len(db["utterances"]),
            "recordings_fetched": len(db["recordings"]),
        }
    return {
        "profile": meta["profile"],
        "date": meta["date"],
        "truth_file": str(meta["truth_file"]),
        "device_log": str(device_log),
        "lines": rows,
        "summary": {
            "total": len(rows),
            "counts": counts,
            "lines_by_fate": fate_lines,
            "counts_by_fate_and_volume": by_volume,
        },
        "db": db_meta,
    }


def print_table(rows: list[dict]) -> None:
    print(f"{'line':<6}{'vol':<7}{'fate':<16}evidence")
    print("-" * 100)
    for row in rows:
        print(
            f"{row['id']:<6}{vol_key(row['volume']):<7}{row['fate']:<16}"
            f"{row['evidence_str']}{'  ! ' + '; '.join(row['notes']) if row['notes'] else ''}"
        )
    print("-" * 100)
    summary = {"total": len(rows), "counts": {}}
    for row in rows:
        summary["counts"][row["fate"]] = summary["counts"].get(row["fate"], 0) + 1
    print("FATE SUMMARY:", json.dumps(summary["counts"]))
    print("BY VOLUME:")
    by_volume: dict[str, dict[str, int]] = {}
    for row in rows:
        by_volume.setdefault(vol_key(row["volume"]), {}).setdefault(row["fate"], 0)
        by_volume[vol_key(row["volume"])][row["fate"]] += 1
    for vol in sorted(by_volume):
        print(
            f"  vol={vol}: "
            + ", ".join(f"{f} {n}" for f, n in sorted(by_volume[vol].items()))
        )


# --------------------------------------------------------------------- main


def analyze(meta: dict, device_log: Path, typed: dict, db: dict) -> list[dict]:
    rows = []
    for line in meta["lines"]:
        device = device_evidence(typed, line)
        quick = quick_matches(db["utterances"], line)
        full_dlg, full_media = full_matches(db["recordings"], line)
        fate, notes = classify(device, quick, full_dlg, full_media)
        rows.append(
            {
                "id": line["id"],
                "speaker": line.get("speaker"),
                "volume": line["volume"],
                "planned_start_s": line.get("planned_start_s"),
                "actual_start_epoch": line["actual_start_epoch"],
                "actual_end_epoch": line["actual_end_epoch"],
                "text": line["text"],
                "fate": fate,
                "notes": notes,
                "evidence_str": evidence_summary(device, quick, full_dlg, full_media),
                "evidence": {
                    "device": {
                        "voice_started": device["voice_started"],
                        "voice_ended": device["voice_ended"],
                        "upload_start": device["upload_start"],
                        "upload_done": device["upload_done"],
                        "upload_failed": device["upload_failed"],
                        "energy": device["energy_stats"],
                        "warns": device["warns"],
                    },
                    "quick": quick,
                    "full_dialogue": full_dlg,
                    "full_media": full_media,
                },
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--truth", required=True, help="truth-<profile>-<date>.jsonl")
    ap.add_argument(
        "--device-log",
        help="device serial log (default: ~/lifelog/device-logs/device-<date>.log)",
    )
    ap.add_argument(
        "--date", help="run date YYYY-MM-DD (default: parsed from truth filename)"
    )
    ap.add_argument(
        "--out",
        help="report path (default: e2e-report-<profile>-<date>.json next to truth)",
    )
    ap.add_argument("--db-container", default=DEFAULT_DB_CONTAINER)
    args = ap.parse_args(argv)

    truth_path = Path(args.truth).expanduser().resolve()
    meta = load_truth(truth_path)
    meta["truth_file"] = str(truth_path)
    date = args.date or meta["date"]
    if not date:
        raise SystemExit(
            "--date required (or name truth file truth-<profile>-<date>.jsonl)"
        )
    meta["date"] = date

    device_log = (
        Path(args.device_log)
        if args.device_log
        else DEFAULT_DEVICE_LOG_DIR / f"device-{date}.log"
    )
    if not device_log.exists():
        raise SystemExit(f"device log not found: {device_log}")

    events = parse_device_log(device_log)
    if not events:
        raise SystemExit(f"no parsable lines in {device_log}")
    tz_offset = estimate_tz_offset(events)
    typed = extract_events(events, tz_offset)
    if tz_offset:
        print(
            f"device log timezone offset: {tz_offset / 3600:+.1f}h (auto-estimated)",
            file=sys.stderr,
        )

    a0 = min(l["actual_start_epoch"] for l in meta["lines"])
    a1 = max(l["actual_end_epoch"] for l in meta["lines"])
    try:
        db = fetch_db(a0, a1, args.db_container)
    except DBAccessError as exc:
        raise SystemExit(
            f"DB ACCESS FAILED (container={args.db_container}): {exc}"
        ) from exc
    if not db["sessions"]:
        print(
            f"WARNING: no server sessions overlap [{fmt_naive(a0)} .. {fmt_naive(a1)}] — "
            "quick/full evidence will be empty",
            file=sys.stderr,
        )

    rows = analyze(meta, device_log, typed, db)
    report = build_report(meta, device_log, db, rows)

    out_path = (
        Path(args.out)
        if args.out
        else truth_path.parent / f"e2e-report-{meta['profile']}-{date}.json"
    )
    out_path.write_text(json.dumps(report, indent=2))

    print(f"truth: {truth_path}  device log: {device_log}")
    print(
        f"window: {fmt_naive(a0)} .. {fmt_naive(a1)}  sessions: {[s['id'] for s in db['sessions']]}"
    )
    print_table(rows)
    print(f"report: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
