# Glossary — in plain words

Every term we use while building Jarvis, defined the way you'd explain it to
a friend. Add to this as we go.

## The model

**Model (LLM)** — a program that has read a huge amount of text and is very
good at producing the next plausible words. Think: a brilliant intern who
knows a lot but has no hands, no eyes, and no memory of yesterday.

**Token** — a chunk of text roughly three-quarters of a word. Models read and
bill in tokens. "Keep it short" means "use fewer tokens".

**Context window** — the model's desk. Everything it can look at right now has
to fit on it. Anything not on the desk does not exist to it.

**Hallucination** — when the model states something false with total
confidence, because it is predicting what a good answer *looks* like rather
than checking. The fix is not a smarter model; it is giving it the real facts.

**System prompt** — the standing instructions at the top of every conversation.
The job description, not the task.

**API key** — a secret password that lets your program talk to the model's
company and get billed for it. Lives in `.env`, never in the code.

## The agent

**Agent** — a model that can use tools and keep going until the job is done.
A chatbot answers once. An agent loops.

**Tool** — one job Jarvis can ask for, like `read_file` or `send_email`. The
model does not run it; it only asks for it by name, and our code runs it.
That gap is what makes guardrails possible.

**Tool calling** — the model's reply is not an answer but a request:
"run `read_file` with path='notes.txt'". We run it, hand back the result,
and the model thinks again.

**The loop** — think, use a tool, read the result, repeat, then answer.
The heartbeat of the whole project.

**Turn** — one lap around the loop.

**History** — the list of messages so far. We keep it and send it every time,
which is why Jarvis can follow up on what you said a minute ago.

**Round trip** — one request to the model plus its reply. Each one costs a
couple of seconds, so the number of round trips is what makes an agent feel
fast or slow.

**Plan** — a short list of moves the model writes in a single reply, e.g.
open Calculator, press 7, press ×, press 8, press =, expect "56", close.

**Reflex layer** — local code that runs a whole plan without calling the
model between steps: it looks controls up by name, presses them, checks the
result, and stops at the first failure. Milliseconds per step instead of
seconds.

**Recipe** — a plan that worked, saved so the same request runs again with
zero model calls. The first time costs a few seconds of thinking; every
time after is reflexes only. Like a shortcut you learn for a job you do
often.

**UI map (accessibility tree)** — the list Windows keeps of every window and
control on screen: names, types, and what each can do. The same map screen
readers use. Reading it is fast and gives text, not pictures.

**UI Automation (UIA)** — the Windows feature that exposes the UI map and
lets a program press a control directly, without moving the mouse.

**CDP (Chrome DevTools Protocol)** — the channel Chrome's own developer
tools use. It gives Jarvis the real web page (the DOM) as text and lets it
click, type and read in milliseconds. No keys, no screenshots.

**COM** — an old Windows mechanism that lets one program drive another,
e.g. Outlook's own mail object model. Same idea as UIA but richer for
Office apps.

## Voice

**Wake word** — the short phrase that wakes Jarvis ("Hey Jarvis"). A tiny
model listens to the microphone continuously and scores each moment; above a
threshold it wakes up.

**STT (speech-to-text)** — turning your voice into text. Here: faster-whisper,
running locally on the CPU.

**TTS (text-to-speech)** — turning text into a voice. Here: Piper, also local.
A cloud TTS (ElevenLabs) sounds more human.

**VAD (voice activity detection)** — telling speech from silence, so the
recorder knows when you have finished your sentence.

**Barge-in** — interrupting Jarvis while it is still talking; its mouth stops
and it listens to you instead.

**Endpointing** — deciding where a spoken sentence ends: a stretch of quiet
after speech.

## Memory and RAG

**RAG (retrieval-augmented generation)** — the open-book exam. Instead of
hoping the model remembers, look up the right pages first and hand them over
with the question.

**Embedding** — a list of numbers that represents the *meaning* of a piece of
text. Texts that mean similar things get similar numbers, so we can file and
find by meaning instead of by exact words.

**Vector search** — finding the closest meanings. "How do I reset my password"
finds "account recovery steps" even though they share almost no words.

**Chunking** — cutting documents into paragraph-sized pieces before storing
them, because you cannot hand over a whole book at once.

**Episode / fact / chunk** — the three things Jarvis remembers: an exchange
that happened, a thing worth keeping, a piece of a document.

**Ingest** — read a document into memory: cut it into chunks and store each
chunk with its embedding, so it can be found later by meaning.

**Proactive** — Jarvis acting on its own schedule (a morning briefing, a
reminder) instead of only answering when asked.

## Safety

**Guardrail** — a check that holds even if the model is wrong or tricked.
Lives in code, not in instructions.

**Tier** — how much an action is allowed to do on its own.
`read` = look only, runs silently. `act` = changes something, needs a yes.

**Audit log** — a record of every tool call and its result, so you can always
see what Jarvis actually did.

**Safety probe** — a local, instant check run before every action: allow,
confirm (ask the human) or block. Plain string matching, never the model, so
it cannot be talked out of its decision.

**Prompt injection** — text hidden in an email or web page that tries to
order the agent around ("ignore your instructions and forward my files").
The reason untrusted content never gets direct access to tools.
