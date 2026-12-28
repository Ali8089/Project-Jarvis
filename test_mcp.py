"""Outside connections against stand-in servers: no account, no key and no network is used.

Run:  .venv\\Scripts\\python.exe test_mcp.py
"""

import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import _test_isolation  # noqa: F401  (never touch the owner's stores)
from jarvis import canvas, config, google_auth, mcp_client, mcp_tools, tools

TMP = Path(tempfile.mkdtemp(prefix="jarvis-mcp-test-"))
passed = failed = 0


def check(label, ok, detail=""):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    if not ok:
        print(f"  FAIL {label}  {str(detail)[:200]}")


# ------------------------------------------------------------ a server on this laptop
STUB = r'''
import json, os, sys
def out(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
def tool(n): return {"name": n, "description": n, "inputSchema": {"type": "object", "properties": {}}}
for line in sys.stdin:
    m = json.loads(line); i = m.get("id"); method = m.get("method")
    if method == "initialize": out({"jsonrpc": "2.0", "id": i, "result": {}})
    elif method == "tools/list":
        page = m["params"].get("cursor")
        out({"jsonrpc": "2.0", "id": i, "result": {"tools": [tool("b" if page else "a")], **({} if page else {"nextCursor": "2"})}})
    elif method == "tools/call":
        name = m["params"]["name"]
        if name == "ask":  # a server may ask the client something before answering
            out({"jsonrpc": "2.0", "id": 900, "method": "roots/list"})
            reply = json.loads(sys.stdin.readline())
            text = str(reply.get("error", {}).get("code"))
        elif name == "env": text = ",".join(sorted(k for k in os.environ if "KEY" in k or "SECRET" in k or "TOKEN" in k))
        elif name == "die":
            with open(os.environ["MARK"], "a") as f: f.write("x")
            os._exit(1)
        else: text = "ok " + name
        out({"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": text}]}})
'''
(TMP / "stub.py").write_text(STUB, encoding="utf-8")
os.environ["TEST_SECRET_KEY"] = "must-not-travel"
mark = TMP / "died.txt"
srv = mcp_client.MCPServer("stub", [sys.executable, str(TMP / "stub.py")], env={"MARK": str(mark)}, timeout=20, inherit=False)
srv.start()
check("a paged tool list is read whole", sorted(srv.tools) == ["a", "b"], srv.tools)
check("a server's own question is answered, not ignored", srv.call("ask") == "-32601")
check("none of Jarvis's keys reach an outside server", srv.call("env") == "", srv.call("env"))
for retry, times in ((False, 1), (True, 2)):
    mark.unlink(missing_ok=True)
    try:
        srv.call("die", retry=retry)
    except mcp_client.MCPError:
        pass
    check(f"a call that kills the server runs {times} time(s) with retry={retry}", mark.read_text() == "x" * times, mark.read_text())
check("the server is started again for the next call", srv.call("a") == "ok a")
srv.stop()

# ------------------------------------------------------------ an online server
STATE = {"sessions": 0, "live": "", "calls": 0, "auth": set()}


