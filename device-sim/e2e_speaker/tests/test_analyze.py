"""Unit + integration tests for the Phase 3 e2e analyzer.

All fixtures are synthetic: fake truth rows, fake serial-log lines and fake
psql output (row_to_json lines). No device or live DB is needed.
"""

import calendar
import json
import time

import analyze
import pytest

# --------------------------------------------------------------------------
# fixture helpers
# --------------------------------------------------------------------------

TZ_OFFSET = -18000  # device log stamps host-LOCAL time (UTC-5), DB is naive UTC


def utc_epoch(h, m, s):
    """Epoch for 2026-12-10 <h:m:s> UTC."""
    return calendar.timegm((2026, 12, 10, h, m, s, 0, 0, 0))


def log_line(utc, msg, level="I", millis=None, tag="src/x.cpp:1"):
    """Render a serial-log line stamped with host-LOCAL time (UTC+TZ_OFFSET)."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(utc + TZ_OFFSET))
    millis = millis if millis is not None else int(utc * 1000)
    return f"{ts} {level} [{millis}][{tag}] {msg}"


def upload_done_msg(rec_epoch, voice_dur_ms=9000):
    v1 = rec_epoch * 1000
    v0 = v1 - voice_dur_ms
    return (
        f"uploadFileFromMemory(): [UPLOAD] Upload done: rec_{rec_epoch}_0.opus "
        f"367ms 27912B/s q=0 voice={v0}-{v1}ms"
    )


def voice_start_msg(vol=-28.5, n=1):
    return f"[VAD] Voice started (utterance {n}) vol={vol}"


VOICE_END_MSG = "[VAD] Voice ended — signaling writer"
ENERGY_MSG = "[AFE] ENERGY t=100.5 rms=0.0021 dbfs=-33.4 state=1 cache=0 n=3"
QUIET_ENERGY_MSG = "[AFE] ENERGY t=110.5 rms=0.0003 dbfs=-60.1 state=0 cache=0 n=1"


# --------------------------------------------------------------------------
# alignment / log parsing
# --------------------------------------------------------------------------


def test_estimate_tz_offset_detects_local_minus_five():
    events = []
    for i, sec in enumerate((24, 84, 144)):
        rec_epoch = utc_epoch(14, 0, sec)
        events.append(
            {
                "naive_epoch": utc_epoch(9, 0, sec),  # local-as-UTC
                "millis": 0,
                "level": "I",
                "tag": "t",
                "msg": upload_done_msg(rec_epoch),
            }
        )
    assert analyze.estimate_tz_offset(events) == TZ_OFFSET


def test_estimate_tz_offset_zero_for_utc_log():
    events = [
        {
            "naive_epoch": utc_epoch(14, 0, 24 + i * 60),
            "millis": 0,
            "level": "I",
            "tag": "t",
            "msg": upload_done_msg(utc_epoch(14, 0, 24 + i * 60) - 9),
        }
        for i in range(3)
    ]
    assert analyze.estimate_tz_offset(events) == 0


def test_estimate_tz_offset_no_uploads_returns_zero():
    assert (
        analyze.estimate_tz_offset(
            [{"naive_epoch": 0, "millis": 0, "level": "I", "tag": "t", "msg": "hi"}]
        )
        == 0
    )


def test_parse_and_extract_aligns_to_utc():
    lines = [
        log_line(utc_epoch(14, 0, 11), voice_start_msg()),
        log_line(utc_epoch(14, 0, 19), VOICE_END_MSG),
        log_line(utc_epoch(14, 0, 24), upload_done_msg(utc_epoch(14, 0, 24))),
        log_line(
            utc_epoch(14, 0, 15), "[RING] Ring overflow: dropped 2 chunks", level="W"
        ),
        log_line(utc_epoch(14, 0, 16), ENERGY_MSG),
        log_line(utc_epoch(14, 0, 17), "Upload start: rec_1796889217_0.opus 40KB"),
        log_line(utc_epoch(14, 0, 18), "[UPLOAD] Upload failed: timeout"),
        "unparsable noise without ts",
    ]
    path = tmp_log(lines)
    events = analyze.parse_device_log(path)
    assert len(events) == 7  # unparsable line skipped

    typed = analyze.extract_events(events, TZ_OFFSET)
    assert typed["voice_started"][0]["epoch"] == utc_epoch(14, 0, 11)
    assert typed["voice_started"][0]["vol_dbfs"] == -28.5
    assert typed["voice_started"][0]["utterance_n"] == 1
    assert typed["voice_ended"][0]["epoch"] == utc_epoch(14, 0, 19)
    done = typed["upload_done"][0]
    assert done["epoch"] == utc_epoch(14, 0, 24)
    assert done["voice_start_epoch"] == utc_epoch(14, 0, 15)
    assert done["voice_end_epoch"] == utc_epoch(14, 0, 24)
    assert typed["upload_start"][0]["file"] == "rec_1796889217_0.opus"
    assert typed["upload_failed"] and typed["upload_failed"][0]["epoch"] == utc_epoch(
        14, 0, 18
    )
    assert typed["energy"][0]["rms"] == 0.0021 and typed["energy"][0]["dbfs"] == -33.4
    markers = {w["marker"] for w in typed["warns"]}
    assert markers == {"ring overflow", "upload failed"}


def tmp_log(lines):
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as fh:
        fh.write("\n".join(lines) + "\n")
        return Path(fh.name)


# --------------------------------------------------------------------------
# text matching
# --------------------------------------------------------------------------


def test_overlap_ratio_exact_and_marker():
    truth = "Marker L01. The quick brown fox jumps."
    assert analyze.overlap_ratio(truth, "marker l01 the quick brown fox jumps") == 1.0
    assert 0 < analyze.overlap_ratio(truth, "the quick brown cat") < 0.6
    assert analyze.overlap_ratio(truth, "something unrelated entirely") == 0.0


def test_segments_from_json_shapes():
    lst = [{"start": 0, "end": 1, "text": "hi"}]
    assert analyze.segments_from_json(lst) == lst
    assert analyze.segments_from_json({"segments": lst}) == lst
    assert analyze.segments_from_json('{"segments": ' + json.dumps(lst) + "}") == lst
    assert analyze.segments_from_json(None) == []
    assert analyze.segments_from_json({"segments": []}) == []


def test_epoch_of_naive_handles_fraction_and_space():
    assert analyze.epoch_of_naive("2026-12-10 14:18:33") == utc_epoch(14, 18, 33)
    assert (
        analyze.epoch_of_naive("2026-12-10 14:18:33.4") == utc_epoch(14, 18, 33) + 0.4
    )


# --------------------------------------------------------------------------
# evidence gathering + classification
# --------------------------------------------------------------------------


def line(id_, a0, a1, text, volume=1.0):
    return {
        "id": id_,
        "actual_start_epoch": a0,
        "actual_end_epoch": a1,
        "text": text,
        "volume": volume,
    }


def typed_for_line(l, **overrides):
    a0, a1 = l["actual_start_epoch"], l["actual_end_epoch"]
    typed = {
        "voice_started": overrides.get(
            "voice_started", [{"epoch": a0 + 1, "vol_dbfs": -30.0, "utterance_n": 1}]
        ),
        "voice_ended": overrides.get("voice_ended", [{"epoch": a1 - 1}]),
        "upload_start": overrides.get(
            "upload_start", [{"epoch": a1 + 4, "file": "rec_1_0.opus"}]
        ),
        "upload_done": overrides.get(
            "upload_done",
            [
                {
                    "epoch": a1 + 4,
                    "file": "rec_1_0.opus",
                    "voice_start_epoch": a0,
                    "voice_end_epoch": a1 + 4,
                }
            ],
        ),
        "upload_failed": overrides.get("upload_failed", []),
        "energy": overrides.get("energy", []),
        "warns": overrides.get("warns", []),
    }
    return typed


def match(text, ratio, **kw):
    m = {
        "text": text,
        "ratio": ratio,
        "recording_id": kw.get("recording_id", 1),
        "category": kw.get("category", "personal"),
        "speaker": "SPEAKER_00",
    }
    return m


def test_device_evidence_energy_and_warn_windows():
    l = line("L01", utc_epoch(14, 0, 10), utc_epoch(14, 0, 20), "Marker L01. fox")
    typed = typed_for_line(
        l,
        energy=[
            {"epoch": utc_epoch(14, 0, 9), "rms": 0.001, "dbfs": -40.0},  # inside [-2]
            {"epoch": utc_epoch(14, 0, 15), "rms": 0.003, "dbfs": -30.0},
            {
                "epoch": utc_epoch(14, 0, 23),
                "rms": 0.002,
                "dbfs": -35.0,
            },  # outside [+2]
        ],
        warns=[
            {"epoch": utc_epoch(13, 59, 59), "marker": "wifi"},  # outside (-11)
            {
                "epoch": utc_epoch(14, 0, 30),
                "marker": "ring overflow",
            },  # exactly +10 -> inside
        ],
    )
    ev = analyze.device_evidence(typed, l)
    assert [e["rms"] for e in ev["energy"]] == [0.001, 0.003]
    assert ev["energy_stats"]["rms_mean"] == pytest.approx(0.002)
    assert ev["energy_stats"]["dbfs_mean"] == pytest.approx(-35.0)
    assert [w["marker"] for w in ev["warns"]] == ["ring overflow"]
    assert len(ev["upload_done"]) == 1


def test_classify_all_fates():
    a0, a1 = utc_epoch(14, 0, 10), utc_epoch(14, 0, 20)
    good_quick = [{"ratio": 0.9}]
    good_full = [match("t", 0.9)]
    poor_full = [match("t", 0.3)]

    def dev(**kw):
        return analyze.device_evidence(
            typed_for_line(line("L", a0, a1, "x"), **kw), line("L", a0, a1, "x")
        )

    fate, _ = analyze.classify(dev(), good_quick, good_full, [])
    assert fate == "PASS"

    fate, _ = analyze.classify(dev(), good_quick, [], good_full)
    assert fate == "MEDIA_MISROUTE"

    fate, _ = analyze.classify(dev(), good_quick, [], [])
    assert fate == "FULL_LOSS"

    fate, _ = analyze.classify(dev(), good_quick, poor_full, [])
    assert fate == "GARBLED"

    fate, notes = analyze.classify(dev(), [], poor_full, [])
    assert fate == "GARBLED"

    fate, _ = analyze.classify(dev(), [], [], [])
    assert fate == "SERVER_DROP"

    warn_dev = analyze.device_evidence(
        typed_for_line(line("L", a0, a1, "x"), warns=[{"epoch": a0, "marker": "wifi"}]),
        line("L", a0, a1, "x"),
    )
    fate, notes = analyze.classify(warn_dev, [], [], [])
    assert fate == "DEVICE_DROP"
    assert any("wifi" in n for n in notes)

    fate, _ = analyze.classify(dev(upload_done=[], upload_start=[]), [], [], [])
    assert fate == "DEVICE_DROP"

    quiet = analyze.device_evidence(
        typed_for_line(
            line("L", a0, a1, "x"),
            voice_started=[],
            voice_ended=[],
            upload_done=[],
            upload_start=[],
            energy=[{"epoch": a0, "rms": 0.0003, "dbfs": -60.0}],
        ),
        line("L", a0, a1, "x"),
    )
    fate, notes = analyze.classify(quiet, [], [], [])
    assert fate == "VAD_MISS"
    assert any("-60.0" in n for n in notes)


# --------------------------------------------------------------------------
# DB plumbing
# --------------------------------------------------------------------------


def test_parse_psql_rows_skips_blank_lines():
    rows = analyze.parse_psql_rows('{"a": 1}\n\n{"a": 2}\n')
    assert [r["a"] for r in rows] == [1, 2]


def test_fetch_db_marks_media_recordings(monkeypatch):
    out = {
        "sessions": [
            {
                "id": 9,
                "started_at": "2026-12-10 14:00:00",
                "ended_at": "2026-12-10 14:20:00",
                "status": "processed",
            }
        ],
        "utterances": [],
        "recordings": [
            {
                "id": 1,
                "timestamp": "2026-12-10 14:05:00",
                "category": "media",
                "split_reason_before": None,
                "split_reason_after": None,
                "speaker_segments": [],
            },
            {
                "id": 2,
                "timestamp": "2026-12-10 14:06:00",
                "category": "personal",
                "split_reason_before": "media content detected",
                "split_reason_after": None,
                "speaker_segments": [],
            },
        ],
    }

    def fake_psql(sql, container=analyze.DEFAULT_DB_CONTAINER, timeout=60):
        if "from sessions" in sql:
            return "\n".join(json.dumps(r) for r in out["sessions"])
        if "from session_utterances" in sql:
            return ""
        return "\n".join(json.dumps(r) for r in out["recordings"])

    monkeypatch.setattr(analyze, "run_psql", fake_psql)
    db = analyze.fetch_db(utc_epoch(14, 0, 0), utc_epoch(14, 10, 0), "c")
    assert [s["id"] for s in db["sessions"]] == [9]
    assert [r["_is_media"] for r in db["recordings"]] == [True, True]
    assert db["recordings"][0]["_rec_epoch"] == utc_epoch(14, 5, 0)


def test_fetch_db_failure_is_explicit(monkeypatch):
    def boom(sql, container=analyze.DEFAULT_DB_CONTAINER, timeout=60):
        raise analyze.DBAccessError("psql exited 2: connection refused")

    monkeypatch.setattr(analyze, "run_psql", boom)
    with pytest.raises(analyze.DBAccessError, match="connection refused"):
        analyze.fetch_db(0, 10, "c")


# --------------------------------------------------------------------------
# end-to-end on synthetic fixtures
# --------------------------------------------------------------------------

L01 = utc_epoch(14, 0, 10), utc_epoch(14, 0, 20)
L02 = utc_epoch(14, 1, 10), utc_epoch(14, 1, 18)
L03 = utc_epoch(14, 2, 10), utc_epoch(14, 2, 20)
L04 = utc_epoch(14, 3, 10), utc_epoch(14, 3, 20)
L05 = utc_epoch(14, 4, 10), utc_epoch(14, 4, 20)
L06 = utc_epoch(14, 5, 10), utc_epoch(14, 5, 20)
L07 = utc_epoch(14, 6, 10), utc_epoch(14, 6, 20)

TRUTH_ROWS = [
    {
        "id": "L01",
        "planned_start_s": 10.0,
        "actual_start_epoch": L01[0],
        "actual_end_epoch": L01[1],
        "volume": 1.0,
        "text": "Marker L01. The quick brown fox jumps.",
    },
    {
        "id": "L02",
        "planned_start_s": 70.0,
        "actual_start_epoch": L02[0],
        "actual_end_epoch": L02[1],
        "volume": 0.25,
        "text": "Marker L02. Whisper test line.",
    },
    {
        "id": "L03",
        "planned_start_s": 130.0,
        "actual_start_epoch": L03[0],
        "actual_end_epoch": L03[1],
        "volume": 1.0,
        "text": "Marker L03. Server lost this one.",
    },
    {
        "id": "L04",
        "planned_start_s": 190.0,
        "actual_start_epoch": L04[0],
        "actual_end_epoch": L04[1],
        "volume": 0.5,
        "text": "Marker L04. Quick only line.",
    },
    {
        "id": "L05",
        "planned_start_s": 250.0,
        "actual_start_epoch": L05[0],
        "actual_end_epoch": L05[1],
        "volume": 1.0,
        "text": "Marker L05. Device warn line.",
    },
    {
        "id": "L06",
        "planned_start_s": 310.0,
        "actual_start_epoch": L06[0],
        "actual_end_epoch": L06[1],
        "volume": 0.5,
        "text": "Marker L06. Garbled speech should show a poor fuzzy text match here.",
    },
    {
        "id": "L07",
        "planned_start_s": 370.0,
        "actual_start_epoch": L07[0],
        "actual_end_epoch": L07[1],
        "volume": 1.0,
        "text": "Marker L07. Media misroute test.",
    },
]


def build_device_log():
    """Serial log covering all lines, stamped in LOCAL time (UTC-5)."""
    out = []

    def energy(utc, msg):
        out.append(log_line(utc, msg))

    def utterance(a0, a1, done_utc, n):
        out.append(log_line(a0 + 1, voice_start_msg(n=n)))
        out.append(log_line(a1 - 1, VOICE_END_MSG))
        out.append(log_line(a1 + 3, "Upload start: rec_x.opus 40KB"))
        out.append(log_line(done_utc, upload_done_msg(done_utc)))

    # L01 PASS: voice + upload + energy, quick + full in DB
    utterance(*L01, utc_epoch(14, 0, 24), 1)
    for s in range(8, 23):
        energy(utc_epoch(14, 0, s), ENERGY_MSG)
    # L02 VAD_MISS: only quiet energy in the window
    for s in range(8, 21):
        energy(utc_epoch(14, 1, s), QUIET_ENERGY_MSG)
    # L03 SERVER_DROP: voice + upload, nothing in DB
    utterance(*L03, utc_epoch(14, 2, 24), 3)
    # L04 FULL_LOSS: voice + upload, quick row only
    utterance(*L04, utc_epoch(14, 3, 24), 4)
    # L05 DEVICE_DROP: voice + upload + warn marker nearby
    utterance(*L05, utc_epoch(14, 4, 24), 5)
    out.append(
        log_line(
            utc_epoch(14, 4, 15), "[RING] Ring overflow: dropped 2 chunks", level="W"
        )
    )
    # L06 GARBLED: voice + upload, poor matches on both levels
    utterance(*L06, utc_epoch(14, 5, 24), 6)
    # L07 MEDIA_MISROUTE: voice + upload, media recording in DB
    utterance(*L07, utc_epoch(14, 6, 24), 7)
    return out


FAKE_DB = {
    "sessions": [
        {
            "id": 9001,
            "started_at": "2026-12-10 14:00:00",
            "ended_at": "2026-12-10 14:20:00",
            "status": "processed",
        }
    ],
    "utterances": [
        {
            "session_id": 9001,
            "utterance_id": utc_epoch(14, 0, 25),
            "created_at": "2026-12-10 14:00:25",
            "transcript": {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 10.0,
                        "text": "Marker L01. The quick brown fox jumps.",
                    }
                ]
            },
        },
        {
            "session_id": 9001,
            "utterance_id": utc_epoch(14, 3, 25),
            "created_at": "2026-12-10 14:03:25",
            "transcript": {
                "segments": [
                    {"start": 0.0, "end": 10.0, "text": "Marker L04. Quick only line."}
                ]
            },
        },
        {
            "session_id": 9001,
            "utterance_id": utc_epoch(14, 5, 26),
            "created_at": "2026-12-10 14:05:26",
            "transcript": {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 10.0,
                        "text": "Marker L06. garbled speech unclear",
                    }
                ]
            },
        },
        {
            "session_id": 9001,
            "utterance_id": utc_epoch(14, 6, 25),
            "created_at": "2026-12-10 14:06:25",
            "transcript": {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 10.0,
                        "text": "Marker L07. Media misroute test.",
                    }
                ]
            },
        },
    ],
    "recordings": [
        {
            "id": 7001,
            "session_id": 9001,
            "timestamp": "2026-12-10 14:00:00",
            "category": "personal",
            "split_reason_before": None,
            "split_reason_after": None,
            "speaker_segments": [
                {
                    "speaker": "SPEAKER_00",
                    "start": 10.0,
                    "end": 20.0,
                    "text": "Marker L01. The quick brown fox jumps.",
                }
            ],
        },
        {
            "id": 7002,
            "session_id": 9001,
            "timestamp": "2026-12-10 14:05:00",
            "category": "personal",
            "split_reason_before": None,
            "split_reason_after": None,
            "speaker_segments": [
                {
                    "speaker": "SPEAKER_00",
                    "start": 10.0,
                    "end": 20.0,
                    "text": "Marker L06. garbled speech unclear",
                }
            ],
        },
        {
            "id": 7003,
            "session_id": 9001,
            "timestamp": "2026-12-10 14:06:00",
            "category": "media",
            "split_reason_before": "media detected",
            "split_reason_after": None,
            "speaker_segments": [
                {
                    "speaker": "SPEAKER_00",
                    "start": 10.0,
                    "end": 20.0,
                    "text": "Marker L07. Media misroute test.",
                }
            ],
        },
    ],
}


@pytest.fixture()
def e2e_env(tmp_path, monkeypatch):
    truth = tmp_path / "truth-easy-2026-12-10.jsonl"
    truth.write_text("\n".join(json.dumps(r) for r in TRUTH_ROWS) + "\n")
    log = tmp_path / "device-2026-12-10.log"
    log.write_text("\n".join(build_device_log()) + "\n")

    def fake_psql(sql, container=analyze.DEFAULT_DB_CONTAINER, timeout=60):
        if "from sessions" in sql:
            return "\n".join(json.dumps(r) for r in FAKE_DB["sessions"])
        if "from session_utterances" in sql:
            return "\n".join(json.dumps(r) for r in FAKE_DB["utterances"])
        if "from recordings" in sql:
            return "\n".join(json.dumps(r) for r in FAKE_DB["recordings"])
        raise AssertionError(f"unexpected query: {sql}")

    monkeypatch.setattr(analyze, "run_psql", fake_psql)
    return {
        "truth": truth,
        "log": log,
        "out": tmp_path / "e2e-report-easy-2026-12-10.json",
    }


def test_main_end_to_end_fate_matrix(e2e_env, capsys):
    rc = analyze.main(
        ["--truth", str(e2e_env["truth"]), "--device-log", str(e2e_env["log"])]
    )
    assert rc == 0
    report = json.loads(e2e_env["out"].read_text())

    fates = {row["id"]: row["fate"] for row in report["lines"]}
    assert fates == {
        "L01": "PASS",
        "L02": "VAD_MISS",
        "L03": "SERVER_DROP",
        "L04": "FULL_LOSS",
        "L05": "DEVICE_DROP",
        "L06": "GARBLED",
        "L07": "MEDIA_MISROUTE",
    }

    # report contents
    assert report["profile"] == "easy" and report["date"] == "2026-12-10"
    assert report["db"]["sessions_in_window"][0]["id"] == 9001
    l01 = report["lines"][0]
    assert l01["evidence"]["device"]["upload_done"][0]["epoch"] == utc_epoch(14, 0, 24)
    assert l01["evidence"]["device"]["energy"]["dbfs_mean"] == pytest.approx(-33.4)
    assert l01["evidence"]["quick"][0]["ratio"] == 1.0
    assert l01["evidence"]["full_dialogue"][0]["recording_id"] == 7001
    l05 = report["lines"][4]
    assert any(
        w["marker"] == "ring overflow" for w in l05["evidence"]["device"]["warns"]
    )
    l07 = report["lines"][6]
    assert l07["evidence"]["full_media"][0]["category"] == "media"

    # class summary + fate x volume
    assert report["summary"]["counts"]["PASS"] == 1
    assert report["summary"]["lines_by_fate"]["DEVICE_DROP"] == ["L05"]
    by_vol = report["summary"]["counts_by_fate_and_volume"]
    assert by_vol["PASS"]["1.00"] == 1
    assert by_vol["VAD_MISS"]["0.25"] == 1
    assert by_vol["FULL_LOSS"]["0.50"] == 1
    assert by_vol["GARBLED"]["0.50"] == 1

    captured = capsys.readouterr()
    assert "FATE SUMMARY" in captured.out and "BY VOLUME" in captured.out
    assert "PASS" in captured.out and "MEDIA_MISROUTE" in captured.out
    # tz offset auto-estimated and printed to stderr
    assert "-5.0h" in captured.err


def test_main_db_failure_is_explicit(e2e_env, monkeypatch, capsys):
    def boom(sql, container=analyze.DEFAULT_DB_CONTAINER, timeout=60):
        raise analyze.DBAccessError("psql exited 1: docker: container not found")

    monkeypatch.setattr(analyze, "run_psql", boom)
    with pytest.raises(SystemExit) as exc:
        analyze.main(
            ["--truth", str(e2e_env["truth"]), "--device-log", str(e2e_env["log"])]
        )
    assert "DB ACCESS FAILED" in str(exc.value)
    assert "container not found" in capsys.readouterr().err + str(exc.value)
