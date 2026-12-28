"""Virtual desktop test harness — complex tasks on a simulated PC.

This machine has no hypervisor (no Hyper-V / VirtualBox / VMware / QEMU, WSL
blocked), so the "virtual machine" here is an in-process simulated desktop:
real UI trees (Calculator, WhatsApp-like list, Spotify-like search page with
decoy rows), real Jarvis code paths (brain loop, streaming plan execution,
reflex.run_plan, rows/find_row/score_row, click_row, spotify_play,
verification, stale ids, hit-test, consent), and a scripted model stream so
no network or real desktop input is used.

Run:  python test_virtual_desktop.py
"""
import os as _os
_os.environ.setdefault("JARVIS_WEB", "0")  # simulated desktop: never start a real browser
import json
import os
import sys
import time
import types

import _test_isolation  # noqa: F401  (never write the owner's real stores)
from jarvis import brain, config, desktop, memory, recipes, reflex, router, safety, tools, voice
from jarvis import latency as _latency
_latency.write = lambda *a, **k: None  # test runs stay out of the live timing log

PASS = 0
FAIL = 0
FAILED = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  FAIL {name}  {detail}")


# =====================================================================
# Virtual controls
# =====================================================================


class VRect:
    def __init__(self, x, y, w, h):
        self.left, self.top, self.right, self.bottom = x, y, x + w, y + h


class VCtrl:
    """A fake UI Automation control with the attributes Jarvis touches."""

    def __init__(self, name, ctype="Button", x=0, y=0, w=120, h=28,
                 children=None, on_invoke=None, value="", password=False, cls=""):
        self.Name = name
        self.ControlTypeName = ctype if ctype.endswith("Control") else ctype + "Control"
        self.BoundingRectangle = VRect(x, y, w, h)
        self.children = list(children or [])
        self.on_invoke = on_invoke
        self._value = value
        self.IsPassword = password
        self.IsOffscreen = False
        self.NativeWindowHandle = 0
        self.ProcessId = 0
        self.ClassName = cls
        self._parent = None
        for c in self.children:
            c._parent = self
        self.invoked = 0
        self.clicked = 0

    def GetChildren(self):
        return list(self.children)

    def GetTopLevelControl(self):
        n = self
        while n._parent is not None:
            n = n._parent
        return n

    def SetActive(self):
        return True

    def invoke(self):
        self.invoked += 1
        if self.on_invoke is not None:
            self.on_invoke()
        return True

    def set_value(self, text):
        self._value = text


class VWindow(VCtrl):
    def __init__(self, name, children=None, cls="Window", pid=1, hwnd=0):
        super().__init__(name, "Window", 0, 0, 900, 700, children, cls=cls)
        self.ProcessId = pid
        self.NativeWindowHandle = hwnd


# =====================================================================
# Fake desktop environment
# =====================================================================


