"""WhatsApp, through the desktop app already signed in on this laptop.

Who may be contacted is decided here, in code, never by the model:
  - the owner's own second number (config.WHATSAPP_SELF) - always allowed;
  - anyone else - only when the user's own words in this request name them,
    and only after a spoken yes (the message read back, or summed up if long);
  - from a background job - only the owner.
Every send opens the chat, then checks the chat header names exactly that
contact before typing; afterwards it checks the message is in the chat.
"""

import ctypes
import re
import threading
import time

from . import config

LOCK = threading.RLock()  # one WhatsApp action at a time (sending, calling, reading the chat)
_CALL_WORDS = ("call", "ring", "phone", "dial", "video")
_SEND_WORDS = ("message", "text", "whatsapp", "send", "tell", "msg", "write", "reply", "share", "forward")


def owner() -> str:
    return (config.WHATSAPP_SELF or "").strip()


def _norm(name: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (name or "").lower()).split())


def is_owner(name: str) -> bool:
    return bool(owner()) and _norm(name) == _norm(owner())


_SELF_RE = re.compile(r"\b(?:me|myself|my (?:second |other )?number|my phone|mine)\b", re.I)


def resolve(to: str) -> str:
    """'me' / 'my number' / the owner's name -> the owner's contact; anyone else as given."""
    t = (to or "").strip()
    if not t or _SELF_RE.fullmatch(t) or is_owner(t):
        return owner()
    return t


def _named_by_user(name: str, user_text: str) -> bool:
    """Did the user's own words name this person? Every word of the name the user
    gave must be there ('message Ahmed' allows 'Ahmed', not 'Ahmed Khan' they never said)."""
    said = set(_norm(user_text).split())
    words = _norm(name).split()
    return bool(words) and all(w in said for w in words)


def short_version(text: str, limit: int = 25) -> str:
    """The message as it will be read back: whole when short, else its start and length."""
    words = (text or "").split()
    if len(words) <= limit:
        return " ".join(words)
    first = re.split(r"(?<=[.!?])\s", " ".join(words))[0]
    first = " ".join(first.split()[:limit])
    return f"a {len(words)}-word message starting: {first}..."


def decide(args: dict, user_text: str, background: bool = False) -> tuple:
    """('allow' | 'confirm' | 'block', reason) for one WhatsApp action."""
    action = str(args.get("action", "")).lower()
    if action not in ("message", "file", "call"):
        return "block", "action must be message, file or call"
    if not owner():
        return "block", "the owner's own WhatsApp contact is not set (WHATSAPP_SELF)"
    to = resolve(str(args.get("to", "")))
    if is_owner(to):
        return "allow", ""
    if background:
        return "block", f"a background job may only contact the owner, not {to!r}"
    words = set(_norm(user_text).split())
    asked = _CALL_WORDS if action == "call" else _SEND_WORDS
    if not _named_by_user(to, user_text) or not any(w in words for w in asked):
        return "block", (f"the user did not ask to {'call' if action == 'call' else 'message'} {to!r} - "
                         "only the owner's own number may be contacted without being asked. Do not try another way.")
    return "confirm", f"whatsapp {action} to {to}"


def question(args: dict) -> str:
    """The spoken yes/no question for contacting someone other than the owner."""
    action = str(args.get("action", "")).lower()
    to = resolve(str(args.get("to", "")))
    if action == "call":
        return f"Should I {'video ' if args.get('video') else ''}call {to} on WhatsApp?"
    if action == "file":
        import os
        return f"Should I send {os.path.basename(str(args.get('path', '')))} to {to} on WhatsApp?"
    return f"Should I send {to}: {short_version(str(args.get('text', '')))}?"


# ------------------------------------------------------------------ the app
def _under_test() -> bool:
    """Test, benchmark and evaluation scripts never touch the real WhatsApp."""
    import os
    import sys
    script = os.path.basename(sys.argv[0] if sys.argv else "").lower()
    return bool(os.environ.get("JARVIS_NO_WHATSAPP")) or script.startswith(("test_", "bench_", "eval_", "real_desktop"))


def find_window():
    """WhatsApp's own main window, found by its program - never another window whose
    title happens to contain "WhatsApp" (a browser tab, a document)."""
    import psutil
    import uiautomation as auto
    for t in auto.GetRootControl().GetChildren():
        try:
            if t.ClassName == "WinUIDesktopWin32WindowClass" and "whatsapp" in (t.Name or "").lower() \
                    and psutil.Process(t.ProcessId).name().lower().startswith("whatsapp"):
                return t
        except Exception:
            continue
    return None


