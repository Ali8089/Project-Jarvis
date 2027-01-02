"""Ego lite: the agent browser with the user's logins, Jarvis's default browser.

Jarvis works in its OWN task space (a group of tabs) there, so it never takes
over the tab the user is looking at. One `ego-browser nodejs` round runs
ego_bridge.mjs for as long as Jarvis needs it and takes commands over a local
socket (~2 ms each, measured). EgoBridge.call() takes the same tool names and
arguments as agent-browser's MCP server, so web.py's steps, checks and guards
work unchanged on top of it.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from . import config
from .mcp_client import MCPError

_BRIDGE = (config.ROOT / "jarvis" / "ego_bridge.mjs").as_posix()


def available() -> bool:
    return os.environ.get("JARVIS_EGO", "1") != "0" and shutil.which("ego-browser") is not None


# ------------------------------------------------------------ snapshot format
# Ego prints a line in several shapes:
#   anchor "English" @1 [url=https://en.wikipedia.org/]
#   @1 role:checkbox[name="Agree"] [checked]
#   radio @3 css:input[name="r"] [checked]
# agent-browser (what web.py reads):  - link "English" [ref=e1, url=https://en.wikipedia.org/]
_TEXT_LINE = re.compile(r'^(?P<ind>\s*)"(?P<name>(?:[^"\\]|\\.)*)"\s*$')
_ROLE = {"anchor": "link", "input": "textbox", "select": "combobox", "h1": "heading", "h2": "heading",
         "h3": "heading", "h4": "heading", "h5": "heading", "h6": "heading"}
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6", "heading")


def _parse_line(s: str):
    """(indent, role, name or None, ref or None, [attrs]) for one Ego line, or None."""
    body = s.strip()
    ind = s[: len(s) - len(s.lstrip())]
    ref = re.search(r"(?:^|\s)@(\d+)(?=\s|$)", body)
    if body.startswith("@"):
        role_m = re.search(r"\brole:([\w-]+)", body)
        role = role_m.group(1) if role_m else "element"
    else:
        role_m = re.match(r"([A-Za-z][\w-]*)", body)
        if not role_m:
            return None
        role = role_m.group(1)
    name_m = (re.match(r'[A-Za-z][\w-]*(?: [\w-]+)*? "((?:[^"\\]|\\.)*)"', body)
              or re.search(r'role:[\w-]+\[name\*?="((?:[^"\\]|\\.)*)"\]', body)  # not a css [name=...] field name
              or re.search(r'css:\S*?\[(?:aria-label|placeholder|title|alt)\*?="((?:[^"\\]|\\.)+)"\]', body))  # icon buttons, search boxes
    attrs = re.findall(r"\s\[([^\]]*)\]", body)  # [checked], [url=...]: a bracket after a space, not a locator's [name=...]
    return ind, role, (name_m.group(1) if name_m else None), (ref.group(1) if ref else None), attrs


def convert_snapshot(snap: str, interactive: bool = True, main_only: bool = False) -> str:
    """Ego's snapshot in agent-browser's line format (refs become e1, e2...).
    interactive: only elements with refs, plus headings for orientation.
    main_only: just the page's main area when it has one."""
    lines = snap.splitlines()
    if main_only:
        start = next((k for k, s in enumerate(lines) if re.match(r"^\s*(main|article)\b", s)), None)
        if start is not None:
            ind = len(lines[start]) - len(lines[start].lstrip())
            end = next((k for k in range(start + 1, len(lines))
                        if lines[k].strip() and len(lines[k]) - len(lines[k].lstrip()) <= ind), len(lines))
            lines = lines[start:end]
    out = []
    for k, s in enumerate(lines):
        if s.startswith("[") or s.strip() in ("", "root"):
            continue
        t = _TEXT_LINE.match(s)
        if t:
            if not interactive:
                out.append(f'{t.group("ind")}- text "{t.group("name")}"')
            continue
        parsed = _parse_line(s)
        if parsed is None:
            continue
        ind, role, name, ref, attrs = parsed
        if ref and name is None and k + 1 < len(lines):  # an unnamed control is named by the text right after it
            nxt = _TEXT_LINE.match(lines[k + 1])
            if nxt and len(nxt.group("ind")) >= len(ind):
                name = nxt.group("name")
        if ref and name is None and role in ("textbox", "searchbox", "input", "textarea") and k:  # its label stands before it
            before = _TEXT_LINE.match(lines[k - 1])
            if before and (len(before.group("ind")) == len(ind) or (k > 1 and lines[k - 2].strip() == "label")):
                name = before.group("name")
        if interactive and not ref and not (role in _HEADINGS and name):
            continue
        line = f"{ind}- {_ROLE.get(role, role)}" + (f' "{name}"' if name is not None else "")
        extra = ([f"ref=e{ref}"] if ref else []) + attrs
        if extra:
            line += " [" + ", ".join(extra) + "]"
        out.append(line)
    return "\n".join(out)


def _sel(selector: str) -> str:
    """agent-browser refs (@e12) -> Ego refs (@12); anything else is passed as is."""
    m = re.fullmatch(r"@?e(\d+)", (selector or "").strip())
    return "@" + m.group(1) if m else selector


