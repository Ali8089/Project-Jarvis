"""The eyes and hands for the desktop.

No screenshots, no coordinates, no model. We ask Windows for its own
machine-readable map of every window (the same map screen readers use),
and we act on controls by name through that map.

    eyes:   list_windows()   read_window("Calculator")
    hands:  invoke("e12")    set_text("e5", "hello")   press_keys("ctrl+s")

Every time a window is read, its controls are numbered e1, e2, ...  The
model refers to a control by that number; we remember which control each
number points at.  IDs belong to ONE snapshot: reading the window again (or
acting on it) invalidates the old ids, so a stale click cannot land on a
control that has since moved.

Performance: the whole window's tree is fetched in ONE UI Automation cache
request (BuildUpdatedCache) instead of one COM round trip per node, and the
result is cached for 15 seconds.  Measured on this machine: 0.47-0.89 s per
read before, 0.03-0.58 s after, and cached reads are instant.
"""

import ctypes
import os
import re
import subprocess
import time

import uiautomation as auto
from uiautomation import uiautomation as _U

from . import cancel, config

# Physical pixels everywhere: UIA rects and SetCursorPos both use them, but a
# DPI-unaware Python process gets virtualised coordinates on a scaled display,
# which is how clicks land in the wrong place at 125%/150% scaling.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

# element id -> (window hwnd, snapshot generation, control object)
_ELEMENTS: dict = {}
_counter = 0
_ELEMENTS_MAX = 3000  # several full window reads; older ids are long stale

# control types worth showing even when they have no name
_INTERESTING = {
    "Edit", "ComboBox", "CheckBox", "RadioButton", "Slider",
    "TabItem", "ListItem", "MenuItem", "TreeItem", "DataItem", "Spinner",
}

# only these types can contain other controls. Skipping the rest saves a
# slow round trip to Windows for every leaf (a button has no children).
_CONTAINERS = {
    "Window", "Pane", "Group", "MenuBar", "Menu", "ToolBar", "List", "Tree",
    "TreeItem", "Tab", "Document", "Custom", "DataGrid", "DataItem",
    "SplitButton", "TitleBar",
}

# ---------------------------------------------------------------- snapshot
# One cached UI Automation call for the whole window.  The old _walk() asked
# Windows for one node at a time; on a Word window that cost 0.9 s and on a
# Chrome page 0.5 s.  BuildUpdatedCache fetches Name / ControlType / Rect /
# IsOffscreen / IsPassword / LocalizedType / Value for every descendant in a
# single call, and the result is reused for 15 s.
_SNAP_PROPS = (30005, 30003, 30001, 30022, 30019, 30004, 30045)
_SNAP_TTL = 15.0
_SNAP_MAX = 700
_SNAP_CACHE: dict = {}   # hwnd -> {"ts", "entries", "tree", "gen"}
_SNAP_GEN: dict = {}     # hwnd -> int (bumped every time the window is re-read)


class _Node:
    __slots__ = ("depth", "ctype", "name", "value", "ctrl", "children")

    def __init__(self, depth, ctype, name, value, ctrl):
        self.depth = depth
        self.ctype = ctype
        self.name = name
        self.value = value
        self.ctrl = ctrl
        self.children = []


def _is_glyph(name: str) -> bool:
    """Icon fonts report their glyphs as private-use characters. Not useful."""
    return bool(name) and all(0xE000 <= ord(c) <= 0xF8FF for c in name)

