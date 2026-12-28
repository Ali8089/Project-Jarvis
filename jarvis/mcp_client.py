"""A small client for MCP servers that talk over stdio (JSON-RPC, one line each).

Jarvis keeps each server running in the background, so a tool call is one
message (tens of ms), not a new program start (~400 ms on Windows). Any MCP
server plugs in the same way: agent-browser today, Gmail/Calendar or web
search later.

    srv = MCPServer("browser", ["agent-browser", "--session", "jarvis", "mcp"])
    text = srv.call("agent_browser_snapshot", {"interactive": True})
"""

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request


_PLAIN_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "USERPROFILE",
              "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
              "USERNAME", "COMPUTERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS"}


class MCPError(RuntimeError):
    pass


def _all_tools(request) -> dict:
    """Every tool a server has, however many pages it lists them in."""
    out, cursor = {}, None
    for _ in range(50):
        listed = request("tools/list", {"cursor": cursor} if cursor else {})
        out.update({t["name"]: t for t in listed.get("tools", [])})
        cursor = listed.get("nextCursor")
        if not cursor:
            break
    return out


class MCPToolError(MCPError):
    """The server answered, but the action itself failed (the connection is fine)."""


class MCPServer:
    def __init__(self, name: str, command: list, env: dict = None, timeout: float = 30.0, cwd: str = None,
                 inherit: bool = True):
        self.name = name
        self.command = list(command)
        self.env = env
        self.cwd = cwd
        self.inherit = inherit  # False: an outside package gets Windows' own variables only, never Jarvis's keys
        self.timeout = timeout
        self.proc = None
        self.tools = {}
        self._id = 0
        self._lock = threading.Lock()
        self._writing = threading.Lock()
        self._replies: "queue.Queue" = queue.Queue()

    # ------------------------------------------------------------ lifecycle
    def _exe(self) -> list:
        cmd = list(self.command)
        found = shutil.which(cmd[0])
        if found:
            cmd[0] = found
        return cmd

    def start(self) -> None:
        env = dict(os.environ) if self.inherit else {k: v for k, v in os.environ.items() if k.upper() in _PLAIN_ENV}
        env.update(self.env or {})
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            self._exe(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=self.cwd,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env, creationflags=flags,
        )
        self._replies = queue.Queue()
        threading.Thread(target=self._reader, args=(self.proc, self._replies), daemon=True).start()
        try:
            self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "jarvis", "version": "1"}})  # a cold start is slow
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools = _all_tools(self._request)
        except BaseException:
            self.stop()  # a half-started server must not be reused: the next call restarts it
            raise

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.proc = None

    # ------------------------------------------------------------ protocol
    def _reader(self, proc, replies) -> None:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                replies.put(msg)
            elif "id" in msg and "method" in msg:  # the server asks Jarvis something: answer, or it waits and gives up
                answer = ({"result": {}} if msg["method"] == "ping"
                          else {"error": {"code": -32601, "message": "Method not found"}})
                try:
                    self._send(dict({"jsonrpc": "2.0", "id": msg["id"]}, **answer), proc)
                except (OSError, ValueError):
                    pass
        replies.put(None)  # the server exited

    def _send(self, msg: dict, proc=None) -> None:
        proc = proc or self.proc
        with self._writing:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

    def _request(self, method: str, params: dict, timeout: float = None) -> dict:
        self._id += 1
        want = self._id
        self._send({"jsonrpc": "2.0", "id": want, "method": method, "params": params})
        deadline = time.time() + (timeout or self.timeout)
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise MCPError(f"{self.name}: no reply to {method} in {timeout or self.timeout:.0f}s")
            try:
                msg = self._replies.get(timeout=left)
            except queue.Empty:
                continue
            if msg is None:
                raise MCPError(f"{self.name}: the server stopped")
            if msg.get("id") != want:
                continue  # a late reply to a call that already timed out
            if "error" in msg:
                raise MCPError(f"{self.name}: {msg['error'].get('message', msg['error'])}")
            return msg.get("result", {})

    # ------------------------------------------------------------ calls
    def call(self, tool: str, args: dict = None, timeout: float = None, retry: bool = True) -> str:
        """Call a tool and return its text. A server found dead is started again; one that dies during the call
        gets the call once more only with `retry` (never for a send: it may have gone through)."""
        with self._lock:
            for attempt in (1, 2):
                if not self.alive():
                    self.start()
                try:
                    res = self._request("tools/call", {"name": tool, "arguments": args or {}}, timeout)
                    break
                except MCPError as exc:
                    try:  # its output closes a moment before the process is counted as gone
                        self.proc.wait(timeout=1)
                    except Exception:
                        pass
                    if attempt == 2 or not retry or self.alive():
                        raise
            text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text").strip()
            if res.get("isError"):
                raise MCPToolError(text or f"{tool} failed")
            return text


class _SessionGone(MCPError):
    pass


class MCPHttp:
    """The same calls for a server reached over HTTPS (streamable HTTP), signed in with a bearer token."""

    def __init__(self, name: str, url: str, token, timeout: float = 60.0):
        self.name, self.url, self.token, self.timeout = name, url, token, timeout
        self.tools, self._session, self._id, self._ready = {}, "", 0, False
        self._lock = threading.Lock()

    def _post(self, msg: dict, timeout: float = None) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18", "Authorization": "Bearer " + self.token()}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, json.dumps(msg).encode("utf-8"), headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                self._session = r.headers.get("Mcp-Session-Id") or self._session
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and self._session:
                raise _SessionGone(f"{self.name}: the server ended the session")
            raise MCPError(f"{self.name}: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:300]}")
        except OSError as exc:
            raise MCPError(f"{self.name}: could not reach the server ({exc})")
        if "id" not in msg:
            return {}
        # a plain JSON reply, or an event stream whose "data:" lines each hold one message
        parts = [ln[5:] for ln in body.splitlines() if ln.startswith("data:")] or [body]
        for part in parts:
            try:
                reply = json.loads(part)
            except ValueError:
                continue
            if reply.get("id") == msg["id"]:
                if "error" in reply:
                    raise MCPError(f"{self.name}: {reply['error'].get('message', reply['error'])}")
                return reply.get("result", {})
        raise MCPError(f"{self.name}: no reply to {msg['method']}")

    def _request(self, method: str, params: dict, timeout: float = None) -> dict:
        self._id += 1
        return self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, timeout)

    def start(self) -> None:
        self._session = ""
        self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "jarvis", "version": "1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.tools = _all_tools(self._request)
        self._ready = True

    def stop(self) -> None:
        self._ready = False

    def call(self, tool: str, args: dict = None, timeout: float = None, retry: bool = True) -> str:
        with self._lock:
            if not self._ready:
                self.start()
            params = {"name": tool, "arguments": args or {}}
            try:
                res = self._request("tools/call", params, timeout)
            except _SessionGone:  # refused before it ran, so sending it again is safe
                self.start()
                res = self._request("tools/call", params, timeout)
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text").strip()
        if not text and res.get("structuredContent"):
            text = json.dumps(res["structuredContent"], ensure_ascii=False)
        if res.get("isError"):
            raise MCPToolError(text or f"{tool} failed")
        return text
