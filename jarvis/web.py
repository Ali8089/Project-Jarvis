"""Jarvis's web layer: real browser control through agent-browser.

The old way (browser.py) pressed Ctrl+L, typed, and watched the window title,
so it could not see the page, could not read it, and guessed when it had
loaded (5-30 s per request). agent-browser talks to Chrome directly: a page
snapshot lists every button/link/field with a ref (@e12), clicks and typing
go to that element, loads are waited for properly, and `read` returns the
page's real text.

Which Chrome:
  * "user": your normal Chrome and logins. Needs remote debugging switched on
    once at chrome://inspect/#remote-debugging (Chrome asks you to Allow).
  * "own":  Jarvis's own Chrome window with a saved profile (sign in once).
  * "auto" (default): your Chrome when it can be reached, otherwise Jarvis's own.
  * "test": a hidden throwaway Chrome, for the benchmark only.
  * "ego" (the default when ego lite is installed): Ego, the agent browser with
    the user's logins; Jarvis works in its own task space of tabs (ego.py).
  * "background": each background task gets its own Ego task space, or a
    headless Chrome with its own saved profile when Ego is not installed
    (chosen per thread with use_mode, never by the variable below).
Set JARVIS_WEB_MODE to choose; JARVIS_WEB=0 turns the layer off (old way).
"""

import collections.abc
import contextlib
import functools
import html.parser
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import cancel, config, ego, safety
from .mcp_client import MCPError, MCPServer

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OWN_PROFILE = os.path.join(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()), "jarvis", "chrome-profile")

BG_PROFILE = os.path.join(os.path.expanduser("~"), ".jarvis", "bg-profile")
OBSCURA = str(config.ROOT / "vendor" / "obscura" / "obscura.exe")  # optional: lighter reading by address

_servers = {}
_servers_lock = threading.Lock()
_local = threading.local()  # this thread's mode override and task state


def _new_state() -> dict:
    return {"collected": [], "urls": {}, "mode_now": {"mode": None, "user_failed_ts": 0.0},
            "last": {"refs": {}, "ts": 0.0, "url": ""}, "cutoff": {"at": None}, "tab": {"id": None, "ego": None},
            "reads": {}, "notes": [], "slot": 0}  # reads/notes: what this task read, for research notes


_FOREGROUND = _new_state()  # shared by the foreground: the voice loop uses a new thread per request


def _state(key: str):
    return (getattr(_local, "state", None) or _FOREGROUND)[key]


class _TaskDict(collections.abc.MutableMapping):
    """A module-level dict that is separate inside each background task."""

    def __init__(self, key):
        self.key = key

    def __getitem__(self, k):
        return _state(self.key)[k]

    def __setitem__(self, k, v):
        _state(self.key)[k] = v

    def __delitem__(self, k):
        del _state(self.key)[k]

    def __iter__(self):
        return iter(_state(self.key))

    def __len__(self):
        return len(_state(self.key))


class _TaskList(collections.abc.MutableSequence):
    """A module-level list that is separate inside each background task."""

    def __init__(self, key):
        self.key = key

    def __getitem__(self, i):
        return _state(self.key)[i]

    def __setitem__(self, i, v):
        _state(self.key)[i] = v

    def __delitem__(self, i):
        del _state(self.key)[i]

    def __len__(self):
        return len(_state(self.key))

    def insert(self, i, v):
        _state(self.key).insert(i, v)


COLLECTED = _TaskList("collected")  # page parts gathered with the 'collect' step, written out by write_document
_mode_now = _TaskDict("mode_now")
_last = _TaskDict("last")  # ref -> (role, name) from the latest snapshot
_cutoff = _TaskDict("cutoff")  # while "at" is set, every call must be answered before that time


@contextlib.contextmanager
def use_mode(mode: str):
    """This thread uses `mode` inside the block; "background" also gets its own state."""
    before = getattr(_local, "mode", None), getattr(_local, "state", None)
    _local.mode = mode
    if mode == "background" and before[0] != "background":
        _local.state = _new_state()
    try:
        yield
    finally:
        _local.mode, _local.state = before


@contextlib.contextmanager
def quick():
    """Computer use mode, in Ego: inside the block a page counts as open once it can be used, not when every picture and
    advert has loaded."""
    _local.until = {"until": "domcontentloaded"} if _mode() == "ego" else {}
    try:
        yield
    finally:
        _local.until = {}


def _built() -> None:
    """In quick(): give a page that builds itself (YouTube) time to show its words; a plain page passes at once."""
    if not getattr(_local, "until", None):
        return
    size, same, end = -1, 0, time.time() + 3
    while time.time() < end and not cancel.requested():
        try:
            now, scripts, busy = _js("JSON.stringify([document.body ? document.body.innerText.length : 0, document.scripts.length, "
                                     "document.readyState == 'loading'])")
        except (MCPError, ValueError, TypeError):
            now, scripts, busy = -1, 1, True
        # a live page (chat, adverts) never stands quite still: once it has its words, small changes do not count
        same = same + 1 if abs(now - size) <= size * (0.08 if now > 600 else 0.02) and not busy else 0
        if not busy and (not scripts or same >= (2 if now > 600 else 8)):
            return
        size = now
        time.sleep(0.12)


PLAIN = False  # a server: pages come over plain HTTP, there is no browser


def use_slot(slot: int) -> None:
    """Which side-by-side job this thread is (inside use_mode("background"))."""
    _local.state["slot"] = slot


def available() -> bool:
    return os.environ.get("JARVIS_WEB", "1") != "0" and (shutil.which("agent-browser") is not None or ego.available())


def _env_for(mode: str) -> dict:
    if mode == "user":
        return {"AGENT_BROWSER_SESSION": "jarvis", "AGENT_BROWSER_AUTO_CONNECT": "1"}
    if mode == "e2e":
        # a real, visible-to-websites Chrome (sites block hidden ones) parked off the
        # screen, with its own throwaway profile: end-to-end tests never touch the user
        return {"AGENT_BROWSER_SESSION": "jarvis-e2e", "AGENT_BROWSER_AUTO_CONNECT": "0", "AGENT_BROWSER_HEADED": "1",
                "AGENT_BROWSER_PROFILE": os.path.join(tempfile.gettempdir(), "jarvis-web-e2e-profile"),
                "AGENT_BROWSER_ARGS": "--window-position=-3000,-3000 --window-size=1366,900",
                "AGENT_BROWSER_EXECUTABLE_PATH": CHROME if os.path.exists(CHROME) else ""}
    if mode == "background":
        os.makedirs(BG_PROFILE, exist_ok=True)
        return {"AGENT_BROWSER_SESSION": "jarvis-bg", "AGENT_BROWSER_AUTO_CONNECT": "0", "AGENT_BROWSER_HEADED": "false",
                "AGENT_BROWSER_PROFILE": BG_PROFILE,
                "AGENT_BROWSER_EXECUTABLE_PATH": CHROME if os.path.exists(CHROME) else ""}
    if mode == "test":
        return {"AGENT_BROWSER_SESSION": "jarvis-test", "AGENT_BROWSER_AUTO_CONNECT": "0",
                "AGENT_BROWSER_PROFILE": os.path.join(tempfile.gettempdir(), "jarvis-web-test-profile"),
                "AGENT_BROWSER_EXECUTABLE_PATH": CHROME if os.path.exists(CHROME) else ""}
    os.makedirs(OWN_PROFILE, exist_ok=True)
    return {"AGENT_BROWSER_SESSION": "jarvis-own", "AGENT_BROWSER_AUTO_CONNECT": "0", "AGENT_BROWSER_HEADED": "1",
            "AGENT_BROWSER_PROFILE": OWN_PROFILE,
            "AGENT_BROWSER_EXECUTABLE_PATH": CHROME if os.path.exists(CHROME) else ""}


