"""Canvas (the university's course site), read only: what is due, grades, announcements.

Written here rather than taken from a package, because whatever runs this holds the owner's access token.
Needs CANVAS_URL (e.g. https://canvas.cityu.edu.hk) and CANVAS_TOKEN in .env. Only GET requests are made.
"""

import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request


def available() -> bool:
    return bool(os.environ.get("CANVAS_URL", "").strip() and os.environ.get("CANVAS_TOKEN", "").strip())


def _get(path: str, params: list) -> list:
    base = os.environ["CANVAS_URL"].strip().rstrip("/")
    if not base.startswith("https://"):
        raise ValueError("CANVAS_URL must start with https://")
    url = f"{base}/api/v1/{path}?" + urllib.parse.urlencode(params + [("per_page", 50)])
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["CANVAS_TOKEN"].strip()})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _local(stamp: str) -> str:
    """'2026-03-01T15:59:00Z' -> the laptop's own time."""
    if not stamp:
        return "no due date"
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%a %d %b %Y %H:%M")


def _courses(extra: list = ()) -> list:
    return [c for c in _get("courses", [("enrollment_state", "active")] + list(extra)) if c.get("name")]


def run(args: dict) -> str:
    action = args.get("action", "due")
    try:
        if action == "due":
            start = time.strftime("%Y-%m-%d")
            end = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400 * int(args.get("days") or 14)))
            rows = []
            for item in _get("planner/items", [("start_date", start), ("end_date", end)]):
                p = item.get("plannable") or {}
                if item.get("plannable_type") == "announcement":
                    continue
                done = (item.get("submissions") or {}) and (item.get("submissions") or {}).get("submitted")
                rows.append(f"{_local(p.get('due_at') or item.get('plannable_date'))} | {item.get('context_name', '')} | "
                            f"{p.get('title') or p.get('name', '')}" + (" (submitted)" if done else ""))
            return "\n".join(rows) or f"Nothing is due from {start} to {end}."
        if action == "grades":
            rows = []
            for c in _courses([("include[]", "total_scores")]):
                e = next((e for e in c.get("enrollments", []) if e.get("type") == "student"), None)
                if e:
                    score = e.get("computed_current_score")
                    rows.append(f"{c['name']}: " + ("no grade shown" if score is None else f"{score}%"))
            return "\n".join(rows) or "No current courses."
        if action == "announcements":
            codes = [("context_codes[]", f"course_{c['id']}") for c in _courses()]
            if not codes:
                return "No current courses."
            rows = []
            for a in _get("announcements", codes)[:10]:
                text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", a.get("message") or "")).split())
                rows.append(f"{_local(a.get('posted_at'))} | {a.get('title', '')}: {text[:300]}")
            return "\n".join(rows) or "No recent announcements."
        return f"ERROR[BAD_ARGS]: unknown action {action!r}"
    except urllib.error.HTTPError as exc:
        return f"ERROR[CANVAS]: HTTP {exc.code}" + (" - the access token was refused" if exc.code == 401 else "")
    except (OSError, ValueError, KeyError) as exc:
        return f"ERROR[CANVAS]: {str(exc)[:200]}"