# friendly key names -> the names SendKeys understands
_SPECIAL = {
    "enter": "Enter", "esc": "Esc", "escape": "Esc", "tab": "Tab",
    "space": "Space", "backspace": "Back", "delete": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "PageUp", "pagedown": "PageDown",
    "insert": "Insert", "printscreen": "Snapshot", "menu": "Apps",
    "win": "Win", "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}


def _register(ctrl, hwnd: int = 0, gen: int = 0) -> str:
    global _counter
    _counter += 1
    eid = f"e{_counter}"
    _ELEMENTS[eid] = (hwnd, gen, ctrl)
    _ELEMENTS.pop(f"e{_counter - _ELEMENTS_MAX}", None)  # only the newest ids are kept
    return eid


def _get(element_id: str):
    item = _ELEMENTS.get(element_id)
    if item is None:
        raise ValueError(f"unknown element {element_id!r}. Read the window again first.")
    hwnd, gen, ctrl = item
    if hwnd and _SNAP_GEN.get(hwnd, gen) != gen:
        raise ValueError(
            f"element {element_id!r} is stale — the screen was read again since. "
            f"Call read_window and use the new id."
        )
    return ctrl


def invalidate(win=None) -> None:
    """Forget cached snapshots (after an action, or when the caller knows better)."""
    try:
        from . import vision as _vision
        _vision.invalidate_cache()
    except Exception:
        pass
    if win is None:
        _SNAP_CACHE.clear()
        for k in list(_SNAP_GEN):
            _SNAP_GEN[k] += 1
        return
    try:
        hwnd = win if isinstance(win, int) else win.NativeWindowHandle
    except Exception:
        return
    _SNAP_CACHE.pop(hwnd, None)
    _SNAP_GEN[hwnd] = _SNAP_GEN.get(hwnd, 0) + 1


def _build_snapshot(win, max_nodes: int = _SNAP_MAX):
    """One COM call -> (entries, tree).  Raises if the cache request fails."""
    iu = _U._AutomationClient.instance().IUIAutomation
    req = iu.CreateCacheRequest()
    for prop in _SNAP_PROPS:
        try:
            req.AddProperty(prop)
        except Exception:
            pass
    req.TreeScope = 7  # element + all descendants
    req.TreeFilter = iu.CreateAndCondition(
        iu.RawViewCondition, iu.CreatePropertyCondition(30022, False)  # on-screen only
    )
    root = win.Element.BuildUpdatedCache(req)
    names = _U.ControlTypeNames
    entries: list = []
    roots: list = []
    stack: list = []
    try:
        kids = root.GetCachedChildren()
    except Exception:
        kids = None
    if kids:
        for i in range(kids.Length - 1, -1, -1):
            stack.append((kids.GetElement(i), 0, roots))
    while stack and len(entries) < max_nodes:
        el, depth, siblings = stack.pop()
        try:
            ctype = names.get(el.CachedControlType, "").replace("Control", "")
            name = el.CachedName or ""
            password = bool(el.CachedIsPassword)
        except Exception:
            continue
        if _is_glyph(name):
            continue
        value = ""
        if ctype == "Edit" and not password:
            try:
                value = el.GetCachedPropertyValue(30045) or ""
                if not isinstance(value, str):
                    value = ""
            except Exception:
                value = ""
        interesting = bool(name) or ctype in _INTERESTING or bool(value)
        node = None
        if interesting:
            ct_int = el.CachedControlType
            ctrl_cls = _U.ControlConstructors.get(ct_int) if hasattr(_U, "ControlConstructors") else None
            try:
                ctrl = ctrl_cls(element=el) if ctrl_cls is not None else auto.Control(element=el)
            except Exception:
                ctrl = auto.Control(element=el)
            node = _Node(depth, ctype, name, value, ctrl)
            entries.append((depth, ctype, name, value, ctrl))
            siblings.append(node)
        child_depth = depth + 1 if interesting else depth
        if child_depth <= 9 and ctype in _CONTAINERS and len(entries) < max_nodes:
            try:
                ck = el.GetCachedChildren()
            except Exception:
                ck = None
            if ck:
                target = node.children if node is not None else siblings
                for i in range(ck.Length - 1, -1, -1):
                    stack.append((ck.GetElement(i), child_depth, target))
    return entries, roots


def _walk(ctrl, depth: int, out: list, budget: list) -> None:
    """Old node-by-node walker, kept as the fallback if a cache request fails."""
    try:
        children = ctrl.GetChildren()
    except Exception:
        return
    for child in children:
        if budget[0] <= 0:
            return
        try:
            ctype = child.ControlTypeName.replace("Control", "")
            name = child.Name or ""
            offscreen = child.IsOffscreen
        except Exception:
            continue
        if offscreen or _is_glyph(name):
            continue

        value = ""
        if ctype == "Edit":
            try:
                if not getattr(child, "IsPassword", False):
                    value = child.GetValuePattern().Value or ""
            except Exception:
                value = ""

        interesting = bool(name) or ctype in _INTERESTING or bool(value)
        child_depth = depth
        if interesting:
            budget[0] -= 1
            out.append((depth, ctype, name, value, child))
            child_depth = depth + 1
        if child_depth <= 9 and ctype in _CONTAINERS:
            _walk(child, child_depth, out, budget)


def _snapshot(win, fresh: bool = False, max_nodes: int = _SNAP_MAX) -> dict:
    """The window's cached tree. Rebuilt when stale or when `fresh` is asked."""
    try:
        hwnd = win.NativeWindowHandle
    except Exception:
        hwnd = 0
    now = time.monotonic()
    hit = _SNAP_CACHE.get(hwnd)
    if hit is not None and not fresh and now - hit["ts"] < _SNAP_TTL:
        return hit
    entries = None
    roots = None
    try:
        entries, roots = _build_snapshot(win, max_nodes)
    except Exception:
        entries = None
    if entries is None:
        out: list = []
        budget = [max_nodes]
        try:
            _walk(win, 0, out, budget)
        except Exception:
            pass
        gen = _SNAP_GEN.get(hwnd, 0) + 1
        _SNAP_GEN[hwnd] = gen
        snap = {"ts": now, "entries": out, "tree": None, "gen": gen}
        _SNAP_CACHE[hwnd] = snap
        return snap
    gen = _SNAP_GEN.get(hwnd, 0) + 1
    _SNAP_GEN[hwnd] = gen
    snap = {"ts": now, "entries": entries, "tree": roots, "gen": gen}
    _SNAP_CACHE[hwnd] = snap
    return snap


def _top_windows():
    return auto.GetRootControl().GetChildren()


def _program(win) -> str:
    """The program a window belongs to, by file name: 'ego', 'chrome', 'notepad' ('' when it cannot be read)."""
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = ctypes.c_void_p
    try:
        p = ctypes.c_void_p(k.OpenProcess(0x1000, False, int(win.ProcessId)))  # QUERY_LIMITED_INFORMATION
        if not p:
            return ""
        path, size = ctypes.create_unicode_buffer(600), ctypes.c_ulong(600)
        done = k.QueryFullProcessImageNameW(p, 0, path, ctypes.byref(size))
        k.CloseHandle(p)
        return os.path.splitext(os.path.basename(path.value))[0].lower() if done else ""
    except Exception:
        return ""


def _find_window(query: str):
    """Find a window by pid, then by TITLE, and only then by window class.

    Class matching last matters: every Chrome/Electron window has class
    Chrome_WidgetWin_1, so searching "chrome" by class picked the first such
    window (the WorkBuddy app) instead of the user's Chrome browser.
    """
    global _IN_SPOTIFY_SCAN
    q = (query or "").strip().lower()
    if not q:
        return None
    children = _top_windows()
    if q.isdigit():
        for w in children:
            try:
                if w.Name and w.ProcessId == int(q):
                    return w
            except Exception:
                continue
    # 1) title contains the query — best match wins, not merely the first:
    #    "chrome" must pick "YouTube - Google Chrome", not a window whose
    #    title happens to mention Chrome ("Open Chrome — DeepSeek Harness").
    title_hits = []
    fg_hwnd = 0
    try:
        fg_hwnd = ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        pass
    browser_query = q in ("chrome", "google chrome")
    for w in children:
        try:
            name = (w.Name or "").lower()
        except Exception:
            continue
        if browser_query:
            # only a real Chrome window: "... - Google Chrome", not any title
            # that happens to mention Chrome
            if not name.endswith("google chrome"):
                continue
        elif not name or q not in name:
            continue
        score = 0
        if name == q:
            score += 100
        elif name.endswith(q) or name.startswith(q):
            score += 50  # "... - Google Chrome"
        if q in name.split():
            score += 20
        if q in ("chrome", "google chrome") and "google chrome" in name:
            score += 30
        if _program(w) == q:
            score += 40  # "ego": Ego itself, not a page or a "Lego" window that has the letters in its title
        # Several windows of the same app tie on title ("... - Google Chrome").
        # Prefer the one already in front, then the topmost in z-order — never
        # an arbitrary one from the middle of the list.
        try:
            if fg_hwnd and w.NativeWindowHandle == fg_hwnd:
                score += 15
        except Exception:
            pass
        title_hits.append((score, w))
    # "ego browser", "the ego window": a program whose title need not say its name
    said = " ".join(x for x in q.split() if x not in ("the", "my", "browser", "window", "app"))
    if said and (not title_hits or max(s for s, _ in title_hits) == 0):
        for w in children:
            try:
                if w.Name and _program(w) == said != "explorer":  # explorer.exe is also the taskbar and the desktop
                    return w
            except Exception:
                continue
    if title_hits:
        title_hits.sort(key=lambda t: -t[0])
        return title_hits[0][1]
    # 2) class contains the query (only if no title matched)
    for w in children:
        try:
            cls = (w.ClassName or "").lower()
            # every Chromium/Electron app has class Chrome_WidgetWin_*, so a
            # partial class match on those says nothing about the app
            if cls and (q == cls or (q in cls and not cls.startswith("chrome_widgetwin"))):
                return w
        except Exception:
            continue
    # 3) "Spotify" also finds the Spotify window whose title is "<Artist> - <Track>"
    #    (Spotify's title almost never says "Spotify", so run_plan/focus_window
    #    on 'Spotify' failed right after a track started playing).
    if "spotify" in q and not _IN_SPOTIFY_SCAN:
        _IN_SPOTIFY_SCAN = True
        try:
            w = _find_spotify_window()
            if w is not None:
                return w
        except Exception:
            pass
        finally:
            _IN_SPOTIFY_SCAN = False
    return None


_IN_SPOTIFY_SCAN = False


def list_windows() -> str:
    """Every open window, one per line: pid, title, class."""
    lines = []
    for w in _top_windows():
        try:
            if w.Name:
                lines.append(f"{w.ProcessId}  {w.Name}  ({w.ClassName})")
        except Exception:
            continue
    return "\n".join(lines) or "(no windows)"


# system surfaces that are never what the user means by a window
_JUNK_TITLES = {"Program Manager", "Windows Input Experience", "Microsoft Text Input Application"}


def window_titles(limit: int = 14) -> str:
    """Titles of the visible top-level windows via Win32 EnumWindows.

    Runs in every turn's prompt.  UIA GetRootControl().GetChildren() cost
    0.6 s per call on a busy desktop (measured); EnumWindows is a few ms.
    """
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    titles: list = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                t = (buf.value or "").strip()
                if t:
                    if t not in _JUNK_TITLES and not t.startswith("_"):
                        titles.append(t[:70])
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(proto(_cb), 0)
    except Exception:
        return ""
    return "; ".join(titles[:limit])


def collect(window: str, max_nodes: int = 120, fresh: bool = False):
    """Find a window and return (window, entries).

    Each entry is (depth, type, name, value, control). read_window turns
    these into text for the model; the reflex layer searches them by name.
    """
    win = _find_window(window)
    if win is None:
        return None, []
    snap = _snapshot(win, fresh=fresh)
    return win, snap["entries"][:max_nodes]


def collect_ctrl(win, max_nodes: int = 120, fresh: bool = False):
    """Same as collect() but for a window object we already hold."""
    try:
        snap = _snapshot(win, fresh=fresh)
    except Exception:
        return []
    return snap["entries"][:max_nodes]


def focus_signature():
    """(type, name, value) of the control that has keyboard focus now, or None."""
    try:
        c = auto.GetFocusedControl()
    except Exception:
        return None
    if c is None:
        return None
    try:
        ctype = (c.ControlTypeName or "").replace("Control", "")
        name = (c.Name or "").strip()
        val = ""
        try:
            vp = c.GetValuePattern()
            if vp is not None:
                val = vp.Value or ""
        except Exception:
            val = ""
        return (ctype, name, val)
    except Exception:
        return None


def focus_info() -> str:
    """Short text: what has keyboard focus right now ('Edit \'Subject\' value=\'\'')."""
    sig = focus_signature()
    if not sig:
        return ""
    ctype, name, val = sig
    out = f"{ctype} {name!r}" if name else ctype
    if val:
        out += f" value={val[:40]!r}"
    return out


def _with_focus(out: str) -> str:
    """Append '-> focused: ...' so the model knows where the next typing lands."""
    if not out or out.startswith("ERROR"):
        return out
    fi = focus_info()
    return f"{out} -> focused: {fi}" if fi else out


def _is_browser(win) -> bool:
    try:
        return (win.ClassName or "").startswith("Chrome_WidgetWin") and \
            re.search(r"google chrome|microsoft edge|new tab", (win.Name or "").lower()) is not None
    except Exception:
        return False


def _page_first(win, entries: list) -> list:
    """For a browser: the address bar, then the PAGE. Chrome's toolbar and
    extension buttons filled the first 45 lines, so the page never showed."""
    if not _is_browser(win):
        return entries
    for i, e in enumerate(entries):
        if e[1] == "Document":
            addr = [x for x in entries[:i] if x[1] == "Edit"][:1]
            return addr + entries[i:]
    return entries


def doc_text(ctrl, limit: int = 2000) -> str:
    """Text inside a document control (Notepad, WordPad...): its value is empty,
    so expect and read_window could not see typed text."""
    try:
        return (ctrl.GetTextPattern().DocumentRange.GetText(limit) or "").replace("\r", "\n").strip()
    except Exception:
        return ""


def read_window(window: str, max_nodes: int = 120) -> str:
    """Return the UI map of one window as text: its named controls and ids."""
    win = _find_window(window)
    if win is None:
        return f"ERROR[NOT_FOUND]: no window matching {window!r}. Try list_windows."
    snap = _snapshot(win)
    entries = _page_first(win, snap["entries"])[:max_nodes]
    gen = snap["gen"]
    hwnd = win.NativeWindowHandle
    lines = []
    fsig = focus_signature()
    marked = False
    for depth, ctype, name, value, child in entries:
        eid = _register(child, hwnd, gen)
        line = "  " * depth + f"{eid}  {ctype}  {name!r}"
        if value:
            line += f"  value={value[:80]!r}"
        elif ctype == "Document" and not _is_browser(win):
            text = doc_text(child, 300)
            if text:
                line += f"  text={text!r}"
        if fsig and not marked and ctype == fsig[0] and (name or "").strip() == fsig[1]:
            line += "  [FOCUSED]"
            marked = True
        lines.append(line)
    body = "\n".join(lines) or "(no readable controls)"
    return f"{win.Name}  (pid {win.ProcessId})\n{body}"


def ground_foreground(max_nodes: int = 30) -> str:
    """A short text map of the window in front right now.

    Called before the model decides, so it does not spend a whole lap asking
    'what is on screen?' first. IDs are live and can be used directly.
    """
    try:
        win = auto.GetForegroundControl()
    except Exception:
        return ""
    if win is None:
        return ""
    try:
        title = win.Name or ""
    except Exception:
        return ""
    if not title:
        return ""
    try:
        snap = _snapshot(win)
    except Exception:
        return ""
    entries = snap["entries"][:max_nodes]
    gen = snap["gen"]
    hwnd = win.NativeWindowHandle
    lines = [f"{title}  (pid {win.ProcessId})"]
    fsig = focus_signature()
    marked = False
    for depth, ctype, name, value, child in entries:
        eid = _register(child, hwnd, gen)
        line = "  " * depth + f"{eid}  {ctype}  {name!r}"
        if value:
            line += f"  value={value[:60]!r}"
        if fsig and not marked and ctype == fsig[0] and (name or "").strip() == fsig[1]:
            line += "  [FOCUSED]"
            marked = True
        lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------- input safety

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


try:
    ctypes.windll.kernel32.GetTickCount.restype = ctypes.c_uint32
except Exception:
    pass

_OWN_INPUT_TS = 0.0


def _idle_ms() -> int:
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
        return (int(ctypes.windll.kernel32.GetTickCount()) - int(info.dwTime)) & 0xFFFFFFFF
    except Exception:
        return 10 ** 9


def _wait_input_gap(quiet_ms: int = 250, max_wait_ms: int = 700) -> bool:
    """Wait for a quiet moment before sending input.

    Returns False when the user is actively typing/clicking right now, so an
    action does not fight the person using the computer. Input we injected
    ourselves a moment ago is not counted against us.
    """
    if time.time() - _OWN_INPUT_TS < 1.0 and _idle_ms() < quiet_ms:
        return True
    deadline = time.time() + max_wait_ms / 1000.0
    while True:
        if _idle_ms() >= quiet_ms:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.03)