def _app():
    from . import desktop
    if _under_test():
        raise RuntimeError("WhatsApp is off-limits during tests - nothing was sent")
    w = find_window()
    if w is None:
        desktop.open_app("WhatsApp")
        for _ in range(20):
            time.sleep(0.5)
            w = find_window()
            if w is not None:
                break
    if w is None:
        raise RuntimeError("WhatsApp is not open and could not be started")
    return w  # never brought to the front: run() works on it off-screen


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMin", ctypes.c_long * 2), ("ptMax", ctypes.c_long * 2), ("rcNormal", ctypes.c_long * 4)]


def _to_front(hwnd) -> bool:
    """Give a window the keyboard. Windows may refuse when nobody is using the computer,
    so it is retried, then done by joining the current foreground thread's input."""
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    if not hwnd or not u.IsWindow(hwnd):
        return False
    for attempt in range(3):
        u.keybd_event(0x12, 0, 0, 0)  # an ALT tap lets this process hand the foreground over
        u.keybd_event(0x12, 0, 2, 0)
        u.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        if u.GetForegroundWindow() == hwnd:
            return True
        try:
            u.SwitchToThisWindow(hwnd, True)  # what Alt+Tab uses; often allowed when SetForegroundWindow is not
            time.sleep(0.15)
            if u.GetForegroundWindow() == hwnd:
                return True
        except Exception:
            pass
        fg_thread = u.GetWindowThreadProcessId(u.GetForegroundWindow(), None)
        me = k.GetCurrentThreadId()
        if fg_thread and fg_thread != me and u.AttachThreadInput(me, fg_thread, True):
            try:
                u.BringWindowToTop(hwnd)
                u.SetForegroundWindow(hwnd)
            finally:
                u.AttachThreadInput(me, fg_thread, False)
            time.sleep(0.15)
            if u.GetForegroundWindow() == hwnd:
                return True
    return u.GetForegroundWindow() == hwnd


# ------------------------------------------------------------ parking off-screen
# WhatsApp does not update while minimized, and minimizing/restoring it shows on screen.
# So Jarvis parks it OPEN just past the right edge of the screens: it keeps the chat up
# to date, Jarvis reads it with no window changes, and the keyboard is borrowed for a
# second only to send. The moment the user takes WhatsApp (clicks it, Alt+Tab, taskbar),
# it comes back on screen and Jarvis stops touching it until they minimize it or leave it
# for USER_TIMEOUT seconds; sends made meanwhile wait in a queue.
PARK = {"parked": False, "user": False, "placement": None, "acting_until": 0.0, "away_since": 0.0}
PENDING: list = []  # sends waiting while the user has WhatsApp
USER_TIMEOUT = 300


def _park_file():
    return config.ROOT / "tmp" / "wa_parked.json"


class _ANIMATIONINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("iMinAnimate", ctypes.c_int)]


class _NoAnimation:
    """Windows' minimize/restore animation off for a moment (not saved: back right after)."""

    def __enter__(self):
        u = ctypes.windll.user32
        self.info = _ANIMATIONINFO(ctypes.sizeof(_ANIMATIONINFO), 0)
        u.SystemParametersInfoW(0x0048, self.info.cbSize, ctypes.byref(self.info), 0)  # SPI_GETANIMATION
        self.was = self.info.iMinAnimate
        if self.was:
            off = _ANIMATIONINFO(ctypes.sizeof(_ANIMATIONINFO), 0)
            u.SystemParametersInfoW(0x0049, off.cbSize, ctypes.byref(off), 0)  # SPI_SETANIMATION, not saved
        return self

    def __exit__(self, *exc):
        if self.was:
            on = _ANIMATIONINFO(ctypes.sizeof(_ANIMATIONINFO), self.was)
            ctypes.windll.user32.SystemParametersInfoW(0x0049, on.cbSize, ctypes.byref(on), 0)
        return False


