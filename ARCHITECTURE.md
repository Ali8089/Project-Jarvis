# How Jarvis is built

![How Jarvis is put together](docs/architecture.svg)

## One request, step by step

```mermaid
sequenceDiagram
    actor You
    participant App as Voice, app, phone or WhatsApp
    participant Brain
    participant Model as AI model
    participant Gate as Safety gate
    participant Tool
    You->>App: "Add a total to the sales table"
    App->>Brain: your words
    Brain->>Brain: memories, lessons, skill (with a time limit)
    loop until the job is done
        Brain->>Model: the request and the results so far
        Model-->>Brain: the next step
        Brain->>Gate: may this run?
        alt paying, deleting, sending
            Gate->>You: asks for your yes
            You-->>Gate: yes or no
        end
        Gate->>Tool: run it
        Tool-->>Brain: what really happened
    end
    Brain->>App: the answer, after checking the proof
    App->>You: speaks or shows it
```

## One request, step by step

1. A request arrives: the wake word (`voice.py`), the app or phone (`app.py`), or a WhatsApp message (`wa_chat.py`).
2. Tiny commands (volume, scroll) run at once without a model (`reflex.py`).
3. `brain.py` builds the instructions: what Jarvis is, the matching memories and lessons, the tools.
4. `router.py` picks a model provider, with a backup if the first is slow or down.
5. The model asks for a tool. `safety.py` and `guard.py` judge it: allow, ask the user, or block.
6. The tool runs (`tools.py`) and its result goes back to the model.
7. Before a final answer the brain checks for unfinished steps and unsaved documents.

## Files

### Ways in
| File | Job |
|---|---|
| `jarvis/voice.py` | Microphone, wake word, speech to text, speaking, interruptions |
| `jarvis/live.py`, `jarvis/voice_id.py` | Live speech recognition; recognising the owner's voice |
| `jarvis/app.py`, `jarvis/ui/` | The app: a local server and its interface |
| `jarvis/phone.py`, `android/` | Phone access over Tailscale, and the Android app (alarms, open line, voice) |
| `jarvis/screen.py` | The laptop's screen, live, for the phone |
| `jarvis/cloud.py`, `jarvis/link.py`, `deploy/` | Jarvis on a server; the laptop and the cloud as one list of jobs |
| `jarvis/plain.py` | Plain-English steps and short spoken summaries |
| `jarvis/wa_chat.py`, `jarvis/wa_call.py`, `jarvis/whatsapp.py` | WhatsApp tasks, calls (unfinished), sending |
| `jarvis/server.py`, `jarvis/web/` | An older phone web page |

### Thinking
| File | Job |
|---|---|
| `jarvis/brain.py` | The loop, the instructions, the checks |
| `jarvis/router.py`, `jarvis/mode.py` | Model providers and backups; fast, computer and work mode; skills on and off |
| `jarvis/cu.py` | Computer mode: a whole plan in one reply, each step run as it is written, proof before "done" |
| `jarvis/tasks.py`, `jarvis/workers.py` | Background jobs; helper workers for big jobs |
| `jarvis/goals.py`, `jarvis/longrun.py` | Goals over days or weeks; hours-long jobs in checked rounds |
| `jarvis/unprompted.py` | The three things it may do without being asked, each off until switched on |
| `jarvis/skills/` | Skills: finance, developer, study, writer, and the two that are built in |

### Hands
| File | Job |
|---|---|
| `jarvis/tools.py` | The list of every tool |
| `jarvis/desktop.py`, `reflex.py`, `cua.py`, `vision.py` | Seeing, clicking and typing in apps |
| `jarvis/office.py` | Word, Excel and PowerPoint: reading and writing the open document directly |
| `jarvis/web.py`, `ego.py`, `browser.py`, `clean_browser.py` | The web browser; a signed-out one for helpers |
| `jarvis/research.py` | Web search and sources: Tavily, then DuckDuckGo, then the browser, then Wikipedia |
| `jarvis/shell.py` | PowerShell commands, judged first |
| `jarvis/docbuilder.py`, `documents.py`, `render.py` | Word, PDF, slides, spreadsheets, and page checks |
| `jarvis/mcp_client.py`, `mcp_tools.py`, `google_auth.py`, `canvas.py`, `connections.py` | Outside connections and their status |
| `jarvis/spotify_api.py`, `reminders.py` | Music; reminders and scheduled tasks |

### Memory
| File | Job |
|---|---|
| `jarvis/memory.py` | Facts, past requests and documents, searched by meaning (LanceDB, a multilingual model) |
| `jarvis/lessons.py` | One-line lessons from failures and ratings, shown when a similar task comes |
| `jarvis/facts.py` | Lasting facts learned from conversation, never secrets |
| `jarvis/owner.py`, `jarvis/profile.py` | The owner's profile and form details |
| `jarvis/recipes.py` | Steps that worked, replayed without a model |

All of this is stored locally and is not part of the repository.

### Safety and housekeeping
| File | Job |
|---|---|
| `jarvis/safety.py`, `jarvis/guard.py` | What is allowed, what needs a yes, respecting what the user ruled out |
| `jarvis/forge.py`, `jarvis/sandbox.py` | Tools and fixes it proposes: tested in a locked box, added only after a yes; the seal on the core files |
| `jarvis/cancel.py` | "Stop" |
| `jarvis/config.py` | Settings, read from `.env` |
| `jarvis/latency.py`, `jarvis/trace.py` | Timing and traces; secrets are masked |

Words used here are explained in [GLOSSARY.md](GLOSSARY.md).
