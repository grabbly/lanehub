#!/usr/bin/env python3
"""Follow a Meet lane for the call assistant: print new caption lines, one
JSON line per batch, and nothing while the call is quiet.

Meant to run under Claude Code's Monitor tool: each printed line wakes the
assistant session once, so it reads only what is new and stays asleep
otherwise. Hints go back through the lane (MCP send_message, or POST /send):
they show only in the operator's panel in the Meet tab.

Config (the key is never printed):
  env LANEHUB_BASE, LANEHUB_LANE, LANEHUB_API_KEY, or a file with those lines
  (KEY=value) given with --env (default ./.lanehub-meet.env).

Usage: python3 meet-watch.py [--env FILE] [--every 30] [--from-start]

Output, one line per batch:
  {"lines": [{"time": "14:03", "from": "Anna", "you": false, "text": "..."}], "meeting": "Meet abc-defg-hij"}
  {"event": "started" | "ended", "meeting": "Meet abc-defg-hij"}
Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

EVENTS = {"[meeting started]": "started", "[meeting ended]": "ended"}


def load_config(path: Path) -> dict:
    conf = {k: os.environ.get(k, "") for k in ("LANEHUB_BASE", "LANEHUB_LANE", "LANEHUB_API_KEY")}
    if path.is_file():
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.removeprefix("export ").strip()
            if k in conf and not conf[k]:
                conf[k] = v.strip().strip('"').strip("'")
    missing = [k for k, v in conf.items() if not v]
    if missing:
        sys.exit(f"meet-watch: missing {', '.join(missing)} (env or {path})")
    conf["LANEHUB_BASE"] = conf["LANEHUB_BASE"].rstrip("/")
    return conf


def get(conf: dict, path: str) -> dict:
    req = urllib.request.Request(f"{conf['LANEHUB_BASE']}/{conf['LANEHUB_LANE']}{path}",
                                 headers={"X-Bridge-Token": conf["LANEHUB_API_KEY"]})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def batches(rows: list[dict]) -> list[dict]:
    """Rows -> what to print: caption lines grouped, start/end as events."""
    out: list[dict] = []
    lines: list[dict] = []
    meeting = ""

    def flush():
        if lines:
            out.append({"lines": list(lines), "meeting": meeting})
            lines.clear()

    for r in rows:
        text = r.get("text") or ""
        meeting = r.get("chatTitle") or meeting
        if r.get("fromIsBot") and text in EVENTS:
            flush()
            out.append({"event": EVENTS[text], "meeting": meeting})
            continue
        lines.append({
            "time": datetime.fromtimestamp(int(r.get("date") or 0)).strftime("%H:%M"),
            "from": r.get("from") or "?",
            "you": r.get("fromUsername") == "you",
            "text": text,
        })
    flush()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env", default=".lanehub-meet.env", help="config file (default ./.lanehub-meet.env)")
    ap.add_argument("--every", type=float, default=30, help="seconds between checks (default 30)")
    ap.add_argument("--from-start", action="store_true", help="also print what is already stored")
    ap.add_argument("--once", action="store_true", help="check once and exit (for testing)")
    args = ap.parse_args()
    conf = load_config(Path(args.env))

    cursor = None
    if not args.from_start:
        newest = get(conf, "/feed?order=desc&limit=1")
        cursor = newest.get("nextCursor") or 0
    failing = False
    while True:
        try:
            q = f"/feed?order=asc&limit=200&after={cursor}" if cursor is not None else "/feed?order=asc&limit=200"
            res = get(conf, q)
            rows = res.get("messages") or []
            if rows:
                cursor = res.get("nextCursor") or cursor
                for b in batches(rows):
                    print(json.dumps(b, ensure_ascii=False), flush=True)
            if failing:
                print(json.dumps({"event": "hub back"}), flush=True)
                failing = False
            if len(rows) == 200:
                continue  # more waiting: read on at once
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if not failing:  # say it once, not every 30 seconds
                code = getattr(exc, "code", None)
                print(json.dumps({"event": "hub unreachable", "error": f"HTTP {code}" if code else type(exc).__name__}),
                      flush=True)
                failing = True
        if args.once:
            return
        time.sleep(args.every)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