def _rect(h):
    from ctypes import wintypes
    r = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(h, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def _screens_right() -> int:
    """The right edge of ALL displays together (two side by side: past the second one)."""
    u = ctypes.windll.user32
    return u.GetSystemMetrics(76) + u.GetSystemMetrics(78)  # SM_XVIRTUALSCREEN + SM_CXVIRTUALSCREEN


def on_no_monitor(rect) -> bool:
    """True when the rectangle touches none of the displays (any number, any layout)."""
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.MonitorFromRect.restype = ctypes.c_void_p
    r = wintypes.RECT(*rect)
    return not u.MonitorFromRect(ctypes.byref(r), 0)  # MONITOR_DEFAULTTONULL


def is_parked(h) -> bool:
    u = ctypes.windll.user32
    return bool(u.IsWindow(h)) and not u.IsIconic(h) and on_no_monitor(_rect(h))


def _save_placement(h) -> None:
    import json
    u = ctypes.windll.user32
    pl = _WINDOWPLACEMENT()
    pl.length = ctypes.sizeof(_WINDOWPLACEMENT)
    u.GetWindowPlacement(h, ctypes.byref(pl))
    PARK["placement"] = {"showCmd": pl.showCmd, "rc": list(pl.rcNormal)}
    try:
        _park_file().parent.mkdir(exist_ok=True)
        _park_file().write_text(json.dumps(PARK["placement"]), encoding="utf-8")
    except OSError:
        pass


def _top_other_window(h):
    """The top visible window on the screens that is not WhatsApp (where the keyboard belongs)."""
    u = ctypes.windll.user32
    cur = u.GetTopWindow(None)
    while cur:
        if cur != h and u.IsWindowVisible(cur) and not u.IsIconic(cur) and u.GetWindowTextLengthW(cur) > 0 \
                and not (u.GetWindowLongW(cur, -20) & 0x80) and not on_no_monitor(_rect(cur)):  # not a tool window
            return cur
        cur = u.GetWindow(cur, 2)  # GW_HWNDNEXT
    return u.FindWindowW("Shell_TrayWnd", None)


def park(w) -> bool:
    """Put WhatsApp open, off-screen, without showing it. False when the user has it.
    WhatsApp never keeps the keyboard afterwards (a minimized window can still be the
    'active' one; restored off-screen it would swallow the user's typing)."""
    if PARK["user"]:
        return False
    h = w.NativeWindowHandle
    u = ctypes.windll.user32
    PARK["acting_until"] = max(PARK["acting_until"], time.time() + 2.0)  # Jarvis's own doing, not the user
    if is_parked(h):
        PARK["parked"] = True
        if u.GetForegroundWindow() == h and not PARK.get("borrowing"):
            _to_front(_top_other_window(h))
        return True
    if PARK["placement"] is None:
        _save_placement(h)
    rc = PARK["placement"]["rc"]
    width, height = max(900, rc[2] - rc[0]), max(700, rc[3] - rc[1])
    with _NoAnimation():
        if u.IsIconic(h):
            u.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE: open, not in front
        elif u.IsZoomed(h):
            u.ShowWindow(h, 4)
        u.SetWindowPos(h, 1, _screens_right() + 200, 0, width, height, 0x0010)  # bottom of the stack, no activate
    time.sleep(0.4)
    if u.GetForegroundWindow() == h and not PARK.get("borrowing"):
        _to_front(_top_other_window(h))
    PARK["acting_until"] = time.time() + 2.0
    PARK["parked"] = is_parked(h)
    return PARK["parked"]


def unpark(w, minimize: bool) -> None:
    """Back exactly where the user had it (minimized if they had it minimized)."""
    h = w.NativeWindowHandle
    u = ctypes.windll.user32
    saved = PARK["placement"]
    PARK["parked"] = False
    if not saved:
        return
    pl = _WINDOWPLACEMENT()
    pl.length = ctypes.sizeof(_WINDOWPLACEMENT)
    u.GetWindowPlacement(h, ctypes.byref(pl))
    for i in range(4):
        pl.rcNormal[i] = saved["rc"][i]
    pl.flags = 0
    if minimize:
        pl.showCmd = 7  # SW_SHOWMINNOACTIVE
    elif saved["showCmd"] == 3:
        pl.showCmd = 3  # it was maximized
    else:
        pl.showCmd = 5 if u.GetForegroundWindow() == h else 4  # SW_SHOW / SW_SHOWNOACTIVATE
    with _NoAnimation():
        u.SetWindowPlacement(h, ctypes.byref(pl))
    try:
        _park_file().unlink()
    except OSError:
        pass


def recover() -> None:
    """Jarvis stopped while WhatsApp was parked (crash, closed terminal): put it back."""
    import json
    try:
        saved = json.loads(_park_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    w = find_window()
    if w is not None and is_parked(w.NativeWindowHandle):
        PARK["placement"] = saved
        unpark(w, minimize=saved.get("showCmd") in (2, 6, 7))
    else:
        try:
            _park_file().unlink()
        except OSError:
            pass


def control_step(state: dict, in_front: bool, minimized: bool, idle: float, now: float) -> str:
    """Who has WhatsApp now: 'user' or 'jarvis'. Pure decision (the watcher acts on it):
    the user takes it by bringing it to the front themselves (input after Jarvis's own
    last action); they give it back by minimizing it or leaving it for USER_TIMEOUT."""
    if state["user"]:
        if minimized:
            state["user"], state["away_since"] = False, 0.0
            return "jarvis"
        if in_front:
            state["away_since"] = 0.0
        elif not state["away_since"]:
            state["away_since"] = now
        elif now - state["away_since"] >= USER_TIMEOUT:
            state["user"], state["away_since"] = False, 0.0
            return "jarvis"
        return "user"
    acted_ago = now - state["acting_until"]
    if in_front and not minimized and acted_ago > 0 and idle < min(3.0, acted_ago):
        state["user"], state["away_since"] = True, 0.0
        return "user"
    return "jarvis"


def watch_control(w) -> str:
    """Called about once a second by the chat watcher."""
    u = ctypes.windll.user32
    h = w.NativeWindowHandle
    before = PARK["user"]
    who = control_step(PARK, u.GetForegroundWindow() == h, bool(u.IsIconic(h)), idle_seconds(), time.time())
    if who == "user" and not before:
        print("  [whatsapp] you took WhatsApp - Jarvis stops using it until you minimize it or leave it")
        if is_parked(h):
            unpark(w, minimize=False)  # straight onto the screen, where they expect it
    elif who == "jarvis" and before:
        PARK["placement"] = None  # their new layout is the one to come back to
        park(w)
        flush_pending()
    return who


def flush_pending() -> None:
    while PENDING and not PARK["user"]:
        args = PENDING.pop(0)
        print(f"  [whatsapp] sending what waited: {run(args)[:120]}")


class _Hidden:
    """WhatsApp (parked off-screen) takes the keys for a moment; then the keyboard goes back
    to the user's window. Waits until the user is not typing, so no keystroke of theirs
    lands in a message."""

    def __init__(self, w):
        self.w, self.h = w, w.NativeWindowHandle

    def __enter__(self):
        from . import desktop
        u = ctypes.windll.user32
        for _ in range(40):  # up to ~8 s for a pause in the user's typing
            if idle_seconds() >= 0.8:
                break
            time.sleep(0.2)
        PARK["acting_until"] = time.time() + 60  # Jarvis's own focus change is not the user taking WhatsApp
        self.prev = u.GetForegroundWindow()
        if self.prev == self.h:  # a stale 'active' WhatsApp: the keyboard goes back to the real top window
            self.prev = _top_other_window(self.h)
        if not park(self.w):
            raise RuntimeError("could not keep WhatsApp out of sight - nothing was sent")
        PARK["borrowing"] = True
        if not _to_front(self.h):
            PARK["borrowing"] = False
            raise RuntimeError("Windows did not let WhatsApp have the keyboard, so nothing was typed or sent")
        desktop.invalidate()
        return self

    def __exit__(self, *exc):
        PARK["borrowing"] = False
        if not (self.prev and _to_front(self.prev)):
            _to_front(_top_other_window(self.h))  # never leave the keyboard in the hidden WhatsApp
        PARK["acting_until"] = time.time() + 1.5
        return False


def _find(root, test, depth: int = 32):
    """First control under root for which test(control) is true (breadth first)."""
    level = [root]
    for _ in range(depth):
        nxt = []
        for c in level:
            try:
                kids = c.GetChildren()
            except Exception:
                continue
            for k in kids:
                try:
                    if test(k):
                        return k
                except Exception:
                    pass
                nxt.append(k)
        if not nxt:
            return None
        level = nxt
    return None


def _find_all(root, test, depth: int = 32, limit: int = 200) -> list:
    out, level = [], [root]
    for _ in range(depth):
        nxt = []
        for c in level:
            try:
                kids = c.GetChildren()
            except Exception:
                continue
            for k in kids:
                try:
                    if test(k):
                        out.append(k)
                        if len(out) >= limit:
                            return out
                except Exception:
                    pass
                nxt.append(k)
        if not nxt:
            break
        level = nxt
    return out


_HEADER_RE = re.compile(r"^(?:Contact|Group|Business) info (.+?)\s*$")


def current_chat(w) -> str:
    """The name in the open chat's header, or ''."""
    head = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and bool(_HEADER_RE.match(c.Name or "")))
    return _HEADER_RE.match(head.Name).group(1) if head else ""


def reset_uia() -> None:
    """Windows accessibility answered 'element not available' and stays that way in this
    process (a fresh process reads fine): drop the shared client so the next call builds a new one."""
    try:
        import uiautomation
        uiautomation.uiautomation._AutomationClient._instance = None
    except Exception:
        pass
    from . import desktop
    desktop.invalidate()


def stale_error(exc: Exception) -> bool:
    return "-2147220991" in str(exc) or "ElementNotAvailable" in type(exc).__name__ or "COMError" in type(exc).__name__


def _value(ctrl) -> str:
    import uiautomation as auto
    try:
        return ctrl.GetPattern(auto.PatternId.ValuePattern).Value or ""
    except Exception:
        return ""


def _set_value(ctrl, text: str) -> None:
    import uiautomation as auto
    ctrl.GetPattern(auto.PatternId.ValuePattern).SetValue(text)


def _wa_pid() -> int:
    w = find_window()
    return int(getattr(w, "ProcessId", 0) or 0) if w is not None else 0


def _is_whatsapp_process(pid: int) -> bool:
    """WhatsApp itself or one of its own child processes (its chat runs in a web-engine
    child, msedgewebview2.exe - the same program name other apps use, so the parent counts)."""
    import psutil
    wa = _wa_pid()
    if not pid or not wa:
        return False
    try:
        p = psutil.Process(pid)
        for _ in range(4):
            if p.pid == wa:
                return True
            p = p.parent()
            if p is None:
                return False
    except Exception:
        return False
    return False


def _keys_ok(expect=None) -> bool:
    """May Jarvis press keys now? Only when the window in front belongs to WhatsApp (its
    main window or its own file dialog) and, if given, the cursor is in that very control.
    Otherwise the keys would land in the user's window - select-all + delete there would
    wipe their work."""
    import uiautomation as auto
    u = ctypes.windll.user32
    pid = ctypes.c_ulong(0)
    u.GetWindowThreadProcessId(u.GetForegroundWindow(), ctypes.byref(pid))
    if not _is_whatsapp_process(pid.value):
        return False
    if expect is None:
        return True
    try:
        focused = auto.GetFocusedControl()
        return focused is not None and tuple(focused.GetRuntimeId()) == tuple(expect.GetRuntimeId())
    except Exception:
        return False


def _keys(combo: str, expect=None) -> None:
    from . import desktop
    for _ in range(4):
        if not _keys_ok(expect):
            raise RuntimeError("WhatsApp did not have the keyboard, so no keys were pressed - nothing was sent")
        out = desktop.press_keys(combo)
        if not out.startswith("ERROR"):
            return
        time.sleep(0.5)  # "you are typing right now": wait for a pause, then check the focus again
    raise RuntimeError(f"could not press {combo} ({out[:60]}) - nothing was sent")


def _paste(text: str, expect=None) -> None:
    from . import desktop
    if not _keys_ok(expect):
        raise RuntimeError("WhatsApp did not have the keyboard, so nothing was typed - nothing was sent")
    out = desktop.type_text(text, force=True)
    if out.startswith("ERROR"):
        raise RuntimeError(f"could not type the message ({out[:80]}) - nothing was sent")


def _click(ctrl) -> None:
    """Press a control without the mouse (the window may be off-screen, where a mouse
    click would land on something else): Invoke, select, or focus it and press Enter."""
    import uiautomation as auto
    for pid, act in ((auto.PatternId.InvokePattern, "Invoke"), (auto.PatternId.TogglePattern, "Toggle"),
                     (auto.PatternId.SelectionItemPattern, "Select"),
                     (auto.PatternId.LegacyIAccessiblePattern, "DoDefaultAction")):
        try:
            pat = ctrl.GetPattern(pid)
            if pat:
                getattr(pat, act)()
                return
        except Exception:
            continue
    ctrl.SetFocus()
    time.sleep(0.1)
    _keys("enter", expect=ctrl)


def _press(ctrl) -> None:
    """For controls that react only to a real press (menus): focus + Enter, never the mouse."""
    ctrl.SetFocus()
    time.sleep(0.15)
    _keys("enter", expect=ctrl)


def open_chat(name: str):
    """Open the chat with exactly this contact. Returns the window; raises when the
    contact is missing, ambiguous, or the opened chat is someone else's."""
    w = _app()
    if _norm(current_chat(w)) == _norm(name):
        return w
    # settings, calls or status may be showing (the chat list's search box can still be found
    # behind them, and the chat then never opens): go to the chat list first
    chats = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == "Chats", depth=40)
    if chats is not None:
        _click(chats)
        time.sleep(1.0)
    box = _find(w, lambda c: c.ControlTypeName == "EditControl" and (c.Name or "").startswith("Search or start"))
    if box is None:
        raise RuntimeError("could not find WhatsApp's search box")
    _set_value(box, name)
    time.sleep(1.5)
    # chat rows read "<name> <time or date> <last message>"; message hits start with another chat's name
    row_re = re.compile(r"^" + re.escape(name) + r"\s+(?:\d{1,2}:\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|yesterday|"
                        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
    rows = _find_all(w, lambda c: c.ControlTypeName in ("DataItemControl", "ListItemControl")
                     and bool(row_re.match(c.Name or "")))
    if not rows:
        _set_value(box, "")
        raise RuntimeError(f"no WhatsApp chat named exactly {name!r}")
    _click(rows[0])
    time.sleep(1.0)
    _set_value(box, "")
    got = current_chat(w)
    if _norm(got) != _norm(name):
        raise RuntimeError(f"opened the chat of {got!r}, not {name!r} - nothing was sent")
    return w


def _message_box(w, name: str):
    box = _find(w, lambda c: c.ControlTypeName == "EditControl" and (c.Name or "").startswith("Type a message"))
    if box is None:
        raise RuntimeError("could not find the message box")
    if _norm((box.Name or "")[len("Type a message to "):]) != _norm(name):
        raise RuntimeError(f"the message box is for {box.Name!r}, not {name!r} - nothing was sent")
    return box


def _fill_box(box, text: str) -> bool:
    """Clear the message box and paste the text; True only when the box then holds it."""
    want = _norm(text)[:40]
    for _ in range(2):
        try:
            box.SetFocus()
        except Exception:
            pass
        time.sleep(0.3)
        _keys("ctrl+a", expect=box)  # every key only when the cursor is in WhatsApp's own box
        _keys("delete", expect=box)
        _paste(text, expect=box)  # pasted: new lines stay inside the message
        time.sleep(0.4)
        if want and want in _norm(_value(box)):
            return True
    try:
        box.SetFocus()
        _keys("ctrl+a", expect=box)
        _keys("delete", expect=box)
    except Exception:
        pass
    return False


def send_message(name: str, text: str) -> str:
    import uiautomation as auto
    text = (text or "").strip()
    if not text:
        return "ERROR[BAD_ARGS]: the message is empty"
    w = open_chat(name)
    if not _discard_preview(w):
        return "ERROR[NOT_SENT]: a file preview is open and would not close - nothing was sent"
    box = _message_box(w, name)
    if not _fill_box(box, text):
        return "ERROR[NOT_SENT]: the message did not land in the message box - cleared it, nothing was sent"
    if _norm(current_chat(w)) != _norm(name):  # last check right before Send
        return "ERROR[NOT_SENT]: the chat changed before sending - nothing was sent"
    send_btn = _text_send_button(w)
    if send_btn is not None:
        send_btn.GetPattern(auto.PatternId.InvokePattern).Invoke()  # the Send button itself: no key needed
    else:
        _keys("enter", expect=box)
    time.sleep(1.5)
    if _norm(text)[:40] in _norm(_value(box)):
        return f"ERROR[UNCONFIRMED]: pressed Send in the chat with {name}, but the message is still in the box"
    start = _norm(text)[:30]
    seen = _find(w, lambda c: start in _norm(c.Name or "") and c.ControlTypeName != "EditControl", depth=80)
    how = "it is in the chat" if seen else "the message box emptied after Send"
    return f"sent to {name} on WhatsApp ({how}): {short_version(text)}"


_SEND_BTN_RE = re.compile(r"^send(?: \d+ selected)?$", re.I)


def _send_button(w):
    """The Send button of an open FILE PREVIEW ("Send 1 selected", or "Send" next to "Remove
    attachment"). A plain "Send" alone only means text is waiting in the message box."""
    btn = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and bool(_SEND_BTN_RE.match((c.Name or "").strip())), depth=80)
    if btn is None:
        return None
    if re.match(r"^send \d+ selected$", (btn.Name or "").strip(), re.I):
        return btn
    rm = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") in ("Remove attachment", "Add file"), depth=80)
    return btn if rm is not None else None