class VirtualDesktop:
    def __init__(self):
        self.windows = {}
        self.next_hwnd = 100
        self.calls = []          # record of side-effect calls (click, glide, keys...)
        self.popen = []
        self.ground_calls = 0
        self.foreground = None
        self._saved = {}

    # -- window helpers -------------------------------------------------
    def add_window(self, name, children=None, cls="Window", pid=None):
        self.next_hwnd += 1
        w = VWindow(name, children, cls=cls, pid=pid or self.next_hwnd, hwnd=self.next_hwnd)
        self.windows[name] = w
        if self.foreground is None:
            self.foreground = w
        return w

    # -- snapshot from the fake tree ------------------------------------
    def snapshot(self, win, fresh=False, max_nodes=700):
        hwnd = win.NativeWindowHandle
        now = time.monotonic()
        hit = desktop._SNAP_CACHE.get(hwnd)
        if hit is not None and not fresh and now - hit["ts"] < desktop._SNAP_TTL:
            return hit
        entries, roots = [], []

        def rec(v, depth, siblings):
            ctype = v.ControlTypeName.replace("Control", "")
            name = v.Name or ""
            value = v._value if (ctype == "Edit" and not v.IsPassword) else ""
            interesting = bool(name) or ctype in desktop._INTERESTING or bool(value)
            node = None
            if interesting:
                node = desktop._Node(depth, ctype, name, value, v)
                entries.append((depth, ctype, name, value, v))
                siblings.append(node)
            cd = depth + 1 if interesting else depth
            for ch in v.children:
                rec(ch, cd, node.children if node is not None else siblings)

        for ch in win.children:
            rec(ch, 0, roots)
        gen = desktop._SNAP_GEN.get(hwnd, 0) + 1
        desktop._SNAP_GEN[hwnd] = gen
        snap = {"ts": now, "entries": entries, "tree": roots, "gen": gen}
        desktop._SNAP_CACHE[hwnd] = snap
        return snap

    def find_window(self, query):
        q = (query or "").strip().lower()
        if not q:
            return None
        if q.isdigit():
            for w in self.windows.values():
                if str(getattr(w, "ProcessId", "")) == q:
                    return w
        for name, w in self.windows.items():
            live = (getattr(w, "Name", "") or name).lower()
            if q in live or q in name.lower():
                return w
        return None

    def control_from_point(self, x, y):
        """Topmost fake control whose rect contains the point (foreground first)."""
        order = [self.foreground] + [w for w in self.windows.values() if w is not self.foreground]
        for w in order:
            if w is None:
                continue
            hit = None

            def walk(v):
                nonlocal hit
                r = v.BoundingRectangle
                if r.left <= x <= r.right and r.top <= y <= r.bottom:
                    hit = v
                    for c in v.children:
                        walk(c)

            walk(w)
            if hit is not None:
                return hit
        return None

    # -- install / restore ---------------------------------------------
    def install(self):
        saved = self._saved
        saved["_find_window"] = desktop._find_window
        saved["_snapshot"] = desktop._snapshot
        saved["collect"] = desktop.collect
        saved["collect_ctrl"] = desktop.collect_ctrl
        saved["invoke_control"] = desktop.invoke_control
        saved["set_text_control"] = desktop.set_text_control
        saved["_find_spotify_window"] = desktop._find_spotify_window
        saved["_search_page_matches"] = desktop._search_page_matches
        saved["subprocess.Popen"] = desktop.subprocess.Popen
        saved["_glide_to"] = desktop._glide_to
        saved["_mouse_click"] = desktop._mouse_click
        saved["_wait_input_gap"] = desktop._wait_input_gap
        saved["_idle_ms"] = desktop._idle_ms
        saved["ControlFromPoint"] = desktop.auto.ControlFromPoint
        saved["media_key"] = desktop.media_key
        saved["_hotkey"] = desktop._hotkey
        saved["open_app"] = desktop.open_app
        saved["ground_foreground"] = desktop.ground_foreground
        saved["focus_window"] = desktop.focus_window
        saved["type_text"] = desktop.type_text
        saved["press_keys"] = desktop.press_keys
        saved["window_titles"] = desktop.window_titles
        saved["shortcut"] = desktop.shortcut
        saved["focus_signature"] = desktop.focus_signature
        saved["focus_info"] = desktop.focus_info
        saved["window_action"] = desktop.window_action
        saved["_fg_info"] = desktop._fg_info

        vd = self
        desktop._SNAP_CACHE.clear()  # no stale snapshots from a previous scenario's hwnd
        desktop._find_window = vd.find_window
        desktop._snapshot = vd.snapshot
        desktop.collect = lambda window, max_nodes=120, fresh=False: (
            (vd.find_window(window), vd.snapshot(vd.find_window(window), fresh=fresh)["entries"][:max_nodes])
            if vd.find_window(window) is not None else (None, [])
        )
        desktop.collect_ctrl = lambda win, max_nodes=120, fresh=False: vd.snapshot(win, fresh=fresh)["entries"][:max_nodes]
        desktop.invoke_control = lambda ctrl: (
            f"invoked {ctrl.Name!r}" if ctrl.invoke() else f"ERROR[NOT_INVOKABLE]: {ctrl.Name!r}"
        )
        desktop.set_text_control = lambda ctrl, text: (
            "ERROR[PASSWORD_FIELD]: no" if ctrl.IsPassword
            else (ctrl.set_value(text), f"set text of {ctrl.Name!r}")[1]
        )
        desktop._find_spotify_window = lambda: vd.find_window("Spotify")
        desktop._search_page_matches = lambda win, query: True  # never launch a real browser
        desktop.subprocess.Popen = lambda *a, **k: vd.popen.append(a)
        # never photograph the real screen (it would be sent to the vision model)
        from jarvis import vision as _vision

        def _no_screen(*a, **k):
            raise RuntimeError("screen capture is switched off in this test")
        for _n in ("_grab", "_grab_marked"):
            saved["vision." + _n] = getattr(_vision, _n)
            setattr(_vision, _n, _no_screen)
        desktop._glide_to = lambda x, y, duration=0.12: vd.calls.append(("glide", x, y))
        desktop._mouse_click = lambda: vd.calls.append(("click",))
        desktop._wait_input_gap = lambda quiet_ms=250, max_wait_ms=700: True
        desktop._idle_ms = lambda: 10 ** 9
        desktop.auto.ControlFromPoint = vd.control_from_point
        desktop.media_key = lambda action="play_pause": (vd.calls.append(("media", action)), f"media {action}")[1]
        desktop._hotkey = lambda combo: vd.calls.append(("hotkey", combo))
        desktop.open_app = lambda name: (vd.calls.append(("open", name)), vd.open_app(name))[1]
        desktop.ground_foreground = lambda max_nodes=30: (setattr(vd, "ground_calls", vd.ground_calls + 1), "")[1]
        desktop.focus_window = lambda name: (setattr(vd, "foreground", vd.find_window(name)), True)[1]
        desktop.type_text = lambda text: (vd.calls.append(("type", text)), vd.type_text(text))[1]
        desktop.press_keys = lambda keys: (vd.calls.append(("keys", keys)), f"pressed {keys}")[1]
        desktop.window_titles = lambda limit=14: "; ".join(w.Name for w in list(vd.windows.values())[:limit])
        desktop.focus_signature = lambda: None
        desktop.focus_info = lambda: ""
        desktop.window_action = lambda action, window=None: (vd.calls.append(("window", action, window)), f"{action}: done")[1]
        desktop._fg_info = lambda: (1, getattr(vd.foreground, "Name", "") or "")

        def _shortcut(combo, app=None, expect_change=True):
            if app:
                target = vd.find_window(app)
                if target is None:
                    return f"ERROR[NOT_FOUND]: no window matching {app!r}"
                vd.foreground = target
            vd.calls.append(("shortcut", combo, app))
            return "ok"

        desktop.shortcut = _shortcut

    def open_app(self, name):
        """Fake launch: 'notepad' creates a Notepad window with an empty editor."""
        low = (name or "").lower()
        if "notepad" in low and "Notepad" not in self.windows:
            edit = VCtrl("Text editor", "Edit", 10, 10, 400, 200, value="")
            w = self.add_window("Notepad", [edit], cls="Notepad", pid=444)
            self.foreground = w
        return f"launched {name}"

    def type_text(self, text):
        """Fake typing: appends to the Edit control of the foreground window."""
        w = self.foreground
        if w is None:
            return "typed 0 characters"
        for c in w.children:
            if c.ControlTypeName == "EditControl":
                c._value = (c._value or "") + text
                return f"typed {len(text)} characters"
        return f"typed {len(text)} characters"

    def restore(self):
        for k, v in self._saved.items():
            if k == "subprocess.Popen":
                desktop.subprocess.Popen = v
            elif k.startswith("vision."):
                from jarvis import vision as _vision
                setattr(_vision, k[len("vision."):], v)
            elif k == "ControlFromPoint":
                desktop.auto.ControlFromPoint = v
            else:
                setattr(desktop, k, v)


# =====================================================================
# Apps
# =====================================================================