def _bg_ego() -> bool:
    return ego.available() and os.environ.get("JARVIS_WEB_MODE", "auto").strip().lower() in ("auto", "ego")


def _server(mode: str) -> MCPServer:
    if mode == "background" and _bg_ego():
        tab = _state("tab")  # each background task: its own Ego task space
        if tab["ego"] is None:
            tab["ego"] = ego.EgoBridge(f"Jarvis task {threading.get_ident() % 100000}")
        return tab["ego"]
    # jobs running side by side each get their own headless browser: one job's reads never meet another's clicks
    slot = _state("slot") if mode == "background" else 0
    name = f"{mode}-{slot}" if slot else mode
    with _servers_lock:
        srv = _servers.get(name)
        if srv is None and mode == "ego":
            srv = _servers[name] = ego.EgoBridge("Jarvis")
        if srv is None:
            env = {k: v for k, v in _env_for(mode).items() if v}
            if slot:  # sign-ins live in the first one only
                env["AGENT_BROWSER_SESSION"] += f"-{slot}"
                env["AGENT_BROWSER_PROFILE"] += f"-{slot}"
                os.makedirs(env["AGENT_BROWSER_PROFILE"], exist_ok=True)
            # actions (click, fill...) on a missing element fail after this, not 30 s;
            # page loads have their own 30 s limit (_load)
            env["AGENT_BROWSER_DEFAULT_TIMEOUT"] = str(int(config.ACTION_WAIT_S * 1000))
            # all tools: the default "core" set leaves out upload (CVs, attachments)
            srv = _servers[name] = MCPServer(f"browser-{name}", ["agent-browser", "mcp", "--tools", "all"], env=env, timeout=30)
        return srv


def _mode() -> str:
    if getattr(_local, "mode", None):
        return _local.mode
    want = os.environ.get("JARVIS_WEB_MODE", "auto").strip().lower()
    if want in ("user", "own", "test", "e2e", "ego"):
        return want
    if ego.available():
        return "ego"
    # auto: your own Chrome first; after a failed attach, use Jarvis's window for a minute
    if time.time() - _mode_now["user_failed_ts"] < 60:
        return "own"
    return "user"


def _call(tool: str, args: dict = None, timeout: float = None) -> str:
    if _cutoff["at"] is not None:
        timeout = max(0.05, _cutoff["at"] - time.time())
    mode = _mode()
    try:
        out = _server(mode).call(tool, args or {}, timeout)
        _mode_now["mode"] = mode
        return out
    except MCPError as exc:
        msg = str(exc).lower()
        attach_problem = any(w in msg for w in ("auto-connect", "auto connect", "devtoolsactiveport", "remote debugging",
                                                "no running chrome", "could not find", "connect"))
        if mode == "user" and os.environ.get("JARVIS_WEB_MODE", "auto") == "auto" and attach_problem:
            _mode_now["user_failed_ts"] = time.time()
            out = _server("own").call(tool, args or {}, timeout)
            _mode_now["mode"] = "own"
            return out
        raise


_TAB = re.compile(r"^\s*(?P<cur>→)?\s*\[(?P<id>t\d+)\]\s+(?P<title>.*?) - (?P<url>\S+)\s*$")


def _tabs() -> list:
    """[{'id','title','url','cur'}] from the server's tab list (JSON), or the text form."""
    raw = _call("agent_browser_tab_list")
    try:
        import json
        data = json.loads(raw).get("data", {})
        return [{"id": t.get("tabId") or t.get("targetId"), "title": t.get("title") or "", "url": t.get("url") or "",
                 "cur": bool(t.get("active")), "user": bool(t.get("user"))}
                for t in data.get("tabs", []) if (t.get("type") or "page") == "page"]
    except (ValueError, AttributeError):
        return [m.groupdict() for m in map(_TAB.match, raw.splitlines()) if m]


# Background threads in one slot share a headless browser (a job and its helpers): each gets its own tab, and the
# slot's lock keeps "switch to my tab + do the step" in one piece. Other slots have their own browser and never wait.
_bg_locks = collections.defaultdict(threading.RLock)


@contextlib.contextmanager
def _own_tab():
    """In background mode, act on this task's own tab (opened on first use)."""
    if PLAIN or _mode() != "background" or _bg_ego():  # an Ego task space has its own current tab
        yield
        return
    with _bg_locks[_state("slot")]:
        tab = _state("tab")
        if tab["id"] is not None:
            try:
                _call("agent_browser_tab_switch", {"tab": tab["id"]})
            except MCPError:
                tab["id"] = None  # the task closed it itself
        if tab["id"] is None:
            _call("agent_browser_tab_new", {})
            tab["id"] = next((t["id"] for t in _tabs() if t["cur"]), None)
            if tab["id"] is None:
                raise MCPError("could not open a tab for this task")
        yield


def close_tab(keep: bool = False) -> None:
    """Close this background task's tab (when the task ends). keep: its Ego pages
    stay open for the user, and the foreground continues in that space ("submit")."""
    tab = _state("tab")
    if tab["ego"] is not None:
        if keep and tab["ego"].alive():
            try:
                tab["ego"].op("release", {}, 10)
                adopt_space(tab["ego"].space)
            except MCPError:
                pass
            tab["ego"].close()
        else:
            tab["ego"].finish()  # closes this task's tabs and ends its space
        tab["ego"] = None
        return
    if tab["id"] is None:
        return
    with _bg_locks[_state("slot")]:
        try:
            _call("agent_browser_tab_close", {"tab": tab["id"]})
        except MCPError:
            pass
        tab["id"] = None


def follow_user_tab() -> None:
    """In your own Chrome, act on the tab you are LOOKING at: the session stays
    bound to one tab, so after you switch tabs it would act on the old one."""
    if (_mode_now["mode"] or _mode()) != "user":
        return
    try:
        from . import desktop
        front = next((t.strip() for t in (desktop.window_titles(40) or "").split("; ")
                      if t.strip().lower().endswith(" - google chrome")), "")
        want = front[: -len(" - Google Chrome")].strip()
        if not want:
            return
        tabs = _tabs()
        cur = next((t for t in tabs if t["cur"]), None)
        if cur and cur["title"].strip() == want:
            return
        hit = next((t for t in tabs if t["title"].strip() == want), None) or \
            next((t for t in tabs if want and want in t["title"]), None)
        if hit:
            _call("agent_browser_tab_switch", {"tab": hit["id"]})
            _forget()
    except Exception:
        pass