def _text_send_button(w):
    return _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "").strip().lower() == "send", depth=80)


def _discard_preview(w) -> bool:
    """Close a file preview left open; True when none is open afterwards."""
    for _ in range(6):
        if _send_button(w) is None:
            return True
        rm = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == "Remove attachment", depth=80)
        if rm is None:
            return False
        _click(rm)
        time.sleep(0.6)
    return _send_button(w) is None


def _pick_file(w, path: str) -> str:
    """Attach -> Document -> Windows' Open dialog -> the file. '' when the dialog took it."""
    import uiautomation as auto
    att = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == "Attach", depth=80)
    if att is None:
        return "ERROR[NOT_SENT]: no Attach button - nothing was sent"
    try:  # opens the menu without the keyboard (the window is parked off-screen)
        att.GetPattern(auto.PatternId.ExpandCollapsePattern).Expand()
    except Exception:
        _press(att)
    doc = None
    for _ in range(8):
        time.sleep(0.3)
        doc = _find(w, lambda c: c.ControlTypeName == "MenuItemControl" and (c.Name or "") == "Document", depth=80)
        if doc is not None:
            break
    if doc is None:
        return "ERROR[NOT_SENT]: the Attach menu did not open - nothing was sent"
    _click(doc)  # Invoke / select first; keys only if WhatsApp truly has the keyboard
    dlg = auto.WindowControl(searchDepth=3, ClassName="#32770", Name="Open")
    if not dlg.Exists(5):
        return "ERROR[NOT_SENT]: the file picker did not open - nothing was sent"
    def cancel():
        try:
            dlg.ButtonControl(Name="Cancel").GetPattern(auto.PatternId.InvokePattern).Invoke()
        except Exception:
            pass

    box = dlg.EditControl(Name="File name:")
    if not box.Exists(2):
        cancel()
        return "ERROR[NOT_SENT]: no file name box in the picker - nothing was sent"
    _set_value(box, path)
    time.sleep(0.2)
    if _value(box) != path:
        cancel()
        return "ERROR[NOT_SENT]: could not enter the file path - nothing was sent"
    btn = dlg.SplitButtonControl(AutomationId="1")  # "Open" is a split button in this dialog
    if not btn.Exists(1):
        btn = dlg.ButtonControl(AutomationId="1")
    if not btn.Exists(1):
        cancel()
        return "ERROR[NOT_SENT]: no Open button in the picker - nothing was sent"
    btn.GetPattern(auto.PatternId.InvokePattern).Invoke()
    for _ in range(10):
        time.sleep(0.3)
        if not dlg.Exists(0):
            return ""
    cancel()
    return "ERROR[NOT_SENT]: the file picker did not accept the file - nothing was sent"