def make_calculator(vd):
    st = {"expr": [], "display": "Display is 0"}

    def press(ch):
        def _f():
            if ch == "=":
                try:
                    st["display"] = "Display is " + str(eval("".join(st["expr"])))
                except Exception:
                    st["display"] = "Display is error"
                st["expr"] = []
            else:
                st["expr"].append(ch)
        return _f

    disp = VCtrl("Display is 0", "Text", 20, 10, 240, 40)
    keys = [
        VCtrl("Seven", "Button", 10, 100, 50, 50, on_invoke=press("7")),
        VCtrl("Multiply by", "Button", 70, 100, 50, 50, on_invoke=press("*")),
        VCtrl("Eight", "Button", 130, 100, 50, 50, on_invoke=press("8")),
        VCtrl("Equals", "Button", 190, 100, 50, 50, on_invoke=press("=")),
        VCtrl("Clear", "Button", 250, 100, 50, 50, on_invoke=lambda: st.update(expr=[], display="Display is 0")),
    ]
    win = vd.add_window("Calculator", [disp] + keys, cls="ApplicationFrameWindow", pid=111)

    # keep the display control's name in sync with state on every read
    orig_children = win.children

    class _LiveDisplay(VCtrl):
        @property
        def Name(self):  # noqa: N802
            return st["display"]

        @Name.setter
        def Name(self, v):
            pass

    disp.__class__ = _LiveDisplay
    return win, st


def make_whatsapp(vd):
    st = {"chat": None}

    def open_chat(name):
        return lambda: st.update(chat=name)

    def row(name):
        t = VCtrl(name, "Text", 0, 0, 80, 20)
        return VCtrl(name, "DataItem", 0, 0, 200, 40, children=[t], on_invoke=open_chat(name))

    rows = [row("Daniel Bhai"), row("Alex Raza"), row("Mummy"), row("Office Group")]
    lst = VCtrl("Chats", "List", 0, 0, 220, 300, children=rows)
    win = vd.add_window("WhatsApp", [lst], cls="ApplicationFrameWindow", pid=222)
    return win, st


def make_spotify(vd, wrong_song=False):
    st = {"playing": None, "title": "", "artist": ""}
    now_text = VCtrl("", "Text", 0, 600, 300, 20)
    pause_btn = VCtrl("Pause", "Button", 0, 630, 60, 30)
    pause_btn.is_playing_marker = True

    def play(title, artist, real=None):
        def _f():
            st["playing"] = (title, artist)
            st["title"] = real or title
            st["artist"] = artist
            now_text.Name = f"Now playing: {st['title']} by {artist}"
            if pause_btn not in win.children:
                win.children.append(pause_btn)
        return _f

    def track(title, kind, artist, btn_name):
        kids = [VCtrl(f"{kind} • {artist}" if artist else kind, "Text", 0, 0, 100, 20)]
        kids.append(VCtrl(btn_name, "Button", 0, 0, 30, 30,
                          on_invoke=play(title, artist, "River Song" if wrong_song else None)))
        return VCtrl(title, "DataItem", 0, 0, 300, 50, children=kids)

    grid = VCtrl("Search results", "DataGrid", 0, 100, 500, 400, children=[
        track("About You", "Song", "The 1975", "Play"),
        track("About You - Live from Madison Square Garden", "Song", "The 1975", "Play About You - Live"),
        track("Mix - The 1975 - About You (Official)", "Playlist", "", "Play Mix - The 1975 - About You"),
        track("The 1975", "Artist", "", "Play The 1975"),
    ])
    win = vd.add_window("Spotify Free", [grid, now_text], cls="Chrome_WidgetWin_1", pid=333)
    return win, st


# =====================================================================
# Scripted model stream
# =====================================================================


class _Delta:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []


class _Choice:
    def __init__(self, delta):
        self.delta = delta


class _Chunk:
    def __init__(self, delta):
        self.choices = [_Choice(delta)]


class _TC:
    def __init__(self, index, id, name, args):
        self.index = index
        self.id = id
        self.function = types.SimpleNamespace(name=name, arguments=args)


