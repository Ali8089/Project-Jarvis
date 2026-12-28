# Jarvis's outside connections

Added 2026-12-28. A server is off until its sign-in is done and its tools are saved; it runs only while used and
closes after 5 idle minutes. Sending, deleting, sharing and inviting always wait for your yes.
Run commands from this folder. Put values in `.env` yourself; never paste them into a chat.

## Working now (no sign-in)
- **paper** (arXiv, Semantic Scholar, Crossref): paper-search-mcp 0.1.4
- **excel** (spreadsheets without Excel): excel-mcp-server 2.6.2
- **markitdown** (PDF and Office files to text): markitdown-mcp 0.0.1a9
- **remind** (built into Jarvis): reminders and scheduled tasks, only while Jarvis runs

## Google (Gmail, Calendar, Drive)
1. Open https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&isAgent=true
   and create a project. It turns on the needed services.
2. Create an OAuth client of type **Desktop app**.
3. Put `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.
4. `.venv\Scripts\python.exe -m jarvis.google_auth`  (sign in in your browser)
5. Restart Jarvis (Quit, then open it).
Drive access is deliberately narrow: Jarvis can read your files, but can only change, share or trash files it
created. For more, add the `drive` scope in `jarvis/google_auth.py` and sign in again.

## Canvas (read only; written for Jarvis, not a third-party package)
1. In Canvas: Account > Settings > New Access Token.
2. In `.env`: `CANVAS_URL=` your Canvas address (starts with https://) and `CANVAS_TOKEN=` the token.
3. Restart Jarvis. Nothing else.

## Microsoft 365 (Softeria ms-365-mcp-server 0.208.4)
1. `.venv\Scripts\python.exe -m jarvis.mcp_tools login m365`  (shows a code to enter at Microsoft)
2. Restart Jarvis.
It asks for: read, write and send mail; your calendar; read your files. A university account may need
the university's approval.

## Telegram (chigwell/telegram-mcp, this signs in as you: it can read all your chats)
1. Create an app at https://my.telegram.org (API development tools).
2. Put `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in `.env`.
3. `.venv\Scripts\python.exe -m jarvis.mcp_tools login telegram`  (phone number and code). It offers to write
   the session into `.env` as `TELEGRAM_SESSION_STRING`; say yes.
4. Restart Jarvis.
It can send files only from Documents, Downloads, Desktop and Jarvis's work folder, after your yes.

## Phone (the app on your phone, through Tailscale)
1. Install Tailscale on the laptop (https://tailscale.com/download) and on the phone, with the same account.
2. In PowerShell, once: `tailscale serve --bg 8793`  (the first time it may ask you to turn on HTTPS; follow its link).
3. In Jarvis: Settings, Phone, On. Scan the code with the phone.
4. In Chrome on the phone: menu, "Add to Home screen", then "Install".
The laptop stays awake while Phone is on; keep it plugged in and the lid open. Sending on WhatsApp also needs it
unlocked. To unpair every phone, delete `%USERPROFILE%\.jarvis-tokens\app.key` and restart Jarvis.

## Good to know
- With everything signed in, Jarvis sends about 113 tool descriptions with every request (about 38,000 tokens,
  against about 6,000 without outside servers). If it gets slow, remove tools from the "use" lists in
  `jarvis/mcp_tools.py` and run `setup` for that server.
- After a package update, run `.venv\Scripts\python.exe -m jarvis.mcp_tools setup <name>` to read its tools again.
- `vendor/mcp/.env` is empty on purpose. It stops a server from reading Jarvis's `.env`.
- Tests, with stand-in servers and no accounts: `.venv\Scripts\python.exe test_mcp.py`

Packages are in `vendor/mcp/` (not in git).