def send_file(name: str, path: str, caption: str = "") -> str:
    import os
    path = os.path.abspath(os.path.expanduser(str(path or "")))
    if not os.path.isfile(path):
        return f"ERROR[NOT_FOUND]: no file at {path}"
    base = os.path.basename(path)
    w = open_chat(name)
    if not _discard_preview(w):
        return "ERROR[NOT_SENT]: an earlier file preview is still open and would not close - nothing was sent"
    _message_box(w, name)  # the chat's own box: the right chat is open
    err = _pick_file(w, path)
    if err:
        return err
    send = None
    for _ in range(12):  # the preview takes a moment to open
        time.sleep(0.5)
        send = _send_button(w)
        if send is not None:
            break
    if send is None:
        return "ERROR[NOT_SENT]: the file preview did not open - nothing was sent"
    items = _find_all(w, lambda c: re.match(r"^Open document, .+, item \d+ of \d+$", c.Name or "") is not None, depth=80)
    names = {re.match(r"^Open document, (.+), item \d+ of (\d+)$", c.Name).group(1) for c in items}
    counts = {re.match(r"^Open document, .+, item \d+ of (\d+)$", c.Name).group(1) for c in items}
    if names and (names != {base} or counts != {"1"}):
        _discard_preview(w)
        return f"ERROR[NOT_SENT]: the preview held {sorted(names)}, not just {base} - discarded it, nothing was sent"
    if not names and _find(w, lambda c: c.ControlTypeName == "TextControl" and (c.Name or "") == base, depth=80) is None:
        _discard_preview(w)
        return f"ERROR[NOT_SENT]: could not see {base} in the preview - discarded it, nothing was sent"
    if caption:
        _paste(caption)
    if _norm(current_chat(w)) != _norm(name):
        _discard_preview(w)
        return "ERROR[NOT_SENT]: the chat changed before sending - nothing was sent"
    _click(send)
    time.sleep(2.0)
    if _send_button(w) is not None:
        return f"ERROR[UNCONFIRMED]: pressed Send for {base}, but the preview is still open"
    seen = _find(w, lambda c: base.lower()[:40] in (c.Name or "").lower() and c.ControlTypeName != "EditControl", depth=80)
    return f"sent {base} to {name} on WhatsApp" + ("" if seen else " (the preview closed after Send)")