class ScriptedModel:
    """Replays a list of replies (text or tool call) in order."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.i = 0
        self.seen = []

    def open_stream(self, messages, tool_schemas, think=None):
        self.seen.append([m.get("role") for m in messages])
        reply = self.replies[self.i] if self.i < len(self.replies) else ("text", "Done.")
        self.i += 1
        kind = reply[0]

        def gen():
            if kind == "text":
                text = reply[1]
                for piece in [text[: max(1, len(text) // 2)], text[max(1, len(text) // 2):]]:
                    if piece:
                        yield _Chunk(_Delta(content=piece))
            else:
                _, name, args = reply
                payload = json.dumps(args)
                yield _Chunk(_Delta(tool_calls=[_TC(0, f"call_{self.i}", name, payload)]))

        return gen(), "scripted"


def install_model(replies):
    model = ScriptedModel(replies)
    saved = router.open_stream
    router.open_stream = model.open_stream
    return model, saved


def restore_model(saved):
    router.open_stream = saved


# =====================================================================
# Scenarios
# =====================================================================


def scenario_calculator_plan():
    """Complex task 1: brain streams a 5-step plan on Calculator; runs locally."""
    print("\n[1] Complex task: 'open calculator and work out 7 times 8' (streamed plan)")
    vd = VirtualDesktop()
    calc, st = make_calculator(vd)
    vd.foreground = calc
    vd.install()

    # stub side-effect stores so nothing real is touched
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety.CONSENT_PATH.unlink(missing_ok=True)
    safety._CONSENT = None

    steps = [
        {"do": "invoke", "name": "Seven"},
        {"do": "invoke", "name": "Multiply by"},
        {"do": "invoke", "name": "Eight"},
        {"do": "invoke", "name": "Equals"},
        {"do": "expect", "text": "Display is 56"},
    ]
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Calculator", "steps": steps}),
        ("text", "56."),
    ])
    confs = []

    def confirm(p):
        confs.append(p)
        return True

    hist = [{"role": "user", "content": "open calculator and work out 7 times 8"}]
    t0 = time.perf_counter()
    os.environ["JARVIS_APP_CONSENT"] = "1"  # opt-in consent: asked once on first use
    try:
        answer = brain.ask(hist, confirm=confirm, voice=True, quick_return=True)
    finally:
        os.environ.pop("JARVIS_APP_CONSENT", None)
    dt = time.perf_counter() - t0
    print(f"       answer={answer!r} in {dt:.2f}s; confirms={len(confs)}")
    check("calculator result is 56", st["display"] == "Display is 56", st["display"])
    check("brain answered without a verify lap", "56" in answer and len(model.replies) == model.i, f"laps={model.i}")
    check("first-use consent asked once", len(confs) == 1, f"{confs}")
    check("the screen was pre-read (front window or the named app)", vd.ground_calls == 1 or brain._named_window(hist[0]["content"]), f"{vd.ground_calls}")
    check("run_plan executed 4 invokes", sum(c.invoked for c in calc.children[1:]) == 4,
          f"{[c.invoked for c in calc.children[1:]]}")

    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_whatsapp_row():
    """Complex task 2: click a row in a list app (duplicate rows, no buttons)."""
    print("\n[2] Complex task: 'open the chat with Daniel Bhai' (row addressing)")
    vd = VirtualDesktop()
    wa, st = make_whatsapp(vd)
    vd.install()
    out = desktop.click_row("WhatsApp", "Daniel Bhai")
    print(f"       click_row -> {out!r}; chat={st['chat']!r}")
    check("row resolved to Daniel Bhai", st["chat"] == "Daniel Bhai", str(st))
    check("reports pressed row", "Daniel Bhai" in out, out)
    # wrong row must not be clicked
    out2 = desktop.click_row("WhatsApp", "Office Group")
    check("second row also resolvable", st["chat"] == "Office Group", str(st))
    vd.restore()


def scenario_spotify():
    """Complex task 3: play a song on a search page full of decoys."""
    print("\n[3] Complex task: 'play About You by The 1975 on Spotify' (decoy rows)")
    vd = VirtualDesktop()
    sp, st = make_spotify(vd, wrong_song=False)
    vd.install()
    out = desktop.spotify_play("About You The 1975")
    print(f"       spotify_play -> {out!r}; playing={st['playing']!r}")
    check("picked the real track, not a decoy", st["playing"] == ("About You", "The 1975"), str(st["playing"]))
    check("verified playback", out.startswith("Playing About You"), out)
    vd.restore()

    print("\n[3b] Wrong-track detection: Spotify plays a different song after the click")
    vd2 = VirtualDesktop()
    sp2, st2 = make_spotify(vd2, wrong_song=True)
    vd2.install()
    out2 = desktop.spotify_play("About You The 1975")
    print(f"       spotify_play -> {out2!r}")
    check("wrong track reported as ERROR, not success", out2.startswith("ERROR[WRONG_TRACK]"), out2)
    vd2.restore()


def scenario_stale_and_hit_test():
    """Complex task 4: stale ids and obscured clicks are refused."""
    print("\n[4] Safety: stale element ids + obscured target")
    vd = VirtualDesktop()
    calc, st = make_calculator(vd)
    vd.install()
    txt = desktop.read_window("Calculator", 20)
    eid = None
    for line in txt.splitlines()[1:]:
        parts = line.strip().split()
        if parts and parts[0].startswith("e"):
            eid = parts[0]
            break
    ok_before = desktop.invoke(eid).startswith("invoked")
    desktop.invalidate()
    after = desktop.invoke(eid)
    print(f"       invoke before invalidate ok={ok_before}; after={after!r}")
    check("id works before invalidate", ok_before)
    check("stale id refused with STALE_SNAPSHOT", after.startswith("ERROR[STALE_SNAPSHOT]"), after)

    # obscured: ControlFromPoint returns a control from another window
    other = VCtrl("Overlay", "Window", 0, 0, 900, 700)
    btn = calc.children[1]  # "Seven"
    vd.foreground = other  # foreground is a different window covering everything
    # make the hit-test's top control belong to the overlay window
    orig = desktop.auto.ControlFromPoint
    desktop.auto.ControlFromPoint = lambda x, y: other
    try:
        out = desktop._click_control(btn)
    finally:
        desktop.auto.ControlFromPoint = orig
    print(f"       click on covered button -> {out!r}")
    check("obscured click refused with WINDOW_OBSCURED", out.startswith("ERROR[WINDOW_OBSCURED]"), out)
    check("no real click was dispatched", ("click",) not in vd.calls, str(vd.calls))
    vd.restore()


def scenario_escalation():
    """Complex task 5: ALL tools are sent from lap 1 (no keyword narrowing)."""
    print("\n[5] All tools from lap 1: no narrowing")
    vd = VirtualDesktop()
    wa, st = make_whatsapp(vd)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None

    model, saved_router = install_model([
        ("tool", "click_row", {"window": "WhatsApp", "row": "Daniel Bhai"}),
        ("text", "Opened the chat with Daniel Bhai."),
    ])
    events = []
    hist = [{"role": "user", "content": "daniel bhai, what is the capital of france?"}]  # -> 'chat' profile (no tools)
    answer = brain.ask(hist, on_event=lambda k, d: events.append((k, d)), confirm=lambda p: True)
    print(f"       answer={answer!r}; events={[e for e in events if e[0]=='tools']}")
    check("all tools sent on the first lap", any(k == "tools" and d == "33 tools" for k, d in events), str(events))
    check("no profile narrowing / escalation needed", not any("escalated" in d for k, d in events if k == "tools"), str(events))
    check("a first-lap click_row in WhatsApp is refused (whatsapp tool only)", st["chat"] is None, str(st))
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_open_and_type():
    """Complex task 6: 'open notepad and type hello world' — launch, type, expect."""
    print("\n[6] Complex task: 'open notepad and type hello world' (launch -> type -> expect)")
    vd = VirtualDesktop()
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety.CONSENT_PATH.unlink(missing_ok=True)
    safety._CONSENT = None

    steps = [
        {"do": "open", "app": "notepad.exe"},
        {"do": "wait", "seconds": 0.1},
        {"do": "type", "text": "hello world"},
        {"do": "expect", "text": "hello world"},
    ]
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Notepad", "steps": steps}),
        ("text", "Done — typed hello world in Notepad."),
    ])
    hist = [{"role": "user", "content": "open notepad and type hello world"}]
    answer = brain.ask(hist, confirm=lambda p: True, voice=True, quick_return=True)
    print(f"       answer={answer!r}; calls={vd.calls}")
    check("notepad window was opened", "Notepad" in vd.windows, str(list(vd.windows)))
    edit = vd.windows["Notepad"].children[0] if "Notepad" in vd.windows else None
    check("text landed in the editor", edit is not None and edit._value == "hello world", getattr(edit, "_value", None))
    check("expect passed -> verified answer", "hello world" in answer, answer)
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_reads_not_loopbreaker():
    """Complex task 7: repeated read-only calls (re-listing windows) are not a loop."""
    print("\n[7] Repeated list_windows after actions must not trigger the loop breaker")
    vd = VirtualDesktop()
    calc, st = make_calculator(vd)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None

    model, saved_router = install_model([
        ("tool", "list_windows", {}),
        ("tool", "list_windows", {}),
        ("tool", "list_windows", {}),
        ("text", "Both windows are closed."),
    ])
    hist = [{"role": "user", "content": "close two new windows that you just opened"}]
    answer = brain.ask(hist, confirm=lambda p: True, voice=True, quick_return=True)
    print(f"       answer={answer!r}")
    check("no loop-breaker abort on repeated reads", "repeated the same action" not in answer, answer)
    check("finished with the model's answer", "Both windows are closed" in answer, answer)
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_failing_tool_loop():
    """Complex task 8: failures with different args are left to the model."""
    print("\n[8] A tool failing with different arguments does not end the turn by itself")
    vd = VirtualDesktop()
    calc, st = make_calculator(vd)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None

    # tools.run returns ERROR for focus_window every time (different args)
    orig_run = tools.run
    tools.run = lambda name, args: f"ERROR[FOREGROUND_REFUSED]: cannot raise {args.get('window')}"
    model, saved_router = install_model([
        ("tool", "focus_window", {"window": "Chrome"}),
        ("tool", "focus_window", {"window": "DeepSeek Platform"}),
        ("tool", "focus_window", {"window": "16120"}),
        ("text", "should never be reached"),
    ])
    try:
        hist = [{"role": "user", "content": "bring chrome to the front"}]
        answer = brain.ask(hist, confirm=lambda p: True, voice=True, quick_return=True)
    finally:
        tools.run = orig_run
        restore_model(saved_router)
        (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
        vd.restore()
    print(f"       answer={answer!r}")
    check("no hard stop after 3 different failures", "failed 3 times" not in answer, answer)
    check("the model got its next lap", model.i >= 4, f"laps={model.i}")


def _stub_side_effects():
    """No real memory / recipes / audit writes during a scenario."""
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    return saved


def _restore_side_effects(saved):
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved


def scenario_quick_shortcut_app():
    """'open new tab in chrome' while CodeEditor is in front must target Chrome."""
    print("\n[9] Quick path: 'open new tab in chrome' with CodeEditor in front")
    vd = VirtualDesktop()
    vd.add_window("CodeEditor AI", [VCtrl("Editor", "Edit")], cls="Chrome_WidgetWin_1", pid=688)
    ch = vd.add_window("NVIDIA Corporation - Google Chrome", [VCtrl("Tab", "TabItem")], cls="Chrome_WidgetWin_1", pid=3556)
    vd.foreground = vd.windows["CodeEditor AI"]
    vd.install()
    try:
        out = voice.quick_answer("open new tab in chrome.")
        check("quick path reported success", out == "New tab open.", str(out))
        check("Chrome was focused before ctrl+t", vd.foreground is ch, getattr(vd.foreground, "Name", None))
        check("ctrl+t was sent after focusing Chrome", ("shortcut", "ctrl+t", "Chrome") in vd.calls, str(vd.calls))
    finally:
        vd.restore()


def scenario_close_plan_vanishes():
    """invoke Close -> wait -> expect old text on the closed window must verify."""
    print("\n[10] Close plan: trailing expect on a window that just closed")
    vd = VirtualDesktop()

    def _close():
        vd.windows.pop("New Tab - Google Chrome", None)

    w = vd.add_window("New Tab - Google Chrome", [VCtrl("Close", on_invoke=_close)], cls="Chrome_WidgetWin_1", pid=3556)
    vd.foreground = w
    vd.install()
    saved = _stub_side_effects()
    steps = [
        {"do": "invoke", "name": "Close"},
        {"do": "wait", "seconds": 0.05},
        {"do": "expect", "text": "jpmorgan"},
    ]
    model, saved_router = install_model([("tool", "run_plan", {"window": "New Tab - Google Chrome", "steps": steps, "done_answer": "Done."})])
    confs = []
    try:
        hist = [{"role": "user", "content": "close that chrome window you just opened."}]
        answer = brain.ask(hist, confirm=lambda p: (confs.append(p), True)[1], voice=True, quick_return=True)
        check("close plan verified without a second model lap", model.i == 1, f"laps={model.i}")
        check("user was not asked to confirm 'close' again", confs == [], str(confs))
        check("window is closed", "New Tab - Google Chrome" not in vd.windows)
        check("short local confirmation", answer == "Done.", answer)
    finally:
        restore_model(saved_router)
        _restore_side_effects(saved)
        vd.restore()


def scenario_unverified_not_spoken():
    """An unconfirmed claim must not be spoken before the [VERIFY] check."""
    print("\n[11] Verify before speak: no double answer")
    vd = VirtualDesktop()
    w = vd.add_window("Notepad", [VCtrl("Text editor", "Edit")], cls="Notepad", pid=444)
    vd.foreground = w
    vd.install()
    saved = _stub_side_effects()
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Notepad", "steps": [{"do": "expect", "text": "never-there", "seconds": 0.05}]}),
        ("text", "Closed it, all done."),
        ("tool", "list_windows", {}),
        ("text", "Verified: the window is gone, though that check failed."),
    ])
    spoken = []
    try:
        hist = [{"role": "user", "content": "close that window"}]
        brain.ask(hist, voice=True, quick_return=True, speak=spoken.append)
        check("unverified claim was NOT spoken", "Closed it, all done." not in spoken, str(spoken))
        check("only the verified answer was spoken", spoken == ["Verified: the window is gone, though that check failed."], str(spoken))
        check("a verify lap was forced", model.i == 4, f"laps={model.i}")
    finally:
        restore_model(saved_router)
        _restore_side_effects(saved)
        vd.restore()




def scenario_choice_guard():
    """Choice guard: 'stay on US website' must never click 'New Zealand'."""
    print("\n[12] Choice guard: user said stay on US, model tries New Zealand")
    vd = VirtualDesktop()
    st = {"text": "You appear to be located in New Zealand.", "nz": False, "us": False}

    class _LiveText(VCtrl):
        @property
        def Name(self):  # noqa: N802
            return st["text"]

        @Name.setter
        def Name(self, v):
            pass

    msg = _LiveText("", "Text", 0, 0, 400, 30)
    msg.__class__ = _LiveText

    def pick_hk():
        st["nz"] = True
        st["text"] = "New Zealand site"

    def pick_us():
        st["us"] = True
        st["text"] = "United States site"

    win = vd.add_window("2027 Year-Ahead Investment Outlook", [
        msg,
        VCtrl("New Zealand", "Button", 0, 40, 100, 30, on_invoke=pick_hk),
        VCtrl("Stay on U.S. site", "Button", 0, 80, 140, 30, on_invoke=pick_us),
        VCtrl("Select a Role", "Button", 0, 120, 120, 30),
    ], cls="Chrome_WidgetWin_1", pid=777)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None

    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "2027 Year-Ahead Investment Outlook", "steps": [
            {"do": "invoke", "name": "New Zealand"}, {"do": "expect", "text": "New Zealand"}]}),
        ("tool", "run_plan", {"window": "2027 Year-Ahead Investment Outlook", "steps": [
            {"do": "invoke", "name": "Stay on U.S. site"}, {"do": "expect", "text": "United States"}]}),
        ("text", "Stayed on the U.S. site."),
    ])
    hist = [{"role": "user", "content": "no. no. there is a task bar open that's saying take me to new zealand website or stay on us website. stay on us website."}]
    answer = brain.ask(hist, confirm=lambda p: True)
    tool_msgs = [m.get("content", "") for m in hist if m.get("role") == "tool"]
    check("New Zealand click was blocked", st["nz"] is False and any("blocked" in t for t in tool_msgs), str(tool_msgs)[:200])
    check("the chosen US option was clicked", st["us"] is True, str(st))
    check("final answer confirms US", "U.S." in answer, answer)
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_existing_chrome():
    """Browser plan drives the visible Chrome window (no second window)."""
    print("\n[13] Existing Chrome window: run_browser_plan drives it via desktop")
    from jarvis import browser

    vd = VirtualDesktop()
    chrome = vd.add_window("New Tab - Google Chrome", [
        VCtrl("Address and search bar", "Edit", 0, 0, 400, 28, value=""),
    ], cls="Chrome_WidgetWin_1", pid=555)
    vd.install()
    saved_running, saved_pk, saved_ensure = browser.running, desktop.press_keys, browser.ensure
    browser.running = lambda: False
    browser.ensure = lambda: (_ for _ in ()).throw(AssertionError("ensure() must not launch a new Chrome window"))

    def pk(keys):
        vd.calls.append(("keys", keys))
        if keys == "enter":
            chrome.Name = "jpmorgan 2027 outlook - Google Search - Google Chrome"
        return f"pressed {keys}"

    desktop.press_keys = pk
    try:
        out = browser.run_plan([
            {"do": "goto", "url": "https://www.google.com/search?q=jpmorgan+2027+outlook"},
            {"do": "wait", "seconds": 0.05},
            {"do": "expect", "text": "2027"},
        ])
        typed = [c[1] for c in vd.calls if c[0] == "type"]
        keys = [c[1] for c in vd.calls if c[0] == "keys"]
        check("no new Chrome process was launched", len(vd.popen) == 0, str(vd.popen))
        check("address bar opened with ctrl+l", "ctrl+l" in keys, str(keys))
        check("URL typed into the existing window", any("google.com/search?q=jpmorgan" in t for t in typed), str(typed))
        check("Enter pressed to navigate", "enter" in keys, str(keys))
        check("expect PASS on the navigated window", "-> PASS" in out, out.replace("\n", " | "))
        # click / fill must also drive the visible window, never launch CDP Chrome
        clicked = {"n": 0}
        chrome.children.append(VCtrl("Sign in", "Button", 0, 40, 100, 30, on_invoke=lambda: clicked.__setitem__("n", clicked["n"] + 1)))
        field = VCtrl("Search", "Edit", 0, 80, 200, 28, value="")
        chrome.children.append(field)
        desktop._SNAP_CACHE.clear()
        c_out = browser.click("Sign in")
        f_out = browser.fill("Search", "hello")
        check("browser_click clicks the control in the visible Chrome window", clicked["n"] == 1 and "clicked" in c_out, c_out)
        check("browser_fill types into the field in the visible Chrome window", field._value == "hello" and "typed into" in f_out, f_out)
        check("click/fill did not launch a new Chrome process", len(vd.popen) == 0, str(vd.popen))
    finally:
        browser.running, desktop.press_keys, browser.ensure = saved_running, saved_pk, saved_ensure
        vd.restore()


def scenario_lap_budget():
    """The same call with the same result four times stops the turn."""
    print("\n[14] Loop detector: 4th identical call and result")
    vd = VirtualDesktop()
    wa, st = make_whatsapp(vd)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None
    same = ("tool", "focus_window", {"window": "NoSuchWindow"})
    model, saved_router = install_model([same, same, same, same, ("text", "should not be reached")])
    hist = [{"role": "user", "content": "bring the window that does not exist in front"}]
    answer = brain.ask(hist, confirm=lambda p: True)
    check("stopped after the fourth identical call", model.i == 4, f"laps={model.i} answer={answer!r}")
    check("answer explains the repeat stop", answer.startswith("I stopped"), answer)
    # history must stay valid for the API: every tool_call id has a tool result
    _valid, _open_ids = True, set()
    for _m in hist:
        if _m.get("role") == "assistant" and _m.get("tool_calls"):
            if _open_ids:
                _valid = False
            _open_ids = {tc["id"] for tc in _m["tool_calls"]}
        elif _m.get("role") == "tool":
            if _m.get("tool_call_id") in _open_ids:
                _open_ids.discard(_m.get("tool_call_id"))
        elif _m.get("role") == "user" and _open_ids:
            _valid = False
    check("history after an early stop has a tool result for every call", _valid and not _open_ids, str([m.get("role") for m in hist]))
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_streamed_paste_verified():
    """Streamed run_plan with ctrl+v is verified locally -> 'Done.' with no extra lap."""
    print("\n[15] Streamed run_plan: ctrl+v paste verified locally, no extra verify lap")
    vd = VirtualDesktop()
    vd.add_window("Notepad", [VCtrl("Text editor", "Edit", 10, 10, 400, 200, value="")], cls="Notepad", pid=444)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Notepad", "steps": [{"do": "press", "keys": "ctrl+v"}], "done_answer": "Done."}),
        ("text", "should not be reached"),
    ])
    hist = [{"role": "user", "content": "paste it in notepad"}]
    answer = brain.ask(hist, confirm=lambda p: True, quick_return=True)
    check("streamed paste confirmed locally -> 'Done.' with one lap", model.i == 1 and answer == "Done.", f"laps={model.i} answer={answer!r}")
    tool_msgs = [m.get("content", "") for m in hist if m.get("role") == "tool"]
    check("paste proof line present in tool result", any("paste sent" in t and "verified locally" in t for t in tool_msgs), str(tool_msgs)[:200])
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_streamed_no_change_not_confirmed():
    """Regression: a streamed run_plan that changes nothing must NOT be 'verified locally'."""
    print("\n[16] Streamed run_plan with no visible change -> NOT confirmed (no false 'Done.')")
    vd = VirtualDesktop()
    vd.add_window("Notepad", [VCtrl("Text editor", "Edit", 10, 10, 400, 200, value="")], cls="Notepad", pid=444)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Notepad", "steps": [{"do": "press", "keys": "ctrl+a"}]}),
        ("text", "Nothing changed there."),
        ("text", "Still nothing changed — it did not work."),
    ])
    hist = [{"role": "user", "content": "select all in notepad"}]
    answer = brain.ask(hist, confirm=lambda p: True, quick_return=True)
    tool_msgs = [m.get("content", "") for m in hist if m.get("role") == "tool"]
    check("no-change streamed plan is marked NOT confirmed", any("NOT confirmed" in t for t in tool_msgs), str(tool_msgs)[:200])
    check("no false 'Done.' from a no-op plan", answer != "Done." and model.i >= 2, f"laps={model.i} answer={answer!r}")
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_streamed_real_change_verified():
    """A streamed run_plan that really changes the window is verified locally -> 'Done.' in 1 lap."""
    print("\n[17] Streamed run_plan with a real screen change -> verified locally, 1 lap")
    vd = VirtualDesktop()
    extra = VCtrl("Added row", "Text", 0, 0, 50, 20)
    win = vd.add_window("Notepad", [VCtrl("Text editor", "Edit", 10, 10, 400, 200, value=""),
                                    VCtrl("Add row", "Button", 0, 220, 80, 24, on_invoke=lambda: win.children.append(VCtrl("Added row", "Text", 0, 0, 50, 20)))],
                       cls="Notepad", pid=444)
    vd.install()
    saved = (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit)
    memory.recall_text = lambda *a, **k: ""
    memory.facts_text = lambda *a, **k: ""
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = config.ROOT / "tmp" / "consent_virtual.json"
    safety._CONSENT = None
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Notepad", "steps": [{"do": "invoke", "name": "Add row"}, {"do": "expect", "text": "Added row"}], "done_answer": "Done."}),
        ("text", "should not be reached"),
    ])
    hist = [{"role": "user", "content": "add a row in notepad"}]
    answer = brain.ask(hist, confirm=lambda p: True, quick_return=True)
    tool_msgs = [m.get("content", "") for m in hist if m.get("role") == "tool"]
    check("real-change streamed plan is verified", any("-> PASS" in t for t in tool_msgs), str(tool_msgs)[:200])
    check("real-change plan finishes with 'Done.' in one lap", answer == "Done." and model.i == 1, f"laps={model.i} answer={answer!r}")
    restore_model(saved_router)
    (memory.recall_text, memory.facts_text, memory.remember_episode, recipes.lookup, recipes.save, safety.audit) = saved
    vd.restore()


def scenario_no_tool_claim():
    """'Paused.' with no tool call must not be spoken or reported as true."""
    print("\n[18] A claimed action with no tool call is checked")
    vd = VirtualDesktop()
    vd.install()
    saved = _stub_side_effects()
    model, saved_router = install_model([("text", "Paused."), ("text", "Paused.")])
    spoken = []
    try:
        answer = brain.ask([{"role": "user", "content": "pause for a while"}], voice=True,
                           quick_return=True, speak=spoken.append)
        check("a claim with no tool call is not streamed to speech", "Paused." not in spoken, str(spoken))
    finally:
        restore_model(saved_router)
        _restore_side_effects(saved)
        vd.restore()


def scenario_streamed_wrong_app():
    """A streamed plan must not act on a different app than the one named."""
    print("\n[19] Streamed run_plan: wrong-app guard applies")
    vd = VirtualDesktop()
    pressed = []
    vd.add_window("Spotify Free", [VCtrl("Next", "Button", on_invoke=lambda: pressed.append(1))], pid=333)
    vd.install()
    saved = _stub_side_effects()
    model, saved_router = install_model([
        ("tool", "run_plan", {"window": "Spotify Free", "steps": [{"do": "invoke", "name": "Next"}]}),
        ("text", "No YouTube window is open."),
    ])
    hist = [{"role": "user", "content": "go to the next one on youtube"}]
    try:
        brain.ask(hist, confirm=lambda p: True, quick_return=True)
        check("nothing was pressed in the other app", pressed == [], str(pressed))
        check("the model was told why", any("BLOCKED" in m.get("content", "") for m in hist if m.get("role") == "tool"))
    finally:
        restore_model(saved_router)
        _restore_side_effects(saved)
        vd.restore()


def scenario_two_plans_one_reply():
    """Two run_plan calls in one reply each act on their own window."""
    print("\n[20] Two plans in one reply, and open-another-app inside a plan")
    vd = VirtualDesktop()
    calc, st = make_calculator(vd)
    vd.foreground = calc
    vd.install()
    saved = _stub_side_effects()
    orig = router.open_stream

    laps = []

    def two_calls(messages, schemas, **kw):
        laps.append(1)
        if len(laps) > 1:
            return iter([_Chunk(_Delta(content="Done."))]), "scripted"

        def gen():
            yield _Chunk(_Delta(tool_calls=[_TC(0, "c1", "run_plan", json.dumps({"window": "Calculator", "steps": [
                {"do": "invoke", "name": "Seven"}, {"do": "invoke", "name": "Multiply by"}, {"do": "invoke", "name": "Eight"},
                {"do": "invoke", "name": "Equals"}, {"do": "open", "app": "notepad.exe"}, {"do": "type", "text": "56"}]}))]))
            yield _Chunk(_Delta(tool_calls=[_TC(1, "c2", "run_plan", json.dumps({"window": "Notepad", "steps": [
                {"do": "type", "text": " done"}]}))]))
        return gen(), "scripted"
    router.open_stream = two_calls
    try:
        brain.ask([{"role": "user", "content": "work out 7 times 8 on the calculator, open notepad and write it"}], confirm=lambda p: True, quick_return=True)
    except Exception:
        pass
    finally:
        router.open_stream = orig
        _restore_side_effects(saved)
        vd.restore()
    note = vd.windows.get("Notepad")
    text = note.children[0]._value if note else ""
    check("calculator got the sum", st["display"] == "Display is 56", st["display"])
    check("typing after 'open notepad' went into Notepad", text.startswith("56"), repr(text))
    check("the second plan ran on its own window", text.endswith(" done"), repr(text))


def _run_capturing(replies, text):
    """Run one request on a scripted model; return (model, answer, messages of the last lap)."""
    vd = VirtualDesktop()
    vd.install()
    saved = _stub_side_effects()
    model, saved_router = install_model(replies)
    sent = []

    def capture(messages, schemas, **kw):
        sent.append([str(m.get("content")) for m in messages])
        return model.open_stream(messages, schemas)
    router.open_stream = capture
    try:
        answer = brain.ask([{"role": "user", "content": text}], confirm=lambda p: True)
    finally:
        restore_model(saved_router)
        _restore_side_effects(saved)
        vd.restore()
    return model, answer, sent[-1]


def scenario_failed_step_note():
    print("\n[21] A final answer after a failed step gets the failed-step note once")
    model, answer, last = _run_capturing(
        [("tool", "read_window", {"window": "NoSuchWindow"}), ("text", "All good."), ("text", "All good.")],
        "what does the window that does not exist say")
    notes = sum("A step failed" in c for c in last)
    check("failed-step note given exactly once", notes == 1 and model.i == 3, f"notes={notes} laps={model.i}")
    check("the second answer is accepted", answer == "All good.", answer)


def scenario_open_checklist_note():
    print("\n[22] An open checklist is pointed out once")
    plan = {"goal": "two things", "items": [{"text": "first", "done": True}, {"text": "second", "done": False}]}
    model, answer, last = _run_capturing(
        [("tool", "update_plan", plan), ("text", "Finished."), ("text", "Finished.")], "do two things")
    notes = sum("checklist items are not done: second" in c for c in last)
    check("open-checklist note given exactly once", notes == 1 and model.i == 3, f"notes={notes} laps={model.i}")
    check("the checklist is sent with each lap", last[-1].startswith("[Your checklist] Goal: two things"), last[-1])
    check("the second answer is accepted", answer == "Finished.", answer)


def scenario_cancelled():
    print("\n[23] A cancel during a tool ends the request before the next model lap")
    from jarvis import cancel

    saved = tools.run
    tools.run = lambda name, args: cancel.request() or "noon"
    try:
        model, answer, _last = _run_capturing(
            [("tool", "current_time", {}), ("text", "It is noon.")], "what time is it")
    finally:
        tools.run = saved
        cancel.clear()
    check("cancelled request answers 'Stopped.'", answer == "Stopped.", answer)
    check("no second model lap after the cancel", model.i == 1, f"laps={model.i}")


def main():
    print("=" * 70)
    print("VIRTUAL DESKTOP TESTS (no real desktop input, no network)")
    print("=" * 70)
    for fn in (scenario_calculator_plan, scenario_whatsapp_row, scenario_spotify,
               scenario_stale_and_hit_test, scenario_escalation, scenario_open_and_type,
               scenario_reads_not_loopbreaker, scenario_failing_tool_loop,
               scenario_quick_shortcut_app, scenario_close_plan_vanishes, scenario_unverified_not_spoken,
               scenario_choice_guard, scenario_existing_chrome, scenario_lap_budget,
               scenario_streamed_paste_verified, scenario_streamed_no_change_not_confirmed,
               scenario_streamed_real_change_verified, scenario_no_tool_claim, scenario_streamed_wrong_app,
               scenario_two_plans_one_reply, scenario_failed_step_note, scenario_open_checklist_note,
               scenario_cancelled):
        try:
            fn()
        except Exception as exc:
            import traceback

            traceback.print_exc()
            check(fn.__name__ + " crashed", False, repr(exc))
    print("\n" + "=" * 70)
    print(f"VIRTUAL DESKTOP: {PASS} passed, {FAIL} failed")
    if FAILED:
        print("failed:", ", ".join(FAILED))
    print("=" * 70)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
