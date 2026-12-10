#!/usr/bin/env python3
"""Playback harness for the e2e speaker test (lifelog device ingest).

Reads a script-*.json (see repo contract), synthesizes each line with Piper
TTS (the 'Marker <ID>.' prefix stays in the JSON but is NOT spoken), applies
the per-line volume as gain, transcodes to OGG/Vorbis, plays each clip through
the default speaker at its scheduled time, and records the ACTUAL start/end
wall-clock times of every played line.

Outputs (under --out, default: runs/<profile>-<YYYY-MM-DD>/):
  truth-<profile>-<date>.jsonl   one line per ACTUAL playback, flushed per line
                                 {"id","planned_start_s","actual_start_epoch",
                                  "actual_end_epoch","volume","text"}
  report-<profile>-<date>.json   planned-vs-actual drift report (written live)
  tts-cache/<id>.ogg             synthesized+gained audio, reused across runs

The device streams 24/7: everything played through the speaker IS ingested.
Use --duration-limit 60 for a short dry-run.

Examples:
  .venv/bin/python play.py --script script-easy.json --synth-only
  .venv/bin/python play.py --script script-easy.json --duration-limit 60
  .venv/bin/python play.py --script script-easy.json
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

DEFAULT_VOICES = {
    "A": "/usr/share/piper-voices/en/en_US/joe/medium/en_US-joe-medium.onnx",
    "B": "/usr/share/piper-voices/en/en_US/amy/medium/en_US-amy-medium.onnx",
}


def which_or_die(name):
    p = shutil.which(name)
    if not p:
        sys.exit(f"required binary not found on PATH: {name}")
    return p


def spoken_text(line):
    """Strip the 'Marker <ID>.' prefix — it stays in JSON for alignment but is
    NOT spoken."""
    return re.sub(r"^Marker\s+\S+\.\s*", "", line["text"])


def synth(line, voice, cache_dir, piper_bin, ffmpeg_bin, length_scale):
    """Synthesize one line (marker stripped, volume gain applied) into
    cache_dir/<id>.ogg."""
    final = cache_dir / f"{line['id']}.ogg"
    if final.exists():
        return final
    raw = cache_dir / f"{line['id']}.raw.wav"
    cmd = [
        piper_bin,
        "-m",
        voice,
        "-f",
        str(raw),
        "-q",
        "--sentence_silence",
        "0.15",
        "--length_scale",
        str(length_scale),
        "-",
    ]
    subprocess.run(cmd, input=spoken_text(line).encode(), check=True)
    gain = line.get("volume", 1.0)
    af = f"volume={gain}" if abs(gain - 1.0) >= 1e-3 else "anull"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(raw),
            "-af",
            af,
            "-c:a",
            "libvorbis",
            "-q:a",
            "4",
            str(final),
        ],
        check=True,
    )
    raw.unlink()
    return final


def ogg_duration(path, ffprobe_bin):
    out = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return float(out)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--script", required=True, type=Path, help="script-*.json")
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="output dir (default: runs/<profile>-<date>/ next to script)",
    )
    ap.add_argument(
        "--duration-limit",
        type=float,
        default=None,
        help="play only lines whose planned start is within this many seconds",
    )
    ap.add_argument(
        "--synth-only",
        action="store_true",
        help="synthesize + report durations only; no playback",
    )
    ap.add_argument(
        "--piper", default=None, help="piper binary (default: PATH piper-tts)"
    )
    ap.add_argument(
        "--player",
        default=None,
        help="playback command (default: pw-play if on PATH, else ffplay)",
    )
    ap.add_argument("--gain-tool", default=None, help="ffmpeg binary (default: PATH)")
    args = ap.parse_args()

    script_path = args.script.resolve()
    s = json.loads(script_path.read_text())
    profile = s["profile"]
    length_scale = float(s.get("length_scale", 1.0))
    voices = {**DEFAULT_VOICES, **s.get("voices", {})}
    lines = s["lines"]
    for l in lines:
        assert l["text"].startswith(f"Marker {l['id']}."), f"bad marker: {l['id']}"

    out_dir = args.out or (
        script_path.parent / "runs" / f"{profile}-{date.today().isoformat()}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = out_dir / "tts-cache"
    cache.mkdir(exist_ok=True)
    truth_path = out_dir / f"truth-{profile}-{date.today().isoformat()}.jsonl"
    report_path = out_dir / f"report-{profile}-{date.today().isoformat()}.json"

    piper_bin = args.piper or which_or_die("piper-tts")
    ffmpeg_bin = args.gain_tool or which_or_die("ffmpeg")
    ffprobe_bin = which_or_die("ffprobe")

    # --- synthesis phase (cached; lazily bounded by --duration-limit).
    # ALL scheduled lines are synthesized BEFORE playback starts, so no
    # piper/ffmpeg dead time sits inside the inter-line pauses. ---
    durs, played_lines = {}, []
    limit_hit = None
    for i, l in enumerate(lines):
        if args.duration_limit is not None:
            # projected planned start using cached/estimated durations so far
            est = sum(durs.values()) + sum(x["pause_after_s"] for x in lines[:i])
            if est >= args.duration_limit:
                limit_hit = l["id"]
                break
        ogg = synth(l, voices[l["speaker"]], cache, piper_bin, ffmpeg_bin, length_scale)
        durs[l["id"]] = ogg_duration(ogg, ffprobe_bin)
        print(
            f"[synth {i + 1}/{len(lines)}] {l['id']} {durs[l['id']]:.1f}s "
            f"vol={l.get('volume', 1.0)}",
            flush=True,
        )
        played_lines.append(l)

    planned = []
    t = 0.0
    for l in played_lines:
        planned.append((l, t))
        t += durs[l["id"]] + l["pause_after_s"]
    total_speech = sum(durs.values())
    total = planned[-1][1] + durs[played_lines[-1]["id"]] if played_lines else 0.0
    print(
        f"\nspeech {total_speech:.0f}s + pauses {total - total_speech:.0f}s "
        f"= planned runtime {total / 60:.1f} min over {len(played_lines)} lines",
        flush=True,
    )
    if args.synth_only:
        return
    if limit_hit:
        print(
            f"duration-limit {args.duration_limit}s reached at {limit_hit} "
            f"-> playing {len(played_lines)} lines"
        )

    # --- playback phase ---
    def write_report(results, done):
        rep = {
            "profile": profile,
            "script": str(script_path),
            "t0_epoch": T0,
            "planned_runtime_s": round(total, 1),
            "lines_total": len(lines),
            "lines_played": done,
            "lines": results,
        }
        vals = [r["drift_start_s"] for r in results]
        if vals:
            rep["drift_start_mean_s"] = round(sum(vals) / len(vals), 3)
            rep["drift_start_max_abs_s"] = round(max(abs(v) for v in vals), 3)
        report_path.write_text(json.dumps(rep, indent=1))

    # pw-play (PipeWire) plays ogg/vorbis natively; ffplay is the fallback
    # (aplay cannot play ogg and is dropped).
    player = args.player or ("pw-play" if shutil.which("pw-play") else "ffplay")
    player_cmd = player.split()
    if player == "ffplay":
        player_cmd += ["-nodisp", "-autoexit", "-loglevel", "quiet"]
    results = []
    truth_f = truth_path.open("a")
    T0 = time.time()
    print(
        f"\nplayback t0 = {time.strftime('%H:%M:%S', time.localtime(T0))} "
        f"-> truth {truth_path}",
        flush=True,
    )
    try:
        for l, ps in planned:
            target = T0 + ps
            while True:
                remain = target - time.time()
                if remain <= 0:
                    break
                time.sleep(min(remain, 0.5))
            start = time.time()
            subprocess.run(player_cmd + [str(cache / f"{l['id']}.ogg")], check=True)
            end = time.time()
            rec = {
                "id": l["id"],
                "planned_start_s": round(ps, 2),
                "actual_start_epoch": round(start, 3),
                "actual_end_epoch": round(end, 3),
                "volume": l.get("volume", 1.0),
                "text": l["text"],
                "drift_start_s": round(start - target, 3),
                "played_s": round(end - start, 2),
                "ogg_planned_s": round(durs[l["id"]], 2),
            }
            results.append(rec)
            truth_f.write(
                json.dumps(
                    {
                        k: rec[k]
                        for k in (
                            "id",
                            "planned_start_s",
                            "actual_start_epoch",
                            "actual_end_epoch",
                            "volume",
                            "text",
                        )
                    }
                )
                + "\n"
            )
            truth_f.flush()
            write_report(results, len(results))
            print(
                f"[{l['id']}] planned {ps:7.1f}s  drift {rec['drift_start_s']:+.2f}s  "
                f"played {rec['played_s']:.1f}s",
                flush=True,
            )
    except KeyboardInterrupt:
        print("\ninterrupted — truth/report still reflect all played lines", flush=True)
    finally:
        truth_f.close()
        write_report(results, len(results))
    print(f"done: {len(results)} lines, truth={truth_path}, report={report_path}")


if __name__ == "__main__":
    main()