def _hide_call_windows(w) -> None:
    """The call's own window ("Voice call") stays out of sight (minimized); the call goes on."""
    from . import wa_call
    for _ in range(6):
        wa_call.hide_call_windows()
        time.sleep(0.25)


def _call_window() -> bool:
    """A call window of WhatsApp's own is open."""
    from . import wa_call
    return wa_call.call_active()


def call(name: str, video: bool = False) -> str:
    w = open_chat(name)
    label = "Video call" if video else "Voice call"
    btn = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == label)
    if btn is None:
        return f"ERROR[NOT_FOUND]: no {label} button in the chat with {name}"
    if _norm(current_chat(w)) != _norm(name):
        return "ERROR[NOT_SENT]: the chat changed before calling - no call was made"
    _click(btn)  # Invoke: what placed the live test call
    live = None
    for _ in range(12):  # the call shows up in the chat ("Voice call In call") and as a second window
        time.sleep(0.5)
        live = _find(w, lambda c: c.ControlTypeName == "ButtonControl" and re.match(
            r"^(?:Voice|Video) call (?:In call|Calling|Ringing|Connecting)", c.Name or "") is not None, depth=80)
        if live is not None or _call_window():
            break
    if live is None and not _call_window():
        return f"ERROR[UNCONFIRMED]: pressed {label} for {name}, but no call started"
    _hide_call_windows(w)
    return f"calling {name} on WhatsApp ({'video' if video else 'voice'})"


