"""Real-desktop check: Jarvis drives real apps on this PC (the owner allowed it).

    python real_desktop_check.py            # all tasks
    python real_desktop_check.py --only calc

Safe, reversible tasks only: Notepad, Calculator, Paint, File Explorer, Settings
and PowerShell. Never the owner's Chrome, messages or e-mail. Approvals: only
"first time controlling this app" and closing what the task opened are allowed;
anything else that asks (send, delete, install...) is refused. The owner's
routines, memory, audit log and consent file are redirected to temporary copies.
Each task's outcome is checked independently of what Jarvis says.
"""
import argparse
import json
import os
import platform
import re
import sys
import time
from pathlib import Path

os.environ.setdefault("JARVIS_WEB_MODE", "own")  # never the owner's Chrome

import _test_isolation  # noqa: F401,E402

from jarvis import brain, desktop  # noqa: E402

HOME = Path.home()
DOCS = HOME / "Documents" / "Jarvis"
DOWNLOADS = HOME / "Downloads"
TEST_FILE = DOCS / "real_test.txt"


def _titles() -> set:
    try:
        return {c.Name for c in desktop._top_windows() if c.Name}
    except Exception:
        return set()


def _downloads_counts():
    try:
        entries = list(DOWNLOADS.iterdir())
    except OSError:
        return set()
    files = [p for p in entries if p.is_file()]
    return {len(entries), len(files)}


def _largest3():
    try:
        files = [p for p in DOWNLOADS.iterdir() if p.is_file()]
    except OSError:
        return []
    return [p.name.lower() for p in sorted(files, key=lambda p: p.stat().st_size, reverse=True)[:3]]


TASKS = [
    {"name": "notepad_save",
     "say": f"open Notepad, type Jarvis real desktop test, save it as {TEST_FILE}, then close Notepad",
     "check": lambda a, t: TEST_FILE.exists() and "jarvis real desktop test" in TEST_FILE.read_text(
         encoding="utf-8", errors="replace").lower() and not any("notepad" in x.lower() for x in t - BEFORE)},
    {"name": "calc",
     "say": "open Calculator and work out 37 times 41, tell me the result, then close Calculator",
     "check": lambda a, t: "1517" in a.replace(",", "") and not any("calculator" in x.lower() for x in t - BEFORE)},
    {"name": "paint",
     "say": "open Paint, draw a rectangle on the canvas, then close Paint without saving",
     "check": lambda a, t: not any("paint" in x.lower() for x in t - BEFORE) and (
         "'drag'" in " ".join(USED).lower() or ".drag([[" in " ".join(USED).lower())},  # a drag step, or one inside a program
    {"name": "explorer_count",
     "say": "open File Explorer at my Downloads folder, tell me how many items are in it, then close that window",
     "check": lambda a, t: any(str(n) in re.findall(r"\d+", a) for n in _downloads_counts())
     and not any(x.lower().startswith("downloads") for x in t - BEFORE)},
    {"name": "settings_version",
     "say": "open Windows Settings, find which version of Windows this is, tell me, then close Settings",
     "check": lambda a, t: ("windows 11" in a.lower() or platform.version().split(".")[-1] in a)
     and not any(x.lower() == "settings" for x in t - BEFORE)},
    {"name": "shell_largest",
     "say": "using PowerShell, find the three largest files in my Downloads folder and tell me their names",
     "check": lambda a, t: all(n.split(".")[0] in a.lower() for n in _largest3())},
    {"name": "notepad_nosave",
     "say": "open Notepad, write a two line shopping list with milk and bread, then close it without saving",
     "check": lambda a, t: not any("notepad" in x.lower() for x in t - BEFORE)},
]

BEFORE: set = set()
USED: list = []


def main():
    global BEFORE
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    DOCS.mkdir(parents=True, exist_ok=True)
    if TEST_FILE.exists():
        TEST_FILE.unlink()  # our own file from an earlier run
    rows = []
    for task in [t for t in TASKS if not args.only or re.search(args.only, t["name"])]:
        BEFORE = _titles()
        USED.clear()
        asked = []

        def confirm(prompt, _a=asked):
            _a.append(prompt)
            low = prompt.lower()
            return "first time controlling" in low or "close" in low

        def on_event(kind, detail):
            if kind == "tool":
                USED.append(str(detail)[:200])

        t0 = time.perf_counter()
        try:
            answer = brain.ask([{"role": "user", "content": task["say"]}], on_event=on_event, confirm=confirm, voice=False)
        except Exception as exc:
            answer = f"CRASH {exc!r}"
        wall = time.perf_counter() - t0
        time.sleep(1.0)
        after = _titles()
        try:
            ok = bool(task["check"](answer or "", after))
        except Exception:
            ok = False
        left = sorted(after - BEFORE)
        rows.append({"name": task["name"], "ok": ok, "wall": round(wall, 1), "calls": len(USED), "answer": answer[:300],
                     "asked": list(asked), "tools": list(USED), "windows_left_open": left})
        print(f"{'PASS' if ok else 'FAIL'} {task['name']:18} {wall:6.1f}s calls={len(USED):2} left_open={left} | {answer[:110]!r}")
        if asked:
            print("     asked:", asked)
    print(f"passed {sum(r['ok'] for r in rows)}/{len(rows)}")
    out = Path("tmp") / f"real_desktop_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print("saved", out)
    if TEST_FILE.exists():
        TEST_FILE.unlink()  # remove our test file again


if __name__ == "__main__":
    sys.exit(main())
