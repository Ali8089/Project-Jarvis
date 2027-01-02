# Jarvis in the cloud

A second Jarvis on your own small server, linked with the one on the laptop. It goes on working while the laptop is
closed. Both show each other's tasks and goals. It is optional: everything on the laptop works without it.

## Setting it up
You need an Ubuntu server with 1 GB of memory (the free tiers of the big clouds are enough), SSH to it with a key, and
[Tailscale](https://tailscale.com) on the laptop and the phone. Everything below uses your own accounts and keys.

On the server:

```bash
git clone https://github.com/Ali8089/Project-Jarvis.git jarvis && cd jarvis
bash deploy/setup.sh Asia/Hong_Kong     # your own time zone
sudo tailscale up                       # sign in with the account the laptop uses
sudo tailscale serve --bg 8793          # only your own devices can reach it
sudo systemctl enable jarvis-cloud
bash deploy/keys.sh                     # your DeepSeek key, and a Tavily key if you have one; this also starts Jarvis
tailscale status --json | grep -m1 DNSName   # the address (leave out the last dot)
cat ~/.jarvis-tokens/app.key            # a secret, like a password
```

On the laptop, make the file `%USERPROFILE%\.jarvis-tokens\cloud.json` with that address and key, then restart Jarvis:

```json
{"url": "https://YOUR-SERVER.YOUR-TAILNET.ts.net", "key": "THE KEY FROM app.key"}
```

If a VPN on the laptop blocks Tailscale, add a second way in, over SSH:
`"ssh": {"to": "USER@SERVER-ADDRESS", "key": "C:\\path\\to\\your-key.pem"}`.
In the server's firewall, leave only SSH open.

## Using it
- The button at the top of the app (**Laptop / Cloud**) says where a new task goes. Or say "in the cloud, ...".
- "Move this to the cloud", "move it to my laptop", or the button on a task or goal.
- The result comes back to the laptop by itself, as soon as it is there.
- A reminder rings in one place only, the one you name. If you name none, Jarvis asks: phone or laptop?
- On the phone, **Screen** shows the laptop's screen live. It opens by itself for a job in computer mode. The laptop must be awake and not locked.
- What you ask of the laptop while it is off waits until it is back on.
- When a cloud job itself wants something done on the laptop, the laptop asks you first.
- The phone app opens the laptop's page when it answers, otherwise the cloud's.

## What works there
Questions, research (search, reading public pages and PDFs), goals, reminders, long jobs.
Not there, on purpose: the screen, files, programs, a signed-in browser, WhatsApp, your mail, and your memory (only the
facts that matter for a task are sent with it).

## How it is put together
- `jarvis/cloud.py` starts it, `jarvis/link.py` links the two. The laptop calls the cloud, never the other way round, and the
  cloud keeps that call open up to 20 seconds so that news arrives at once. A request sent twice after a cut is done once.
- With a VPN on, the laptop reaches the cloud through SSH instead of Tailscale, so the SSH port stays open (key file only).
- The page listens on the server itself only; Tailscale passes on your own devices, and every call needs its key.
- The laptop keeps the address and key in `%USERPROFILE%\.jarvis-tokens\cloud.json`. Delete that file to unlink.
- The server's own keys: run `bash deploy/keys.sh` there. To see what it is doing: `journalctl -u jarvis-cloud -f`.
- New code: copy `jarvis`, `deploy` and `requirements-cloud.txt` there, then `bash deploy/setup.sh` and
  `sudo systemctl restart jarvis-cloud`.
- Telegram is optional: put `TELEGRAM_BOT_TOKEN` and `TELEGRAM_OWNER_ID` in the server's `.env`
  (`python -m jarvis.cloud --whoami` shows your number).

## Commands (typed in the app, or on Telegram)
| Type | What it does |
|---|---|
| `/brief 08:00` or `/brief off` | reminders and deadlines each morning |
| `/deadlines on` or `off` | a nudge for anything due within a day |
| `/watch <address> <what to tell you about>` | looks at a page every 6 hours |
| `/unwatch <id>`, `/unprompted`, `/pause`, `/resume` | manage them |
| `/overnight [3h] <goal>` | a long research or writing job that checks itself |
| `/build [3h] <what to build>` | (laptop only) writes and tests code in its own folder |
| `/longjobs`, `/stoplong <id>` | see or stop long jobs |