class _KeepFocus:
    """For steps that need no keyboard (a file, a call): WhatsApp stays parked; if one of its
    windows (the file dialog) takes the focus anyway, it goes straight back to the user."""

    def __init__(self, w):
        self.w, self.h = w, w.NativeWindowHandle

    def __enter__(self):
        u = ctypes.windll.user32
        PARK["acting_until"] = time.time() + 60
        self.prev = u.GetForegroundWindow()
        if self.prev == self.h:
            self.prev = _top_other_window(self.h)
        if not park(self.w):
            raise RuntimeError("could not keep WhatsApp out of sight - nothing was sent")
        return self

    def __exit__(self, *exc):
        u = ctypes.windll.user32
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(u.GetForegroundWindow(), ctypes.byref(pid))
        if _is_whatsapp_process(pid.value):  # a WhatsApp window took the keyboard: hand it back
            if not (self.prev and _to_front(self.prev)):
                _to_front(_top_other_window(self.h))
        PARK["acting_until"] = time.time() + 1.5
        return False


SENT_PATHS: set = set()  # files sent in the current job (the job's own end never sends them twice)


def _do(action: str, to: str, args: dict) -> str:
    import os
    w = _app()
    if action == "message":
        with LOCK, _Hidden(w):  # typing needs the keyboard for a moment (every key checked)
            return send_message(to, str(args.get("text", "")))
    with LOCK, _KeepFocus(w):  # a file or a call: no keyboard at all
        if action == "call":
            return call(to, bool(args.get("video")))
        out = send_file(to, str(args.get("path", "")))
    if out.startswith("sent "):
        SENT_PATHS.add(os.path.normcase(os.path.abspath(str(args.get("path", "")))))
        caption = str(args.get("text", "") or "").strip()
        if caption:  # the words go as their own message right after the file
            with LOCK, _Hidden(w):
                more = send_message(to, caption)
            out += "" if more.startswith("sent") else f" (the note with it did not go: {more[:80]})"
    return out