def adopt_space(name: str) -> None:
    """The foreground continues in this Ego space (a work task's pages, kept for the user)."""
    with _servers_lock:
        old = _servers.get("ego")
        if old is not None and getattr(old, "space", None) == name:
            return
        _servers["ego"] = ego.EgoBridge(name)
    if old is not None:
        try:
            if old.alive():
                old.op("release", {}, 10)
        except MCPError:
            pass
        old.close()


def release() -> None:
    """End of a foreground request: Ego's control goes back to the user (pages stay open)."""
    srv = _servers.get("ego")
    if srv is not None and srv.alive():
        try:
            srv.op("release", {}, 10)
        except MCPError:
            pass


def connected() -> bool:
    """True once a browser session is up (never starts one: used for cheap page context)."""
    srv = _servers.get(_mode_now["mode"] or "")
    return srv is not None and srv.alive()


def which_chrome() -> str:
    return {"ego": "Ego", "background": "the background browser", "user": "your Chrome", "own": "Jarvis's Chrome window", "test": "the test browser", "e2e": "the test browser"}.get(_mode_now["mode"] or _mode(), "")


# ------------------------------------------------------------------ page state
_LINE = re.compile(r'^\s*-\s+(?P<role>[A-Za-z][\w ]*?)(?:\s+"(?P<name>(?:[^"\\]|\\.)*)")?(?:\s|$).*?\[(?:[^\]]*?, )?ref=(?P<ref>e\d+)[,\]]')


def _js(script: str):
    """Run page JavaScript and decode its (doubly JSON-encoded) result."""
    import json as _json
    val = _call("agent_browser_eval", {"script": script}).strip()
    for _ in range(3):
        try:
            val = _json.loads(val)
        except (ValueError, TypeError):
            break
        if not isinstance(val, str):
            break
    return val


_URLS = _TaskDict("urls")  # ref -> link address from the latest snapshot


def _remember(snapshot: str) -> None:
    refs = {}
    for line in snapshot.splitlines():
        m = _LINE.match(line)
        if m:
            refs[m.group("ref")] = (m.group("role").strip(), (m.group("name") or "").replace('\\"', '"'))
            u = re.search(r"\[ref=%s,[^\]]*?url=([^\],\s]+)" % m.group("ref"), line)
            if u:
                _URLS[m.group("ref")] = u.group(1)
            else:
                _URLS[m.group("ref")] = ""  # an older page may have had a link with this number
    _last.update(refs=refs, ts=time.time())


def _lines(snap: str) -> list:
    """In quick() without nameless elements: they pushed the page's real ones off the end of the list."""
    lines = snap.splitlines()
    if getattr(_local, "until", None):
        lines = [l for l in lines if '"' in l or re.match(r"\s*- (?:textbox|searchbox|combobox|checkbox|radio)\b", l)]
    return lines


def snapshot(interactive: bool = True, max_lines: int = 80) -> str:
    out = _call("agent_browser_snapshot", {"interactive": interactive, "compact": True})
    _remember(out)
    lines = _lines(out)
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more elements; scroll or read to see more)"]
    return "\n".join(lines)


def title_url() -> tuple:
    """(title, address) in ONE round trip (two calls took up to 4 s on a heavy page)."""
    try:
        import json as _json
        val = _js("JSON.stringify([document.title, location.href])")
        return str(val[0]), str(val[1])
    except Exception:
        try:
            return _call("agent_browser_get_title"), _call("agent_browser_get_url")
        except MCPError:
            return "", ""


_MAIN_SELECTORS = ("main", "[role=main]", "#content", "#main", "article")
_FIND_MAIN = json.dumps(list(_MAIN_SELECTORS)) + ".find(s => document.querySelector(s)) || ''"


def _main_snapshot(max_lines: int, found: str = None) -> str:
    """The page's MAIN area, clickable things with refs. A full snapshot of a real
    page starts with 60+ lines of menus, so the job links fell off the end and
    the model guessed ref numbers (clicking "Back end" instead of a job)."""
    try:
        # find the main area with one quick check (a selector that does not
        # match made agent-browser wait before failing)
        found = _js(_FIND_MAIN) if found is None else found
    except MCPError:
        found = ""
    for sel in ([found] if isinstance(found, str) and found else []):
        try:
            out = _call("agent_browser_snapshot", {"interactive": True, "compact": True, "selector": sel, "includeUrls": True})
        except MCPError:
            continue
        if out.strip() and len(out.splitlines()) >= 3:
            _remember(out)
            lines = _lines(out)
            more = f"\n... ({len(lines) - max_lines} more; scroll or read for the rest)" if len(lines) > max_lines else ""
            return "(main content)\n" + "\n".join(lines[:max_lines]) + more
    return snapshot(True, max_lines)


def page_state(max_lines: int = 120) -> str:
    """Title, address and the page's clickable elements with refs (what the model acts on)."""
    follow_user_tab()
    with _own_tab():
        found = None
        try:  # in one question: a page that is still loading takes seconds to answer each
            t, u, found = map(str, _js(f"JSON.stringify([document.title, location.href, {_FIND_MAIN}])"))
        except (MCPError, ValueError, TypeError):
            t, u = title_url()
        _last["url"] = u
        return f"[page now] {t}  <{u}>  ({which_chrome()})\n" + _main_snapshot(max_lines, found)


def name_of(target: str) -> str:
    """'@e12' -> the element's name from the latest snapshot ('' if unknown)."""
    m = re.fullmatch(r"@?(e\d+)", (target or "").strip())
    if not m:
        return target or ""
    role, name = _last["refs"].get(m.group(1), ("", ""))
    return name or role


def role_of(target: str) -> str:
    """'@e12' -> the element's role from the latest snapshot ('' if unknown)."""
    m = re.fullmatch(r"@?(e\d+)", (target or "").strip())
    return _last["refs"].get(m.group(1), ("", ""))[0].lower() if m else ""


_CLICKABLE = {"button", "link", "menuitem", "tab", "checkbox", "radio", "option", "switch", "menuitemcheckbox", "treeitem"}
_TYPEABLE = {"textbox", "searchbox", "combobox", "spinbutton", "textarea"}


def _ref(target: str, kind: str = "") -> str:
    """A ref for a target given as '@e12', 'e12', or the element's visible text."""
    t = (target or "").strip()
    m = re.fullmatch(r"@?(e\d+)", t)
    if m:
        return "@" + m.group(1)
    if time.time() - _last["ts"] > 5 or not _last["refs"]:
        snapshot(True)
    want = t.lower().strip('"\' ')
    prefer = _TYPEABLE if kind == "fill" else _CLICKABLE if kind == "click" else set()

    def ranked(refs):
        # a search box and its button are often both called "Search": click
        # means the button, fill means the box
        return sorted(refs, key=lambda r: 0 if _last["refs"][r][0].lower() in prefer else 1)
    exact = ranked([r for r, (_ro, n) in _last["refs"].items() if n.strip().lower() == want])
    if prefer and not any(_last["refs"][r][0].lower() in prefer for r in exact):
        # "click English": a link "English — Wikipedia" beats a language dropdown named just "English"
        near = [r for r, (ro, n) in _last["refs"].items() if want and want in n.lower() and ro.lower() in prefer]
        exact = near or exact
    if not exact:
        exact = ranked([r for r, (_ro, n) in _last["refs"].items() if want and want in n.lower()])
    if not exact:
        snapshot(True)  # the page may have changed since
        exact = ranked([r for r, (_ro, n) in _last["refs"].items() if want and want in n.strip().lower()])
    if not exact:
        raise MCPError(f"no element named {target!r} on the page - use a ref (@eN) from the page list")
    return "@" + exact[0]


