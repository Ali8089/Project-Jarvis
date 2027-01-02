"""Outside MCP servers as Jarvis tools.

A server's tool list is fetched once by `python -m jarvis.mcp_tools setup <name>` and kept in mcp_cache/, so
starting Jarvis starts no server: each one runs only from its first call until Jarvis closes it, idle. A server
that needs a sign-in stays off until the sign-in is there, even with its list saved.
Jarvis decides what needs a yes (sending, deleting, sharing, inviting) - never the server.
"""

import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config
from .mcp_client import MCPError, MCPHttp, MCPServer

VENDOR = config.ROOT / "vendor" / "mcp"
CACHE = config.ROOT / "mcp_cache"
TOKENS = Path.home() / ".jarvis-tokens"  # sign-ins: a hidden folder, which Jarvis's file tools refuse to read
IDLE_S = 300  # a server unused this long is closed (RAM)
SEP = "__"


def _exe(server: str, name: str) -> str:
    return str(VENDOR / server / "Scripts" / (name + ".exe"))


_M365 = ["list-mail-messages", "get-mail-message", "create-draft-email", "send-mail", "delete-mail-message",
         "list-calendar-events", "get-calendar-view", "create-calendar-event", "delete-calendar-event",
         "list-folder-files", "search-onedrive-files", "get-download-url"]
# "use": the tools offered to the model (None = all the server has). "needs": .env names, without which it is off.
SERVERS = {
    "paper": {"command": [_exe("paper", "python"), "-m", "paper_search_mcp.server"],
              "use": ["search_arxiv", "search_semantic", "search_crossref", "download_arxiv", "read_arxiv_paper",
                      "read_semantic_paper"],
              "env": {"PYTHONUTF8": "1"}},
    "excel": {"command": [_exe("excel", "excel-mcp-server"), "stdio"],
              # 46 tools are about 14,000 tokens on every request; these cover ordinary spreadsheet work
              "use": ["create_workbook", "describe_workbook", "create_sheet", "delete_sheet", "read_range", "write_range",
                      "format_range", "sort_range", "find_cells", "set_table", "create_chart", "create_pivot_table",
                      "import_csv", "export_csv"]},
    "markitdown": {"command": [_exe("markitdown", "markitdown-mcp")], "use": None, "env": {"PYTHONUTF8": "1"}},
    "m365": {"command": ["node", str(VENDOR / "m365" / "node_modules" / "@softeria" / "ms-365-mcp-server" / "dist" / "index.js"),
                         "--org-mode",
                         # only these tools, so the sign-in asks for no more than they need (mail, calendar, read files)
                         "--enabled-tools", "^(" + "|".join(_M365) + ")$"],
             "env": {"MS365_MCP_TOKEN_CACHE_PATH": str(TOKENS / "m365.json"),
                     "MS365_MCP_SELECTED_ACCOUNT_PATH": str(TOKENS / "m365-account.json")},
             "use": _M365, "signed_in": TOKENS / "m365.json"},
    # the folders after the program are the only ones its file tools may read from or write to
    "telegram": {"command": [_exe("telegram", "telegram-mcp"), str(config.WORK_DIR), str(Path.home() / "Documents"),
                             str(Path.home() / "Downloads"), str(Path.home() / "Desktop")],
                 "needs": ["TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION_STRING"],
                 "use": ["get_chats", "list_chats", "get_messages", "list_messages", "search_messages", "send_message",
                         "reply_to_message", "send_file", "get_me"]},
    # Google's full lists are 57 tools, about 35,000 tokens on every request
    "gmail": {"url": "https://gmailmcp.googleapis.com/mcp/v1",
              "use": ["search_threads", "get_thread", "get_message", "create_draft", "send_message", "reply", "forward",
                      "trash_thread", "label_thread", "list_labels"]},
    "gdrive": {"url": "https://drivemcp.googleapis.com/mcp/v1",
               "use": ["search_files", "list_recent_files", "read_file_content", "get_file_metadata", "create_file",
                       "share_file", "trash_file"]},
    "gcalendar": {"url": "https://calendarmcp.googleapis.com/mcp/v1",
                  "use": ["list_calendars", "list_events", "search_events", "get_event", "create_event", "update_event",
                          "delete_event", "respond_to_event", "suggest_time"]},
}
for _name in ("gmail", "gdrive", "gcalendar"):
    SERVERS[_name].update(needs=["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"], signed_in=TOKENS / "google.json")

# sends, deletes, shares, invites, pays, or sets a standing rule (a mail filter can forward or delete by itself)
_ASK = re.compile(r"send|reply|forward|delete|remove|trash|spam|share|invite|permission|request_access|filter|sensitive|"
                  r"unsubscribe|block|ban|leave|pay|respond")
_READ = re.compile(r"^(get|list|search|read|find|download|convert|suggest|validate)")
# arguments that name a file on this laptop (not "fileId" or "profile")
_PATH_ARG = re.compile(r"(^|_)(path|paths|uri|file)$|Path$")
_running: dict = {}  # server name -> [client, last used]
LAST_ERROR: dict = {}  # server name -> why its last call failed (cleared by one that works); the app shows it
_lock = threading.Lock()


