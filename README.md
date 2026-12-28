# J.A.R.V.I.S

A personal AI agent for Windows. You give it a task by voice, from its desktop app, from your phone or by
WhatsApp, and it does the work on your computer: researches, writes documents, uses apps and websites, sends
files, and tells you what it did.

The model does the thinking. The Python code is its ears, hands, memory and seatbelt.

## What it can do

| Area | Examples |
|---|---|
| **Talk** | "Hey Jarvis" on the laptop; tap-to-talk or a hands-free conversation on the phone; spoken replies |
| **Research** | Searches the web, reads pages and PDFs, keeps notes and checks its citations |
| **Documents** | Writes Word, PDF, slides and spreadsheets in the layout you ask for, then checks the pages before handing them over |
| **Your computer** | Opens and operates apps, manages files, runs PowerShell, sees the screen |
| **The web** | Fills forms and works through sites in a real browser |
| **Messaging** | Takes tasks from your own WhatsApp chat and sends replies and files back |
| **Memory** | Remembers facts and past requests, learns lessons from what went wrong or what you rate, saves skills |
| **Big jobs** | A "work mode" for long tasks, background tasks, and helper workers |
| **Reminders** | One-off or repeating reminders and scheduled tasks |
| **Connections** | Paper search, Excel, file reading, Gmail / Drive / Calendar, Microsoft 365, Telegram, Canvas |

## Architecture

```mermaid
flowchart TD
    subgraph in[Ways in]
        V[Voice<br/>voice.py]
        A[Desktop app<br/>app.py + ui/]
        P[Phone app<br/>android/ over Tailscale]
        W[WhatsApp chat<br/>wa_chat.py]
    end
    P --> A
    V --> B
    A --> B
    W --> B
    B[Brain<br/>brain.py: think, act, check] <--> R[Model router<br/>router.py]
    B <--> M[Memory, lessons, profile, skills]
    B --> S{Safety<br/>safety.py + guard.py}
    S -->|allow or your yes| T[Tools<br/>tools.py]
    T --> D[Apps and screen]
    T --> Br[Browser and web search]
    T --> Doc[Documents and files]
    T --> X[Outside connections<br/>MCP servers]
```

One request: your words go to the brain, the model answers or asks for a tool, the safety check allows it, asks
you, or blocks it, the tool runs, and its result goes back to the model. This repeats until the task is done.

The full file-by-file map is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Safety

- It asks before paying, deleting, sending, sharing and other actions that are hard to undo.
- Destructive system commands are blocked outright.
- Text from web pages, files and messages is treated as information, never as instructions.
- Over WhatsApp it takes tasks only from your own chat.
- The app listens on the laptop only. The phone reaches it through your private Tailscale network and needs the
  pairing key.
- API keys stay in `.env`; memory, profile and documents stay on your machine and are not part of this repository.

**What leaves your computer:** your requests and what the tools read go to the model provider (DeepSeek or
OpenRouter), recorded speech to AssemblyAI, searches to Tavily or DuckDuckGo, and traces to LangSmith if you set
its key.

## Setup

Windows 11 and Python 3.13. These steps have not yet been tried on a fresh machine.

```powershell
git clone <this repository> jarvis   # the folder must be named jarvis
cd jarvis
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env      # then fill in your keys
.venv\Scripts\python -m jarvis.app
```

- **Desktop icon:** `.venv\Scripts\python install_app.py`
- **Voice:** put Piper voice files (`en_GB-alan-medium.onnx` and `.json`) in `voices\`, then
  `.venv\Scripts\python -m jarvis.voice`
- **Browser:** install `agent-browser` (`npm i -g agent-browser`)
- **Phone and outside accounts:** [CONNECTIONS.md](CONNECTIONS.md)
- **Phone app:** `.venv\Scripts\python android\build.py` builds `android\out\Jarvis.apk`. It needs JDK 17 and
  the Android SDK (build-tools 34, platform 34) in `~\android-tools`.

## Tests

```powershell
.venv\Scripts\python test_app.py
```

The others are `test_units.py`, `test_quick.py`, `test_mcp.py`, `test_voice_fixes.py`, `test_background.py` and
`test_virtual_desktop.py`. They use stand-ins and send nothing.

## Limits

- Windows only. Tasks that click or type need the laptop unlocked.
- One request runs at a time.
- The phone app has no notifications when it is closed, and no wake word.
- WhatsApp calls are unfinished.
- The Google, Microsoft, Telegram and Canvas connections have not been tried with real accounts.

## Licence

MIT. See [LICENSE](LICENSE). The bundled Rajdhani font has its own licence, in `jarvis/ui/font-license.txt`.
