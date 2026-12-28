"""Google sign-in for the Gmail, Drive and Calendar servers.

The owner signs in once in their own browser (`python -m jarvis.google_auth`). The refresh token stays in
~/.jarvis-tokens (a hidden folder, which Jarvis's file tools refuse to read).
"""

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import config  # noqa: F401  (loads .env)
from .mcp_client import MCPError

STORE = Path.home() / ".jarvis-tokens" / "google.json"
SCOPES = ["https://www.googleapis.com/auth/" + s for s in (
    "gmail.readonly", "gmail.compose", "gmail.modify", "drive.readonly", "drive.file",
    "calendar.calendarlist.readonly", "calendar.events.freebusy", "calendar.events")]
_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"


def _post(data: dict) -> dict:
    data = dict(data, client_id=os.environ.get("GOOGLE_CLIENT_ID", ""), client_secret=os.environ.get("GOOGLE_CLIENT_SECRET", ""))
    with urllib.request.urlopen(_TOKEN, urllib.parse.urlencode(data).encode(), timeout=30) as r:
        return json.load(r)


def _save(tok: dict) -> None:
    STORE.parent.mkdir(exist_ok=True)
    STORE.write_text(json.dumps(tok), encoding="utf-8")


def token() -> str:
    """A current access token, refreshed when it is about to end."""
    try:
        tok = json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise MCPError("Google is not signed in yet: run  python -m jarvis.google_auth")
    if time.time() > tok.get("expires_at", 0) - 60:
        try:
            new = _post({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        except (OSError, ValueError, KeyError):
            raise MCPError("Google sign-in has expired: run  python -m jarvis.google_auth")
        tok.update(access_token=new["access_token"], expires_at=time.time() + new.get("expires_in", 3600))
        _save(tok)
    return tok["access_token"]


def login() -> None:
    if not os.environ.get("GOOGLE_CLIENT_ID"):
        raise SystemExit("Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to .env first.")
    got = {}

    class Back(BaseHTTPRequestHandler):
        def do_GET(self):
            got.update(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Signed in. You can close this tab.")

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Back)
    redirect = f"http://127.0.0.1:{server.server_port}"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    url = _AUTH + "?" + urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    print("Opening your browser to sign in to Google. If it does not open, paste this address:\n" + url)
    webbrowser.open(url)
    server.timeout = 300
    end = time.time() + 300
    while "code" not in got and "error" not in got and time.time() < end:
        server.handle_request()
    if got.get("state") != state or "code" not in got:
        raise SystemExit("Sign-in did not finish: " + got.get("error", "no answer within 5 minutes"))
    tok = _post({"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect, "code_verifier": verifier})
    tok["expires_at"] = time.time() + tok.get("expires_in", 3600)
    _save(tok)
    print("Signed in. Restart Jarvis (Quit, then open it) to use Gmail, Drive and Calendar.")


if __name__ == "__main__":
    login()