def enabled() -> list:
    """Servers with a saved tool list and everything they need."""
    if os.environ.get("JARVIS_MCP", "1") == "0":  # tests and benchmarks
        return []
    return [n for n, s in SERVERS.items()
            if (CACHE / f"{n}.json").is_file() and all(os.environ.get(k) for k in s.get("needs", []))
            and ("signed_in" not in s or s["signed_in"].is_file())]


def _split(name: str) -> tuple:
    server, _, tool = name.partition(SEP)
    return server, tool


def _guard_env() -> None:
    """Some packages load the nearest .env above their own files, which is Jarvis's with every key in it
    (the Telegram server does). An empty one next to them is found first."""
    if VENDOR.is_dir() and not (VENDOR / ".env").exists():
        (VENDOR / ".env").write_text("# empty on purpose: see jarvis/mcp_tools.py\n", encoding="utf-8")


def _client(server: str):
    spec = SERVERS[server]
    if "url" in spec:
        from . import google_auth
        return MCPHttp(server, spec["url"], google_auth.token, timeout=60)
    env = dict(spec.get("env") or {}, **{k: os.environ.get(k, "") for k in spec.get("needs", [])})
    config.WORK_DIR.mkdir(parents=True, exist_ok=True)  # where a server's own downloads land
    _guard_env()
    return MCPServer(server, spec["command"], env=env, timeout=90, cwd=str(config.WORK_DIR), inherit=False)


def _get(server: str):
    with _lock:
        if server not in _running:
            _running[server] = [_client(server), time.time()]
            if len(_running) == 1:
                threading.Thread(target=_close_idle, name="mcp-idle", daemon=True).start()
        _running[server][1] = time.time()
        return _running[server][0]


def _close_idle() -> None:
    while True:
        time.sleep(30)
        with _lock:
            for name in [n for n, (_, used) in _running.items() if time.time() - used > (IDLE_S if "url" not in SERVERS[n] else 3600)]:
                _running.pop(name)[0].stop()
            if not _running:
                return


def _safe_path(key: str, value: str) -> str:
    """One local path, through the same privacy fence as Jarvis's own file tools."""
    from . import tools

    if not value.strip() or re.match(r"(?i)(https?|data):", value):
        return value
    uri = value.lower().startswith("file:")
    if uri:
        from urllib.parse import urlparse
        from urllib.request import url2pathname
        value = url2pathname(urlparse(value).path)
    path = tools._safe_path(value)
    return Path(path).as_uri() if uri or key == "uri" else str(path)


def _safe_args(args: dict) -> dict:
    out = dict(args)
    for key, value in args.items():
        if not _PATH_ARG.search(key):
            continue
        if isinstance(value, str):
            out[key] = _safe_path(key, value)
        elif isinstance(value, list):
            out[key] = [_safe_path(key, v) if isinstance(v, str) else v for v in value]
    return out


def call(server: str, tool: str, args: dict) -> str:
    if "url" not in SERVERS[server]:  # a server on this laptop can open files; an online one cannot
        try:
            args = _safe_args(args or {})
        except (ValueError, OSError, PermissionError) as exc:
            return f"ERROR: {exc}"
    try:
        # only a look-up is sent again when a server dies mid-call: a send might have gone through
        out = _get(server).call(tool, args or {}, retry=reads_only(f"{server}{SEP}{tool}"))
    except MCPError as exc:
        if type(exc).__name__ != "MCPToolError":  # the connection failed, not just this request
            LAST_ERROR[server] = str(exc)[:160]
        return f"ERROR[{server.upper()}]: {str(exc)[:600]}"
    except Exception as exc:
        LAST_ERROR[server] = str(exc)[:160]
        return f"ERROR[{server.upper()}]: could not run ({type(exc).__name__}: {str(exc)[:200]})"
    LAST_ERROR.pop(server, None)
    return _compact(out) or "(done, nothing returned)"


# said of every mail, event and file, and of no use to a reader
_NOISE = {"historyId", "internalDate", "sizeEstimate", "viewUrl", "addressDisplayNames", "etag", "kind", "iCalUID", "sequence",
          "nextPageToken", "resultCountEstimate", "messageCount", "iconLink", "thumbnailLink", "htmlLink"}