# ------------------------------------------------------------ the bridge
class EgoBridge:
    def __init__(self, space: str):
        self.space = space
        self._lock = threading.Lock()
        self._proc = None
        self._sock = None
        self._file = None
        self._id = 0

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._sock is not None

    def _start(self) -> None:
        port_file = os.path.join(tempfile.gettempdir(), f"jarvis-ego-{os.getpid()}-{id(self)}.port")
        if os.path.exists(port_file):
            os.remove(port_file)
        cfg = json.dumps({"space": self.space, "portFile": port_file.replace("\\", "/")})
        script = f"globalThis.EGO_CFG = {cfg}; await import('file:///{_BRIDGE}')"
        self._proc = subprocess.Popen(["ego-browser", "nodejs", "-e", script], stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, shell=False,
                                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        deadline = time.time() + 30  # starts ego lite itself when it is not running
        while not os.path.exists(port_file):
            if self._proc.poll() is not None or time.time() > deadline:
                self.close()
                raise MCPError("browser-ego: could not start Ego (is ego lite installed?)")
            time.sleep(0.05)
        port = ""
        for _ in range(50):  # the file may exist a moment before its number is written
            port = open(port_file).read().strip()
            if port.isdigit():
                break
            time.sleep(0.02)
        if not port.isdigit():
            self.close()
            raise MCPError("browser-ego: the Ego bridge did not report its port")
        port = int(port)
        os.remove(port_file)
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self._file = self._sock.makefile("rw", encoding="utf-8", newline="\n")

    def op(self, op: str, args: dict = None, timeout: float = 30) -> object:
        """One bridge command; raises MCPError on failure."""
        with self._lock:
            if not self.alive():
                self._start()
            self._id += 1
            self._sock.settimeout(timeout + 5)
            try:
                self._file.write(json.dumps({"id": self._id, "op": op, "args": args or {}}) + "\n")
                self._file.flush()
                reply = json.loads(self._file.readline() or "null")
            except (OSError, ValueError) as exc:
                self.close()  # a late reply would be read as the next command's: start fresh
                raise MCPError(f"no reply to {op} from Ego ({type(exc).__name__}) - timed out or the bridge stopped")
            if not reply:
                self.close()
                raise MCPError(f"Ego bridge closed during {op}")
        if not reply.get("ok"):
            raise MCPError(reply.get("error") or f"{op} failed")
        return reply.get("result")

    def close(self) -> None:
        for f in (self._file, self._sock):
            try:
                f and f.close()
            except OSError:
                pass
        self._file = self._sock = None
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.wait(3)  # the bridge ends its round when the socket closes
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def finish(self) -> None:
        """Close Jarvis's tabs in this space and hand it back (end of a background task)."""
        try:
            if self.alive():
                self.op("finish", {"keep": []}, timeout=15)
        except MCPError:
            pass
        self.close()

    # -------------------------------------------- agent-browser tool names
    def call(self, tool: str, args: dict = None, timeout: float = None) -> str:
        a = args or {}
        t = timeout or 30
        ms = int(min(t, config.ACTION_WAIT_S) * 1000)
        name = tool.replace("agent_browser_", "")
        if name == "open":
            return self.op("goto", {"url": a["url"], "timeout": int(t * 1000), "until": a.get("until")}, t)
        if name == "snapshot":
            raw = self.op("snapshot", {"full": True}, t)
            return convert_snapshot(raw, bool(a.get("interactive", True)), main_only=bool(a.get("selector")))
        if name == "eval":
            return self.op("evaluate", {"script": a["script"]}, t)
        if name == "get_title":
            return self.op("title", {}, t)
        if name == "get_url":
            return self.op("url", {}, t)
        if name in ("check", "uncheck"):
            ref = _sel(a["selector"]).lstrip("@")
            raw = self.op("snapshot", {"full": True}, t)
            line = next((ln for ln in raw.splitlines() if re.search(r"(?:^|\s)@%s(?=\s|$)" % re.escape(ref), ln)), "")
            if ("[checked]" in line) == (name == "check") and re.search(r"\[(?:un)?checked\]", line):
                return "already " + name + "ed"
            return self.op("click", {"sel": "@" + ref if ref.isdigit() else a["selector"], "timeout": ms}, t)
        if name == "click":
            return self.op("click", {"sel": _sel(a["selector"]), "timeout": ms}, t)
        if name == "fill":
            return self.op("fill", {"sel": _sel(a["selector"]), "text": a.get("text", ""), "timeout": ms}, t)
        if name == "type":
            return self.op("type", {"sel": _sel(a["selector"]), "text": a.get("text", ""), "timeout": ms}, t)
        if name == "press":
            return self.op("press", {"key": a.get("key", "Enter")}, t)
        if name == "select":
            return self.op("select", {"sel": _sel(a["selector"]), "values": a.get("values", []), "timeout": ms}, t)
        if name == "back":
            return self.op("back", {"timeout": int(t * 1000)}, t)
        if name == "wait_for_load":
            wait = int(a.get("waitTimeoutMs", t * 1000))
            return self.op("waitLoad", {"state": a.get("state", "domcontentloaded"), "timeout": wait}, wait / 1000 + 2)
        if name == "wait_for_text":
            wait = int(a.get("waitTimeoutMs", 8000))
            return self.op("waitText", {"text": a["text"], "timeout": wait}, wait / 1000 + 2)
        if name == "read":
            if a.get("url"):
                return self.op("readUrl", {"url": a["url"], "timeout": int(t * 1000)}, t)
            return self.op("readText", {}, t)
        if name == "upload":
            sel = _sel(a.get("selector") or "")
            return self.op("upload", {"sel": sel, "files": list(a.get("files") or []), "timeout": ms}, t + 10)
        if name == "user_tab":
            return self.op("useUserTab", {"title": a.get("title", "")}, t)
        if name == "user_tabs":
            return self.op("userTabs", {}, t)
        if name == "tab_list":
            return json.dumps({"data": {"tabs": self.op("tabs", {}, t)}})
        if name == "tab_new":
            return self.op("newPage", {}, t)
        if name == "tab_switch":
            return self.op("switchTab", {"tab": a["tab"]}, t)
        if name == "tab_close":
            return self.op("closeTab", {"tab": a.get("tab")}, t)
        raise MCPError(f"{tool} is not available in Ego")
