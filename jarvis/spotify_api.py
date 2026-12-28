"""Spotify Web API adapter — the API-first route for "play X on Spotify".

The UI Automation path works, but it has to load a search page, read the
result rows, click Play and poll the now-playing bar.  The Web API does the
same job with two HTTP calls (~200 ms) and its response *is* the proof of
what is playing.

It is optional and off unless credentials are present in .env:

    JARVIS_SPOTIFY_CLIENT_ID=...
    JARVIS_SPOTIFY_CLIENT_SECRET=...
    JARVIS_SPOTIFY_REFRESH_TOKEN=...      (or JARVIS_SPOTIFY_ACCESS_TOKEN)

Get the refresh token once with the helper (opens your browser, catches the
redirect on 127.0.0.1:8888):

    python -m jarvis.spotify_api --login

Requires a Spotify Premium account for playback control.  Without
credentials `available()` is False and desktop.spotify_play uses UIA as
before — nothing breaks.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
AUTH_URL = "https://accounts.spotify.com/authorize"
REDIRECT = "http://127.0.0.1:8888/callback"
SCOPE = "user-modify-playback-state user-read-playback-state user-read-currently-playing"

_client_id = os.environ.get("JARVIS_SPOTIFY_CLIENT_ID", "").strip()
_client_secret = os.environ.get("JARVIS_SPOTIFY_CLIENT_SECRET", "").strip()
_refresh = os.environ.get("JARVIS_SPOTIFY_REFRESH_TOKEN", "").strip()
_access = os.environ.get("JARVIS_SPOTIFY_ACCESS_TOKEN", "").strip()
_access_ts = 0.0
_access_expires = 0.0


def available() -> bool:
    """True when the API route can be tried at all."""
    return bool((_client_id and _client_secret and _refresh) or _access)


def _token() -> str:
    """A valid access token, refreshing it when needed."""
    global _access, _access_ts, _access_expires
    if _access and (not _access_expires or time.time() < _access_expires - 30):
        return _access
    if not (_client_id and _client_secret and _refresh):
        if _access:
            return _access
        raise RuntimeError("no Spotify API credentials")
    basic = base64.b64encode(f"{_client_id}:{_client_secret}".encode()).decode()
    data = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": _refresh}
    ).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=data,
        headers={"Authorization": "Basic " + basic,
                 "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        payload = json.loads(r.read().decode())
    _access = payload["access_token"]
    _access_expires = time.time() + float(payload.get("expires_in", 3600))
    return _access


def _call(method: str, path: str, *, params: dict | None = None, body: dict | None = None):
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": "Bearer " + _token(),
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read().decode() or "{}"
        return json.loads(raw) if raw.strip() else {}


def _norm(text: str) -> str:
    import re

    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _best_track(query: str) -> dict | None:
    """The track that best matches the request, by title+artist coverage."""
    res = _call("GET", "/search", params={"q": query, "type": "track", "limit": 10})
    items = (res.get("tracks") or {}).get("items") or []
    if not items:
        return None
    qw = set(_norm(query).split())
    variant = {"live", "remix", "karaoke", "instrumental", "acoustic", "cover",
               "slowed", "reverb", "mix", "version", "edit", "sped", "nightcore"}
    best, best_score = None, -1e9
    for i, t in enumerate(items):
        name = t.get("name", "")
        artists = " ".join(a.get("name", "") for a in t.get("artists") or [])
        words = set(_norm(name + " " + artists).split())
        hits = len(words & qw)
        score = hits * 60 + 100.0 * hits / max(1, len(qw)) - i * 10
        for w in set(_norm(name).split()):
            if w in variant:
                score += 100 if w in qw else -150
        if score > best_score:
            best, best_score = t, score
    return best


def _current() -> tuple[bool, str, str]:
    """(is_playing, track_name, artists) from the player state."""
    try:
        res = _call("GET", "/me/player/currently-playing")
    except urllib.error.HTTPError as exc:
        if exc.code == 204:
            return False, "", ""
        raise
    item = res.get("item") or {}
    artists = ", ".join(a.get("name", "") for a in item.get("artists") or [])
    return bool(res.get("is_playing")), item.get("name", ""), artists


def _ensure_device() -> None:
    """Make sure a Spotify player is active; open the desktop app if not."""
    try:
        res = _call("GET", "/me/player/devices")
    except Exception:
        return
    devices = res.get("devices") or []
    if any(d.get("is_active") for d in devices):
        return
    if devices:
        _call("PUT", "/me/player", body={"device_ids": [devices[0]["id"]], "play": False})
        return
    # No device at all: start the desktop app and give it a moment to register.
    try:
        import subprocess

        subprocess.Popen(["cmd", "/c", "start", "", "spotify:"])
        time.sleep(2.0)
    except Exception:
        pass


def play(query: str) -> str:
    """Search + start playback through the Web API, verified by the player state."""
    _ensure_device()
    track = _best_track(query)
    if not track:
        return f"ERROR[NO_RESULTS]: Spotify API found nothing for {query!r}"
    uri = track.get("uri")
    name = track.get("name", query)
    artists = ", ".join(a.get("name", "") for a in track.get("artists") or [])
    try:
        _call("PUT", "/me/player/play", body={"uris": [uri]})
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode()).get("error", {}).get("message", "")
        except Exception:
            pass
        if exc.code == 403:
            return f"ERROR[SPOTIFY_PREMIUM]: playback needs Premium ({detail or 'forbidden'})"
        if exc.code == 404:
            return f"ERROR[NO_DEVICE]: no active Spotify player ({detail or 'no device'})"
        return f"ERROR[SPOTIFY_API]: {detail or exc}"
    # Prove it: the player state must name the track we started.
    want = [w for w in _norm(name).split() if len(w) > 2]
    deadline = time.time() + 4.0
    last = ""
    while time.time() < deadline:
        time.sleep(0.25)
        try:
            playing, cur, cur_artists = _current()
        except Exception:
            continue
        if cur:
            last = cur
        if playing and cur and (not want or all(w in _norm(cur) for w in want)):
            return f"Playing {cur} by {cur_artists or artists} on Spotify."
    if last:
        return f"ERROR[WRONG_TRACK]: asked for {name!r} but Spotify is playing {last!r}"
    return f"ERROR[NOT_PLAYING]: started {name!r} but the player did not confirm playback"


# ---------------------------------------------------------------- one-time login


def _login() -> None:
    """Authorization Code flow with a local redirect listener; prints the refresh token."""
    import http.server
    import threading
    import webbrowser

    if not (_client_id and _client_secret):
        print("Set JARVIS_SPOTIFY_CLIENT_ID and JARVIS_SPOTIFY_CLIENT_SECRET in .env first.")
        return
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in qs.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h2>Done. You can close this tab.</h2>")

        def log_message(self, *args):  # silence the server log
            return

    server = http.server.HTTPServer(("127.0.0.1", 8888), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = AUTH_URL + "?" + urllib.parse.urlencode(
        {"client_id": _client_id, "response_type": "code", "redirect_uri": REDIRECT,
         "scope": SCOPE, "show_dialog": "true"}
    )
    print("Open this URL and approve access:\n", url)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    deadline = time.time() + 120
    while time.time() < deadline and "code" not in result and "error" not in result:
        time.sleep(0.2)
    server.shutdown()
    if "code" not in result:
        print("No code received:", result.get("error", "timed out"))
        return
    basic = base64.b64encode(f"{_client_id}:{_client_secret}".encode()).decode()
    data = urllib.parse.urlencode(
        {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": REDIRECT}
    ).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=data,
        headers={"Authorization": "Basic " + basic,
                 "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        payload = json.loads(r.read().decode())
    print("\nAdd this line to .env:\n")
    print("JARVIS_SPOTIFY_REFRESH_TOKEN=" + payload.get("refresh_token", ""))
    print("\n(keep the client id/secret lines too)")


if __name__ == "__main__":
    import sys

    if "--login" in sys.argv:
        _login()
    elif "--status" in sys.argv:
        print("available:", available())
        if available():
            print("current:", _current())
    else:
        print(__doc__)