def _forget() -> None:
    _last.update(refs={}, ts=0.0)


def _act(tool: str, target: str, extra: dict = None) -> str:
    """Act on a target; a stale ref from a text lookup is re-resolved once."""
    kind = "fill" if tool.endswith(("_fill", "_type")) else "click"
    ref = _ref(target, kind)
    try:
        return _call(tool, dict(extra or {}, selector=ref)), ref
    except MCPError as exc:
        if "no longer loaded" in str(exc).lower() or "stale" in str(exc).lower():
            if not re.fullmatch(r"@?e\d+", (target or "").strip()):
                _forget()
                ref = _ref(target, kind)
                return _call(tool, dict(extra or {}, selector=ref)), ref
            raise MCPError("that ref is from an older page - use a ref from the newest [page now]")
        raise


_TIMED_OUT = re.compile(r"timed out|timeout|no reply to", re.I)


def _load(what: str, tool: str, args: dict) -> str:
    """A call that waits for a page: it returns as soon as the page is ready."""
    start = time.time()
    try:
        return _call(tool, args, timeout=config.LOAD_WAIT_S)
    except MCPError as exc:
        if not _TIMED_OUT.search(str(exc)):
            raise
        left = config.LOAD_WAIT_S - (time.time() - start)
        if tool != "agent_browser_wait_for_load" and left > 1:
            # the action limit is short: give a slow page the rest of its load time
            try:
                _call("agent_browser_wait_for_load",
                      {"state": "domcontentloaded", "waitTimeoutMs": int(left * 1000)}, timeout=left + 2)
                return "loaded (slowly)"
            except MCPError:
                pass
        raise MCPError(config.slow_load(what)) from exc


def _settle() -> None:
    try:
        _load("the page", "agent_browser_wait_for_load",
              {"state": "domcontentloaded", "waitTimeoutMs": int(config.LOAD_WAIT_S * 1000)})
    except MCPError as exc:
        if "did not finish loading" in str(exc):
            raise


def _has_text_under(full: str, at: int) -> bool:
    """The line holding position `at`, or the next one with words, is a sentence rather than a list entry."""
    start = full.rfind("\n", 0, at) + 1
    lines = [ln for ln in full[start:start + 600].split("\n") if ln.strip()][:3]
    return any(len(ln) > 80 for ln in lines)


def _section(full: str, filter_text: str, limit: int) -> str:
    """The wanted part of a page's text. Pure: the same matching serves the open
    tab and pages fetched by address."""
    f = (filter_text or "").strip()
    if not f:
        if len(full) > limit:
            return full[:limit] + f"\n... (page text continues: {len(full) - limit} more characters - read with a filter word to jump to a part)"
        return full
    low = full.lower()
    i = -1
    end = None
    for m in re.finditer(r"(?m)^(#{1,6})\s*(.+)$", full):
        if f.lower() in m.group(2).lower():
            i = m.start()
            # the section ends at the next heading of the same or a higher level
            nxt = re.search(r"(?m)^#{1,%d}\s" % len(m.group(1)), full[m.end():])
            end = m.end() + nxt.start() if nxt else None
            break
    if i >= 0 and end is not None:
        return full[i:end][:limit]
    if i < 0:
        hits = [m.start() for m in re.finditer(re.escape(f.lower()), low)]
        # the entry about it: a line that starts with the words and has text under it; then any place with text
        # under it. A contents list, a menu or another entry's sentence names the word long before that.
        starts = [h for h in hits if not full[full.rfind("\n", 0, h) + 1:h].strip()]
        i = next((h for h in starts + hits if _has_text_under(full, h)), hits[0] if hits else -1)
    if i < 0:
        words = [w for w in re.findall(r"[a-z0-9]+", f.lower()) if len(w) > 2]
        i = min([low.find(w) for w in words if low.find(w) >= 0] or [-1])
    if i >= 0:
        start = max(0, low.rfind("\n", 0, i) + 1)
        return full[start:start + limit]
    return f"(no part of the page matches {f!r}; the page starts:)\n" + full[:min(limit, 3000)]


def read(filter_text: str = "", limit: int = 20000, url: str = "") -> str:
    """The page's text. With filter: the part starting at that heading/word.
    agent-browser's own section filter often matched nothing (25-character
    'no match' replies on job sites), so the word is searched in the full text first.
    With url: that page is fetched by address, leaving the user's tab alone."""
    if url:
        _check_url(url)
        with _own_tab():
            full = _load("the page", "agent_browser_read", {"url": url})
            _remember_read(url, full)
            return _section(full, filter_text, limit)
    follow_user_tab()
    with _own_tab():
        full = _call("agent_browser_read", {}, timeout=30)
        _remember_read(_last["url"], full)  # the address from the last page state: no extra call
        f = (filter_text or "").strip()
        out = _section(full, f, limit)
        if f and out.startswith("(no part of the page matches"):
            try:
                part = _call("agent_browser_read", {"filter": f}, timeout=30)
                if len(part) > 60:
                    return part[:limit]
            except MCPError:
                pass
        return out


# ------------------------------------------------------------ pages by address
@functools.lru_cache(maxsize=None)
def _agent_browser_exe() -> str:
    """The real agent-browser program. npm's .cmd shim is never run: cmd.exe would
    execute whatever follows an '&' in an address, and addresses come from web pages."""
    found = shutil.which("agent-browser")
    if found and (os.name != "nt" or found.lower().endswith(".exe")):
        return found
    if found:
        exe = os.path.join(os.path.dirname(found), "node_modules", "agent-browser", "bin", "agent-browser-win32-x64.exe")
        if os.path.isfile(exe):
            return exe
    raise MCPError("agent-browser program not found")


