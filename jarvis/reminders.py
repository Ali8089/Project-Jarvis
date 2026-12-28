"""Reminders and scheduled tasks. They fire only while Jarvis is running; one that came due while it was off
fires when it next starts.

A reminder is said (and shown in the app). A scheduled task ("run": true) is carried out as a background job,
so anything that needs the owner's yes still waits for it.
"""

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

from . import config

FILE = config.ROOT / "reminders.json"
EVERY_S = 15
_lock = threading.Lock()
_thread = None


def _load() -> list:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(rows: list) -> None:
    temp = FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, FILE)


def _later(at: datetime, repeat: str, now: datetime) -> datetime:
    """The next time after `now` for a repeating reminder (missed ones are not replayed one by one)."""
    step = timedelta(days=7 if repeat == "weekly" else 1)
    while at <= now or (repeat == "weekdays" and at.weekday() > 4):
        at += step
    return at


def add(text: str, at: str = "", in_minutes=None, repeat: str = "none", run: bool = False, now: datetime = None) -> str:
    now = now or datetime.now()
    if not (text or "").strip():
        return "ERROR[BAD_ARGS]: say what to remind about in \"text\"."
    try:
        when = now + timedelta(minutes=float(in_minutes)) if in_minutes else datetime.strptime(at.strip()[:16].replace("T", " "), "%Y-%m-%d %H:%M")
    except (ValueError, AttributeError):
        return "ERROR[BAD_ARGS]: give \"at\" as YYYY-MM-DD HH:MM (local time) or \"in_minutes\"."
    if when <= now:
        if repeat == "none":
            return f"ERROR[BAD_ARGS]: {when:%Y-%m-%d %H:%M} is in the past (now {now:%Y-%m-%d %H:%M})."
        when = _later(when, repeat, now)
    row = {"id": uuid.uuid4().hex[:6], "text": text.strip(), "at": when.strftime("%Y-%m-%d %H:%M"),
           "repeat": repeat, "run": bool(run)}
    with _lock:
        _save(_load() + [row])
    return (f"saved {row['id']}: {'task' if run else 'reminder'} at {row['at']}"
            + ("" if repeat == "none" else f", {repeat}") + " (only while Jarvis is running)")


def cancel(reminder_id: str) -> str:
    with _lock:
        rows = _load()
        keep = [r for r in rows if r["id"] != reminder_id]
        if len(keep) == len(rows):
            return f"ERROR[NOT_FOUND]: no reminder {reminder_id!r}."
        _save(keep)
    return f"cancelled {reminder_id}"


def listing() -> str:
    rows = sorted(_load(), key=lambda r: r["at"])
    return "\n".join(f"{r['id']} | {r['at']} | {r['repeat']} | {'task' if r['run'] else 'reminder'} | {r['text']}"
                     for r in rows) or "No reminders."


def due(now: datetime = None) -> list:
    """Take what is due: one-off ones are removed, repeating ones move on."""
    now = now or datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    with _lock:
        rows = _load()
        ready = [r for r in rows if r["at"] <= stamp]
        if ready:
            keep = []
            for r in rows:
                if r["at"] > stamp:
                    keep.append(r)
                elif r["repeat"] != "none":
                    keep.append(dict(r, at=_later(datetime.strptime(r["at"], "%Y-%m-%d %H:%M"), r["repeat"], now)
                                     .strftime("%Y-%m-%d %H:%M")))
            _save(keep)
    return ready


def _say(row: dict) -> None:
    from . import tasks
    if row["run"]:
        tasks.start(row["text"])
    else:
        print(f"  [reminder] {row['text']}")
        tasks.ANNOUNCE.put("Reminder: " + row["text"])


def start(deliver=None) -> None:
    """Watch the clock. `deliver(row)` takes each due one; the first caller's wins (the app starts before voice)."""
    global _thread
    if _thread is not None:
        return

    def watch():
        while True:
            for row in due():
                try:
                    (deliver or _say)(row)
                except Exception as exc:
                    print(f"  [reminder] could not deliver {row['text']!r}: {exc}")
            time.sleep(EVERY_S)

    _thread = threading.Thread(target=watch, name="reminders", daemon=True)
    _thread.start()