def run(args: dict) -> str:
    """The whatsapp tool. The guard (decide) has already allowed or been approved."""
    action = str(args.get("action", "")).lower()
    to = resolve(str(args.get("to", "")))
    if action not in ("message", "file", "call"):
        return "ERROR[BAD_ARGS]: action must be message, file or call"
    if PARK["user"]:  # the user has WhatsApp right now: Jarvis does not touch it
        PENDING.append(dict(args))
        return (f"queued: the user is using WhatsApp right now, so this {action} to {to} goes out as soon as "
                "they minimize it or leave it")
    for attempt in (1, 2):
        try:
            out = _do(action, to, args)
        except RuntimeError as exc:
            return f"ERROR[WHATSAPP]: {exc}"
        except Exception as exc:
            if attempt == 1 and stale_error(exc):
                reset_uia()  # stale accessibility references: build a fresh client and try once more
                continue
            return f"ERROR[WHATSAPP]: {type(exc).__name__}: {str(exc)[:160]} - check the chat before trying again"
        if attempt == 1 and out.startswith("ERROR[NOT_SENT]: the message did not land"):
            reset_uia()  # the box could not be read back: start fresh once (nothing was sent)
            continue
        return out
    return out


# ------------------------------------------------------- "while you're away"
def idle_seconds() -> float:
    """How long since the last keyboard or mouse input on this PC."""
    class _LII(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    lii = _LII()
    lii.cbSize = ctypes.sizeof(_LII)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    return max(0.0, (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0)


def notify_owner(text: str) -> str:
    """A short message to the owner's own number (job finished or stuck while they were away)."""
    if not owner():
        return "ERROR: WHATSAPP_SELF is not set"
    from . import desktop, safety
    desktop.init_thread()
    out = run({"action": "message", "to": "me", "text": text})
    safety.audit("whatsapp", {"action": "message", "to": owner(), "text": text}, "allow", out)
    return out