def _obscura_text(url: str) -> str:
    """The page rendered by Obscura, as markdown; '' when it could not (the caller falls back).
    No stealth or proxy flags, and its refusal of private addresses stays on."""
    try:
        r = subprocess.run([OBSCURA, "fetch", url, "--dump", "markdown"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30, shell=False,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


class _PublicOnly(urllib.request.HTTPRedirectHandler):
    """A public page may not send the reader on to this machine or its network (a server's own settings live there)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from . import tools
        if tools._public_address(newurl):
            raise MCPError("that page redirects to a private address, which is not read")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Words(html.parser.HTMLParser):
    """A page's text, without its scripts, menus and footers."""
    SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer", "button", "select"}
    LINE = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table", "title", "dt", "dd"}

    def __init__(self, skip: set):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.inside = [], skip, []

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.inside.append(tag)
        elif tag in self.LINE:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in self.inside:  # one left open inside it ends with it
            while self.inside.pop() != tag:
                pass
        elif tag in self.LINE:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.inside:
            self.out.append(data)

    @classmethod
    def of(cls, page: str) -> str:
        for skip in (cls.SKIP, {"script", "style"}):  # a page that is all menu is given whole
            reader = cls(skip)
            reader.feed(page)
            reader.close()
            lines = (" ".join(l.split()) for l in "".join(reader.out).split("\n"))
            text = "\n".join(l for l in lines if l)
            if len(text) >= 200:
                break
        return text


def _plain_text(url: str) -> str:
    from . import tools
    why = tools._public_address(url)
    if why:
        raise MCPError(why)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; Jarvis)"})
    try:
        with urllib.request.build_opener(_PublicOnly).open(req, timeout=config.LOAD_WAIT_S) as r:
            raw = r.read(2_000_000).decode(r.headers.get_content_charset() or "utf-8", "replace")
    except MCPError:
        raise
    except Exception as exc:
        raise MCPError(f"could not fetch it: {type(exc).__name__} {getattr(exc, 'code', '')}".strip())
    return _Words.of(raw)


def _fetch_one(url: str) -> str:
    """One page's text over HTTP, without opening it in Chrome."""
    if not re.match(r"https?://", url, re.I) or re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
        raise MCPError("only http(s) addresses can be fetched")
    if PLAIN:
        return _plain_text(url)
    if _mode() == "background" and os.path.isfile(OBSCURA):
        text = _obscura_text(url)
        if len(text) >= 200:
            return text
    try:
        r = subprocess.run([_agent_browser_exe(), "read", url], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=config.LOAD_WAIT_S, shell=False,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        raise MCPError(config.slow_load("page"))
    except OSError as exc:
        raise MCPError(f"could not run agent-browser: {str(exc)[:100]}")
    if r.returncode != 0:
        why = (r.stderr or r.stdout or "").strip().splitlines()
        raise MCPError(why[0][:120] if why else f"exit code {r.returncode}")
    if len(r.stdout) < 200 and os.path.isfile(OBSCURA):  # a page drawn by its scripts comes back nearly empty
        return _obscura_text(url) or r.stdout
    return r.stdout


def fetch_many(urls: list, filter_text: str = "", limit: int = 6000) -> list:
    """Several pages at once (the MCP client takes one call at a time, so each
    gets its own process). Returns {'url', 'text', 'error'} in input order."""
    mode = _mode()  # the pool's threads do not inherit this thread's mode

    def one(u):
        try:
            with use_mode(mode):
                page = _fetch_one(u)
            text = _section(page, filter_text, limit)
        except Exception as exc:
            return {"url": u, "text": None, "error": str(exc)[:120]}
        problem = _fetched_problem(text)
        if problem:
            return {"url": u, "text": None, "error": problem}
        found.append((u, page))
        return {"url": u, "text": text, "error": None}

    found = []
    todo = list(dict.fromkeys(str(u).strip() for u in urls))[:20]
    with _own_tab(), ThreadPoolExecutor(max_workers=4) as pool:
        out = list(pool.map(one, todo))
    for u, page in found:  # recorded here: the pool's threads have their own state
        _remember_read(u, page)
    return out


_HUMAN_TEXT = re.compile(r"verify(?:ing)? you are (?:a )?human|confirm you are (?:a )?human|are you a robot|captcha|"
                         r"unusual traffic|performing security verification|access denied", re.I)


def _remember_read(url: str, text: str) -> None:
    """Every page text read in this task, so a research note can be checked against it."""
    if url and text:
        reads = _state("reads")
        if len(text) > len(reads.get(url, "")):
            reads[url] = text


def _check_url(url: str) -> None:
    if not re.match(r"^https?://", url or "", re.I) or re.search(r"[\s\x00-\x1f]", url):
        raise MCPError("only http(s) addresses can be read by address")


def _fetched_problem(text: str) -> str:
    """Why a page fetched by address is not real content ('' if it is)."""
    if text.startswith("(no part of the page matches"):
        return "no part matches the filter"
    if len(text) < 200:
        return "almost no text on the page (it may need the browser)"
    if _HUMAN_TEXT.search(text[:1500]):
        return "the site showed a human-verification page instead"
    return ""


def _first_line(text: str) -> str:
    return next((s for s in (line.lstrip("# \t").strip() for line in text.splitlines()) if s), "")[:150]


def _save_item(label: str, url: str, text: str, filt) -> int:
    """Add to COLLECTED; the same page and part replaces, never duplicates. Returns its index."""
    item = {"label": label[:150], "url": url, "text": text, "filter": filt}
    same = next((k for k, it in enumerate(COLLECTED) if it["url"] == url and it.get("filter") == filt), None)
    if same is None:
        COLLECTED.append(item)
        return len(COLLECTED) - 1
    COLLECTED[same] = item
    return same


_OPTION_ROLES = ("option", "menuitem", "menuitemradio", "listitem", "treeitem", "radio", "gridcell")


def _shows(value: str) -> bool:
    """Does the page (its text or any field) show this value now?"""
    import json as _json
    js = ("(n=>{n=n.toLowerCase();const vals=[...document.querySelectorAll('input,textarea,select')].map(e=>"
          "e.tagName==='SELECT'?(e.selectedOptions[0]||{}).text||'':e.value).join(' ');"
          "return (document.body.innerText+' '+vals).toLowerCase().includes(n)})(" + _json.dumps(value) + ")")
    return "true" in str(_call("agent_browser_eval", {"script": js})).lower()


def _choose(target: str, value: str) -> tuple:
    """Pick `value` in a dropdown: a native select directly; a custom one (div lists, search-as-you-type
    boxes, date fields) by opening it, typing, and clicking the option whose text matches. Verified."""
    if not value:
        raise MCPError("choose needs a value")
    ref = _ref(target, "fill")
    try:
        _call("agent_browser_select", {"selector": ref, "values": [value]})
        return "ok — chosen", f"choose {value!r} in {ref} {name_of(ref)!r}"
    except MCPError:
        pass  # not a native select
    _call("agent_browser_click", {"selector": ref})
    if role_of(ref) in _TYPEABLE or role_of(ref) == "textbox":
        try:
            _call("agent_browser_fill", {"selector": ref, "text": value})  # filters the list / types a date
        except MCPError:
            pass
    time.sleep(0.4)
    _forget()
    snapshot(True, 400)
    want = value.lower().strip()
    opts = [(r, ro.lower(), n) for r, (ro, n) in _last["refs"].items() if ro.lower() in _OPTION_ROLES and n.strip()]
    pick = (next((r for r, ro, n in opts if n.strip().lower() == want), None)
            or next((r for r, ro, n in opts if n.strip().lower().startswith(want)), None)
            or next((r for r, ro, n in opts if want in n.lower()), None))
    if pick:
        _call("agent_browser_click", {"selector": "@" + pick})
        how = f"picked {name_of('@' + pick)!r}"
    else:
        _call("agent_browser_press", {"key": "Enter"})  # a search box that completes on Enter
        how = "typed it and pressed Enter (no matching option was listed)"
    _forget()
    if not _shows(value):
        raise MCPError(f"the field does not show {value!r} after choosing ({how}) - read the page and try the exact option text")
    return f"ok — {how}", f"choose {value!r} in {ref}"


# ------------------------------------------------------------------ plans
_STATE_AFTER_TIMEOUT_S = 3.0


def _state_while_loading() -> str:
    """The page state after a load timeout, without waiting long for it again."""
    _cutoff["at"] = time.time() + _STATE_AFTER_TIMEOUT_S
    try:
        return page_state()
    except MCPError as exc:
        if _TIMED_OUT.search(str(exc)):
            return "[page now] (page state unavailable - still loading)"
        raise
    finally:
        _cutoff["at"] = None


def _page_text() -> tuple:
    """(address, visible lines), or ('', []) when the page cannot be asked."""
    try:
        url, text = _js("JSON.stringify([location.href, document.body ? document.body.innerText : ''])")
        return url, [l.strip() for l in str(text).splitlines() if l.strip()]
    except Exception:
        return "", []


def _new_message(before: tuple, slow: bool) -> str:
    """Text that appeared on the same page after a press ("Booked", "Please fill in your name"). The element
    list after a press has no such messages, so the model pressed again. slow: give the page a moment."""
    for attempt in range(2 if slow else 1):
        if attempt:
            time.sleep(0.8)
        url, lines = _page_text()
        if not before[0] or url != before[0]:
            return ""  # another page: its state is shown anyway
        new = [l for l in lines if l not in set(before[1])]
        if new:
            return "; the page now says: " + " | ".join(l[:150] for l in new[:4])
    return ""


# what Enter would press right now: the button itself, or the submit button of the form being typed in
_ENTER_PRESSES = ("(()=>{const e=document.activeElement;if(!e||e.tagName==='TEXTAREA'||e.tagName==='A'||e.isContentEditable)"
                  "return '';const b=e.tagName==='BUTTON'||e.type==='submit'||e.type==='button'?e:e.form&&e.form.querySelector("
                  "'button:not([type]),button[type=submit],input[type=submit],input[type=image]');"
                  "return b?(b.innerText||b.value||b.getAttribute('aria-label')||''):''})()")


def run(steps: list, guard_fn=None) -> str:
    """Run web steps; returns one line per step and the page state afterwards.

    guard_fn(action, label, title) -> reason or None, checked before each
    action (CAPTCHA pages, chats the user did not name...).
    """
    log = []
    read_text = ""
    follow_user_tab()
    held = contextlib.ExitStack()  # this task's tab, held for one step at a time
    for i, step in enumerate(steps[:30], 1):
        do = str(step.get("do", "")).strip().lower()
        t0 = time.perf_counter()
        label, note, failed = do, "ok", False
        at = title_url()[1] if getattr(_local, "until", None) else ""
        if cancel.requested():
            log.append(f"{i}. {do} -> FAILED: stopped by the user (0 ms)")
            log.append(f"plan stopped at step {i}.")
            break
        try:
            held.enter_context(_own_tab())
            by_address = do in ("collect", "read") and (step.get("urls") or str(step.get("url", "") or "").strip())
            if guard_fn is not None and do not in ("read", "wait", "expect") and not by_address:
                title = title_url()[0]
                why = guard_fn(do, name_of(str(step.get("target", ""))), title)
                if why:
                    raise MCPError(f"blocked — {why}")
            if _mode() == "background" and (do == "copy" or
                                            (do == "press" and str(step.get("keys", "")).lower().replace(" ", "") == "ctrl+v")):
                raise MCPError("the clipboard is the user's: not available in the background (use collect or fill)")
            if do in ("open", "goto"):
                url = str(step.get("url", "")).strip()
                if url and not re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
                    url = ("https://" + url) if "." in url.split("/")[0] and " " not in url else \
                        "https://www.google.com/search?q=" + re.sub(r"\s+", "+", url)
                label = f"open {url!r}"
                _forget()
                note = "ok — " + _load("the page", "agent_browser_open", {"url": url, **getattr(_local, "until", {})}).splitlines()[0][:120]
                _last["url"] = url  # a read in this same plan belongs to this page
                # a site's automatic "Just a moment..." check often clears by itself: wait for it
                # (never interact with it); if it stays, the step reports the human check
                deadline = time.time() + config.LOAD_WAIT_S
                while True:
                    t_now = title_url()[0]
                    if not re.search(r"just a moment|checking your browser|attention required", t_now, re.I):
                        if re.search(r"google\.[a-z.]+/sorry/|recaptcha", title_url()[1], re.I):
                            raise MCPError("Google shows an 'unusual traffic' CAPTCHA - go to the site directly "
                                           "(e.g. en.wikipedia.org) instead of searching, or ask the user to complete it")
                        break
                    if cancel.requested():
                        raise MCPError("stopped by the user")
                    if time.time() < deadline:
                        time.sleep(1.2)
                        continue
                    if _mode() == "ego":
                        _server("ego").op("handOff", {}, 10)
                        raise MCPError(f"the site shows a human-verification check ({t_now!r}) - the page is handed to "
                                       "the user in Ego: tell them to complete it and say when done")
                    raise MCPError(f"the site shows a human-verification check ({t_now!r}) - ask the user to complete it in Chrome")
            elif do == "click":
                before = title_url()[1]
                shown = _page_text()
                _o, ref = _act("agent_browser_click", str(step.get("target", "")))
                pressed = name_of(ref)
                label = f"click {ref} {pressed!r}"
                link = urllib.parse.urljoin(before, _URLS.get(ref.lstrip("@")) or "")  # sites also write "/watch?v=..."
                _forget()
                _settle()
                now = title_url()[1]
                _last["url"] = now or _last["url"]
                if link.startswith("http") and now == before and link.split("#")[0] != before.split("#")[0]:
                    _load("the page", "agent_browser_open", {"url": link})  # the click did not take: go to its address
                    _last["url"] = link
                    note = f"ok — opened its link {link}"
                else:
                    note += _new_message(shown, safety.takes_button(pressed))
            elif do == "fill":
                # models put the text in "value" as often as in "text"
                _txt = str(step.get("text") or step.get("value") or "")
                _o, ref = _act("agent_browser_fill", str(step.get("target", "")), {"text": _txt})
                label = f"fill {ref} {name_of(ref)!r}" + ("" if _txt else " with EMPTY text (field cleared)")
            elif do == "type":
                if step.get("target"):
                    ref = _ref(str(step["target"]))
                    label = f"type into {ref}"
                    _call("agent_browser_type", {"selector": ref, "text": str(step.get("text") or step.get("value") or "")})
                else:
                    label = "type"
                    import json as _json
                    js = ("(t=>{const el=document.activeElement;if(!el||el===document.body)return 'no field has focus';"
                          "if('value' in el){el.value+=t;el.dispatchEvent(new Event('input',{bubbles:true}));}"
                          "else document.execCommand('insertText',false,t);return 'ok'})(" + _json.dumps(str(step.get("text") or step.get("value") or "")) + ")")
                    r = _call("agent_browser_eval", {"script": js})
                    if "no field" in r:
                        raise MCPError("no field has focus: give type a target (@ref of the box)")
            elif do == "press" and str(step.get("keys", "")).lower().replace(" ", "") in ("ctrl+w", "ctrl+f4"):
                label = "close this tab"
                _call("agent_browser_tab_close", {})
                _forget()
            elif do == "press" and str(step.get("keys", "")).lower().replace(" ", "") == "ctrl+v":
                # a key event sent into a page does not paste the clipboard: insert it ourselves
                from . import desktop
                import json as _json
                clip = desktop.auto.GetClipboardText() or ""
                if step.get("target"):
                    _act("agent_browser_click", str(step["target"]))
                js = ("(t=>{const el=document.activeElement;if(!el||el===document.body)return 'no field has focus';"
                      "if('value' in el){const s=el.selectionStart??el.value.length,e=el.selectionEnd??el.value.length;"
                      "el.value=el.value.slice(0,s)+t+el.value.slice(e);el.dispatchEvent(new Event('input',{bubbles:true}));}"
                      "else document.execCommand('insertText',false,t);return 'ok'})(" + _json.dumps(clip) + ")")
                if "no field" in _call("agent_browser_eval", {"script": js}):
                    raise MCPError("no field has focus: click the box first (or give press a target)")
                label = f"paste {len(clip)} characters"
            elif do == "press" and str(step.get("keys", "")).lower().replace(" ", "") == "ctrl+t":
                label = "new tab"
                _call("agent_browser_tab_new", {})
                _forget()
            elif do in ("tabs", "close_tabs", "close_tab", "switch_tab"):
                tabs = _tabs()
                want = str(step.get("target", "") or "").strip().lower()
                if do == "tabs":
                    label = "tabs"
                    note = f"ok — in {which_chrome()}: " + "; ".join(f"{t['id']} {t['title'][:60]}" + (" (current)" if t["cur"] else "") for t in tabs)
                    if _mode() == "ego":  # the owner's own open tabs exist too: say so, instead of searching around
                        try:
                            mine = [x for sp in _call("agent_browser_user_tabs") for x in sp.get("titles", [])]
                            if mine:
                                note += "; the user's own open tabs: " + "; ".join(m[:50] for m in mine[:8]) + \
                                        " (to work in one the user asked for: the user_tab step. Ego does not let you close or " \
                                        "switch these: when the user wants that, tell them so in one sentence)"
                        except MCPError:
                            pass
                elif do == "close_tabs":
                    keep = [t for t in tabs if t["cur"]] if not want else \
                        [t for t in tabs if want in t["title"].lower() or want in t["url"].lower()]
                    if want and not keep:  # it used to close every tab, the wanted one's look-alike included
                        raise MCPError(f"no tab matching {step.get('target')!r} to keep, so none were closed")
                    gone = [t for t in tabs if t not in keep and not t.get("user")]  # the user's own tabs stay
                    for t in gone:
                        _call("agent_browser_tab_close", {"tab": t["id"]})
                    label = "close other tabs"
                    note = f"ok — closed {len(gone)} tab(s), kept: " + ", ".join(t["title"][:40] for t in keep)
                else:
                    hit = next((t for t in tabs if want and (want == t["id"] or want in t["title"].lower())), None)
                    if hit is None:
                        raise MCPError(f"no tab matching {step.get('target')!r}")
                    _call("agent_browser_tab_close" if do == "close_tab" else "agent_browser_tab_switch", {"tab": hit["id"]})
                    label = f"{do.replace('_', ' ')} {hit['title'][:40]!r}"
                _forget()
            elif do == "press" and str(step.get("keys", "")).lower().replace(" ", "") in ("ctrl+f", "ctrl+l", "f6", "alt+d", "ctrl+h", "ctrl+j"):
                raise MCPError("browser shortcut keys do not work inside a page: use 'open' for an address, "
                               "'read' with a filter word to find text on the page")
            elif do == "press":
                key = str(step.get("keys") or step.get("key") or "Enter")
                key = "+".join(k.capitalize() if len(k) > 1 else k for k in key.replace(" ", "").split("+"))
                label = f"press {key}"
                enter = key.lower() in ("enter", "return")
                button = ""
                if enter:
                    try:
                        button = " ".join(str(_js(_ENTER_PRESSES)).split())
                    except Exception:
                        button = ""
                    if safety.takes_button(button):  # a press like that is checked: it has to be a click
                        raise MCPError(f"Enter here would press {button!r}: click that button instead")
                    shown = _page_text()
                _call("agent_browser_press", {"key": key.replace("Ctrl", "Control")})
                if enter:
                    _forget()
                    _settle()
                    note += _new_message(shown, False)
            elif do == "user_tab":
                if _mode() != "ego":
                    raise MCPError("user_tab works in Ego only")
                want = str(step.get("target", "") or "")
                note = "ok — " + str(_call("agent_browser_user_tab", {"title": want}))
                label = f"user_tab {want!r}"
                _forget()
            elif do == "upload":
                path = os.path.abspath(os.path.expanduser(str(step.get("path") or step.get("file") or "")))
                if not os.path.isfile(path):
                    raise MCPError(f"no such file: {path}")
                tgt = str(step.get("target", "") or "").strip()
                ref = _ref(tgt, "click") if tgt else ""
                try:
                    _call("agent_browser_upload", {"selector": ref or "input[type=file]", "files": [path]})
                except MCPError as exc:
                    # the target is the button that opens the file picker: use the page's file box
                    if not ref or "not_file_input" not in str(exc) and "not an <input" not in str(exc):
                        raise
                    boxes = int(str(_js("document.querySelectorAll('input[type=file]').length")) or 0)
                    if boxes != 1:
                        raise MCPError(f"{ref} is a button and the page has {boxes} file boxes - give the file box's ref")
                    _call("agent_browser_upload", {"selector": "input[type=file]", "files": [path]})
                name = os.path.basename(path)
                shown = name.lower() in str(_js("(document.body.innerText + ' ' + [...document.querySelectorAll('input[type=file]')]"
                                                ".map(i => [...(i.files||[])].map(f => f.name).join(' ')).join(' '))")).lower()
                label = f"upload {name!r}" + (f" via {ref}" if ref else "")
                note = "ok — attached" + (" (the page shows it)" if shown else " (the page does not show the file name yet - check it)")
            elif do == "choose":
                note, label = _choose(str(step.get("target", "")), str(step.get("value") or step.get("text") or ""))
            elif do == "select":
                ref = _ref(str(step.get("target", "")))
                label = f"select {ref}"
                _call("agent_browser_select", {"selector": ref, "values": [str(step.get("value") or step.get("text") or "")]})
            elif do in ("check", "uncheck"):
                ref = _ref(str(step.get("target", "")))
                label = f"{do} {ref}"
                _call(f"agent_browser_{do}", {"selector": ref})
            elif do == "scroll":
                direction = str(step.get("direction", "down")).lower()
                label = f"scroll {direction}"
                amount = int(step.get("amount", 600)) * (-1 if direction == "up" else 1)
                _call("agent_browser_eval", {"script": f"window.scrollBy({{top: {amount}, behavior: 'instant'}}); 'ok'"})
            elif do == "back":
                _call("agent_browser_back", {})
                _forget()
                _settle()
            elif do == "wait":
                if step.get("text"):
                    label = f"wait for {step['text']!r}"
                    _call("agent_browser_wait_for_text", {"text": str(step["text"]), "waitTimeoutMs": 8000}, timeout=12)
                else:
                    secs = min(float(step.get("seconds", 0.5)), 2.0)
                    label = f"wait {secs}s"
                    time.sleep(secs)
            elif do == "read":
                label = "read" + (f" {step.get('filter')!r}" if step.get("filter") else "")
                url = str(step.get("url", "") or "").strip()
                if url:
                    label += f" {url}"
                    read_text = read(str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000), url=url)
                else:
                    read_text = read(str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000))
                note = f"ok — {len(read_text)} characters of page text (below)"
            elif do == "collect" and isinstance(step.get("urls"), list) and step["urls"]:
                label = f"collect {len(step['urls'])} pages" + (f" {step.get('filter')!r}" if step.get("filter") else "")
                got = fetch_many(step["urls"], str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000))
                names = step.get("labels") if isinstance(step.get("labels"), list) else []
                given = [str(u).strip() for u in step["urls"]]  # labels follow the list as given, repeats included
                bad = "; ".join(f"{g['url'][:100]} ({g['error'][:90]})" for g in got if g["error"])
                good = [g for g in got if not g["error"]]
                if not good:
                    raise MCPError(f"could not fetch any of those pages ({bad[:120]}) - open them in the browser instead")
                for g in good:
                    i = given.index(g["url"])
                    name = str(names[i]) if i < len(names) and names[i] else _first_line(g["text"])
                    _save_item(name, g["url"], g["text"], step.get("filter"))
                unique = len(dict.fromkeys(given))
                note = f"ok — collected {len(good)} of {len(got)} pages at once" + (f"; failed: {bad}" if bad else "")
                if unique > len(got):
                    note += f"; {unique - len(got)} more address(es) NOT fetched (20 at a time) - collect them in another step"
            elif do == "collect" and str(step.get("url", "") or "").strip():
                url = str(step["url"]).strip()
                label = "collect" + (f" {step.get('filter')!r}" if step.get("filter") else "") + f" {url}"
                text = read(str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000), url=url)
                problem = _fetched_problem(text)
                if problem:
                    raise MCPError(f"nothing saved from {url}: {problem}. Open it in the browser if it should have content.")
                n = _save_item(str(step.get("label") or _first_line(text)), url, text, step.get("filter"))
                note = f"ok — item #{n + 1} saved ({len(text)} characters; {len(COLLECTED)} items in total): {text[:100]!r}"
            elif do == "collect":
                # gather this item's text exactly (job description, article section...);
                # write_document puts everything collected into Word/Notepad at the end
                text = read(str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000))
                label = "collect" + (f" {step.get('filter')!r}" if step.get("filter") else "")
                if text.startswith("(no part of the page matches"):
                    raise MCPError(f"this page has no part matching {step.get('filter')!r} - nothing saved. "
                                   "Check [page now]: is this the right page?")
                t_now, u_now = title_url()
                item = {"label": str(step.get("label") or t_now)[:150], "url": u_now, "text": text}
                same = next((k for k, it in enumerate(COLLECTED)
                             if it["url"] == u_now and it.get("filter") == step.get("filter")), None)
                item["filter"] = step.get("filter")
                if same is None:
                    COLLECTED.append(item)
                    note = f"ok — item #{len(COLLECTED)} saved ({len(text)} characters): {text[:100]!r}"
                else:
                    COLLECTED[same] = item  # the same page again replaces, never duplicates
                    note = f"ok — item #{same + 1} updated ({len(text)} characters; {len(COLLECTED)} items in total)"
            elif do == "copy":
                # page text to the clipboard, verbatim: the model never retypes it
                # (typing a job description through the model took 15-22 s and paraphrased it)
                text = read(str(step.get("filter", "") or ""), int(step.get("max_chars", 6000) or 6000))
                from . import desktop
                desktop.auto.SetClipboardText(text)
                label = "copy" + (f" {step.get('filter')!r}" if step.get("filter") else "")
                note = f"ok — copied {len(text)} characters to the clipboard (paste with ctrl+v): {text[:120]!r}"
            elif do == "expect":
                needle = str(step.get("text", "")).strip()
                label = f"expect {needle!r}"
                import json as _json
                js = ("(n=>{n=n.toLowerCase();const vals=[...document.querySelectorAll('input,textarea')].map(e=>e.value).join(' ');"
                      "return (document.title+' '+location.href+' '+document.body.innerText+' '+vals).toLowerCase().includes(n)})("
                      + _json.dumps(needle) + ")")
                if needle and "true" in _call("agent_browser_eval", {"script": js}).lower():
                    note = "PASS"
                else:
                  try:
                    _call("agent_browser_wait_for_text", {"text": needle, "waitTimeoutMs": 3000}, timeout=6)
                    note = "PASS"
                  except MCPError:
                    note, failed = f"FAILED: {needle!r} is not on the page", True
            else:
                note, failed = f"FAILED: unknown step {do!r}", True
        except MCPError as exc:
            note, failed = f"FAILED: {str(exc)[:200]}", True
        finally:
            held.close()
        if not failed and (do in ("open", "goto", "back") or do in ("click", "press") and title_url()[1] != at):
            _built()
        ms =round((time.perf_counter() - t0) * 1000)
        log.append(f"{i}. {label} -> {note} ({ms} ms)")
        if failed:
            log.append(f"plan stopped at step {i}.")
            break
    # the text asked for comes before the page's elements: a long result is cut in the middle, and with the
    # element list first the model never saw what it had asked to read
    if read_text:
        log.append("[page text]\n" + read_text)
    content_only = bool(steps) and all(str(s.get("do", "")).lower() in ("read", "collect", "copy", "expect", "wait", "tabs")
                                       for s in steps[:30])
    try:
        if content_only and not any("FAILED" in line for line in log):
            # reading/collecting changes nothing on the page: skip the element list
            # (a big page's list took ~6 s); browser_read gives it when needed
            with _own_tab():
                t_now, u_now = title_url()
            log.append(f"[page now] {t_now}  <{u_now}>  ({which_chrome()}) - unchanged; use browser_read for its elements")
        elif any("FAILED" in line and "did not finish loading" in line for line in log):
            log.append(_state_while_loading())
        else:
            log.append(page_state())
    except MCPError as exc:
        log.append(f"[page now] (could not read the page: {str(exc)[:120]})")
    return "\n".join(log)
