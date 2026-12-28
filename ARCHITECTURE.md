# How Jarvis is built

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
| `jarvis/phone.py`, `android/` | Phone access over Tailscale, and the Android app |
| `jarvis/plain.py` | Plain-English steps and short spoken summaries |
| `jarvis/wa_chat.py`, `jarvis/wa_call.py`, `jarvis/whatsapp.py` | WhatsApp tasks, calls (unfinished), sending |
| `jarvis/server.py`, `jarvis/web/` | An older phone web page |

### Thinking
| File | Job |
|---|---|
| `jarvis/brain.py` | The loop, the instructions, the checks |
| `jarvis/router.py`, `jarvis/mode.py` | Model providers and backups; fast or work mode |
| `jarvis/tasks.py`, `jarvis/workers.py` | Background jobs; helper workers for big jobs |
| `jarvis/skills/` | How-to notes added to the instructions |

### Hands
| File | Job |
|---|---|
| `jarvis/tools.py` | The list of every tool |
| `jarvis/desktop.py`, `reflex.py`, `cua.py`, `vision.py` | Seeing, clicking and typing in apps |
| `jarvis/web.py`, `ego.py`, `browser.py` | The web browser |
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
| `jarvis/owner.py`, `jarvis/profile.py` | The owner's profile and form details |
| `jarvis/recipes.py` | Steps that worked, replayed without a model |

All of this is stored locally and is not part of the repository.

### Safety and housekeeping
| File | Job |
|---|---|
| `jarvis/safety.py`, `jarvis/guard.py` | What is allowed, what needs a yes, respecting what the user ruled out |
| `jarvis/cancel.py` | "Stop" |
| `jarvis/config.py` | Settings, read from `.env` |
| `jarvis/latency.py`, `jarvis/trace.py` | Timing and traces; secrets are masked |

Words used here are explained in [GLOSSARY.md](GLOSSARY.md).
