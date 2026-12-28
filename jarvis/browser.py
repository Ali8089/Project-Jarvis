"""The browser adapter — Jarvis's door into Chrome (and Edge).

Chrome has a built-in debugging channel called CDP (Chrome DevTools Protocol):
the same channel its own developer tools use. When Chrome is started with
--remote-debugging-port=9222, we can ask it things over that channel:

    * which tabs are open
    * read the page as text (the real page, not a screenshot)
    * click a link or button by its visible text
    * type into a field
    * go to a URL

No API keys, no cloud, no pixels. Milliseconds per action.

We use our own Chrome profile (jarvis/.chrome-profile) so this never fights
with the Chrome you already have open. That profile starts empty; if you want
Jarvis to be logged into your sites, log in once in the window it opens.
"""

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote_plus

from . import cancel, config

PORT = int(os.environ.get("JARVIS_CDP_PORT", "9222"))
PROFILE = config.ROOT / ".chrome-profile"

_CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _chrome_exe():
    for p in _CHROME_PATHS:
        if Path(p).exists():
            return p
    return None


def _http(path: str):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


_RUNNING = {"ts": 0.0, "up": False}


def running() -> bool:
    """Is Jarvis's own debug-port Chrome running? Asking a closed port took
    2 s on Windows, and every browser action asked 2-3 times (4-6 s of a
    search was this). A 0.15 s connect test answers first, cached 5 s."""
    now = time.time()
    if now - _RUNNING["ts"] < 5.0:
        return _RUNNING["up"]
    import socket
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=0.15).close()
        up = _http("/json/version") is not None
    except OSError:
        up = False
    _RUNNING.update(ts=now, up=up)
    return up


def desktop_chrome():
    """Title of a visible Chrome/Edge window that is NOT Jarvis's CDP one, or None.

    The user's normal Chrome has no debugging port. Opening Jarvis's own
    Chrome in that situation created a second window every time ("IT AGAIN
    OPENED A NEW WINDOW FOR SEARCHING"). When a visible Chrome window exists
    we drive THAT window through the desktop instead.
    """
    from . import desktop

    try:
        raw = desktop.window_titles(limit=40)
    except Exception:
        return None
    for t in (raw or "").split("; "):
        low = t.strip().lower()
        if not low:
            continue
        if "google chrome" in low or "microsoft edge" in low or low in ("chrome", "new tab", "edge"):
            if running():
                # Jarvis's own CDP Chrome window is also titled "... - Google Chrome".
                try:
                    cdp_titles = {x.get("title", "").lower() for x in _tabs()}
                except Exception:
                    cdp_titles = set()
                if low.split(" - google chrome")[0] in cdp_titles or low.split(" - microsoft edge")[0] in cdp_titles:
                    continue
            return t.strip()
    if running() or os.environ.get("JARVIS_CDP_CHROME") == "1":
        return None
    # no Chrome window: open the user's normal one (their own signed-in profile)
    if desktop.open_app("chrome.exe").startswith("ERROR"):
        return None
    deadline = time.time() + config.LOAD_WAIT_S
    while True:
        for t in (desktop.window_titles(limit=40) or "").split("; "):
            if t.strip().lower().endswith("google chrome"):
                return t.strip()
        if time.time() >= deadline or cancel.requested():
            return None
        time.sleep(0.2)


def _title_of(ref: str) -> str:
    """Current title of a window found by pid/title reference."""
    from . import desktop

    try:
        w = desktop._find_window(ref)
        return (w.Name or "") if w is not None else ""
    except Exception:
        return ""


def _load_url(ref: str, url: str, title_ref: str = None, wait_s: float = None) -> str:
    """Type a URL into an existing Chrome window's address bar and wait for load."""
    from . import desktop

    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        # bare text: search Google rather than navigate to a broken host
        if "." not in url.split("/")[0] or " " in url:
            url = "https://www.google.com/search?q=" + quote_plus(url)
        else:
            url = "https://" + url
    before = _title_of(ref) or _title_of(title_ref or ref)
    desktop.focus_window(title_ref or ref)
    # each step must succeed: a refused key (the user typing) used to be
    # ignored, then the goto waited 5 s and reported the OLD page as loaded
    for r in (desktop.press_keys("ctrl+l"), desktop.type_text(url), desktop.press_keys("enter")):
        if str(r).startswith("ERROR"):
            raise RuntimeError(f"could not open the address: {r}")
    wait_s = config.LOAD_WAIT_S if wait_s is None else wait_s
    deadline = time.time() + wait_s
    changed = False
    while time.time() < deadline:
        if cancel.requested():
            return "FAILED: stopped by the user"
        time.sleep(0.2)
        # Poll by pid: after navigation the OLD title no longer matches the
        # window, so polling title_ref always returned '' and every goto
        # waited the full timeout (measured 9.6 s for silo.com).
        now = _title_of(ref) or _title_of(title_ref or ref)
        if now and now != before:
            changed = True
            break
    time.sleep(0.1)
    now = _title_of(ref) or _title_of(title_ref or ref)
    if not changed and wait_s > 0:
        raise RuntimeError(f"{config.slow_load('the page')}; the window title is still {now!r}")
    return f"loaded {now!r}"


