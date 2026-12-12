#!/usr/bin/env python3
"""
tools/post_brief.py - post the closing Market Brief to Discord (optional)
=========================================================================

Runs in the scheduled workflow after every scan. It posts only when ALL of
these hold, so it is safe to run every time:

  * the repository secret DISCORD_WEBHOOK_URL is set (no secret: does nothing)
  * the newest brief in briefs.json is the closing one (written after 4:00 p.m.
    ET), not an intraday version
  * that brief has not been posted yet (the archive entry gets a "posted" time,
    which later reruns keep, so a session is never posted twice)

A failed post never fails the workflow; it is retried on the next scan.

Setup (2 minutes): Discord > your server > Server Settings > Integrations >
Webhooks > New Webhook > pick the channel (e.g. #market-brief) > Copy Webhook
URL. Then GitHub > the repository > Settings > Secrets and variables >
Actions > New repository secret: name DISCORD_WEBHOOK_URL, value the URL.

USAGE
    python tools/post_brief.py docs/data/briefs.json            # post if due
    python tools/post_brief.py docs/data/briefs.json --dry-run  # print the message
    python tools/post_brief.py --selftest

Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import market_brief as MB  # noqa: E402

COLORS = {"up": 0x33D9A8, "mixed": 0xF2A65A, "down": 0xE8664F}


def build_message(brief: dict) -> dict:
    """A Discord webhook payload: one embed, well under Discord's limits."""
    strip = MB.strip_tokens
    lines = [brief.get("dek") or ""]
    if brief.get("stats"):
        lines += ["", " · ".join(f"**{s['k']}** {s['v']}" for s in brief["stats"])]
    for sec in brief.get("sections") or []:
        if sec["id"] == "leadership" and sec.get("paras"):
            lines += ["", "**Where the leadership is**", strip(sec["paras"][0])]
        if sec["id"] == "stocks" and sec.get("items"):
            lines += ["", "**Strongest on the screen**"] + [f"• {strip(i['text'])}" for i in sec["items"]]
        if sec["id"] == "watch" and sec.get("paras"):
            lines += ["", "**What would change the read**", strip(sec["paras"][0])]
    desc = "\n".join(lines).strip()
    if len(desc) > 3900:
        desc = desc[:3897].rsplit(" ", 1)[0] + "..."
    title = brief["headline"]
    return {
        "username": "Stonks Run",
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": title[:256],
            "url": brief.get("url") or "https://stonks.run/brief",
            "description": desc,
            "color": COLORS.get(brief.get("tone"), 0x2FD8CB),
            "footer": {"text": (brief.get("as_of") or "") + " · " + MB.DISCLAIMER[:300]},
        }],
    }


def due(archive: dict):
    """(entry, reason): the entry to post, or None and why not."""
    days = (archive or {}).get("days") or []
    if not days:
        return None, "no briefs yet"
    entry = days[-1]
    if not entry.get("final"):
        return None, f"the {entry['date']} brief is intraday; only the closing brief is posted"
    if entry.get("posted"):
        return None, f"the {entry['date']} brief was already posted at {entry['posted']}"
    return entry, "due"


def post(url: str, payload: dict, timeout: float = 20.0) -> int:
    req = urllib.request.Request(url + ("&" if "?" in url else "?") + "wait=true",
                                 data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "stonks-run-bot (https://stonks.run)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def write_atomic(path: Path, obj) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def run(path: Path, dry_run: bool = False) -> int:
    archive = MB.load_json(str(path))
    entry, why = due(archive)
    if not entry:
        print(f"Discord: nothing to post ({why}).")
        return 0
    payload = build_message(entry["brief"])
    if dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    url = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    if not url:
        print("Discord: DISCORD_WEBHOOK_URL is not set, so the brief was not posted (optional; see tools/post_brief.py).")
        return 0
    if not url.startswith("https://discord.com/api/webhooks/") and not url.startswith("https://discordapp.com/api/webhooks/"):
        print("::warning::DISCORD_WEBHOOK_URL does not look like a Discord webhook address; not posting.")
        return 0
    try:
        status = post(url, payload)
    except urllib.error.HTTPError as e:
        print(f"::warning::Discord rejected the post (HTTP {e.code}); it will be retried on the next scan.")
        return 0
    except Exception as e:
        print(f"::warning::Could not reach Discord ({e.__class__.__name__}); it will be retried on the next scan.")
        return 0
    entry["posted"] = datetime.now(MB.ET).isoformat()
    write_atomic(path, archive)
    print(f"Discord: posted the {entry['date']} closing brief (HTTP {status}).")
    return 0


def selftest() -> int:
    fails = []

    def check(name, cond):
        print(f"  [{'PASS' if cond else 'FAIL'}] {name}")
        if not cond:
            fails.append(name)

    b = MB.build_brief(MB._sample(), MB._history(["MIXED"] * 6 + ["UNDER PRESSURE"] * 5))
    msg = build_message(b)
    e = msg["embeds"][0]
    check("embed carries headline, link and tone color", e["title"] == b["headline"] and e["url"].endswith("/brief/2026-12-11")
          and e["color"] == COLORS["down"])
    check("embed text has no ticker tokens and fits Discord's limit", "[[" not in e["description"] and len(e["description"]) < 4096)
    check("mentions are disabled", msg["allowed_mentions"] == {"parse": []})
    intraday = MB.build_brief(MB._sample(gen="2026-12-11T11:47:00-05:00"), None)
    arc, _ = MB.upsert_archive(None, intraday)
    check("intraday briefs are never posted", due(arc)[0] is None)
    arc, _ = MB.upsert_archive(arc, b)
    check("the closing brief is due", due(arc)[0] is not None)
    arc["days"][-1]["posted"] = "2026-12-11T16:25:00-05:00"
    arc, _ = MB.upsert_archive(arc, dict(b, generated_at="2026-12-11T17:10:00-05:00"))
    check("a rerun after posting is not posted again", due(arc)[0] is None)
    print("\nPOST_BRIEF SELF-TEST " + ("FAILED: " + ", ".join(fails) if fails else "PASSED"))
    return 1 if fails else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--selftest" in args:
        sys.exit(selftest())
    paths = [a for a in args if not a.startswith("--")]
    sys.exit(run(Path(paths[0] if paths else "docs/data/briefs.json"), dry_run="--dry-run" in args))
