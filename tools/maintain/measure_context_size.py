#!/usr/bin/env python3
"""Summarise how large the main agent's context gets in real Claude Code sessions with Exoma.

Reads Claude Code transcripts offline and prints one JSON object of totals. It never prints a
folder name, a session id or any message text. Not part of the test suite.

A session counts when its transcript carries the Exoma banner and a typed prompt. Per model
call of the main agent (subagent records are left out):

  context   input + cache write + cache read: what the model read for that call
  tokens    context + output: the count the paired comparison in docs/evaluation/metrics.md uses

A call is one message id. A resumed session copies earlier messages into a new transcript, so
an id already counted in an earlier transcript is not counted again. There is no comparison
group: the figures describe session size, not what Exoma saved or added.

  python tools/maintain/measure_context_size.py --until 2027-01-01
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

BANNER = re.compile(r"Workflow Main Agent\s*\S+\s*v\d+\.\d+\.\d+")
KINDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
LARGE = 100_000
VERY_LARGE = 300_000


def read_session(path: Path) -> dict:
    """The main agent's calls of one transcript: {message id: (input, write, read, output)}."""
    calls: dict[str, tuple[int, ...]] = {}
    banner = prompted = False
    start = ""
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            banner = banner or bool(BANNER.search(line))
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            if rec.get("type") == "user":
                typed = isinstance(msg.get("content"), str) and not rec.get("isMeta")
                prompted = prompted or typed
                continue
            usage, mid = msg.get("usage"), msg.get("id")
            if rec.get("type") != "assistant" or not usage or not mid or msg.get("model") == "<synthetic>":
                continue
            row = tuple(int(usage.get(kind) or 0) for kind in KINDS)
            # One message is written once per content block; the last copy has the full output.
            if mid not in calls or row[3] >= calls[mid][3]:
                calls[mid] = row
            start = start or str(rec.get("timestamp") or "")
    return {"folder": path.parent.name, "start": start, "calls": calls, "counts": banner and prompted}


def without_copies(sessions: list[dict]) -> list[dict]:
    """Sessions in start order, each keeping only the calls no earlier transcript held."""
    seen: set[str] = set()
    kept = []
    for session in sorted(sessions, key=lambda s: s["start"]):
        own = {mid: row for mid, row in session["calls"].items() if mid not in seen}
        seen.update(own)
        if own:
            kept.append({**session, "calls": own})
    return kept


def share(part: float, whole: float) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def summarise(sessions: list[dict]) -> dict:
    if not sessions:
        return {"sessions": 0}
    peaks = sorted(max(sum(row[:3]) for row in s["calls"].values()) for s in sessions)
    rows = [row for s in sessions for row in s["calls"].values()]
    total = sum(map(sum, rows))
    quartiles = statistics.quantiles(peaks, n=4) if len(peaks) > 1 else peaks * 3
    return {
        "sessions": len(sessions),
        "project_folders": len({s["folder"] for s in sessions}),
        "first_day": sessions[0]["start"][:10],
        "last_day": sessions[-1]["start"][:10],
        "calls_per_session_median": statistics.median(len(s["calls"]) for s in sessions),
        "peak_context": {
            "p25": round(quartiles[0]), "median": round(statistics.median(peaks)),
            "p75": round(quartiles[2]), "max": peaks[-1],
            "under_100k_percent": share(sum(p < LARGE for p in peaks), len(peaks)),
            "100k_to_300k_percent": share(sum(LARGE <= p <= VERY_LARGE for p in peaks), len(peaks)),
            "over_300k_percent": share(sum(p > VERY_LARGE for p in peaks), len(peaks)),
        },
        "token_percent": {name: share(sum(row[i] for row in rows), total)
                          for i, name in enumerate(("input", "cache_write", "cache_read", "output"))},
        "token_percent_in_calls_from_100k": share(sum(sum(r) for r in rows if sum(r[:3]) >= LARGE), total),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--transcripts", type=Path, default=Path.home() / ".claude" / "projects")
    ap.add_argument("--since", default="", help="first start day, YYYY-MM-DD")
    ap.add_argument("--until", default="9999", help="last start day, YYYY-MM-DD")
    ap.add_argument("--exclude", action="append", default=["exoma", "agent-workflow", "Temp"],
                    help="leave out transcript folders whose name contains this (case ignored)")
    args = ap.parse_args()
    skip = [word.lower() for word in args.exclude]
    files = [path for path in sorted(args.transcripts.glob("*/*.jsonl"))
             if not any(word in path.parent.name.lower() for word in skip)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        sessions = [s for s in pool.map(read_session, files, chunksize=8) if s["calls"] and s["counts"]]
    chosen = [s for s in without_copies(sessions) if args.since <= s["start"][:10] <= args.until]
    print(json.dumps(summarise(chosen), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
