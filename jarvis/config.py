"""Settings.

Everything that changes between machines (keys, folder, model name) lives
in a file called ".env" next to main.py. This module reads that file once
at startup and hands the values to the rest of the program.
"""

import os
import time
from pathlib import Path

# The project folder (the one that contains main.py and .env)
ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    """Read key=value lines from .env into the process environment.

    We do this by hand instead of installing a library so you can see
    exactly what happens: read the text file, split on "=", keep both sides.
    """
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()

# The secret key that lets us talk to DeepSeek. Empty string means "not set".
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()

# Optional: cloud speech-to-text (AssemblyAI). Empty = use the local Whisper model.
ASSEMBLYAI_API_KEY = os.environ.get("ASSEMBLYAI_API_KEY", "").strip()
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()  # web search without a browser (free tier)
# the owner's own second WhatsApp number, as its contact is named in WhatsApp: the only
# contact Jarvis may message or call without being asked (kept in .env, never sent anywhere)
WHATSAPP_SELF = os.environ.get("WHATSAPP_SELF", "").strip()

# Optional: free NVIDIA Nemotron endpoint (build.nvidia.com). Fast first provider.
# OpenRouter (OpenAI-compatible; Gemini/OpenAI/Anthropic models are region-blocked from Hong Kong,
# but DeepSeek/GLM/Qwen/Mistral work). .env may name the key "openrouterKey".
OPENROUTER_API_KEY = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("openrouterKey") or "").strip()
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1214").strip()
OPENROUTER_FALLBACK_MODEL = os.environ.get("OPENROUTER_FALLBACK_MODEL", "qwen/qwen4-35b-a3b").strip()

# Vision fallback on OpenRouter (used only if the primary brain's own vision
# call fails). DeepSeek Flash itself sees images — no extra model needed.
VISION_MODEL = os.environ.get("JARVIS_VISION_MODEL", "qwen/qwen3-vl-30b-a3b-instruct").strip()

# Latency hedge: if the primary provider has not produced its first token
# within this many milliseconds, the next provider is started in parallel and
# whichever answers first wins. 0 disables the hedge.
HEDGE_MS = int(os.environ.get("JARVIS_HEDGE_MS", "1200") or 1200)
# Hidden reasoning ("thinking"): off for every request by default (fast, cheap).
# "auto" brings back the old keyword guess; "on" thinks on every lap.
THINKING = os.environ.get("JARVIS_THINKING", "off").strip().lower()
# how long a click/fill waits for its element before failing (page loads wait LOAD_WAIT_S)
ACTION_WAIT_S = float(os.environ.get("JARVIS_ACTION_WAIT_S", "8") or 8)

# Cap on reply length. OpenRouter defaults some models (GPT-6 Luna among them)
# to max_tokens=65536, which must be reserved up front and can exceed the
# account's credit ("402 - requires more credits"). A spoken reply plus a tool
# call never needs anywhere near that.
OPENROUTER_MAX_TOKENS = int(os.environ.get("OPENROUTER_MAX_TOKENS", "1024") or 1024)
# DeepSeek's own API: room for long plans / documents (1024 cut tool calls in half)
MAX_OUTPUT_TOKENS = int(os.environ.get("JARVIS_MAX_OUTPUT_TOKENS", "4096") or 4096)

NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "").strip()
NVIDIA_BASE_URL = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").strip()
NVIDIA_MODEL = os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b").strip()

# Speech language: "multi" (follows the speaker: English, Urdu, Hindi, mixed) or a code like "en-IN".
STT_LANG = os.environ.get("JARVIS_STT_LANG", "en-IN").strip()

# Speech-to-text engine: "local" (Whisper on this PC) or "assemblyai" (cloud).
STT_ENGINE = os.environ.get("JARVIS_STT_ENGINE", "assemblyai").strip().lower()

# DeepSeek speaks the same "language" as OpenAI, so we point the standard
# OpenAI client at DeepSeek's address instead.
BASE_URL = os.environ.get("JARVIS_BASE_URL", "https://api.deepseek.com").strip()

# Which model answers. "deepseek-flash" is the V4.1 Flash alias.
MODEL = os.environ.get("JARVIS_MODEL", "deepseek-flash").strip()

# The one folder Jarvis is allowed to look inside. This is our first guardrail:
# even a tool that only reads cannot wander outside this box.
_workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
# the folder the file tools work in: the user's home unless set (Jarvis's own folder stays private)
WORKSPACE = Path(_workspace).expanduser().resolve() if _workspace else Path.home().resolve()
# Jarvis's own folder (code, settings, logs, test files) is private to the file
# tools, except these folders (a test sandbox, for instance).
SHARED_DIRS = [Path(p).expanduser().resolve() for p in os.environ.get("JARVIS_SHARED_DIRS", "").split(os.pathsep) if p.strip()]
# test runs only: shell commands may touch nothing outside the workspace and shared folders
SHELL_JAIL = os.environ.get("JARVIS_SHELL_JAIL", "") == "1"
# Jarvis's own scratch folder: shell commands start here, so helper scripts and
# downloads never litter the user's folders (results go where the user asked)
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or Path(
    os.environ.get("JARVIS_DOC_DIR") or Path.home() / "Documents" / "Jarvis") / "work").expanduser().resolve()

CLOUD = os.environ.get("JARVIS_CLOUD", "") == "1"  # this is the Jarvis on the server (set by cloud.py)

# Safety net: how many laps around the loop before we force a stop.
MAX_TURNS = int(os.environ.get("JARVIS_MAX_TURNS", "12"))

# Tool calls one request may use before Jarvis stops and says so.
MAX_TOOL_CALLS = int(os.environ.get("JARVIS_MAX_TOOL_CALLS", "150"))  # runaway seatbelt, not a work limit
# Longest wait for an app or a page to be ready; every wait returns as soon as it is.
LOAD_WAIT_S = float(os.environ.get("JARVIS_LOAD_WAIT_S", "30") or 30)


def slow_load(what: str) -> str:
    return f"{what} did not finish loading in {LOAD_WAIT_S:g} s (it may be slow or unavailable)"


# A tool result longer than this is saved to tmp/results; the prompt gets its head and tail.
RESULT_CAP = int(os.environ.get("JARVIS_RESULT_CAP", "6000") or 6000)
# Earlier requests are kept whole up to this many characters (~12k tokens), older ones summarised.
HISTORY_CHARS = int(os.environ.get("JARVIS_HISTORY_CHARS", "48000") or 48000)


def put_in_place(temp, path) -> None:
    """os.replace, tried again for a moment: Windows refuses it while something else (the antivirus) has the file open."""
    for left in range(20, -1, -1):
        try:
            return os.replace(temp, path)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.05)
