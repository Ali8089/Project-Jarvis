"""Using the app from the owner's phone, over Tailscale (their own private network).

Jarvis still listens on this laptop only. `tailscale serve` passes requests from the owner's own devices to it, so
nothing is opened to the Wi-Fi or the internet, and every request still needs the key in the pairing code.
"""

import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

from . import config

KEY_FILE = Path.home() / ".jarvis-tokens" / "app.key"  # a hidden folder Jarvis's file tools refuse to read
_address = {"url": "", "state": "", "at": 0.0}


def key() -> str:
    """The app's key, the same from one start to the next (a paired phone keeps it)."""
    try:
        saved = KEY_FILE.read_text(encoding="utf-8").strip()
        if len(saved) >= 30:
            return saved
    except OSError:
        pass
    new = secrets.token_urlsafe(24)
    KEY_FILE.parent.mkdir(exist_ok=True)
    KEY_FILE.write_text(new, encoding="utf-8")
    return new


def _tailscale() -> str:
    found = shutil.which("tailscale")
    if found:
        return found
    exe = Path(os.environ.get("ProgramFiles", "")) / "Tailscale" / "tailscale.exe"
    return str(exe) if exe.is_file() else ""


def _run(*args) -> str:
    r = subprocess.run([_tailscale(), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout


def look(port: int) -> dict:
    """{"state": what is missing, or "ready", "url": the laptop's address}. Asked at most every 20 seconds."""
    if time.time() - _address["at"] < 20:
        return {"state": _address["state"], "url": _address["url"]}
    state, url = "Install Tailscale on this laptop and on your phone", ""
    if _tailscale():
        try:
            info = json.loads(_run("status", "--json") or "{}")
            name = str((info.get("Self") or {}).get("DNSName", "")).rstrip(".")
            if info.get("BackendState") != "Running" or not name:
                state = "Sign in to Tailscale on this laptop"
            elif f":{port}" not in _run("serve", "status"):
                state = f"Run once in PowerShell:  tailscale serve --bg {port}"
            else:
                state, url = "ready", f"https://{name}"
        except (OSError, ValueError, subprocess.SubprocessError):
            state = "Tailscale did not answer"
    _address.update(state=state, url=url, at=time.time())
    return {"state": state, "url": url}


def qr_svg(text: str) -> str:
    """The text as a QR picture, or '' when nothing here can draw one (the link is shown anyway)."""
    python = config.ROOT / "vendor" / "mcp" / "telegram" / "Scripts" / "python.exe"  # it ships with `qrcode`
    if not python.is_file():
        return ""
    code = ("import io,sys,qrcode,qrcode.image.svg as s;b=io.BytesIO();"
            "qrcode.make(sys.stdin.read(),image_factory=s.SvgPathFillImage,border=2).save(b);sys.stdout.write(b.getvalue().decode())")
    try:
        r = subprocess.run([str(python), "-I", "-c", code], input=text, capture_output=True, text=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout[r.stdout.find("<svg"):] if "<svg" in r.stdout else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def keep_awake(on: bool) -> None:
    """Stop the laptop sleeping while a phone may want it (the screen may still turn off). Per thread."""
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if on else 0))