def _desktop_plan(win_title: str, steps: list) -> str:
    """Run browser-plan steps on the visible Chrome window through the desktop.

    Supports goto / press / type / wait / expect directly; click and fill use
    the window's UI tree (Chrome exposes page controls through UIA).
    """
    from . import desktop, guard

    w = desktop._find_window(win_title)
    if w is None:
        return f"ERROR: Chrome window {win_title!r} is not open"
    ref = str(w.ProcessId)
    title_ref = win_title
    desktop.focus_window(title_ref)
    log = []
    for i, step in enumerate(steps[:MAX_STEPS], 1):
        action = str(step.get("do", "")).strip().lower()
        label, note, failed = action, "ok", False
        t0 = time.perf_counter()
        human = guard.check_human_page(_title_of(ref)) if action in ("click", "fill", "press", "type") else None

        if human:
            note, failed = f"FAILED: blocked — {human}", True

        elif action == "goto":
            url = str(step.get("url", ""))
            label = f"goto {url!r}"
            try:
                note = _load_url(ref, url, title_ref=title_ref)
                failed = note.startswith("FAILED")
            except Exception as exc:
                note, failed = f"ERROR: {exc}", True

        elif action == "press":
            keys = str(step.get("keys", ""))
            label = f"press {keys!r}"
            desktop.focus_window(title_ref)
            r = desktop.press_keys(keys)
            if r.startswith("ERROR"):
                note, failed = r, True

        elif action == "type":
            label = "type"
            desktop.focus_window(title_ref)
            r = desktop.type_text(str(step.get("text") or step.get("value") or ""))
            if r.startswith("ERROR"):
                note, failed = r, True

        elif action == "click":
            target = str(step.get("target", ""))
            label = f"click {target!r}"
            why = guard.check(target) if guard.active() else None
            why = why or guard.check_recipient(target, _title_of(ref))
            if why:
                note, failed = f"FAILED: blocked — {why}", True
            else:
                from . import reflex
                r = "ERROR[NOT_FOUND]"
                if re.fullmatch(r"e\d+", target.strip()):
                    try:
                        r = desktop.invoke_control(desktop._get(target.strip()))
                    except Exception as exc:
                        r = f"ERROR[STALE_SNAPSHOT]: {exc}"
                try:
                    if not r.startswith("ERROR"):
                        raise StopIteration
                    _w, entries = desktop.collect(ref, fresh=True)
                    entry, _entries, err = reflex._resolve(ref, entries, target)
                    if entry is not None:
                        r = desktop.invoke_control(entry[4])
                except StopIteration:
                    pass
                except Exception:
                    pass
                if r.startswith("ERROR"):
                    r = desktop.click_row(ref, target)
                if r.startswith("ERROR"):
                    note, failed = (f"FAILED: could not click {target!r} in the visible Chrome window "
                                    f"({r[:80]}). Use see_screen to see the page or run_plan with keys."), True
                else:
                    note = r

        elif action == "fill":
            target = str(step.get("target", ""))
            text_val = str(step.get("text") or step.get("value") or "")
            label = f"fill {target!r}"
            why = guard.check(target) if guard.active() else None
            if why:
                note, failed = f"FAILED: blocked — {why}", True
            else:
                done = False
                if re.fullmatch(r"e\d+", target.strip()):
                    try:
                        r = desktop.set_text_control(desktop._get(target.strip()), text_val)
                        if not r.startswith("ERROR"):
                            note, done = r, True
                    except Exception:
                        pass
                try:
                    if done:
                        raise StopIteration
                    _win, entries = desktop.collect(ref, fresh=True)
                    want = set(re.findall(r"[a-z0-9]+", target.lower()))
                    edits = [e for e in entries if e[1] in ("Edit", "ComboBox", "Document")]
                    exact = [e for e in edits if target.lower() in (e[2] or "").lower()]
                    ranked = exact or sorted(
                        (e for e in edits if want & set(re.findall(r"[a-z0-9]+", (e[2] or "").lower()))),
                        key=lambda e: -len(want & set(re.findall(r"[a-z0-9]+", (e[2] or "").lower()))))
                    for e in ranked:
                        if True:
                            r = desktop.set_text_control(e[4], text_val)
                            if not r.startswith("ERROR"):
                                note, done = f"typed into {e[2]!r}", True
                                break
                except Exception:
                    pass
                if not done:
                    note, failed = (f"FAILED: no field named {target!r} in the visible Chrome window. "
                                    "Use run_plan with press ctrl+l / type instead."), True

        elif action == "wait":
            from . import reflex
            seconds = reflex._wait_seconds(step)
            label = f"wait {seconds}s"
            time.sleep(seconds)

        elif action == "expect":
            needle = str(step.get("text", "")).strip().lower()
            label = f"expect {step.get('text', '')!r}"
            deadline = time.time() + float(step.get("seconds", 2.5))
            while True:
                hay = _title_of(ref).lower()
                try:
                    _win, fresh = desktop.collect(ref, fresh=True)
                    hay += " " + " ".join((e[2] or "") + " " + (e[3] or "") for e in fresh).lower()
                except Exception:
                    pass
                if needle and needle in hay:
                    note, failed = "PASS", False
                    break
                if time.time() >= deadline:
                    note, failed = f"FAILED: {needle!r} not found in the Chrome window. Title: {_title_of(ref)!r}", True
                    break
                time.sleep(0.2)

        elif action == "read":
            note = "ok (the page is shown below)"

        else:
            note, failed = f"FAILED: unknown step {action!r}", True

        ms = round((time.perf_counter() - t0) * 1000)
        log.append(f"{i}. {label} -> {note} ({ms} ms)")
        if failed:
            log.append(f"plan stopped at step {i}.")
            break
    try:
        log.append("[page now] " + desktop.read_window(ref, 45))
    except Exception:
        pass
    return "\n".join(log) if log else "(no steps)"


