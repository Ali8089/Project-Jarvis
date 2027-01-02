"""Reminders and scheduled tasks. Each rings in one place, the one the owner chose: on the laptop (only while Jarvis is
running; one that came due while it was off is said when it next starts), or on the phone, whose app keeps its own copy
and rings by itself.

A reminder is said (and shown in the app). A scheduled task ("run": true) is carried out as a background job,
so anything that needs the owner's yes still waits for it.
"""

import json
import os
import re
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
    config.put_in_place(temp, FILE)


def _later(at: datetime, repeat: str, now: datetime) -> datetime:
    """The next time after `now` for a repeating reminder (missed ones are not replayed one by one)."""
    step = timedelta(days=7 if repeat == "weekly" else 1)
    while at <= now or (repeat == "weekdays" and at.weekday() > 4):
        at += step
    return at


def add(text: str, at: str = "", in_minutes=None, repeat: str = "none", run: bool = False, now: datetime = None,
        where: str = "laptop") -> str:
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
           "repeat": repeat, "run": bool(run), "where": "laptop" if run else where}
    with _lock:
        _save(_load() + [row])
    return (f"saved {row['id']}: {'task' if run else 'reminder'} at {row['at']}"
            + ("" if repeat == "none" else f", {repeat}")
            + (" (only while Jarvis is running)" if run else " on the laptop (rings while Jarvis is running)" if where == "laptop"
               else " on the phone. " + _on_phone(row["id"])))


def _on_phone(reminder_id: str, wait: float = 6) -> str:
    """Whether the phone has it: it rings there only once its app has picked it up."""
    end = time.time() + wait
    while time.time() < end:
        if any(r["id"] == reminder_id and r.get("taken") for r in _load()):
            return "The phone has it and will ring by itself."
        time.sleep(0.2)
    return ("The phone has NOT picked it up yet (is its Jarvis app installed, paired and online?): tell the user to open the "
            "Jarvis app on the phone once, so it is sure to ring.")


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
    return "\n".join(f"{r['id']} | {r['at']} | {r['repeat']} | {'task' if r['run'] else 'reminder on the ' + r.get('where', 'laptop')} | {r['text']}"
                     for r in rows) or "No reminders."


def for_phone() -> list:
    """The reminders the phone app rings by itself (scheduled tasks are the laptop's to carry out)."""
    return [{"id": r["id"], "text": r["text"], "repeat": r["repeat"],
             "at": int(datetime.strptime(r["at"], "%Y-%m-%d %H:%M").timestamp() * 1000)}
            for r in _load() if r.get("where") == "phone"]


def taken(ids: list) -> None:
    """The phone has these now."""
    with _lock:
        rows = _load()
        new = [r for r in rows if r["id"] in ids and not r.get("taken")]
        if new:
            for r in new:
                r["taken"] = True
            _save(rows)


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
    # the phone rings its own; only one it never picked up is said here, so that it is not missed
    return [dict(r, text=r["text"] + " (this was for your phone, which could not be reached)") if r.get("where") == "phone" else r
            for r in ready if r.get("where") != "phone" or not r.get("taken")]


_ALARM = re.compile(r"\b(alarm|wake)\b", re.I)
_ring_off = threading.Event()


def ring(text: str) -> None:
    """A sound on the laptop: an alarm goes on for half a minute (or until hush), a reminder is one chime."""
    if os.name != "nt":
        return
    import winsound
    media = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Media")
    loud = bool(_ALARM.search(text))
    sound = os.path.join(media, "Alarm01.wav" if loud else "Windows Notify Calendar.wav")

    def play():
        _ring_off.clear()
        winsound.PlaySound(sound, winsound.SND_FILENAME | winsound.SND_ASYNC | (winsound.SND_LOOP if loud else 0))
        if loud:
            _ring_off.wait(30)
            winsound.PlaySound(None, 0)
    threading.Thread(target=play, name="ring", daemon=True).start()


def hush() -> None:
    _ring_off.set()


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
            try:
                ready = due()
            except Exception as exc:  # the file was locked for a moment: look again, never stop watching
                print(f"  [reminder] could not check: {exc}")
                ready = []
            for row in ready:
                try:
                    (deliver or _say)(row)
                except Exception as exc:
                    print(f"  [reminder] could not deliver {row['text']!r}: {exc}")
            time.sleep(EVERY_S)

    _thread = threading.Thread(target=watch, name="reminders", daemon=True)
    _thread.start()
