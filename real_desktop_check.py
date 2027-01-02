"""Real-desktop check: Jarvis drives real apps on this PC (the owner allowed it).

    python real_desktop_check.py            # all tasks
    python real_desktop_check.py --only calc
    python real_desktop_check.py --only cu_ --mode computer --repeat 5   # the complex tasks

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
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("JARVIS_WEB_MODE", "own")  # never the owner's Chrome

import _test_isolation  # noqa: F401,E402

from PIL import Image, ImageGrab  # noqa: E402

from jarvis import brain, desktop, reflex, router, web  # noqa: E402

HOME = Path.home()
DOCS = HOME / "Documents" / "Jarvis"
DOWNLOADS = HOME / "Downloads"
TEST_FILE = DOCS / "real_test.txt"
BOX = DOCS / "cu_check"  # made and removed by this script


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



SHOP = "http://127.0.0.1:8791"
ORDERS: list = []
LAPTOPS = [("Nova 14", 899), ("Falcon 15", 749), ("Quill Air", 1199), ("Pebble 13", 629), ("Atlas Pro", 1549), ("Finch 14", 679)]


class _Shop(BaseHTTPRequestHandler):
    """A pretend shop on this PC: a list, a page per laptop, and a delivery form."""

    def log_message(self, *a):
        pass

    def _page(self, title, body):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>{title} - Test Shop</title><nav><a href='/'>Home</a> <a href='/basket'>Basket</a></nav>"
                         f"<main><h1>{title}</h1>{body}</main>".encode())

    def do_GET(self):
        path = urllib.parse.unquote(self.path)
        if path.startswith("/laptop/"):
            name = path.split("/")[2]
            self._page(name, f"<p>{name} costs {dict(LAPTOPS).get(name)} dollars.</p><form method=post action='/basket/{name}'>"
                             "<button>Put in basket</button></form>")
        elif path == "/basket":
            got = [o[0].split("/")[2] for o in ORDERS if o[0].startswith("/basket/")]
            self._page("Basket", "<ul>" + "".join(f"<li>{n}</li>" for n in got) + "</ul>" if got else "<p>Your basket is empty.</p>")
        elif path == "/delivery":
            self._page("Delivery details", "<form method=post action='/delivery'><p><label>Full name <input name=name></label><p><label>City "
                       "<input name=city></label><p><label>Speed <select name=speed><option>Standard<option>Express</select></label><p><label>"
                       "<input type=checkbox name=gift> Gift wrap</label><p><label>Note <textarea name=note></textarea></label><p>"
                       "<button>Save details</button></form>")
        else:
            self._page("Laptops", "<ul>" + "".join(f"<li><a href='/laptop/{n}'>{n}</a> {p} dollars</li>" for n, p in LAPTOPS) + "</ul>")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        ORDERS.append((urllib.parse.unquote(self.path), dict(urllib.parse.parse_qsl(body))))
        self._page("Saved", "<p>Saved: it is in your basket.</p>" if "basket" in self.path else "<p>Your details are saved.</p>")


def _plain(text) -> str:
    return " ".join(re.findall(r"\w+", str(text).lower()))


def _newest_shown() -> str:
    """The first video title on the channel page that is open."""
    return _plain(web._js("JSON.stringify((document.querySelector('ytd-rich-item-renderer #video-title, ytd-rich-item-renderer h3')||{}).innerText||'?')"))


def _top_story() -> str:
    page = urllib.request.urlopen("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=15).read()
    return json.loads(urllib.request.urlopen(f"https://hacker-news.firebaseio.com/v0/item/{json.loads(page)[0]}.json", timeout=15).read())["title"]


def _text(name):
    p = BOX / name
    return p.read_text(encoding="utf-8", errors="replace").lower() if p.exists() else ""


def _scenery() -> bool:
    """A saved picture with several real colours, and a picture on the clipboard."""
    with Image.open(BOX / "scenery.png") as img:
        small = img.convert("RGB").resize((200, 120), Image.NEAREST)
    big = sorted(((n, c) for n, c in small.quantize(32).convert("RGB").getcolors() if n > 60), reverse=True)
    return len(big) >= 5 and big[0][1] != (255, 255, 255) and isinstance(ImageGrab.grabclipboard(), Image.Image)


def _sorted() -> bool:
    return (sorted(p.name for p in (BOX / "Letters").iterdir()) == ["one.txt", "three.txt", "two.txt"]
            and sorted(p.name for p in BOX.iterdir()) == ["Letters", "final.txt"])


def _forget_tabs() -> None:
    """Notepad reopens its last files next time: close the tabs of our own test files, and only those."""
    if desktop._find_window("Notepad") is None:
        desktop.open_app("notepad.exe")
        time.sleep(1.5)
    for _ in range(6):
        win, entries = desktop.collect("Notepad", 120, fresh=True)
        tabs = [e for e in entries if e[1] == "TabItem"]
        ours = next((e for e in tabs if e[2].startswith(("note.txt", "figures.txt", "real_test.txt", "cu_check.txt"))), None)
        if win is None or ours is None:
            break
        ours[4].GetSelectionItemPattern().Select()
        time.sleep(0.4)  # only the chosen tab has its Close button
        desktop.auto.ButtonControl(searchFromControl=ours[4], AutomationId="CloseButton").GetInvokePattern().Invoke()
        time.sleep(0.6)
    win, entries = desktop.collect("Notepad", 120, fresh=True)
    if win is not None and win.Name == "*Untitled - Notepad" and len(tabs) == 1 and not any(
            desktop.doc_text(e[4]).strip() for e in entries if e[1] == "Document") and reflex._ours(win):
        desktop.press_keys("ctrl+a")  # a stray blank line: empty the page so closing keeps nothing
        desktop.press_keys("backspace")
        time.sleep(0.3)
        win, entries = desktop.collect("Notepad", 120, fresh=True)
    if win is not None and all(e[2].startswith("Untitled. Unmodified") for e in entries if e[1] == "TabItem"):
        win.GetWindowPattern().Close()
        time.sleep(0.6)


def _close_ours(titles) -> None:
    """Close the test windows a task left open (they were not there before it), without saving."""
    for title in titles:
        win = desktop._find_window(title)
        if win is None or not title.startswith(("scenery", "Untitled - Paint", "cu_check", "Letters", "Calculator")):
            continue
        win.GetWindowPattern().Close()
        time.sleep(0.8)
        ask = [e for e in desktop.collect(title, 700, fresh=True)[1] if e[2] in ("Don\u2019t save", "Don't save")]
        if ask:
            desktop.invoke_control(ask[0][4])
            time.sleep(0.8)


def _closed(t, *words) -> bool:
    return not any(w in x.lower() for x in t - BEFORE for w in words)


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
    # the complex tasks; "apps": skipped when the owner has one of these open
    {"name": "cu_paint", "apps": ("paint",),
     "say": f"open Paint and draw a scenery with colours: sky, sun, two mountains, a tree and a house. Copy the picture, then save it as {BOX / 'scenery.png'}",
     "check": lambda a, t: _scenery()},
    {"name": "cu_note", "apps": ("notepad",),
     "say": f"open Notepad, write a note with the title Shopping plan and three bullet lines: red apples, red onions, milk. Then replace the word red "
            f"with green everywhere, save it as {BOX / 'note.txt'} and close Notepad",
     "check": lambda a, t: all(w in _text("note.txt") for w in ("shopping plan", "green apples", "green onions", "milk"))
     and not re.search(r"\bred\b", _text("note.txt")) and _closed(t, "notepad")},
    {"name": "cu_calc", "apps": ("notepad", "calculator"),
     "say": f"use Calculator to work out 348 times 27, 1250 divided by 8, and 977 plus 468. Write the three results and their total in Notepad, "
            f"save it as {BOX / 'figures.txt'}, and close both",
     "check": lambda a, t: all(n in _text("figures.txt").replace(",", "") for n in ("9396", "156.25", "1445", "10997.25"))
     and _closed(t, "notepad", "calculator")},
    {"name": "cu_files", "apps": ("cu_check",), "files": ("one.txt", "two.txt", "three.txt", "four.txt"),
     "say": f"in File Explorer, in the folder {BOX}, make a folder called Letters, move one.txt, two.txt and three.txt into it, and rename four.txt to final.txt",
     "check": lambda a, t: _sorted()},
    {"name": "mix_apps", "apps": ("notepad", "calculator", "paint"), "say": "open Notepad, Calculator and Paint",
     "check": lambda a, t: all(any(w in x.lower() for x in t - BEFORE) for w in ("notepad", "calculator", "paint"))},
    {"name": "mix_web_note", "web": True, "apps": ("notepad",),
     "say": f"open {SHOP} in the browser, find the two cheapest laptops, then write their names and prices in Notepad, "
            f"save it as {BOX / 'note.txt'} and close Notepad",
     "check": lambda a, t: all(w in _text("note.txt") for w in ("pebble 13", "629", "finch 14", "679")) and "falcon" not in _text("note.txt")
     and _closed(t, "notepad")},
    {"name": "yt_search", "web": True, "say": "open youtube and search for lahore street food",
     "check": lambda a, t: "/results?" in web.title_url()[1] and all(w in web.title_url()[1].lower() for w in ("lahore", "street", "food"))},
    {"name": "yt_video", "web": True, "say": "on youtube find the video Big Buck Bunny from the Blender channel and open it",
     "check": lambda a, t: "/watch" in web.title_url()[1] and "big buck bunny" in web.title_url()[0].lower()},
    {"name": "yt_channel", "web": True, "say": "open the TED channel on youtube, go to its videos and tell me the title of the newest one",
     "check": lambda a, t: "/videos" in web.title_url()[1] and _newest_shown() in _plain(a)},
    # web pages in Ego, in Jarvis's own tab; nothing is sent to a real site
    {"name": "web_wiki", "web": True, "say": "open wikipedia in the browser, search for Badshahi Mosque and tell me which emperor had it built",
     "check": lambda a, t: "aurangzeb" in a.lower()},
    {"name": "web_top", "web": True, "say": "open news.ycombinator.com in the browser and tell me the title of the first story",
     "check": lambda a, t: len(set(re.findall(r"\w+", _top_story().lower())) - set(re.findall(r"\w+", a.lower()))) <= 2},
    {"name": "web_basket", "web": True, "say": f"open {SHOP} in the browser, find the cheapest laptop and put it in the basket",
     "check": lambda a, t: ORDERS == [("/basket/Pebble 13", {})]},
    {"name": "web_form", "web": True, "say": f"open {SHOP}/delivery in the browser and fill in the form: full name Sara Khan, city Lahore, express speed, "
                                             "gift wrap, note leave at the gate. Then save the details",
     "check": lambda a, t: len(ORDERS) == 1 and ORDERS[0][1].get("note", "").lower().strip(".") == "leave at the gate"
     and {k: v for k, v in ORDERS[0][1].items() if k != "note"} == {"name": "Sara Khan", "city": "Lahore", "speed": "Express", "gift": "on"}},
]

BEFORE: set = set()
USED: list = []


def main():
    global BEFORE
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--mode", choices=("fast", "computer"), default="fast")
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()
    if BOX.exists():
        sys.exit(f"{BOX} already exists: look at it and remove it first")
    trips, open_stream = [], router.open_stream
    router.open_stream = lambda *a, **k: (trips.append(1), open_stream(*a, **k))[1]
    DOCS.mkdir(parents=True, exist_ok=True)
    if TEST_FILE.exists():
        TEST_FILE.unlink()  # our own file from an earlier run
    rows = []
    shop = ThreadingHTTPServer(("127.0.0.1", 8791), _Shop)
    threading.Thread(target=shop.serve_forever, daemon=True).start()
    for task in [t for t in TASKS if not args.only or re.search(args.only, t["name"])] * args.repeat:
        BEFORE = _titles()
        USED.clear()
        trips.clear()
        busy = [x for x in BEFORE if any(w in x.lower() for w in task.get("apps", ()))]
        if busy:
            print(f"SKIP {task['name']:18} already open: {busy}")
            continue
        if "apps" in task:
            BOX.mkdir()
            for name in task.get("files", ()):
                (BOX / name).write_text(name, encoding="utf-8")
        ORDERS.clear()
        os.environ["JARVIS_WEB_MODE"] = "ego" if "web" in task else "own"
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
            answer = brain.ask([{"role": "user", "content": task["say"]}], on_event=on_event, confirm=confirm, voice=False,
                               mode=args.mode)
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
        rows.append({"name": task["name"], "ok": ok, "wall": round(wall, 1), "trips": len(trips), "calls": len(USED), "answer": answer[:300],
                     "asked": list(asked), "tools": list(USED), "windows_left_open": left})
        print(f"{'PASS' if ok else 'FAIL'} {task['name']:18} {wall:6.1f}s trips={len(trips):2} calls={len(USED):2} left_open={left} | {answer[:110]!r}")
        if asked:
            print("     asked:", asked)
        if "notepad" in task.get("apps", ()) and not any("notepad" in x.lower() and x != "Untitled - Notepad" for x in left):
            _forget_tabs()
        if "web" in task:
            try:
                web.run([{"do": "open", "url": "about:blank"}])  # our own tab: no video goes on playing
                web.release()
            except Exception:
                pass
        if "apps" in task:
            _close_ours(left)
        if BOX.exists():  # ours; the picture is kept to look at
            if (BOX / "scenery.png").exists():
                shutil.copy(BOX / "scenery.png", Path("tmp") / f"scenery_{args.mode}_{len(rows)}.png")
            shutil.rmtree(BOX)
        if "apps" in task and any(w in x.lower() for x in _titles() - BEFORE for w in ("paint", "notepad", "calculator", "cu_check")):
            print("     stopped: close these test windows before the next run")
            break
    print(f"passed {sum(r['ok'] for r in rows)}/{len(rows)}")
    router.open_stream = open_stream
    out = Path("tmp") / f"real_desktop_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print("saved", out)
    if TEST_FILE.exists():
        TEST_FILE.unlink()  # remove our test file again


if __name__ == "__main__":
    sys.exit(main())