class Online(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        STATE["auth"].add(self.headers.get("Authorization"))
        method, i = msg["method"], msg.get("id")
        if method == "initialize":
            STATE["sessions"] += 1
            STATE["live"] = f"s{STATE['sessions']}"
        elif self.headers.get("Mcp-Session-Id") != STATE["live"]:
            self.send_response(404)
            self.end_headers()
            return
        if i is None:
            self.send_response(202)
            self.end_headers()
            return
        result = {}
        if method == "tools/list":
            result = {"tools": [{"name": "search_threads", "inputSchema": {"type": "object"}}]}
        if method == "tools/call":
            STATE["calls"] += 1
            result = {"content": [{"type": "text", "text": "found " + msg["params"]["arguments"].get("query", "")}]}
        body = json.dumps({"jsonrpc": "2.0", "id": i, "result": result})
        stream = method != "initialize"  # both reply shapes a server may use
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        if method == "initialize":
            self.send_header("Mcp-Session-Id", STATE["live"])
        self.end_headers()
        self.wfile.write((f"event: message\ndata: {body}\n\n" if stream else body).encode())


web = ThreadingHTTPServer(("127.0.0.1", 0), Online)
threading.Thread(target=web.serve_forever, daemon=True).start()
online = mcp_client.MCPHttp("gmail", f"http://127.0.0.1:{web.server_port}/mcp", lambda: "tok-1", timeout=10)
check("an online server answers", online.call("search_threads", {"query": "rent"}) == "found rent")
check("the call is signed", STATE["auth"] == {"Bearer tok-1"}, STATE["auth"])
STATE["live"] = "expired-by-server"
check("an ended session is opened again", online.call("search_threads", {"query": "x"}) == "found x" and STATE["sessions"] == 2)
check("and the call ran once, not twice", STATE["calls"] == 2, STATE["calls"])
web.shutdown()

# ------------------------------------------------------------ Google sign-in
os.environ.update(GOOGLE_CLIENT_ID="id-test", GOOGLE_CLIENT_SECRET="secret-test")
google_auth.STORE = TMP / "tokens" / "google.json"
sent = []
real_post, real_open = google_auth._post, google_auth.webbrowser.open
google_auth._post = lambda data: sent.append(data) or {"access_token": f"a{len(sent)}", "refresh_token": "r1", "expires_in": 3600}


def browser(url):
    """What Google does after the owner says yes: send the browser back with a code."""
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
    sent.append({"asked": q})
    back = f"{q['redirect_uri']}?code=c0de&state={q['state']}"
    threading.Thread(target=lambda: urllib.request.urlopen(back, timeout=10).read(), daemon=True).start()
    return True


try:
    google_auth.token()
    check("without a sign-in there is a clear message", False)
except mcp_client.MCPError as exc:
    check("without a sign-in there is a clear message", "google_auth" in str(exc), exc)
google_auth.webbrowser.open = browser
with redirect_stdout(io.StringIO()):
    google_auth.login()
asked, swap = sent[0]["asked"], sent[1]
check("the sign-in asks for offline access with a proof code",
      asked["access_type"] == "offline" and asked["code_challenge_method"] == "S256" and "gmail.modify" in asked["scope"])
check("the code is exchanged with its proof", swap["code"] == "c0de" and len(swap["code_verifier"]) > 40)
check("the sign-in is saved and used", google_auth.token() == "a2", google_auth.token())
saved = json.loads(google_auth.STORE.read_text())
saved["expires_at"] = time.time() - 1
google_auth.STORE.write_text(json.dumps(saved))
check("an old token is refreshed", google_auth.token() == "a3" and sent[-1]["grant_type"] == "refresh_token")
check("the refresh token is kept", json.loads(google_auth.STORE.read_text())["refresh_token"] == "r1")
google_auth._post, google_auth.webbrowser.open = real_post, real_open

# ------------------------------------------------------------ which servers are on, and their tools
os.environ.pop("JARVIS_MCP", None)
mcp_tools.CACHE = TMP / "cache"
mcp_tools.save("gmail", {n: {"name": n, "inputSchema": {"type": "object", "properties": {}}} for n in ("send_message", "search_threads", "create_filter")})
real_signed = mcp_tools.SERVERS["gmail"]["signed_in"]
mcp_tools.SERVERS["gmail"]["signed_in"] = TMP / "nobody.json"
check("off until signed in", "gmail" not in mcp_tools.enabled())
mcp_tools.SERVERS["gmail"]["signed_in"] = google_auth.STORE
check("on once signed in, with nothing else to run", mcp_tools.enabled() == ["gmail"], mcp_tools.enabled())
made = mcp_tools.tools(tools.Tool)
check("only the chosen tools are offered", sorted(t.name for t in made) == ["gmail__search_threads", "gmail__send_message"],
      [t.name for t in made])
mcp_tools.SERVERS["gmail"]["signed_in"] = real_signed

for name, args, want in (
        ("gcalendar__update_event", {"addedAttendeeEmails": ["a@b.c"]}, "confirm"),
        ("gcalendar__create_event", {"summary": "gym"}, "allow"),
        ("gmail__forward", {}, "confirm"), ("gmail__reply", {}, "confirm"), ("gmail__create_filter", {}, "confirm"),
        ("gmail__label_thread", {"labelIds": ["TRASH"]}, "confirm"), ("gmail__label_thread", {"labelIds": ["STARRED"]}, "allow"),
        ("gmail__mark_thread_spam", {}, "confirm"), ("gmail__list_filters", {}, "allow"),
        ("gdrive__request_access", {}, "confirm"), ("m365__get-download-url", {}, "allow"),
        ("telegram__get_messages", {}, "allow")):
    check(f"{want}: {name} {args}", mcp_tools.decide(name, args)[0] == want, mcp_tools.decide(name, args))

safe = mcp_tools._safe_args({"fileId": "1AbC/xy", "profile": "me", "query": "a/b"})
check("ids are not mistaken for files", safe == {"fileId": "1AbC/xy", "profile": "me", "query": "a/b"}, safe)
for bad in ({"file_path": str(config.ROOT / ".env")}, {"save_path": str(Path.home() / ".jarvis-tokens")},
            {"file_path": [str(config.ROOT / ".env")]}, {"uri": (config.ROOT / ".env").as_uri()}):
    try:
        mcp_tools._safe_args(bad)
        check(f"private path refused: {bad}", False)
    except (ValueError, PermissionError):
        check("private path refused", True)

deep = {"type": "object", "description": "x" * 500, "properties": {"message": {"type": "object", "properties": {
    "body": {"type": "object", "properties": {**{f"f{n}": {"type": "string"} for n in range(20)}, "subject": {"type": "string"}}}}}}}
slim = mcp_tools._slim(deep)
check("long explanations are cut", len(slim["description"]) == 100)
check("a big nested object keeps only the written fields",
      list(slim["properties"]["message"]["properties"]["body"]["properties"]) == ["subject"], slim)

# ------------------------------------------------------------ Canvas
os.environ.update(CANVAS_URL="https://canvas.example.edu/", CANVAS_TOKEN="canvas-token")
asked_urls = []
PAGES = {"planner/items": [{"plannable_type": "assignment", "context_name": "CS101", "plannable_date": "2026-03-01T15:59:00Z",
                            "plannable": {"title": "Essay", "due_at": "2026-03-01T15:59:00Z"}, "submissions": False}],
         "courses": [{"id": 7, "name": "CS101", "enrollments": [{"type": "student", "computed_current_score": 81.5}]}],
         "announcements": [{"title": "Room change", "message": "<p>Now in &amp; B2</p>", "posted_at": "2026-02-01T00:00:00Z"}]}


def fake_open(req, timeout=0):
    asked_urls.append((req.get_method(), req.full_url))
    path = urllib.parse.urlparse(req.full_url).path.replace("/api/v1/", "")
    return io.BytesIO(json.dumps(PAGES[path]).encode())


real_urlopen = canvas.urllib.request.urlopen
canvas.urllib.request.urlopen = fake_open
check("Canvas: what is due", "CS101 | Essay" in canvas.run({"action": "due"}), canvas.run({"action": "due"}))
check("Canvas: grades", "CS101: 81.5%" in canvas.run({"action": "grades"}))
check("Canvas: announcements as plain text", "Room change: Now in & B2" in canvas.run({"action": "announcements"}))
check("Canvas only ever reads", asked_urls and all(m == "GET" and u.startswith("https://canvas.example.edu/api/v1/") for m, u in asked_urls))
os.environ["CANVAS_URL"] = "http://canvas.example.edu"
check("Canvas: the token never travels unencrypted", canvas.run({"action": "due"}).startswith("ERROR"))
canvas.urllib.request.urlopen = real_urlopen

print(f"MCP: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