def _glide_to(x: int, y: int, duration: float = 0.12) -> None:
    """Move the pointer smoothly instead of teleporting (smoothstep easing)."""
    user32 = ctypes.windll.user32
    pt = ctypes.wintypes.POINT()
    try:
        user32.GetCursorPos(ctypes.byref(pt))
    except Exception:
        pt.x, pt.y = x, y
    steps = max(3, int(duration / 0.012))
    for i in range(1, steps + 1):
        t = i / steps
        e = t * t * (3 - 2 * t)
        user32.SetCursorPos(int(pt.x + (x - pt.x) * e), int(pt.y + (y - pt.y) * e))
        time.sleep(duration / steps)
    global _OWN_INPUT_TS
    _OWN_INPUT_TS = time.time()  # our own pointer move is not the user being active


def _mouse_click() -> None:
    global _OWN_INPUT_TS
    user32 = ctypes.windll.user32
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # left down
    time.sleep(0.03)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # left up
    _OWN_INPUT_TS = time.time()


def drag_path(win, points) -> str:
    """Hold the left button down along a path of points given as 0-1000 fractions of
    the window (0,0 = top-left, 1000,1000 = bottom-right): drawing, sliders,
    selecting by dragging, moving things."""
    try:
        pts = [(float(p[0]), float(p[1])) for p in points]
    except Exception:
        return "ERROR[BAD_ARGS]: points must be a list of [x, y] pairs from 0 to 1000"
    if len(pts) < 2 or not all(0 <= x <= 1000 and 0 <= y <= 1000 for x, y in pts):
        return "ERROR[BAD_ARGS]: give at least 2 points, each [x, y] from 0 to 1000 across the window"
    try:
        left, top, right, bottom = _rect(win)
    except Exception as exc:
        return f"ERROR[DRAG_FAILED]: no window to drag in ({str(exc)[:80]})"
    screen = [(int(left + (right - left) * x / 1000), int(top + (bottom - top) * y / 1000)) for x, y in pts]
    global _OWN_INPUT_TS
    user32 = ctypes.windll.user32
    vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    vw, vh = max(1, user32.GetSystemMetrics(78)), max(1, user32.GetSystemMetrics(79))

    def move(x, y):
        # real mouse-move INPUT (SendInput): apps that read pointer input ignore SetCursorPos
        ax = int((x - vx) * 65535 / max(1, vw - 1))
        ay = int((y - vy) * 65535 / max(1, vh - 1))
        user32.mouse_event(0x0001 | 0x8000 | 0x4000, ax, ay, 0, 0)  # MOVE | ABSOLUTE | VIRTUALDESK

    def glide(x0, y0, x1, y1, steps=12):
        for i in range(1, steps + 1):
            move(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
            time.sleep(0.01)

    try:
        move(*screen[0])
        time.sleep(0.05)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # left down
        time.sleep(0.05)
        for (x0, y0), (x1, y1) in zip(screen, screen[1:]):
            glide(x0, y0, x1, y1)
        time.sleep(0.05)
    finally:
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # always let go
        _OWN_INPUT_TS = time.time()
        invalidate()
    return _with_focus(f"dragged through {len(screen)} points")


# ---------------------------------------------------------------- computer use mode (jarvis/cu.py)
def belongs(win, hwnd: int = None) -> bool:
    """Is this window (the one in front by default) `win` itself or one of its dialogs?"""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow() if hwnd is None else hwnd
    return bool(hwnd) and win.NativeWindowHandle in (hwnd, user32.GetAncestor(hwnd, 3))  # GA_ROOTOWNER


def alive(win) -> bool:
    user32 = ctypes.windll.user32
    return bool(user32.IsWindow(win.NativeWindowHandle) and user32.IsWindowVisible(win.NativeWindowHandle))


def take_front(win) -> bool:
    """Bring a window forward when Windows refuses focus_window (a notification popup keeps the front, live 30 Dec):
    raise it and click an empty spot of its title bar, which does nothing else."""
    from ctypes import wintypes

    user32, hwnd = ctypes.windll.user32, ctypes.c_void_p(win.NativeWindowHandle)
    for after in (-1, -2):  # topmost and back: above the others, without the keyboard
        user32.SetWindowPos(hwnd, ctypes.c_void_p(after), 0, 0, 0, 0, 0x13)  # NOSIZE | NOMOVE | NOACTIVATE
    time.sleep(0.15)
    rect, hit = wintypes.RECT(), ctypes.c_size_t()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    for y in (rect.top + 12, rect.top + 20):
        for x in range(rect.right - 190, rect.left + 40, -25):
            spot = ctypes.c_ssize_t(((y & 0xFFFF) << 16) | (x & 0xFFFF))
            hit.value = 0
            user32.SendMessageTimeoutW(hwnd, 0x84, None, spot, 2, 200, ctypes.byref(hit))  # WM_NCHITTEST
            if hit.value == 2 and owns_point(win, x, y):  # HTCAPTION
                click_at(x, y)
                time.sleep(0.15)
                return belongs(win)
    return False


def owns_point(win, x: int, y: int) -> bool:
    """Is `win` (or its dialog) what a click at this screen position would hit?"""
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
    user32.WindowFromPoint.restype = ctypes.c_void_p
    hit = user32.WindowFromPoint(ctypes.wintypes.POINT(int(x), int(y)))
    return bool(hit) and belongs(win, user32.GetAncestor(ctypes.c_void_p(hit), 2))  # GA_ROOT


def label_at(x: int, y: int) -> str:
    """The name of the control under a screen position, so a click there is judged like a click by name."""
    try:
        ctrl = auto.ControlFromPoint(int(x), int(y))
        for _ in range(4):  # an icon inside a button has no name of its own
            if ctrl is None or ctrl.ControlTypeName in ("WindowControl", "PaneControl", "DocumentControl"):
                return ""
            if (ctrl.Name or "").strip():
                return ctrl.Name.strip()[:80]
            ctrl = ctrl.GetParentControl()
    except Exception:
        pass
    return ""


_CANVAS = {}  # (window, its rectangle) -> the drawing area: found once, before a drawing covers it


def _white_area(img):
    """The big pure-white rectangle in a picture of a window, or None."""
    import numpy as np
    white = (np.asarray(img.convert("RGB")) == 255).all(axis=2)
    h, w = white.shape
    rows = np.flatnonzero(white.sum(axis=1) > 0.3 * w)
    if len(rows) < 0.2 * h:
        return None
    runs = np.split(rows, np.flatnonzero(np.diff(rows) > 1) + 1)
    rows = max(runs, key=len)
    cols = np.flatnonzero(white[rows[0]:rows[-1] + 1].mean(axis=0) > 0.9)
    if len(rows) < 0.2 * h or len(cols) < 0.3 * w:
        return None
    return int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1


def canvas_rect(win):
    """The drawing area of a paint program on the screen (left, top, right, bottom), or None."""
    box = _rect(win)
    key = (win.NativeWindowHandle, box)
    for _d, _t, name, _v, ctrl in collect_ctrl(win, 700):
        if "canvas" in (name or "").lower():
            r = ctrl.BoundingRectangle
            r = (max(r.left, box[0]), max(r.top, box[1]), min(r.right, box[2]), min(r.bottom, box[3]))
            if r[2] - r[0] > 200 and r[3] - r[1] > 150:
                return r
    if key not in _CANVAS:
        from . import vision
        img = vision.crop(box)
        area = _white_area(img) if img is not None else None
        if not area:
            return None
        _CANVAS[key] = tuple(a + b for a, b in zip(area, (box[0], box[1]) * 2))
    return _CANVAS[key]


def shape_points(shape: dict) -> list:
    """One shape as the path the pen follows, in 0-999 positions. ValueError when it makes no sense."""
    import math
    kinds = [k for k in ("line", "rect", "ellipse", "polyline", "polygon", "dot") if k in shape]
    if len(kinds) != 1:
        raise ValueError("each shape needs exactly one of line, rect, ellipse, polyline, polygon, dot")
    kind, v = kinds[0], shape[kinds[0]]
    try:
        flat = [float(n) for p in v for n in (p if isinstance(p, (list, tuple)) else [p])]
    except (TypeError, ValueError):
        raise ValueError(f"{kind} needs numbers from 0 to 999")
    size = {"line": 4, "rect": 4, "ellipse": 4, "dot": 2}.get(kind)
    if (size and len(flat) != size) or len(flat) % 2 or (not size and len(flat) < 4):
        raise ValueError(f"{kind} has the wrong number of positions")
    if not all(math.isfinite(n) and -200 <= n <= 1200 for n in flat):
        raise ValueError(f"{kind} is outside 0 to 999")
    flat = [min(999.0, max(0.0, n)) for n in flat]
    pts = list(zip(flat[::2], flat[1::2]))
    if kind == "rect":
        (x0, y0), (x1, y1) = pts
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    if kind == "ellipse":
        (x0, y0), (x1, y1) = pts
        cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, abs(x1 - x0) / 2, abs(y1 - y0) / 2
        n = max(16, min(60, int((rx + ry) / 5)))
        return [(cx + rx * math.cos(2 * math.pi * i / n), cy + ry * math.sin(2 * math.pi * i / n)) for i in range(n + 1)]
    return pts + [pts[0]] if kind == "polygon" else pts


def _pointer(x: float, y: float) -> None:
    """Real mouse-move input to a screen position (apps that read pointer input ignore SetCursorPos)."""
    user32 = ctypes.windll.user32
    vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    vw, vh = max(2, user32.GetSystemMetrics(78)), max(2, user32.GetSystemMetrics(79))
    user32.mouse_event(0x0001 | 0x8000 | 0x4000, round((x - vx) * 65535 / (vw - 1)), round((y - vy) * 65535 / (vh - 1)), 0, 0)


STROKE_STEP, STROKE_PAUSE, EDGE = 40, 0.002, 12  # pixels between pointer positions along a stroke, and the pause at each
FILL_PEN, FILL_GAP = 4, 2.0  # colouring an area in: the pen's width, and the pixels between its lines


def fill_strokes(outline: list, gap: float) -> list:
    """Pen paths that colour in a closed outline, line by line from the top (screen pixels)."""
    strokes, last = [], None  # last: the one span of the line above, while the pen can stay down
    y, bottom = min(p[1] for p in outline) + gap / 2, max(p[1] for p in outline)
    while y < bottom:
        xs = sorted(x0 + (y - y0) * (x1 - x0) / (y1 - y0)
                    for (x0, y0), (x1, y1) in zip(outline, outline[1:]) if (y0 <= y) != (y1 <= y))
        spans = list(zip(xs[::2], xs[1::2]))
        for a, b in spans:
            if last and len(spans) == 1 and a <= last[1] and b >= last[0]:
                strokes[-1] += [(b, y), (a, y)] if strokes[-1][-1][0] > (last[0] + last[1]) / 2 else [(a, y), (b, y)]
            else:
                strokes.append([(a, y), (b, y)])
        last = spans[0] if len(spans) == 1 else None
        y += gap
    return strokes


def _pen(win):
    """The paint program's pen width slider, or None."""
    try:
        slider = next((e[4] for e in collect_ctrl(win, 700) if e[1] == "Slider" and e[2] == "Size"), None)
        return slider and slider.GetRangeValuePattern()
    except Exception:
        return None


def draw(win, area, shapes: list, width: float = FILL_PEN) -> str:
    """Draw shapes with the pen that is selected: fast strokes, positions 0-999 across `area`; "fill" colours one in.
    (drag_path glides slowly, which ordinary drags need; a picture has hundreds of strokes.)"""
    global _OWN_INPUT_TS
    left, top, right, bottom = area
    try:
        paths = [shape_points(s) for s in shapes]
        width = min(60.0, max(1.0, float(width)))
    except (ValueError, TypeError) as exc:
        return f"ERROR[BAD_ARGS]: {exc}; nothing was drawn"
    mouse, pen, set_to = ctypes.windll.user32.mouse_event, _pen(win), None

    def at(v, low, high):  # 0 and 999 mean the picture's edge: go a little past it, so no gap is left there
        return low - 4 if v <= 1 else high + 3 if v >= 998 else low + v * (high - low - 1) / 999

    for n, (shape, path) in enumerate(zip(shapes, paths)):
        pts = [(at(x, left, right), at(y, top, bottom)) for x, y in path]
        fill = bool(shape.get("fill")) and pts[0] == pts[-1] and len(pts) > 3
        want = FILL_PEN if fill else width
        if pen and want != set_to:
            pen.SetValue(want)
            time.sleep(0.05)
            set_to = want
        strokes = [(pts, STROKE_STEP)]
        if fill:  # a straight line needs only its ends
            strokes += [(s, 10 ** 6) for s in fill_strokes(pts, FILL_GAP if pen else 1.0)]
        for pts, stride in strokes:
            if cancel.requested():
                return f"FAILED: stopped by the user after {n} of {len(paths)} shapes"
            if not belongs(win):
                return f"FAILED: another window came to the front after {n} of {len(paths)} shapes"
            # press down inside the edge (at the edge the pen would grab the handle that resizes the picture), then go out
            start = (min(max(pts[0][0], left + EDGE), right - 1 - EDGE), min(max(pts[0][1], top + EDGE), bottom - 1 - EDGE))
            if start != pts[0] and len(pts) > 1:
                pts = [start] + pts
            if not owns_point(win, *map(int, start)):
                return f"FAILED: something covers the drawing area after {n} of {len(paths)} shapes"
            _pointer(*start)
            time.sleep(0.008)
            try:
                mouse(0x0002, 0, 0, 0, 0)  # left down
                time.sleep(0.008)
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    steps = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) / stride))
                    for i in range(1, steps + 1):
                        _pointer(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
                        time.sleep(STROKE_PAUSE)
            finally:
                mouse(0x0004, 0, 0, 0, 0)  # always let go
                _OWN_INPUT_TS = time.time()
            time.sleep(0.008)
    invalidate()
    return f"drew {len(paths)} shapes"


def type_path(ctrl, text: str) -> str:
    """Type a path into a dialog's file name box as keys: dialogs ignore a value set from outside,
    and the clipboard may hold a picture the owner wants."""
    global _OWN_INPUT_TS
    if not _wait_input_gap():
        return "ERROR[USER_ACTIVE]: you are typing right now; not sending text"
    ctrl.SetFocus()
    time.sleep(0.05)
    focus = focus_signature()
    if not focus or not focus[1].lower().startswith("file name"):
        return "ERROR[FOCUS]: the file name box did not take the cursor, so nothing was typed"
    auto.SendKeys("{Ctrl}a", waitTime=0.05)
    auto.SendKeys("".join({"{": "{{", "}": "}}"}.get(c, c) for c in text), interval=0.002, waitTime=0.1)
    _OWN_INPUT_TS = time.time()
    invalidate()
    now = focus_signature()
    if not now or now[2].strip().lower() != text.lower():
        return f"ERROR[TYPED_WRONG]: the file name box shows {(now or ('', '', ''))[2]!r}"
    return "typed the file name"


def _hit_test(ctrl, x: int, y: int):
    """What is really under (x, y)?  (ok, error_code)."""
    try:
        top = auto.ControlFromPoint(x, y)
    except Exception:
        top = None
    if top is None:
        return True, ""
    try:
        tr = top.BoundingRectangle
        cr = ctrl.BoundingRectangle
    except Exception:
        return True, ""
    try:
        if top.GetTopLevelControl().NativeWindowHandle != ctrl.GetTopLevelControl().NativeWindowHandle:
            return False, "WINDOW_OBSCURED"
    except Exception:
        pass
    inside = (
        cr.left <= (tr.left + tr.right) // 2 <= cr.right
        and cr.top <= (tr.top + tr.bottom) // 2 <= cr.bottom
    )
    overlap = (
        min(cr.right, tr.right) > max(cr.left, tr.left)
        and min(cr.bottom, tr.bottom) > max(cr.top, tr.top)
    )
    if inside or overlap:
        return True, ""
    return False, "TARGET_MOVED"


def _click_control(ctrl) -> str:
    """Real mouse click on a control's centre: hit-test, glide, settle, click."""
    name = ""
    try:
        name = ctrl.Name
        r = ctrl.BoundingRectangle
    except Exception as exc:
        return f"ERROR[TARGET_MOVED]: cannot locate the control: {str(exc)[:60]}"
    if r.right <= r.left or r.bottom <= r.top:
        return f"ERROR[TARGET_MOVED]: {name!r} has no size on screen"
    x = (r.left + r.right) // 2
    y = (r.top + r.bottom) // 2
    ok, code = _hit_test(ctrl, x, y)
    if not ok:
        return f"ERROR[{code}]: {name!r} is not the control under the cursor position — re-read the window"
    if not _wait_input_gap():
        return "ERROR[USER_ACTIVE]: you are using the mouse or keyboard right now; not clicking"
    _glide_to(x, y)
    time.sleep(0.09)  # hover settle: menus and hit-testing need a moment
    _mouse_click()
    invalidate()
    return _with_focus(f"clicked {name!r}")


def invoke(element_id: str) -> str:
    """Press a control by element id."""
    try:
        ctrl = _get(element_id)
    except ValueError as exc:
        return f"ERROR[STALE_SNAPSHOT]: {exc}"
    return invoke_control(ctrl)


def invoke_control(ctrl) -> str:
    """Press a control the way its own app expects: invoke, toggle or select."""
    name = ""
    try:
        name = ctrl.Name
    except Exception:
        pass
    for getter, action in (
        ("GetInvokePattern", "Invoke"),
        ("GetTogglePattern", "Toggle"),
        ("GetSelectionItemPattern", "Select"),
        ("GetExpandCollapsePattern", "Expand"),
    ):
        fn = getattr(ctrl, getter, None)
        if fn is None:
            continue
        try:
            method = getattr(fn(), action)
            try:
                method(waitTime=0.05)
            except TypeError:
                method()
            invalidate()
            return _with_focus(f"invoked {name!r}")
        except Exception:
            continue
    # No pattern: fall back to a real mouse click, with hit-test and glide.
    return _click_control(ctrl)


def set_text(element_id: str, text: str) -> str:
    """Put text into a field by element id."""
    try:
        ctrl = _get(element_id)
    except ValueError as exc:
        return f"ERROR[STALE_SNAPSHOT]: {exc}"
    return set_text_control(ctrl, text)


def set_text_control(ctrl, text: str) -> str:
    """Put text into a field, without touching the keyboard if the app allows."""
    if getattr(ctrl, "IsPassword", False):
        return "ERROR[PASSWORD_FIELD]: that is a password field; I will not type into it."
    combo = getattr(ctrl, "ControlTypeName", "") == "ComboBoxControl"
    if combo:
        # an editable combo box (a Save As "File name") keeps its text in an inner
        # edit field, and dialogs ignore a value set from outside: type it instead
        try:
            inner = ctrl.EditControl(searchDepth=2)
            if inner.Exists(0, 0):
                ctrl = inner
        except Exception:
            pass
    try:
        if combo:
            raise RuntimeError("type into combo boxes")
        ctrl.GetValuePattern().SetValue(text)
        invalidate()
        return _with_focus(f"set text of {ctrl.Name!r}")
    except Exception:
        pass
    try:
        if not _wait_input_gap():
            return "ERROR[USER_ACTIVE]: you are typing right now; not sending text"
        ctrl.SetFocus()
        auto.SendKeys("{Ctrl}a", waitTime=0.05)
        out = type_text(text, force=True)  # pastes, and gives the owner's clipboard back
        if out.startswith("ERROR"):
            return out
        return _with_focus(f"typed into {ctrl.Name!r}")
    except Exception as exc:
        return f"ERROR[SET_TEXT_FAILED]: could not set text: {exc}"


def _to_sendkeys(keys: str) -> str:
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    if not parts:
        raise ValueError("no keys given")
    out = ""
    for p in parts[:-1]:
        if p not in ("ctrl", "alt", "shift", "win"):
            raise ValueError(f"not a modifier key: {p!r}")
        out += "{" + _SPECIAL[p] + "}"
    last = parts[-1]
    if last in _SPECIAL:
        out += "{" + _SPECIAL[last] + "}"
    elif len(last) == 1:
        out += last
    else:
        raise ValueError(f"unknown key: {last!r}")
    return out


def press_keys(keys: str) -> str:
    """Press a key combination in the focused window, e.g. 'ctrl+s' or 'alt+tab'."""
    global _OWN_INPUT_TS
    try:
        seq = _to_sendkeys(keys)
        if not _wait_input_gap():
            return "ERROR[USER_ACTIVE]: you are typing right now; not sending keys"
        auto.SendKeys(seq, waitTime=0.05)
        _OWN_INPUT_TS = time.time()
        invalidate()
        return _with_focus(f"pressed {keys}")
    except Exception as exc:
        return f"ERROR[BAD_KEYS]: {exc}"


def type_text(text: str, force: bool = False) -> str:
    """Type text into whatever has focus, via the clipboard so it is instant.

    The user's clipboard is saved and put back afterwards: Jarvis typing
    "word" into Start search used to wipe a Goldman Sachs article the user had
    just copied, so the next paste put the word "word" into Word.

    force=True is for dictation: the user explicitly asked Jarvis to type what
    they say, so an active mouse/keyboard must not refuse the paste (that
    aborted dictation after its first phrase: ERROR[USER_ACTIVE]).
    """
    global _OWN_INPUT_TS
    try:
        if not force and not _wait_input_gap():
            return "ERROR[USER_ACTIVE]: you are typing right now; not typing"
        if "\n" not in text and len(text) <= 40 and (_fg_info()[1] or "").startswith("Calculator"):
            # Calculator does not evaluate a pasted "1234*56=": type it as keys
            auto.SendKeys(text.replace("{", "{{").replace("}", "}}").replace("=", "{Enter}"), interval=0.01, waitTime=0.05)
            _OWN_INPUT_TS = time.time()
            invalidate()
            return _with_focus(f"typed {len(text)} characters")
        prev = None
        try:
            prev = auto.GetClipboardText()
        except Exception:
            prev = None
        auto.SetClipboardText(text)
        auto.SendKeys("{Ctrl}v", waitTime=0.05)
        _OWN_INPUT_TS = time.time()
        invalidate()
        if isinstance(prev, str) and prev and prev != text:
            time.sleep(0.25)  # let the target app finish reading the clipboard
            try:
                auto.SetClipboardText(prev)
            except Exception:
                pass
        return _with_focus(f"typed {len(text)} characters")
    except Exception as exc:
        return f"ERROR[TYPE_FAILED]: {exc}"


_APP_ALIASES = {
    "word": "winword", "microsoft word": "winword", "ms word": "winword", "winword": "winword",
    "excel": "excel", "microsoft excel": "excel", "ms excel": "excel",
    "powerpoint": "powerpnt", "power point": "powerpnt", "microsoft powerpoint": "powerpnt",
    "outlook": "outlook", "microsoft outlook": "outlook", "onenote": "onenote",
    "paint": "mspaint", "ms paint": "mspaint", "microsoft paint": "mspaint",
    "notepad": "notepad", "calculator": "calc", "calc": "calc",
    "cmd": "cmd", "command prompt": "cmd", "terminal": "wt",
    "explorer": "explorer", "file explorer": "explorer",
    "chrome": "chrome", "google chrome": "chrome", "edge": "msedge", "microsoft edge": "msedge",
    "spotify": "spotify",
}


def _start_menu_lnk(name: str):
    """Newest-matching Start-menu shortcut for an app name ("Word" -> Word 2016.lnk)."""
    from pathlib import Path

    want = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    if len(want) < 3:
        return None
    roots = []
    for env in ("ProgramData", "APPDATA"):
        base = os.environ.get(env)
        if base:
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    best = None
    for root in roots:
        try:
            for p in root.rglob("*.lnk"):
                stem = re.sub(r"[^a-z0-9]+", "", p.stem.lower())
                if stem == want or stem.startswith(want):
                    if best is None or len(p.stem) < len(best.stem):
                        best = p
        except Exception:
            continue
    return best


def _window_handles() -> set:
    """Handles of the visible, titled top-level windows."""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    handles: set = set()
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            handles.add(hwnd)
        return True

    user32.EnumWindows(proto(_cb), 0)
    return handles


def _cannot_find(exe: str, handles: set) -> bool:
    """Is one of these new windows Windows' own "cannot find 'x'" message? It is closed: a window that
    appeared was taken for the app itself."""
    user32 = ctypes.windll.user32
    for hwnd in handles:
        kind, title = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(260)
        user32.GetClassNameW(hwnd, kind, 64)
        user32.GetWindowTextW(hwnd, title, 260)
        if kind.value == "#32770" and title.value.strip().lower() == exe.strip().lower():
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            return True
    return False


def open_app(name: str) -> str:
    """Start a program by its name, e.g. 'calc.exe', 'notepad.exe' or 'Word'.

    Three ways in, because a bare exe name only works for apps on PATH:
    1. an explicit exe/path -> run it directly;
    2. a Start-menu shortcut ("Word" -> Word 2016.lnk) -> os.startfile;
    3. the shell "start" command (App Paths, ms-settings:, registered apps).
    The old version only tried (1), so open_app("Word") failed and Jarvis told
    the user Microsoft Word was not installed.
    """
    raw = (name or "").strip()
    if not raw:
        return "ERROR[LAUNCH_FAILED]: no app name given"
    exe = _APP_ALIASES.get(raw.lower(), raw)
    base = exe.lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    key = base.rsplit(".", 1)[0] if base.endswith(".exe") else base
    title_keys = {
        "calc": "Calculator", "notepad": "Notepad", "mspaint": "Paint",
        "explorer": "File Explorer", "spotify": "Spotify", "winword": "Word",
        "excel": "Excel", "powerpnt": "PowerPoint", "msedge": "Edge",
        "chrome": "Chrome", "outlook": "Outlook", "wt": "Terminal",
    }
    search = title_keys.get(key, key)
    started, err = False, ""
    before = _window_handles()
    if base.endswith(".exe") and ("\\" in raw or "/" in raw or ":" in raw):
        try:
            subprocess.Popen(exe)
            started = True
        except Exception as exc:
            return f"ERROR[LAUNCH_FAILED]: could not launch {name!r}: {exc}"
    if not started:
        lnk = _start_menu_lnk(raw) or _start_menu_lnk(exe)
        if lnk is not None:
            try:
                os.startfile(str(lnk))
                started = True
            except Exception as exc:
                err = str(exc)
    if not started:
        try:
            subprocess.Popen(exe)
            started = True
        except Exception as exc:
            err = str(exc)
    if not started:
        try:
            subprocess.Popen(["cmd", "/c", "start", "", exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            started = True
        except Exception as exc:
            err = str(exc)
    if not started:
        return f"ERROR[LAUNCH_FAILED]: could not launch {name!r}: {err}"
    deadline = time.time() + config.LOAD_WAIT_S
    while True:
        if cancel.requested():
            return "FAILED: stopped by the user"
        fresh = _window_handles() - before
        if _cannot_find(exe, fresh):
            return f"ERROR[LAUNCH_FAILED]: Windows cannot find a program called {name!r}"
        if fresh or (search and _find_window(search) is not None):
            invalidate()
            return f"launched {name}"
        if time.time() >= deadline:
            break
        time.sleep(0.15)
    invalidate()
    return (f"{config.slow_load(name)}. It was launched but no window was seen - NOT confirmed; "
            "check list_windows before saying it opened")


def volume_key(times: int = 1, up: bool = True) -> str:
    """Press the Windows volume keys (works in any app, no UI needed)."""
    vk = 0xAF if up else 0xAE
    for _ in range(max(1, min(times, 50))):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
    return f"pressed volume {'up' if up else 'down'} x{times}"


def volume_mute() -> str:
    """Press the Windows mute key."""
    ctypes.windll.user32.keybd_event(0xAD, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0xAD, 0, 2, 0)
    return "pressed mute"


_VK = {"win": 0x5B, "shift": 0x10, "alt": 0x12, "ctrl": 0x11,
       "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "d": 0x44, "tab": 0x09, "enter": 0x0D, **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)}}


def _hotkey(combo: str) -> None:
    """Press a key combination globally (works even when SendKeys doesn't)."""
    keys = [_VK[k.strip().lower()] for k in combo.split("+")]
    for k in keys:
        ctypes.windll.user32.keybd_event(k, 0, 0, 0)
    for k in reversed(keys):
        ctypes.windll.user32.keybd_event(k, 0, 2, 0)


def wheel(win=None, down: bool = True, notches: int = 3) -> str:
    """Turn the mouse wheel over the middle of a window (the one in front when none is given).

    Unlike Page Down, the wheel scrolls what is under the pointer whatever has keyboard
    focus (a PDF in Edge ignored Page Down once its toolbar had been clicked). The
    pointer goes back where it was."""
    user32 = ctypes.windll.user32
    from ctypes import wintypes
    try:
        if win is not None:
            left, top, right, bottom = _rect(win)
            title = getattr(win, "Name", "") or ""
        else:
            hwnd = user32.GetForegroundWindow()
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            left, top, right, bottom = r.left, r.top, r.right, r.bottom
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            title = buf.value
    except Exception as exc:
        return f"ERROR[NOT_FOUND]: no window to scroll ({str(exc)[:80]})"
    if right - left < 50 or bottom - top < 50:
        return f"ERROR[NOT_FOUND]: the window {title!r} is minimized or too small to scroll"
    x, y = (left + right) // 2, top + (bottom - top) * 55 // 100
    global _OWN_INPUT_TS
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    try:
        user32.SetCursorPos(x, y)
        time.sleep(0.03)
        for _ in range(max(1, min(30, int(notches)))):
            user32.mouse_event(0x0800, 0, 0, ctypes.c_uint32(-120 if down else 120).value, 0)  # WHEEL, one notch
            time.sleep(0.02)
    finally:
        user32.SetCursorPos(pt.x, pt.y)
        _OWN_INPUT_TS = time.time()
        invalidate()
    return f"scrolled {'down' if down else 'up'} {notches} wheel notches over {title[:60]!r}"


def click_at(x, y) -> str:
    """Left-click at absolute screen coordinates (physical pixels)."""
    try:
        x, y = int(round(float(x))), int(round(float(y)))
    except Exception:
        return "ERROR[BAD_ARGS]: x and y must be numbers"
    try:
        user32 = ctypes.windll.user32
        # Virtual-screen metrics (76..79) cover EVERY monitor; the primary
        # metrics (0/1) rejected valid clicks on the second display.
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            vx, vy, vw, vh = 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        if not (vx <= x < vx + vw and vy <= y < vy + vh):
            return f"ERROR[OFF_SCREEN]: ({x}, {y}) is outside the desktop ({vx},{vy} {vw}x{vh})"
        _glide_to(x, y, 0.08)
        _mouse_click()
        invalidate()
        return _with_focus(f"clicked at ({x}, {y})")
    except Exception as exc:
        return f"ERROR[CLICK_FAILED]: {exc}"


def _rect(ctrl):
    from ctypes import wintypes

    r = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(ctrl.NativeWindowHandle, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


_LAST_ACTED = {"title": ""}


_LAST_ROW = {"title": ""}


def last_row() -> str:
    """The list row (chat, file...) Jarvis opened last."""
    return _LAST_ROW["title"]


def init_thread() -> None:
    """UI Automation is COM: every thread must initialise it before first use,
    or screen reading there fails (and can stay broken for the process)."""
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass


def note_acted(title: str) -> None:
    """Remember the window Jarvis last worked on, so 'that window' can be resolved."""
    if title:
        _LAST_ACTED["title"] = str(title)


def last_acted_title() -> str:
    return _LAST_ACTED["title"]


def focus_window(name: str) -> bool:
    """Bring a window to the front by title substring. True when it is now in front."""
    w = _find_window(name)
    return bool(w) and _focus(w)


def _focus(w) -> bool:
    hwnd = w.NativeWindowHandle
    try:
        if ctypes.windll.user32.GetForegroundWindow() == hwnd:
            note_acted(w.Name)
            return True  # already in front: the dance below cost 0.7 s per step
    except Exception:
        pass
    user32 = ctypes.windll.user32
    try:
        w.SetActive()
    except Exception:
        pass
    time.sleep(0.15)
    if user32.GetForegroundWindow() != hwnd:
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            # Windows only lets the foreground process call SetForegroundWindow;
            # a synthetic ALT tap is the standard way to unlock it.
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.2)
    ok = user32.GetForegroundWindow() == hwnd
    if not ok:
        try:
            w.SetActive()
            time.sleep(0.2)
            ok = user32.GetForegroundWindow() == hwnd
        except Exception:
            pass
    invalidate()
    if ok:
        try:
            note_acted(w.Name)
        except Exception:
            pass
    return ok


def _fg_info():
    """(hwnd, title) of the window in front right now."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return hwnd, buf.value


def _names_of(win) -> list:
    try:
        return [e[2] for e in collect_ctrl(win, 400, fresh=True)]
    except Exception:
        return []


def shortcut(combo: str, app: str = None, expect_change: bool = True) -> str:
    """Send a global hotkey, optionally after bringing `app` to the front.

    The quick voice path used to press ctrl+t on whatever window happened to
    be in front, so "open new tab in chrome" opened a tab in WorkBuddy.  Now
    a named app is focused first, and the hotkey only counts as done when the
    screen actually changed (new title, new controls, or a new window in
    front).  Returns "ok" or an ERROR[...] string; on ERROR the caller lets
    the model handle the request instead of claiming success.
    """
    if app:
        if not focus_window(app):
            return f"ERROR[NOT_FOUND]: no window matching {app!r}"
    hwnd0, title0 = _fg_info()
    fg0 = auto.GetForegroundControl()
    before_names = _names_of(fg0) if expect_change else None
    _hotkey(combo)
    if not expect_change:
        return "ok"
    deadline = time.time() + 1.2
    while time.time() < deadline:
        time.sleep(0.1)
        hwnd1, title1 = _fg_info()
        if hwnd1 != hwnd0 or title1 != title0:
            invalidate()
            note_acted(title1)
            return "ok"
        win = auto.GetForegroundControl()
        if win is not None and _names_of(win) != before_names:
            invalidate()
            note_acted(title1)
            return "ok"
    invalidate()
    return f"ERROR[NO_EFFECT]: {combo} did not change the screen"


def _screens() -> list:
    """The free area (left, top, right, bottom) of every screen, from left to right."""
    from ctypes import wintypes

    class Info(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT), ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    found, user32 = [], ctypes.windll.user32
    kind = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t)

    def add(monitor, _dc, _rect_, _data):
        info = Info(size=ctypes.sizeof(Info))
        if user32.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
            found.append((info.work.left, info.work.top, info.work.right, info.work.bottom))
        return True

    user32.EnumDisplayMonitors(None, None, kind(add), 0)
    return sorted(found)


def _frame(hwnd) -> tuple:
    """(what is seen of the window, its full size with the invisible borders)."""
    from ctypes import wintypes
    full, seen = wintypes.RECT(), wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(full))
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(hwnd), 9, ctypes.byref(seen), ctypes.sizeof(seen)):
        seen = full
    return (seen.left, seen.top, seen.right, seen.bottom), (full.left, full.top, full.right, full.bottom)


def arrange(win, action: str) -> str:
    """Move or size exactly this window, without pressing keys, and check that it happened.
    front | minimize | maximize | restore | snap_left | snap_right | center | other_screen"""
    user32, hwnd = ctypes.windll.user32, win.NativeWindowHandle
    invalidate(win)
    if action == "minimize":
        user32.ShowWindow(hwnd, 6)
        ok = _soon(lambda: user32.IsIconic(hwnd))
        return "minimize: done" if ok else "ERROR[NO_EFFECT]: minimize had no effect"
    if action in ("maximize", "restore"):
        user32.ShowWindow(hwnd, 3 if action == "maximize" else 9)
        ok = _soon(lambda: user32.IsZoomed(hwnd) if action == "maximize" else not user32.IsIconic(hwnd))
    elif action == "front":
        ok = True
    elif action in ("snap_left", "snap_right", "center", "other_screen"):
        screens = _screens()
        big = user32.IsZoomed(hwnd)
        if user32.IsIconic(hwnd) or big and action != "other_screen":
            user32.ShowWindow(hwnd, 9)
            _soon(lambda: not user32.IsIconic(hwnd) and not user32.IsZoomed(hwnd))
        seen, _full = _frame(hwnd)
        at = max(range(len(screens)), key=lambda i: max(0, min(seen[2], screens[i][2]) - max(seen[0], screens[i][0]))
                 * max(0, min(seen[3], screens[i][3]) - max(seen[1], screens[i][1])))
        if action == "other_screen":
            if len(screens) < 2:
                return "ERROR[NO_SCREEN]: only one screen is connected"
            if big:
                user32.ShowWindow(hwnd, 9)
                _soon(lambda: not user32.IsZoomed(hwnd))
                seen, _full = _frame(hwnd)
            at = (at + 1) % len(screens)
        left, top, right, bottom = screens[at]
        half = (left + right) // 2
        if action == "snap_left":
            want = (left, top, half, bottom)
        elif action == "snap_right":
            want = (half, top, right, bottom)
        else:
            w, h = min(seen[2] - seen[0], right - left), min(seen[3] - seen[1], bottom - top)
            x, y = left + (right - left - w) // 2, top + (bottom - top - h) // 2
            want = (x, y, x + w, y + h)
        for _ in range(2):  # a second time when the new screen has another scale
            seen, full = _frame(hwnd)
            put = [w + f - s for w, f, s in zip(want, full, seen)]
            user32.SetWindowPos(hwnd, None, put[0], put[1], put[2] - put[0], put[3] - put[1], 0x14)  # NOZORDER | NOACTIVATE
            time.sleep(0.1)
        seen, _full = _frame(hwnd)
        ok = left - 12 <= seen[0] < right and abs(seen[1] - want[1]) <= 12 and (
            abs(seen[2] - want[2]) <= 12 if action == "snap_right" else abs(seen[0] - want[0]) <= 12)
        if big and action == "other_screen":
            user32.ShowWindow(hwnd, 3)
    else:
        return f"ERROR[BAD_ACTION]: unknown window action {action!r}"
    if not ok:
        return f"ERROR[NO_EFFECT]: {action} had no effect"
    if not (_focus(win) or take_front(win)):
        return f"ERROR[NO_FOCUS]: {action} done, but Windows did not let it come to the front"
    return f"{action}: done"


def _soon(true, seconds: float = 1.0) -> bool:
    end = time.time() + seconds
    while not true():
        if time.time() > end:
            return False
        time.sleep(0.03)
    return True


def window_action(action: str, window: str = None) -> str:
    """Move / maximize / minimize / snap / center a window.

    action: center | other_screen | maximize | minimize | snap_left | snap_right | show_desktop
    Verifies the window actually moved; tries the other direction if not.
    """
    w = None
    if window:
        w = _find_window(window)
        if not w:
            return f"ERROR[NOT_FOUND]: no window matching {window!r}"
        try:
            w.SetActive()
        except Exception:
            pass
        time.sleep(0.25)
    if action == "center":
        # Windows has no "center" shortcut, so the model used to improvise with
        # win+down / snap_left / snap_right and moved the window three times.
        # SetWindowPos does it in one step, in the middle of the work area.
        if w is None:
            return "ERROR[NO_WINDOW]: center needs a window name"
        hwnd = w.NativeWindowHandle
        user32 = ctypes.windll.user32
        try:
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE: a maximized window cannot move
                time.sleep(0.2)
        except Exception:
            pass
        from ctypes import wintypes

        work = wintypes.RECT()
        user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)  # SPI_GETWORKAREA
        try:
            r = _rect(w)
        except Exception as exc:
            return f"ERROR[NO_RECT]: {exc}"
        width, height = r[2] - r[0], r[3] - r[1]
        left = work.left + max(0, (work.right - work.left - width) // 2)
        top = work.top + max(0, (work.bottom - work.top - height) // 2)
        SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
        user32.SetWindowPos(hwnd, 0, int(left), int(top), 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.15)
        try:
            r2 = _rect(w)
        except Exception:
            r2 = None
        invalidate(w)
        if r2 and abs(r2[0] - left) <= 4 and abs(r2[1] - top) <= 4:
            try:
                note_acted(w.Name)
            except Exception:
                pass
            return "center: done"
        return "ERROR[NO_EFFECT]: center had no effect"
    if action in ("maximize", "minimize") and w is not None:
        # Use the Win32 call and CHECK the real state. The old version sent
        # win+up and reported success as soon as the rectangle changed at all
        # (a snap/move on a second monitor counted as "maximized"), so Jarvis
        # claimed "Chrome is maximized" when it was not.
        hwnd = w.NativeWindowHandle
        user32 = ctypes.windll.user32
        try:
            if action == "maximize":
                if user32.IsZoomed(hwnd):
                    return "maximize: done (already maximized)"
                user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                time.sleep(0.35)
                if not user32.IsZoomed(hwnd):
                    _hotkey("win+up")
                    time.sleep(0.45)
                invalidate(w)
                if user32.IsZoomed(hwnd):
                    try:
                        note_acted(w.Name)
                    except Exception:
                        pass
                    return "maximize: done"
                return "ERROR[NO_EFFECT]: maximize had no effect"
            else:
                if user32.IsIconic(hwnd):
                    return "minimize: done (already minimized)"
                user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                time.sleep(0.3)
                if not user32.IsIconic(hwnd):
                    _hotkey("win+down")
                    time.sleep(0.45)
                invalidate(w)
                if user32.IsIconic(hwnd):
                    return "minimize: done"
                return "ERROR[NO_EFFECT]: minimize had no effect"
        except Exception as exc:
            return f"ERROR[NO_EFFECT]: {action} failed ({str(exc)[:60]})"
    if w is not None and action in ("snap_left", "snap_right", "other_screen"):
        return arrange(w, action)  # the keys moved whatever was in front
    combos = {
        "snap_left": ["win+left"],
        "snap_right": ["win+right"],
        "show_desktop": ["win+d"],
        "other_screen": ["win+shift+right", "win+shift+left"],
    }
    if action not in combos:
        return f"ERROR[BAD_ACTION]: unknown window action {action!r}"
    before = None
    try:
        before = _rect(w) if w is not None else None
    except Exception:
        before = None
    for combo in combos[action]:
        _hotkey(combo)
        time.sleep(0.45)
        if before is None:
            invalidate()
            return f"{action}: done"
        try:
            if _rect(w) != before:
                invalidate()
                return f"{action}: done"
        except Exception:
            invalidate()
            return f"{action}: done"
    return f"ERROR[NO_EFFECT]: {action} had no effect (already there, or only one monitor?)"


_SPOTIFY_PID = None
_SPOTIFY_PID_TS = 0.0


def _find_spotify_window():
    """Find the Spotify window.

    Spotify's window is titled with whatever is playing ("Maanu - Jhol"), so
    the title almost never says "Spotify" and the address bar is the only
    marker. That marker is unreliable to probe cheaply: Spotify is a web app
    whose UI Automation tree re-renders, so a bounded probe finds the address
    bar on one call and an empty pane on the next.

    So: trust a cached pid (validated by pid + window class, which cannot be
    fooled by a re-render), and only when that misses pay for a real scan of
    the Chrome windows. A scan costs ~0.5 s per window; the cache means we
    almost never pay it twice in a row.
    """
    global _SPOTIFY_PID, _SPOTIFY_PID_TS
    if _SPOTIFY_PID and time.time() - _SPOTIFY_PID_TS < 120:
        w = _find_window(_SPOTIFY_PID)
        if w is not None:
            try:
                if (w.ClassName or "") == "Chrome_WidgetWin_1":
                    return w
            except Exception:
                return w
        _SPOTIFY_PID = None  # stale: Spotify was closed or restarted
    w = _find_window("Spotify")
    if w is not None:
        _SPOTIFY_PID = str(w.ProcessId)
        _SPOTIFY_PID_TS = time.time()
        return w
    for cand in _top_windows():
        try:
            if (cand.ClassName or "") != "Chrome_WidgetWin_1":
                continue
        except Exception:
            continue
        try:
            entries = collect_ctrl(cand, 250, fresh=True)
        except Exception:
            continue
        for _d, ctype, name, value, _c in entries:
            blob = f"{name or ''} {value or ''}".lower()
            if "spotify" in blob:
                _SPOTIFY_PID = str(cand.ProcessId)
                _SPOTIFY_PID_TS = time.time()
                return cand
    return None


def _norm(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace - for title matching."""
    t = (text or "").replace("\xa0", " ").lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


# ---------------------------------------------------------------- rows
# Nearly every real app shows a LIST of similar things - search results, chat
# threads, files, settings, songs - and gives each row the same generic
# buttons ("Play", "Open", "Delete", "Chats"). Matching a control by its own
# name therefore cannot tell one row from another: WhatsApp exposes two
# buttons named "Chats", Chrome two named "Tab search", and Spotify names the
# top result's button just "Play" while every decoy is "Play <full title>".
#
# So Jarvis addresses a control by the ROW it lives in: find the row whose
# own title answers the request, then act on the button inside that row.

_ROW_CONTAINERS = {"DataGrid", "List", "Tree", "Table"}


def _row_from_node(node):
    """(title, kind, detail, button_control) from one snapshot node."""
    title = node.name or ""
    kind = detail = ""
    btn = None
    stack = [(node, 0)]
    seen = 0
    while stack and seen < 80:
        cur, depth = stack.pop(0)
        for ch in cur.children:
            seen += 1
            if ch.ctype == "Button" and btn is None and ch.name.strip():
                btn = ch.ctrl
            if not kind and ch.ctype in ("DataItem", "Text") and "•" in ch.name:
                parts = [p.strip() for p in ch.name.replace("\xa0", " ").split("•")]
                if len(parts) >= 2 and parts[0]:
                    kind, detail = parts[0].lower(), parts[1]
            if depth < 4:
                stack.append((ch, depth + 1))
    if not title and btn is not None:
        try:
            title = btn.Name or ""
        except Exception:
            pass
    if btn is None:
        btn = node.ctrl  # rows without a button are clicked themselves
    return title, kind, detail, btn


def rows(win, max_nodes: int = 700, fresh: bool = False):
    """Every list row in a window, in page order: [(title, kind, detail, ctrl)].

    Works on any app. A row is a child of a DataGrid / List / Tree / Table,
    which is how Windows reports list content for Spotify, WhatsApp, Explorer,
    Settings and most WinUI apps alike.
    """
    snap = _snapshot(win, fresh=fresh)
    tree = snap.get("tree")
    if tree is not None:
        out = []

        def walk(nodes):
            for n in nodes:
                if n.ctype in _ROW_CONTAINERS:
                    for ch in n.children:
                        title, kind, detail, btn = _row_from_node(ch)
                        if title or btn is not None:
                            out.append((title, kind, detail, btn))
                walk(n.children)

        walk(tree)
        return out
    # Fallback for the live walker (no tree): the old live-children method.
    out = []
    for _depth, ctype, _name, _value, grid in snap["entries"][:max_nodes]:
        if ctype not in _ROW_CONTAINERS:
            continue
        try:
            kids = grid.GetChildren()
        except Exception:
            continue
        for row in kids:
            try:
                if row.IsOffscreen:
                    continue
            except Exception:
                pass
            title, kind, detail, btn = row_info(row)
            if title or btn is not None:
                out.append((title, kind, detail, btn))
    return out


def row_info(row):
    """Pull (title, kind, detail, primary_button) out of one live list row."""
    title = ""
    try:
        title = row.Name or ""
    except Exception:
        pass
    kind = detail = ""
    btn = None
    stack = [(row, 0)]
    seen = 0
    while stack and seen < 80:
        ctrl, depth = stack.pop(0)
        try:
            kids = ctrl.GetChildren()
        except Exception:
            continue
        for ch in kids:
            seen += 1
            try:
                ctype = ch.ControlTypeName.replace("Control", "")
                name = ch.Name or ""
            except Exception:
                continue
            if ctype == "Button" and btn is None and name.strip():
                btn = ch
            if not kind and ctype in ("DataItem", "Text") and "•" in name:
                parts = [p.strip() for p in name.replace("\xa0", " ").split("•")]
                if len(parts) >= 2 and parts[0]:
                    kind, detail = parts[0].lower(), parts[1]
            if depth < 4:
                stack.append((ch, depth + 1))
    if not title and btn is not None:
        try:
            title = btn.Name or ""
        except Exception:
            pass
    if btn is None:
        btn = row
    return title, kind, detail, btn


def find_row(win, query: str, prefer_kind: str = "", max_nodes: int = 700, fresh: bool = False):
    """The list row that best answers `query`: (title, kind, detail, button).

    Returns (None, reason) when nothing plausible is on screen, so callers can
    report a real failure instead of clicking an arbitrary row.
    """
    items = rows(win, max_nodes, fresh=fresh)
    if not items:
        return None, "no list rows in this window"
    best, best_score = None, 0.0
    for i, (title, kind, detail, btn) in enumerate(items):
        if btn is None:
            continue
        s = score_row(title, kind, detail, query, i, prefer_kind)
        if best is None or s > best_score:
            best, best_score = (title, kind, detail, btn), s
    if best is None or best_score <= 0:
        return None, f"no row matching {query!r} (saw: {', '.join(t for t, _k, _d, _b in items[:6] if t)[:120]})"
    return best, None


# Words that mark a DIFFERENT item with the same name: a live cut, a remix, a
# karaoke track, a "Mix". If the user did not ask for one, a row carrying it
# is a decoy. "Mix - The 1975 - About You (Official)" matched every word of
# "About You The 1975" and used to beat the real track.
#
# Only words that genuinely change WHICH item it is. Generic prepositions and
# filler ("from", "official", "video", "audio") are left out: they appear in
# ordinary titles and wrongly pushed the requested version down.
_VARIANT_WORDS = {
    "live", "remix", "remixed", "karaoke", "instrumental", "acoustic", "cover",
    "slowed", "reverb", "mix", "playlist", "session", "version", "edit",
    "radio", "extended", "demo", "unplugged", "stripped", "sped", "nightcore",
    "anniversary", "remaster", "remastered", "tribute", "medley", "lofi", "8d",
}


def score_row(title, kind, detail, query, index=0, prefer_kind=""):
    """How well does this row answer the request? Higher is better.

    A row's identity is its title AND its subtitle: "About You" / "Song • The
    1975" answers "the 1975 about you" completely, while the artist row "The
    1975" answers only half of it. Scoring title alone let the artist row win
    whenever the user said the artist first, so coverage is measured over both.
    """
    t, q = _norm(title), _norm(query)
    if not t or not q:
        return -1e9
    tw, qw = set(t.split()), set(q.split())
    dn = _norm(detail)
    dw = set(dn.split())
    score = 0.0
    if t == q:
        score += 1000
    elif q.startswith(t) or t.startswith(q):
        score += 400
    whole = tw | dw
    hits = len(whole & qw)
    score += hits * 60
    score += 100.0 * hits / max(1, len(qw))
    if dw & qw:
        score += 150
    if prefer_kind and kind.startswith(prefer_kind):
        score += 150
    for w in tw:
        if w in _VARIANT_WORDS:
            score += 250 if w in qw else -200
    score -= index * 25  # ties go to the app's own ranking
    return score


def _search_page_matches(win, query: str) -> bool:
    """Is this window already showing search results for `query`?

    Re-navigating costs a full page load (2-4 s). Asking for the same song
    twice in a row is common, so skip the trip when the page is already right.
    """
    q = set(_norm(query).split())
    if not q:
        return False
    try:
        for child in win.GetChildren():
            for node in [child] + list(child.GetChildren() or []):
                try:
                    name = node.Name or ""
                except Exception:
                    continue
                low = name.lower()
                if low.startswith("search for ") and "spotify" in low:
                    page = set(_norm(name).split())
                    return bool(q & page) and len(q & page) >= min(2, len(q))
    except Exception:
        pass
    return False


def _now_playing(entries):
    """(is_playing, title, artist) from Spotify's now-playing bar."""
    playing = any((n or "").strip().lower() == "pause" for _d, _t, n, _v, _c in entries)
    for _d, _t, name, _v, _c in entries:
        n = (name or "")
        if n.lower().startswith("now playing:"):
            body = n.split(":", 1)[1].strip()
            title, _, artist = body.partition(" by ")
            return playing, title.strip(), artist.strip()
    return playing, "", ""


# Transport words are not song names. The model reached for
# spotify_play {"query": "pause"} to pause the music; searching Spotify for
# the word "pause" is nonsense. A media key does the real job in any app.
_TRANSPORT_QUERY = re.compile(
    r"^\s*(pause|play|resume|stop|next|previous|prev|skip|forward|back|"
    r"mute|unmute|shuffle|repeat|loop)\s*(it|this|that|the)?\s*"
    r"(music|song|track|video|audio|playback)?\s*$",
    re.I,
)


def _transport_action(query: str):
    """Map a transport phrase to a media-key action, or None if it is a real query."""
    m = _TRANSPORT_QUERY.match(query or "")
    if not m:
        return None
    word = m.group(1).lower()
    return {
        "pause": "play_pause", "play": "play_pause", "resume": "play_pause",
        "stop": "play_pause", "next": "next", "skip": "next", "forward": "next",
        "previous": "prev", "prev": "prev", "back": "prev",
    }.get(word, "play_pause")


def _track_matches(title: str, artist: str, words: list) -> bool:
    """Does the now-playing bar match the row we clicked?

    The bar often shows only the title ("About You") while the row is
    "About You - The 1975". Requiring every row word in the title alone
    reported WRONG_TRACK for the right song. Match against title+artist,
    or accept the title when its words are a subset of the row's words.
    """
    hay = _norm(f"{title} {artist}")
    tw = [w for w in _norm(title).split() if len(w) > 2]
    return bool(words) and (all(w in hay for w in words) or (tw and all(w in words for w in tw)))


def spotify_play(query: str) -> str:
    """Open Spotify, search for `query` and press Play on the best result row."""
    from urllib.parse import quote

    act = _transport_action(query)
    if act:
        # A media key is the right hand for this, and it works whatever app
        # is playing - no window hunting, no searching for the word "pause".
        return media_key(act)

    # API-first: two HTTP calls when Spotify credentials are configured, and
    # the player state itself proves what is playing. Falls through to the
    # window path below when credentials are absent or the API refuses.
    try:
        from . import spotify_api

        if spotify_api.available():
            out = spotify_api.play(query)
            if not out.startswith("ERROR"):
                return out
            print(f"  (spotify api: {out[:70]} — using the window instead)")
    except Exception as exc:  # noqa: BLE001
        print(f"  (spotify api failed: {str(exc)[:60]} — using the window instead)")

    win = _find_spotify_window()
    if win is None or not _search_page_matches(win, query):
        subprocess.Popen(["cmd", "/c", "start", "", "spotify:search:" + quote(query)])
        deadline = time.time() + config.LOAD_WAIT_S
        while time.time() < deadline:
            if cancel.requested():
                return "FAILED: stopped by the user"
            time.sleep(0.25)
            win = _find_spotify_window()
            if win is not None:
                break
    if win is None:
        return f"ERROR[SPOTIFY_NOT_FOUND]: {config.slow_load('Spotify')}"
    try:
        win.SetActive()
    except Exception:
        pass

    # Wait for the result rows to render, then pick the row by its own title.
    best, err = None, "no rows yet"
    end = time.time() + config.LOAD_WAIT_S
    while time.time() < end:
        if cancel.requested():
            return "FAILED: stopped by the user"
        best, err = find_row(win, query, prefer_kind="song", fresh=True)
        if best is not None:
            break
        time.sleep(0.15)
    if best is None:
        return f"ERROR[NO_RESULTS]: {config.slow_load('the Spotify results')} ({err})"

    row_title, _kind, _detail, btn = best
    _matches = _track_matches

    # Already playing the requested track? Clicking Play again would PAUSE it
    # (that happened live: a retry returned "playback did not start").
    want = [w for w in _norm(row_title).split() if len(w) > 2]
    _p, _t, _a = _now_playing(collect_ctrl(win, 300, fresh=True))
    if _p and _t and _matches(_t, _a, want):
        return f"Playing {_t} on Spotify."

    out = invoke_control(btn)

    # Prove playback AND prove it is the track we clicked. A "Pause" button
    # only proves *something* is playing: Spotify carries on with whatever
    # was already on, and Jarvis announced "Playing Nadiyon Paar..." for a
    # request for "About You". The now-playing bar must name the row we hit.
    end = time.time() + 5
    last_title = ""
    while time.time() < end:
        time.sleep(0.25)
        playing, title, artist = _now_playing(collect_ctrl(win, 300, fresh=True))
        if not playing or not title:
            continue
        last_title = title
        if _matches(title, artist, want):
            return f"Playing {title} on Spotify."
    if last_title:
        return (
            f"ERROR[WRONG_TRACK]: pressed play on {row_title!r} but Spotify is playing "
            f"{last_title!r}. The right track was not started."
        )
    return f"ERROR[NOT_PLAYING]: pressed play on {row_title!r} but playback did not start"


def media_key(action: str = "play_pause") -> str:
    """Global media key: play/pause (0xB3), next (0xB0), prev (0xB1). Works on whatever is playing."""
    vk = {"play_pause": 0xB3, "next": 0xB0, "prev": 0xB1}.get(action, 0xB3)
    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
    ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
    return f"pressed media {action}"


def click_row(window: str, query: str, prefer_kind: str = "") -> str:
    """Find the list row that answers `query` in ANY app and press its button.

    The general form of what spotify_play does, for every other list-based
    app: a chat thread in WhatsApp, a file in Explorer, a result in Settings.
    Addresses the control by the row it lives in, so duplicate button names
    ("Chats", "Open", "Play") can no longer pick the wrong item.
    """
    win = _find_window(window)
    if win is None:
        return f"ERROR[NOT_FOUND]: no window matching {window!r}. Try list_windows."
    try:
        win.SetActive()
    except Exception:
        pass
    best, err = None, "no rows yet"
    # Short wait: if the window has no list rows at all, polling for 6 s only
    # stalls the turn (measured 6.8 s for a Chrome window with no rows).
    end = time.time() + 1.6
    while time.time() < end:
        best, err = find_row(win, query, prefer_kind=prefer_kind, fresh=True)
        if best is not None:
            break
        time.sleep(0.15)
    if best is None:
        return f"ERROR[NO_ROWS]: {err}"
    title, _kind, _detail, btn = best
    out = invoke_control(btn)
    if out.startswith("ERROR"):
        return out
    _LAST_ROW["title"] = title
    return _with_focus(f"pressed {title!r}")
