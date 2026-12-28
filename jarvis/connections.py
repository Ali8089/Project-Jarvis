"""What Jarvis is connected to, for the app's Connections list. Reads settings and files only: no server is
started and no account is contacted, so "connected" means signed in and set up, until a call says otherwise."""

import os
import subprocess
import time
from pathlib import Path

from . import canvas, config, mcp_tools

# row shown in the app -> the servers behind it
_ROWS = (("Telegram", ("telegram",)), ("Google: Gmail, Drive, Calendar", ("gmail", "gdrive", "gcalendar")),
         ("Microsoft 365", ("m365",)), ("Paper search", ("paper",)), ("Excel", ("excel",)),
         ("File reading (MarkItDown)", ("markitdown",)))


def _server(name: str, loaded: set) -> tuple:
    """(state, detail) for one server. state: on | off | problem | restart."""
    spec = mcp_tools.SERVERS[name]
    if "url" not in spec:
        program = Path(spec["command"][1] if spec["command"][0] == "node" else spec["command"][0])
        if not program.is_file():
            return "off", "Not installed"
    missing = [k for k in spec.get("needs", []) if not os.environ.get(k)]
    if "signed_in" in spec and not spec["signed_in"].is_file():
        return "off", "Not signed in yet" if not missing else "Not set up yet"
    if missing:
        return "off", "Not signed in yet" if missing == ["TELEGRAM_SESSION_STRING"] else "Not set up yet"
    if not (mcp_tools.CACHE / f"{name}.json").is_file():
        return "off", "Not set up yet"
    if name in mcp_tools.LAST_ERROR:
        return "problem", mcp_tools.LAST_ERROR[name]
    if name not in loaded:
        return "restart", "Restart Jarvis to use it"
    return "on", "Signed in" if spec.get("needs") or "signed_in" in spec else "No sign-in needed"


_whatsapp = [False, 0.0]  # is the desktop app running, and when that was looked up


def _whatsapp_open() -> bool:
    if time.time() - _whatsapp[1] > 20:
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WhatsApp.Root.exe", "/NH"], capture_output=True,
                                 text=True, errors="replace", timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            _whatsapp[:] = ["WhatsApp.Root" in out, time.time()]
        except (OSError, subprocess.SubprocessError):
            _whatsapp[:] = [False, time.time()]
    return _whatsapp[0]


def status(chat_on: bool) -> list:
    """[{"name", "state", "detail"}] for every connection."""
    from . import tools

    loaded = {t.name.split(mcp_tools.SEP)[0] for t in tools.TOOLS if t.tier == "mcp"}
    if not config.WHATSAPP_SELF:
        rows = [{"name": "WhatsApp", "state": "off", "detail": "Not set up yet"}]
    elif not _whatsapp_open():
        rows = [{"name": "WhatsApp", "state": "off", "detail": "The WhatsApp app is not open"}]
    else:
        rows = [{"name": "WhatsApp", "state": "on" if chat_on else "off",
                 "detail": "Watching your chat for requests" if chat_on else "Chat is off (Settings)"}]
    have = canvas.available()
    rows.append({"name": "Canvas", "state": ("on" if any(t.name == "canvas" for t in tools.TOOLS) else "restart") if have else "off",
                 "detail": "Read only" if have else "Not set up yet"})
    for label, servers in _ROWS:
        states = [_server(s, loaded) for s in servers]
        state, detail = next((s for s in states if s[0] != "on"), states[0])
        rows.append({"name": label, "state": state, "detail": detail})
    return rows
