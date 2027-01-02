<div align="center">

# J.A.R.V.I.S

**A personal AI agent that lives on your Windows PC, your phone and your own small cloud server.**

Say what you want done. It thinks, uses your computer, checks the result, and tells you in plain words.

![Platform](https://img.shields.io/badge/platform-Windows%2011-black)
![Python](https://img.shields.io/badge/python-3.13-black)
![Phone](https://img.shields.io/badge/phone-Android%2010%2B-black)
![Licence](https://img.shields.io/badge/licence-MIT-black)

[What it can do](#what-it-can-do) · [Modes and skills](#modes-and-skills) · [How it works](#how-it-works) · [Safety](#safety-and-privacy) · [Setup](#setup) · [Limits](#limits)

</div>

---

<div align="center">
<img src="docs/demo.gif" alt="A task typed into Jarvis, its steps as it works, and the answer" width="885">
<br><sub>The real interface, playing sample jobs.</sub>
</div>

Most assistants answer questions. Jarvis does the work: it opens the apps, fills the forms, writes the document, reads
the mail, and comes back with the result. A language model does the thinking; about 26,000 lines of Python are its ears,
hands, memory and seatbelt. There is no agent framework underneath, so every step can be read and changed.

> *"Hey Jarvis, set an alarm for nine thirty."*
> — On your phone or on your laptop?
>
> *"Turn on finance mode and compare VOO with the Tracker Fund."*
>
> *"Open Excel, make a table of these sales with a total, and add a chart."*
>
> *"In the cloud, research three suppliers."* — then close the laptop. The result is waiting when you open it.

## What it can do

| | |
|---|---|
| **Talk** | "Hey Jarvis" on the laptop. Keep talking without the name while the conversation is open, interrupt it at any time, and it waits until you have finished your sentence. On the phone: tap to talk, or a hands-free conversation. |
| **Use your computer** | Opens and arranges apps, clicks, types, draws in Paint, manages files, runs PowerShell. It reads a window's real controls first and uses a screenshot only when it must. |
| **Word, Excel, PowerPoint** | Writes straight into the open document: headings, bullets, tables, formulas, charts, slides. It sees what is in the document, so it can change one cell or make one line bold. |
| **Write finished documents** | Reports, PDFs, decks and spreadsheets built section by section, with sources, then rendered and checked page by page. |
| **Research** | Searches, reads pages and PDFs in full, keeps a note with a quote for each fact, and checks its own citations. |
| **Use the web** | Works in a real browser, in tabs of its own: searches, forms, bookings, videos. |
| **Mail, calendar, files** | Gmail, Google Calendar and Drive; Microsoft 365, Telegram and Canvas can be connected too. |
| **WhatsApp** | Takes tasks from your own chat and sends answers and files back. |
| **Reminders and alarms** | One-off or repeating, ringing on the one device you choose, also with the phone app closed. |
| **Dictate** | On the laptop, or from the phone: what you say there is typed into the window on your laptop. |
| **Remember** | Facts about you, past requests, lessons from mistakes. Searched by meaning, in many languages, stored on your machine. |
| **Work for hours** | Background jobs, helper workers for big jobs, goals with steps and dates, overnight research that checks itself. |
| **Improve itself** | It may propose a new tool or a fix. It is tested in a locked box, and nothing changes until you approve it. |

### On your phone

The phone is not a smaller copy. From anywhere you can:

- talk to Jarvis and hear the answer;
- **watch the laptop's screen live** while it works there, and steer it;
- dictate into an open document on the laptop;
- approve or refuse what it asks;
- get alarms, and the files it made.

When the laptop is off, the app opens the cloud instead and goes back when the laptop answers.

<div align="center">
<img src="docs/phone.png" alt="The phone app at work" height="440">
&nbsp;
<img src="docs/phone-tasks.png" alt="The list of jobs on the phone" height="440">
</div>

### Laptop and cloud, as one

A second, smaller Jarvis runs on your own server (1 GB of memory is enough). Both show the same list of jobs and goals. A
job can be started in the cloud, moved across in either direction, and its result comes back by itself. The cloud has no
access to your screen, files, mail or memory. See [CLOUD.md](CLOUD.md).

## Modes and skills

**Modes** change *how* it works. Switch by voice, by typing, or with the button in the app.

| Mode | For | How it behaves |
|---|---|---|
| **Fast** | everyday requests | short thinking, instant answers |
| **Computer** | working in apps and on websites | one plan of many steps, run while it is still being written, and proven before it says "done" |
| **Work** | long, careful jobs | deep thinking, research notes, documents checked before you get them |

**Skills** change *what it knows how to do well*. Say "turn on finance mode". A skill goes with any mode, one at a time.

| Skill | What it adds |
|---|---|
| [**Finance**](jarvis/skills/finance.md) | Stocks, ETFs and the economy, in US, Hong Kong and world markets. Every number with its date and source, both sides of the case. It never trades and never tells you to buy. |
| [**Developer**](jarvis/skills/developer.md) | Reproduce the bug, find the cause, make the smallest fix, run the tests, report what was really run. |
| [**Study**](jarvis/skills/study.md) | Explains step by step, checks that you understood, builds exam practice from your mistakes. |
| [**Writer**](jarvis/skills/writer.md) | Posts, e-mails, letters and articles in your own voice, without filler and without invented facts. |

Two more are built in: [how to work carefully](jarvis/skills/work.md) and [how to behave on a desktop](jarvis/skills/computer-use.md).
A skill is one Markdown file in `jarvis/skills/`. To add your own, write the file and give it a name in `SKILLS` in
[`jarvis/mode.py`](jarvis/mode.py).

## How it works

![How Jarvis is put together: ways in, brain, safety gate, hands, proof, phone, server and outside services](docs/architecture.svg)

1. Your words go to the brain with the few memories and lessons that fit them.
2. The model answers, or asks for a tool.
3. **Code, not the model,** decides whether that step is allowed, needs your yes, or is blocked.
4. The step runs and its real result goes back to the model. This repeats until the job is done.
5. Before it says "done", it has to show proof: the text on the page, the file on the disk, the window in front.

A few things that make it work well:

- **Steps start before the plan is finished.** Each step of a plan runs the moment it is written.
- **A slow model call is raced** by a second one; the first to answer wins.
- **Preparation has a time limit.** Memory, lessons and the screen are looked up side by side, and a slow one is left out rather than waited for.
- **What worked is kept.** A solved request is saved and replayed without the model; a mistake becomes a one-line lesson.

<div align="center">
<img src="docs/app.png" alt="A long job in work mode, with its steps" width="49%">
<img src="docs/connections.png" alt="The connections page" width="49%">
</div>

The file-by-file map and a step-by-step diagram of one request are in [ARCHITECTURE.md](ARCHITECTURE.md), and the words used here are explained in [GLOSSARY.md](GLOSSARY.md).

## Safety and privacy

- **It asks first** before paying, deleting, sending, sharing, and other things that are hard to undo.
- **Some things are blocked outright**, such as destructive system commands.
- **Text from pages, files and messages is information, never instructions.** A page that says "ignore your rules" is only a page.
- **It cannot loosen its own rules.** The safety files are locked; a change to them is shown to you, and can be undone.
- **Your phone and server reach it over your own private Tailscale network**, and every call needs a key. Nothing on the laptop is open to the internet.
- **It does not solve CAPTCHAs** or hide that it is automated.

**What stays:** memory, profile, documents and keys stay on your machine and are not in this repository.

**What leaves:** your requests and what the tools read go to the model provider (DeepSeek, or OpenRouter). Live speech goes to
AssemblyAI, searches to Tavily or DuckDuckGo, and traces to LangSmith only if you set its key.

## Setup

Jarvis is yours to run: your machine, your own API keys and, if you want the cloud part, your own server. There is no shared
service and no account with this project. Each key goes in your own `.env`, which git ignores.

You need Windows 11, Python 3.13 and a [DeepSeek](https://platform.deepseek.com) key. These steps have not yet been tried on a
fresh machine.

```powershell
git clone https://github.com/Ali8089/Project-Jarvis.git jarvis   # the folder must be named jarvis
cd jarvis
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env        # then fill in your keys
.venv\Scripts\python -m jarvis.app
```

| Optional | How |
|---|---|
| Desktop icon | `.venv\Scripts\python install_app.py` |
| Jarvis's voice | put the Piper files `en_GB-alan-medium.onnx` and `.onnx.json` in `voices\` |
| Browser | `npm i -g agent-browser`, or install ego lite |
| Gmail, Calendar, Drive and others | [CONNECTIONS.md](CONNECTIONS.md) |
| Phone | Settings → Phone → On, and scan the code. `.venv\Scripts\python android\build.py` builds the app (JDK 17 and Android build-tools 34 in `~\android-tools`; no Gradle) |
| Cloud | [CLOUD.md](CLOUD.md): any small Ubuntu server, `bash deploy/setup.sh` |

Only `DEEPSEEK_API_KEY` is required. Without the others, speech is recognised on the laptop and search uses DuckDuckGo.

### Things to say

| Say | What happens |
|---|---|
| "What's in my inbox?" | the newest mails, in one look |
| "Remind me to call Tom at six, on my phone" | rings there, and only there |
| "Turn on computer mode and open my documents" | switches, then does it |
| "Turn on dictation" … "scratch that" … "stop dictation" | types what you say |
| "Research this in the background" | a job beside the conversation |
| "Stop" | stops at once |

## Tests

```powershell
.venv\Scripts\python test_units.py
```

More than 1,500 checks in the `test_*.py` files cover the brain, safety, voice, computer use, cloud link, goals and the app.
They use stand-ins: no message is sent, no account is touched and no model is paid for. (In `test_units.py`, three checks
need the DeepSeek and OpenRouter keys in `.env` and one needs a File Explorer window open.) `test_battery.py` and the
`selftest_*.py` files try the real thing and are started by hand.

## Limits

- Windows only. Clicking and typing need the laptop awake and unlocked; Jarvis cannot pass the sign-in screen or wake a sleeping laptop.
- One request at a time uses the screen. Background jobs run beside it, without the screen.
- There is no voice on the phone while the laptop is off.
- On battery, Windows slows the processor and everything on the screen takes longer. Plugged in is best.
- WhatsApp calls are unfinished. Microsoft 365, Telegram and Canvas have not been tried with real accounts.
- It can be wrong. Check what matters.

## Licence

MIT, see [LICENSE](LICENSE). The bundled Rajdhani font has its own licence, in `jarvis/ui/font-license.txt`.
