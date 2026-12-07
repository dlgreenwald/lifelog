"""Stage M prototype harness (#159): meaningfulness scoring against Ollama.

Prompt-first prototype — NOT wired into the pipeline. Renders the Stage M
prompt (/tmp/stage_m/prompt.txt) over transcripts from the live DB, calls
Ollama at temperature 0, and prints the structured features next to the
mechanically computed ones for calibration against known verdicts.

Usage (docker cp into the server container, like split_prompt_harness.py):
    docker cp scripts/meaningfulness_harness.py lifelog-server-1:/tmp/
    docker compose exec server python /tmp/meaningfulness_harness.py 2026-12-06
Optional: a second arg filters recording ids (comma-separated).
"""

import asyncio
import json
import sys
import time
import urllib.request
from datetime import datetime

PROMPT_PATH = "/tmp/stage_m/prompt.txt"
CUTOFF = sys.argv[1] if len(sys.argv) > 1 else "2026-12-06"
ONLY_IDS = {int(x) for x in sys.argv[2].split(",")} if len(sys.argv) > 2 else None
BASE_URL = "http://host.docker.internal:11434/v1/chat/completions"
MODEL = "qwen2.5:7b"


def call(prompt):
    body = {
        "model": MODEL,
        "messages": [
            {
                "role": "system",
                "content": "You classify whether recorded speech is a real conversation or ambient pickup. Count conservatively and cite transcript words.",
            },
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0,
        "stream": False,
    }
    req = urllib.request.Request(
        BASE_URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])


async def main():
    from lifelog import database as db

    await db.init_pool()
    prompt_template = open(PROMPT_PATH).read()
    cutoff = datetime.fromisoformat(CUTOFF)
    async with db.pool.acquire() as conn:
        if ONLY_IDS:
            rows = await conn.fetch(
                """
                SELECT r.id, r.category, r.speaker_segments::text AS segs
                FROM recordings r WHERE r.id = ANY($1::int[]) ORDER BY r.id
                """,
                sorted(ONLY_IDS),
            )
        else:
            rows = await conn.fetch(
                """
                SELECT r.id, r.category, r.speaker_segments::text AS segs
                FROM recordings r JOIN sessions s ON s.id = r.session_id
                WHERE s.started_at >= $1 ORDER BY r.id
                """,
                cutoff,
            )
    if ONLY_IDS:
        rows = [r for r in rows if r["id"] in ONLY_IDS]

    for row in rows:
        segs = json.loads(row["segs"])
        starts = [float(s.get("start", 0)) for s in segs]
        ends = [float(s.get("end", 0)) for s in segs]
        span = max(ends) - min(starts) if segs else 0.0
        speech = sum(e - s for s, e in zip(starts, ends))
        density = speech / span if span > 0 else 0.0
        speakers = {s.get("speaker") for s in segs}
        marker = (
            f"[speech density: {speech:.0f}s of speech across a {span:.0f}s span "
            f"({round(100 * density)}% of the time)]"
        )
        lines = [
            f"[{float(s.get('start', 0)):.1f}s] {s.get('speaker')}: {s.get('text', '')}"
            for s in segs
        ]
        prompt = prompt_template.replace("{density}", marker).replace(
            "{transcript}", "\n".join(lines)
        )
        t0 = time.monotonic()
        try:
            out = call(prompt)
        except Exception as exc:  # noqa: BLE001 - prototype
            print(f"r{row['id']} ERROR {exc}")
            continue
        dt = time.monotonic() - t0
        agree = out.get("verdict") == ("meaningful" if row["category"] in ("personal", "work") else "not_meaningful")
        print(
            f"r{row['id']} | db={row['category']:<15} | verdict={out.get('verdict'):<15} "
            f"{'OK ' if agree else 'DIFF'} | mech: {speech:.0f}s/{span:.0f}s={round(100 * density)}% "
            f"spk={len(speakers)} | llm: exch={out.get('exchanges')} uptake={out.get('uptake_exchanges')} "
            f"bits={out.get('new_information_bits')} flow={out.get('flow')} | {dt:.1f}s"
        )
        print(f"      reason: {out.get('reason')}")


if __name__ == "__main__":
    asyncio.run(main())