def ensure() -> str:
    """Make sure Chrome is open with its debugging port. Launch it if not."""
    if running():
        return "ok"
    if os.environ.get("JARVIS_CDP_CHROME") != "1":
        return "ERROR[NO_CHROME]: no Chrome window found. Use open_app 'chrome.exe' and try again."
    exe = _chrome_exe()
    if not exe:
        return "ERROR: no Chrome or Edge found on this computer"
    PROFILE.mkdir(exist_ok=True)
    subprocess.Popen(
        [
            exe,
            f"--remote-debugging-port={PORT}",
            f"--user-data-dir={PROFILE}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + config.LOAD_WAIT_S
    while time.time() < deadline:
        if cancel.requested():
            return "FAILED: stopped by the user"
        _RUNNING["ts"] = 0.0
        if running():
            return "ok"
        time.sleep(0.2)
    return f"ERROR: {config.slow_load('Chrome')}"


class _Session:
    """One short conversation with a tab. CDP is request/response over websocket."""

    def __init__(self, ws_url: str):
        import websocket  # imported here: only needed when we actually touch a page

        self.ws = websocket.create_connection(ws_url, timeout=20, suppress_origin=True)
        self.n = 0

    def call(self, method: str, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", str(msg["error"])))
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _tabs():
    return [t for t in (_http("/json/list") or []) if t.get("type") == "page"]


def _pick(tab=None):
    tabs = _tabs()
    if not tabs:
        return None
    if tab is None:
        return tabs[0]
    if isinstance(tab, int) or (isinstance(tab, str) and tab.isdigit()):
        i = int(tab)
        return tabs[i] if 0 <= i < len(tabs) else None
    want = str(tab).lower()
    for t in tabs:
        if want in (t.get("title", "") + " " + t.get("url", "")).lower():
            return t
    return None


def _evaluate(tab, expression: str):
    """Run a JavaScript expression in the tab and return its value."""
    s = _Session(tab["webSocketDebuggerUrl"])
    try:
        res = s.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
    finally:
        s.close()
    if res.get("exceptionDetails"):
        detail = res["exceptionDetails"]
        text = detail.get("exception", {}).get("description") or detail.get("text") or "JS error"
        raise RuntimeError(text)
    return res.get("result", {}).get("value")


def _eval_on(session, expression: str):
    """Like _evaluate but reuses an existing WebSocket session.

    Opening a WebSocket costs ~10-30ms each time. A browser plan with 5
    steps that each call _evaluate was burning 50-150ms just on connection
    overhead. Reusing one session eliminates that.
    """
    res = session.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
    if res.get("exceptionDetails"):
        detail = res["exceptionDetails"]
        text = detail.get("exception", {}).get("description") or detail.get("text") or "JS error"
        raise RuntimeError(text)
    return res.get("result", {}).get("value")


# The page map: every visible thing you can click or type into, given an id.
_PAGE_MAP_JS = r"""
(() => {
  document.querySelectorAll('[data-jarvis]').forEach(el => el.removeAttribute('data-jarvis'));
  const sel = 'a[href],button,input,textarea,select,[role=button],[role=link],[role=tab],[role=checkbox],[contenteditable=true],[onclick]';
  const out = []; let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (el.disabled) continue;
    const tag = el.tagName.toLowerCase();
    const raw = el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || el.title || el.name || '';
    const label = raw.replace(/\s+/g, ' ').trim().slice(0, 80);
    if (!label && !['input','textarea','select'].includes(tag)) continue;
    const id = 'e' + (++i);
    el.setAttribute('data-jarvis', id);
    out.push({id, tag, type: el.type || '', label, value: (el.value || '').slice(0, 60)});
  }
  const body = document.body ? document.body.innerText : '';
  return {
    title: document.title,
    url: location.href,
    text: body.replace(/\n{3,}/g, '\n\n').trim().slice(0, 4000),
    elements: out
  };
})()
"""


def tabs() -> str:
    """List the open tabs."""
    if not running():
        win = desktop_chrome()
        if win:
            return f"Jarvis's own Chrome is not running; the open Chrome window is {win!r}. Use read_window / see_screen / run_plan on that window instead."
    ensure()
    items = _tabs()
    if not items:
        return "No tabs open. Use browser_goto to open a page."
    lines = []
    for i, t in enumerate(items):
        lines.append(f"{i}  {t.get('title', '')[:70]!r}  {t.get('url', '')[:90]}")
    return "\n".join(lines)


def read(tab=None) -> str:
    """Read the page: its text and its clickable/typable elements with ids."""
    if not running():
        win = desktop_chrome()
        if win:
            from . import desktop
            return desktop.read_window(win)
    ensure()
    t = _pick(tab)
    if t is None:
        return "ERROR: no tab open. Use browser_goto first."
    info = _evaluate(t, _PAGE_MAP_JS)
    lines = [f"{info['title']}  {info['url']}"]
    for e in info["elements"]:
        kind = e["tag"] + (f"[{e['type']}]" if e["type"] else "")
        line = f"  {e['id']}  {kind}  {e['label']!r}"
        if e["value"]:
            line += f"  value={e['value']!r}"
        lines.append(line)
    lines.append("--- page text ---")
    lines.append(info["text"] or "(empty)")
    return "\n".join(lines)


def _find_js(target: str) -> str:
    """JS that resolves a target: an id like 'e3', or visible text."""
    t = json.dumps(target)
    return f"""
(() => {{
  const t = {t};
  let el = document.querySelector('[data-jarvis="' + t + '"]');
  if (el) return el;
  const sel = 'a,button,input,textarea,select,[role=button],[role=link],[role=tab],[role=checkbox],[onclick]';
  const all = [...document.querySelectorAll(sel)].filter(e => {{
    const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0;
  }});
  const label = e => ((e.innerText || e.value || e.placeholder || e.getAttribute('aria-label') || e.title || '') + '').replace(/\\s+/g,' ').trim().toLowerCase();
  const want = t.toLowerCase();
  return all.find(e => label(e) === want) || all.find(e => label(e).includes(want)) || null;
}})()
"""


def _desktop_click(win_title: str, target: str) -> str:
    """Click on the visible Chrome window through the desktop (no CDP)."""
    from . import desktop

    w = desktop._find_window(win_title)
    if w is None:
        return f"ERROR: Chrome window {win_title!r} is not open"
    ref = str(w.ProcessId)
    desktop.focus_window(win_title)
    if re.match(r"^e\d+$", str(target)):
        r = desktop.invoke(str(target))
        if not r.startswith("ERROR"):
            return f"clicked {r}"
    try:
        _win, entries = desktop.collect(ref, fresh=True)
        tl = str(target).strip().lower()
        exact = [e for e in entries if tl and (e[2] or "").strip().lower() == tl]
        partial = [e for e in entries if tl and tl in (e[2] or "").lower() and e not in exact]
        for e in exact + partial:
            r = desktop.invoke_control(e[4])
            if not r.startswith("ERROR"):
                return f"clicked {e[2]!r}"
    except Exception:
        pass
    r = desktop.click_row(ref, str(target))
    if not r.startswith("ERROR"):
        return f"clicked {target!r}"
    return (f"ERROR: nothing clickable matches {target!r} in the visible Chrome window. "
            "Use see_screen to see the page.")


def click(target: str, tab=None) -> str:
    """Click an element by id (e3) or by its visible text."""
    if not running():
        win = desktop_chrome()
        if win:
            return _desktop_click(win, target)
    ensure()
    t = _pick(tab)
    if t is None:
        return "ERROR: no tab open"
    js = f"""
(() => {{
  const el = {_find_js(target)};
  if (!el) return {{ok: false}};
  el.scrollIntoView({{block: 'center'}});
  el.click();
  return {{ok: true, tag: el.tagName.toLowerCase(), label: ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').replace(/\\s+/g,' ').trim().slice(0, 60)}};
}})()
"""
    res = _evaluate(t, js)
    if not res or not res.get("ok"):
        return f"ERROR: nothing clickable matches {target!r}. Read the page first."
    return f"clicked {res['tag']} {res['label']!r}"


def fill(target: str, text: str, tab=None) -> str:
    """Type into a field by id or visible text (placeholder, label or name)."""
    if not running():
        win = desktop_chrome()
        if win:
            from . import desktop
            w = desktop._find_window(win)
            ref = str(w.ProcessId) if w is not None else win
            desktop.focus_window(win)
            try:
                _win, entries = desktop.collect(ref, fresh=True)
                tl = str(target).strip().lower()
                exact = [e for e in entries if tl and (e[2] or "").strip().lower() == tl]
                partial = [e for e in entries if tl and tl in (e[2] or "").lower() and e not in exact]
                for e in exact + partial:
                    r = desktop.set_text_control(e[4], text)
                    if not r.startswith("ERROR"):
                        return f"typed into {e[2]!r}"
            except Exception:
                pass
            return (f"ERROR: no field matches {target!r} in the visible Chrome window. "
                    "Use run_plan with press ctrl+l / type instead.")
    ensure()
    t = _pick(tab)
    if t is None:
        return "ERROR: no tab open"
    payload = json.dumps(text)
    js = f"""
(() => {{
  const el = {_find_js(target)};
  if (!el) return {{ok: false}};
  el.focus();
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype
              : el.tagName === 'SELECT' ? HTMLSelectElement.prototype
              : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(el, {payload}); else el.value = {payload};
  el.dispatchEvent(new Event('input', {{bubbles: true}}));
  el.dispatchEvent(new Event('change', {{bubbles: true}}));
  return {{ok: true, label: (el.placeholder || el.getAttribute('aria-label') || el.name || el.tagName).slice(0, 60)}};
}})()
"""
    res = _evaluate(t, js)
    if not res or not res.get("ok"):
        return f"ERROR: no field matches {target!r}. Read the page first."
    return f"typed into {res['label']!r}"


def goto(url: str, tab=None) -> str:
    """Open a URL in the tab (or the first tab) and wait for it to load."""
    if not running():
        win = desktop_chrome()
        if win:
            from . import desktop
            w = desktop._find_window(win)
            if w is not None:
                try:
                    desktop.focus_window(win)
                    return _load_url(str(w.ProcessId), url, title_ref=win)
                except Exception as exc:
                    return f"ERROR: {exc}"
    ensure()
    t = _pick(tab) or _pick(0)
    if t is None:
        return "ERROR: no tab open"
    s = _Session(t["webSocketDebuggerUrl"])
    try:
        s.call("Page.navigate", url=url)
        deadline = time.time() + config.LOAD_WAIT_S
        while time.time() < deadline:
            if cancel.requested():
                return "FAILED: stopped by the user"
            state = s.call("Runtime.evaluate", expression="document.readyState", returnByValue=True)
            if state.get("result", {}).get("value") == "complete":
                break
            time.sleep(0.1)
        else:
            return f"ERROR: {config.slow_load('the page')}"
        title = s.call("Runtime.evaluate", expression="document.title", returnByValue=True)
        return f"loaded {title.get('result', {}).get('value', '')!r}"
    finally:
        s.close()


MAX_STEPS = 40


def _ego_js():
    """web._js while Jarvis's own Ego tab is open, else None (never opens one)."""
    from . import web

    return web._js if web.connected() and web._mode_now["mode"] == "ego" else None


def youtube_play(query: str, chrome: bool = None) -> str:
    """Search YouTube and play the first result — ONE call instead of ten.

    The model used to do: goto results -> read page -> click a result -> wait
    -> read again -> click play -> wait -> expect... each step a 2-second model
    lap. Here the whole chain runs locally in one go.
    """
    from urllib.parse import quote_plus

    from . import brain, desktop, web

    act = desktop._transport_action(query)
    if act:
        # "pause"/"next" is not something to search YouTube for.
        return desktop.media_key(act)

    url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
    if chrome is None:
        chrome = "chrome" in getattr(brain._REQUEST, "text", "").lower()
    # Jarvis's own Ego tab, so whatever the owner has open stays where it is
    if not chrome and web.available() and web._mode() == "ego":
        out = web.run([{"do": "open", "url": url}])
        if "-> FAILED" in out or "-> ERROR" in out or out.startswith("ERROR"):
            return "ERROR: could not open YouTube in Ego: " + out[:200]
        try:
            return _play_first(web._js, query)
        except Exception as exc:
            return f"ERROR: YouTube in Ego: {str(exc)[:160]}"

    if not running():
        win = desktop_chrome()
        if win:
            # a new tab: typing the address in the current one replaced the owner's page
            out = _desktop_plan(win, [{"do": "press", "keys": "ctrl+t"}, {"do": "goto", "url": url},
                                      {"do": "wait", "seconds": 2.5}])
            if "FAILED" in out or out.startswith("ERROR"):
                return "ERROR: could not open YouTube in the Chrome window: " + out[-160:]
            w = desktop._find_window(win)
            ref = str(w.ProcessId) if w is not None else win
            r = desktop.click_row(ref, query)
            if r.startswith("ERROR"):
                return ("ERROR: opened YouTube results for " + query + " in your Chrome window, "
                        "but could not click the first video. Say 'click the first video' or use see_screen.")
            time.sleep(2.0)
            title = _title_of(ref)
            if "youtube" in title.lower() and "results" not in title.lower() and "search" not in title.lower():
                return "playing: " + re.sub(r"\s*-\s*YouTube\s*$", "", title, flags=re.I).strip()[:80]
            return "ERROR: clicked the first result but the watch page did not open (title: " + title[:80] + ")"
    ensure()
    t = _pick(0)
    if t is None:
        return "ERROR: no tab open"
    goto(url)
    return _play_first(lambda js: _evaluate(t, js), query)


def _play_first(evaluate, query: str) -> str:
    """On an open YouTube results page: click the first video and prove it plays."""
    # wait only until the results are actually on the page (not for every ad script)
    deadline = time.time() + config.LOAD_WAIT_S
    while time.time() < deadline:
        if cancel.requested():
            return "FAILED: stopped by the user"
        try:
            n = evaluate("document.querySelectorAll('a#video-title-link, a#video-title, ytd-video-renderer a[href*=\"/watch?v=\"]').length")
        except Exception:
            n = 0
        if n:
            break
        time.sleep(0.15)
    else:
        return f"ERROR: {config.slow_load('the YouTube results')}"
    res = evaluate(
        """(() => {
  const a = document.querySelector('a#video-title-link') || document.querySelector('a#video-title')
        || [...document.querySelectorAll('a[href*="/watch?v="]')].find(x => x.offsetParent);
  if (!a) return {ok: false};
  const title = (a.getAttribute('title') || a.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
  a.click();
  return {ok: true, title};
})()""",
    )
    if not res or not res.get("ok"):
        return f"ERROR: no video results for {query!r}"
    title = res.get("title") or query
    # wait for the watch page (the player shows up)
    deadline = time.time() + config.LOAD_WAIT_S
    while time.time() < deadline:
        if cancel.requested():
            return "FAILED: stopped by the user"
        info = evaluate("({url: location.href, player: !!document.querySelector('.ytp-play-button'), skip: !!document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern')})")
        if "/watch" in (info or {}).get("url", "") and info.get("player"):
            break
        time.sleep(0.2)
    else:
        return f"ERROR: {config.slow_load('the video page')}"
    # if an ad is playing, try to skip it
    time.sleep(0.2)
    try:
        evaluate("(() => { const b = document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern'); if (b) b.click(); return true; })()")
    except Exception:
        pass

    # PROVE it is actually playing. Checking that a play button exists is not
    # evidence: YouTube shows one on a paused video too, which is how Jarvis
    # came to announce "Playing ..." over a video frozen at 0:00. We read the
    # <video> element itself and, if it is paused, press play and re-check.
    for attempt in range(3):
        try:
            state = evaluate("(() => { const v = document.querySelector('video'); if (!v) return null; return {paused: v.paused, t: v.currentTime, ready: v.readyState}; })()")
        except Exception:
            state = None
        if state and not state.get("paused") and state.get("ready", 0) >= 2:
            return f"playing: {title}"
        if state and state.get("paused"):
            try:
                evaluate("(() => { const v = document.querySelector('video'); if (v) v.play(); const b = document.querySelector('.ytp-play-button'); if (b) b.click(); return true; })()")
            except Exception:
                pass
        time.sleep(0.6)

    # Still not playing. Say so rather than claim success.
    return f"ERROR: opened {title!r} but playback did not start (the video is paused). Try pressing play."


def run_plan(steps: list) -> str:
    """Run a whole chain of browser moves in one go, no model call between steps.

    Steps (each a dict with "do"):
        goto    url      open a URL and wait for it to load
        click   target   click an element by id (e3) or visible text
        fill    target + text   type into a field
        wait    seconds  pause
        expect  text     check the page shows this text; stops the plan if not

    Refer to controls by their visible text when possible: ids are assigned
    when the page is read, and a navigation makes old ids stale.

    All steps share a single WebSocket session to the tab, avoiding the
    ~10-30ms connection overhead per step that the old per-call _evaluate
    incurred.

    When Jarvis's CDP Chrome is not running but the user has a Chrome window
    open, the plan is executed on THAT window through the desktop instead of
    launching a second Chrome window.
    """
    if not running():
        win = desktop_chrome()
        if win:
            return _desktop_plan(win, steps)
    ensure()
    t = _pick(0)
    if t is None:
        return "ERROR: no tab open. Use browser_goto first."
    s = _Session(t["webSocketDebuggerUrl"])
    log = []
    try:
        for i, step in enumerate(steps[:MAX_STEPS], 1):
            action = str(step.get("do", "")).strip().lower()
            label, note, failed = action, "ok", False
            t0 = time.perf_counter()

            if action == "goto":
                url = str(step.get("url", ""))
                label = f"goto {url!r}"
                try:
                    s.call("Page.navigate", url=url)
                    deadline = time.time() + config.LOAD_WAIT_S
                    while time.time() < deadline:
                        if cancel.requested():
                            raise InterruptedError
                        state = s.call("Runtime.evaluate", expression="document.readyState", returnByValue=True)
                        if state.get("result", {}).get("value") == "complete":
                            break
                        time.sleep(0.1)
                    else:
                        raise RuntimeError(config.slow_load("the page"))
                    title_res = s.call("Runtime.evaluate", expression="document.title", returnByValue=True)
                    note = f"loaded {title_res.get('result', {}).get('value', '')!r}"
                except InterruptedError:
                    note, failed = "FAILED: stopped by the user", True
                except Exception as exc:
                    note, failed = f"ERROR: {exc}", True

            elif action == "click":
                target = str(step.get("target", ""))
                label = f"click {target!r}"
                from . import guard as _guard
                _why = _guard.check(target) if _guard.active() else None
                if _why:
                    log.append(f"{i}. {label} -> FAILED: blocked — {_why} (0 ms)")
                    log.append(f"plan stopped at step {i}.")
                    break
                js = f"""
(() => {{
  const el = {_find_js(target)};
  if (!el) return {{ok: false}};
  el.scrollIntoView({{block: 'center'}});
  el.click();
  return {{ok: true, tag: el.tagName.toLowerCase(), label: ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').replace(/\\s+/g,' ').trim().slice(0, 60)}};
}})()"""
                try:
                    res = _eval_on(s, js)
                    if not res or not res.get("ok"):
                        note, failed = f"ERROR: nothing clickable matches {target!r}", True
                    else:
                        note = f"clicked {res['tag']} {res['label']!r}"
                except Exception as exc:
                    note, failed = f"ERROR: {exc}", True

            elif action == "fill":
                target = str(step.get("target", ""))
                text_val = str(step.get("text") or step.get("value") or "")
                label = f"fill {target!r}"
                payload = json.dumps(text_val)
                js = f"""
(() => {{
  const el = {_find_js(target)};
  if (!el) return {{ok: false}};
  el.focus();
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype
              : el.tagName === 'SELECT' ? HTMLSelectElement.prototype
              : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(el, {payload}); else el.value = {payload};
  el.dispatchEvent(new Event('input', {{bubbles: true}}));
  el.dispatchEvent(new Event('change', {{bubbles: true}}));
  return {{ok: true, label: (el.placeholder || el.getAttribute('aria-label') || el.name || el.tagName).slice(0, 60)}};
}})()"""
                try:
                    res = _eval_on(s, js)
                    if not res or not res.get("ok"):
                        note, failed = f"ERROR: no field matches {target!r}", True
                    else:
                        note = f"typed into {res['label']!r}"
                except Exception as exc:
                    note, failed = f"ERROR: {exc}", True

            elif action == "wait":
                seconds = float(step.get("seconds", 0.5))
                label = f"wait {seconds}s"
                time.sleep(seconds)

            elif action == "expect":
                needle = str(step.get("text", "")).strip().lower()
                label = f"expect {step.get('text', '')!r}"
                deadline = time.time() + float(step.get("seconds", 2.5))
                while True:
                    try:
                        info = _eval_on(s, _PAGE_MAP_JS)
                    except Exception:
                        info = {}
                    hay = (info.get("text", "") + " " + " ".join(e["label"] for e in info.get("elements", []))).lower()
                    if needle and needle in hay:
                        note, failed = "PASS", False
                        break
                    if time.time() >= deadline:
                        shown = info.get("text", "").replace("\n", " ")[:160]
                        note, failed = f"FAILED: not on the page. Page shows: {shown!r}", True
                        break
                    time.sleep(0.15)

            elif action == "read":
                try:
                    note = "ok\n" + (_eval_on(s, _PAGE_MAP_JS).get("text", "") or "")[:4000]
                except Exception as exc:  # noqa: BLE001
                    note, failed = f"FAILED: {exc}", True

            else:
                note, failed = f"FAILED: unknown step {action!r}", True

            ms = round((time.perf_counter() - t0) * 1000)
            log.append(f"{i}. {label} -> {note} ({ms} ms)")
            if failed:
                log.append(f"plan stopped at step {i}.")
                break
    finally:
        s.close()

    return "\n".join(log) if log else "(no steps)"


def skip_ad() -> str:
    """Skip a YouTube ad in the current tab — click the Skip button, or jump
    the ad to its end if it has no skip button yet.

    Deliberately does NOT call ensure(): launching Chrome just to look for an
    ad opened a window the user never asked for, every time the model reached
    for this tool while Spotify was playing.
    """
    evaluate = _ego_js()
    if evaluate is None:
        if not running():
            return "ERROR: no YouTube page open, so there is no ad to skip"
        t = _pick(0)
        if t is None:
            return "ERROR: no tab open"
        evaluate = lambda js: _evaluate(t, js)
    try:
        res = evaluate("""(() => {
  const sels = ['.ytp-skip-ad-button', '.ytp-ad-skip-button', '.ytp-ad-skip-button-modern', '.ytp-ad-overlay-close-button'];
  for (const s of sels) { const b = document.querySelector(s); if (b && b.offsetParent !== null) { b.click(); return {ok: true, how: 'clicked'}; } }
  const v = document.querySelector('video');
  if (document.querySelector('.ad-showing') && v) { v.currentTime = v.duration || 999; return {ok: true, how: 'jumped'}; }
  return {ok: false};
})()""")
    except Exception as exc:
        return f"ERROR: {str(exc)[:60]}"
    if res and res.get("ok"):
        return "Skipped the ad."
    return "ERROR: no ad is playing right now"


def play_pause() -> str:
    """Press the YouTube player's play/pause button in the current tab.

    Deliberately does NOT call ensure(): launching Chrome just to look for a
    player opened a window the user never asked for, every time the model
    reached for this tool while Spotify was playing.
    """
    evaluate = _ego_js()
    if evaluate is None:
        if not running():
            return ("ERROR: no YouTube page open, so there is no video to pause. "
                    "Use media_key to pause whatever is playing.")
        t = _pick(0)
        if t is None:
            return "ERROR: no tab open"
        evaluate = lambda js: _evaluate(t, js)
    try:
        res = evaluate("""(() => {
  const b = document.querySelector('.ytp-play-button');
  if (!b) return {ok: false};
  b.click();
  return {ok: true, state: b.getAttribute('aria-label') || ''};
})()""")
    except Exception as exc:
        return f"ERROR: {str(exc)[:60]}"
    return "Done." if res and res.get("ok") else "ERROR: no player on this page"