def _compact(text: str) -> str:
    """A service's JSON without its padding, one item a line: ten mails fit in one look instead of four."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return text

    def lean(x):
        if isinstance(x, dict):
            return {k: v for k, v in ((k, lean(v)) for k, v in x.items() if k not in _NOISE) if v not in (None, "", [], {})}
        if isinstance(x, list):
            return [lean(v) for v in x]
        return html.unescape(x) if isinstance(x, str) else x

    def line(x) -> str:
        return json.dumps(x, ensure_ascii=False, separators=(",", ":"))

    data = lean(data)
    if isinstance(data, dict):
        return "\n".join(f"{k}:\n" + "\n".join(map(line, v)) if isinstance(v, list) else f"{k}: {v if isinstance(v, str) else line(v)}"
                         for k, v in data.items())
    return "\n".join(map(line, data)) if isinstance(data, list) else text


def reads_only(name: str) -> bool:
    return bool(_READ.match(_split(name)[1]))


def decide(name: str, args: dict) -> tuple:
    """("allow" | "confirm", why). Sending, deleting, sharing and inviting wait for the owner's yes."""
    server, tool = _split(name)
    if reads_only(name):
        return "allow", ""
    text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    if (_ASK.search(tool) or args.get("overwrite") or "attendee" in text.lower() or '"guests"' in text
            or re.search(r'"(TRASH|SPAM)"', text)):
        return "confirm", f"{server}: {tool.replace('_', ' ').replace('-', ' ')} {text[:200]}"
    return "allow", ""


# what a mail or calendar entry is written with; Microsoft's objects carry dozens of fields besides
_KEEP = {"subject", "body", "content", "contentType", "toRecipients", "ccRecipients", "bccRecipients", "emailAddress",
         "address", "name", "start", "end", "dateTime", "timeZone", "location", "displayName", "attendees", "type",
         "isAllDay", "isOnlineMeeting", "reminderMinutesBeforeStart", "importance", "recurrence"}


def _slim(schema, depth: int = 0):
    """The argument list without what no request needs: long explanations, and fields buried more than five
    objects deep (Microsoft's mail and event objects go much further). It is sent with every request."""
    if isinstance(schema, list):
        return [_slim(x, depth) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k in ("$schema", "examples") or (k == "title" and isinstance(v, str)):
            continue
        if k == "description" and isinstance(v, str):
            out[k] = v[:100] if depth < 2 else v[:40]
        elif k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            if depth < 5:
                nested_object = k == "properties" and depth >= 2 and len(v) > 15
                out[k] = {name: _slim(sub, depth + 1) for name, sub in v.items() if not nested_object or name in _KEEP}
        elif k == "required" and depth >= 5:
            continue
        else:
            out[k] = _slim(v, depth)
    return out


def tools(Tool) -> list:
    out = []
    for server in enabled():
        try:
            listed = json.loads((CACHE / f"{server}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for t in listed:
            out.append(Tool(name=f"{server}{SEP}{t['name']}"[:64], description=t["description"], schema=t["schema"],
                            tier="mcp", run=lambda a, s=server, n=t["name"]: call(s, n, a)))
    return out


def save(server: str, have: dict) -> str:
    """Keep the tools Jarvis will offer, out of everything the server listed."""
    use = SERVERS[server].get("use")
    picked = [have[n] for n in use if n in have] if use else list(have.values())
    CACHE.mkdir(exist_ok=True)
    (CACHE / f"{server}.json").write_text(json.dumps(
        [{"name": t["name"], "description": " ".join((t.get("description") or "").split())[:300],
          "schema": _slim(t.get("inputSchema") or {"type": "object", "properties": {}})} for t in picked],
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    missing = [n for n in (use or []) if n not in have]
    return f"{server}: {len(picked)} of {len(have)} tools saved" + (f"; not found: {', '.join(missing)}" if missing else "")


def setup(server: str) -> str:
    """Start the server once and save its tools."""
    client = _client(server)
    try:
        client.start()
        have = client.tools
    finally:
        client.stop()
    return save(server, have)


def main(argv: list) -> None:
    if len(argv) >= 2 and argv[0] == "setup":
        for server in argv[1:]:
            try:
                print(setup(server))
            except Exception as exc:
                print(f"{server}: FAILED - {type(exc).__name__}: {str(exc)[:200]}")
    elif len(argv) == 2 and argv[0] == "list":
        client = _client(argv[1])
        client.start()
        print("\n".join(sorted(client.tools)))
        client.stop()
    elif len(argv) == 2 and argv[0] == "login" and argv[1] in ("m365", "telegram"):
        TOKENS.mkdir(exist_ok=True)
        spec = SERVERS[argv[1]]
        command = (spec["command"] + ["--login"] if argv[1] == "m365"
                   else [_exe("telegram", "telegram-mcp-generate-session")])
        from .mcp_client import _PLAIN_ENV
        env = {k: v for k, v in os.environ.items() if k.upper() in _PLAIN_ENV}
        env.update(spec.get("env") or {}, **{k: os.environ.get(k, "") for k in spec.get("needs", [])})
        _guard_env()
        # from Jarvis's folder, so Telegram's offer to write the session into .env writes Jarvis's .env
        subprocess.run(command, env=env, cwd=str(config.ROOT))
    else:
        print("python -m jarvis.mcp_tools setup <server>... | list <server> | login m365|telegram\nservers: "
              + ", ".join(SERVERS))


if __name__ == "__main__":
    main(sys.argv[1:])
