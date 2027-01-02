"""Provider router — use the fastest healthy model, fall back automatically.

Order: DeepSeek (primary brain) -> OpenRouter (GPT-6 Luna fallback) -> NVIDIA.
A provider that fails is put in cooldown (60 s, doubling) and skipped; the
next one answers. Every provider speaks the OpenAI-compatible protocol.
"""

import os
import queue
import re
import threading
import time
import types

from openai import OpenAI

from . import cancel, config

_clients: dict = {}
_health: dict = {}  # name -> (consecutive_failures, cooldown_until)
_ttft: dict = {}    # name -> last measured time-to-first-token (seconds)
_slow_until: dict = {}  # name -> timestamp until which it is tried last


def providers() -> list:
    out = []
    # DeepSeek is the primary brain. deepseek-flash thinks by default: ~130
    # hidden reasoning chunks before every short reply (4-7 s per turn), so
    # thinking is disabled unless a lap explicitly asks for it.
    if config.DEEPSEEK_API_KEY:
        for name in ("deepseek", "deepseek-again"):  # a slow answer is usually one slow line: the same request again overtakes it
            out.append({"name": name, "base": config.BASE_URL, "key": config.DEEPSEEK_API_KEY, "model": config.MODEL,
                        "extra": {"extra_body": {"thinking": {"type": "disabled"}}}})
    # OpenRouter (GPT-6 Luna) is the fallback. It needs the VPN: OpenAI models
    # are region-blocked from Hong Kong and answer 403 without it.
    if getattr(config, "OPENROUTER_API_KEY", ""):
        base = getattr(config, "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        primary = getattr(config, "OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1214")
        out.append({"name": "openrouter", "base": base, "key": config.OPENROUTER_API_KEY, "model": primary, "extra": {"extra_body": {"reasoning": {"enabled": False}}}})
        fb = getattr(config, "OPENROUTER_FALLBACK_MODEL", "")
        # An explicitly empty fallback means "this model only" on OpenRouter.
        if fb and fb != primary:
            out.append({"name": "openrouter-fb", "base": base, "key": config.OPENROUTER_API_KEY, "model": fb, "extra": {"extra_body": {"reasoning": {"enabled": False}}}})
    if getattr(config, "NVIDIA_API_KEY", ""):
        out.append(
            {
                "name": "nvidia",
                "base": getattr(config, "NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
                "key": config.NVIDIA_API_KEY,
                "model": getattr(config, "NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"),
                "extra": {"reasoning_effort": "none"},  # no hidden thinking -> ~0.5 s answers
            }
        )
    # JARVIS_BRAIN picks ONE brain for a test run (no fallback to the others, so no surprise credits)
    want = {"nemotron": "nvidia", "nvidia": "nvidia", "deepseek": "deepseek", "openrouter": "openrouter"}.get(
        os.environ.get("JARVIS_BRAIN", "").strip().lower())
    if want:
        out = [p for p in out if p["name"].startswith(want)]
    return out


def _client(p: dict) -> OpenAI:
    if p["name"] not in _clients:
        _clients[p["name"]] = OpenAI(api_key=p["key"], base_url=p["base"], timeout=25, max_retries=0)
    return _clients[p["name"]]


def warm() -> None:
    """Open the line to the first provider now, so the request that follows does not pay for it."""
    p = next(iter(providers()), None)
    if p and p["name"] == "deepseek" and time.time() - _warmed["at"] > 4:
        _warmed["at"] = time.time()
        _client(p).models.list(timeout=4)


_warmed = {"at": 0.0}


def _chain(first, rest):
    yield first
    yield from rest


def _wants_thinking(messages: list) -> bool:
    """Decide whether this lap is worth spending hidden reasoning tokens on.

    Reasoning costs 140-170 extra tokens and a second or more of latency. It
    pays for itself only on genuinely multi-step or ambiguous work: an explicit
    "think"/"plan", a long multi-clause request, or a lap that already failed
    once. Everything else - the overwhelming majority of voice commands - runs
    with thinking off.
    """
    mode = getattr(config, "THINKING", "off")
    if mode != "auto":
        return mode == "on"
    text = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            text = str(m.get("content") or "").lower()
            break
    if not text:
        return False
    # NOT for [VERIFY]: a verification lap is a single cheap check, and turning
    # reasoning on there added seconds to every action that needed confirming.
    if re.search(r"\b(think|plan|figure out|work out|step by step|why|explain|compare|analyse|analyze|reason)\b", text):
        return True
    # Several clauses joined by sequencing words = a real multi-step task.
    # Two "and"s used to switch thinking on for ordinary voice commands
    # ("click the chrome to the second display and maximize it"), adding
    # seconds per lap. Only genuinely long multi-step requests pay for it now.
    clauses = len(re.findall(r"\b(and then|then|after that|also|plus|and)\b", text))
    return clauses >= 3 and len(text.split()) >= 12


def _extra_for(p: dict, think: bool, effort: str = None) -> dict:
    """Provider-specific request options (thinking on/off; effort "low" unless work mode asks for more)."""
    if think:
        effort = effort or "low"
        if p["name"].startswith("openrouter"):
            return {"extra_body": {"reasoning": {"enabled": True, "effort": effort}}}
        if p["name"] == "nvidia":
            return {"reasoning_effort": "medium"}
        if p["name"].startswith("deepseek"):
            return {"extra_body": {"thinking": {"type": "enabled"}}, "reasoning_effort": effort}
        return {}
    return dict(p["extra"])


def _fail(p: dict, exc: Exception) -> None:
    fails = _health.get(p["name"], (0, 0))[0] + 1
    msg = str(exc).lower()
    # A region block (403 from Hong Kong) will not clear in 60 s; a long
    # cooldown stops every later turn paying for the same failed call.
    if p["name"].startswith("deepseek") and ("402" in msg or "insufficient" in msg or "balance" in msg):
        cool = 600  # out of credit: look again every 10 minutes, so a top-up is noticed without a restart
    elif "402" in msg or "credits" in msg:
        cool = 3600  # no credit there: asking again only delays the answer
    elif "region" in msg or "403" in msg:
        cool = 600
    elif "connection error" in msg:
        cool = 5  # the laptop's internet, not the provider: back on the best one as soon as it returns
    else:
        cool = min(60 * fails, 300)
    _health[p["name"]] = (fails, time.time() + cool)


_LAST_RESORT = {"nvidia"}


def open_stream(messages: list, tool_schemas: list, think: bool = None, max_tokens: int = None, effort: str = None):
    """Open a streaming chat completion. Returns (chunk_iterator, provider_name).

    Thinking is on when `think` is True, else decided by _wants_thinking.
    Latency hedge: the primary provider is started immediately; if its first
    token has not arrived within config.HEDGE_MS, the next provider is started
    in parallel and whichever produces a token first wins. That keeps the fast
    DeepSeek path (no extra cost when it answers quickly) while never waiting
    seconds on a stalled provider when OpenRouter has a fast model ready.
    """
    think = _wants_thinking(messages) if think is None else think
    now = time.time()
    all_p = providers()
    healthy = [p for p in all_p if _health.get(p["name"], (0, 0))[1] <= now]
    order = healthy or all_p
    if not order:
        raise RuntimeError("no model provider configured")
    # A provider that was slow on its last call goes behind a fresh one. A
    # last-resort model (weaker) never races or leads: it runs only when every
    # main provider has failed - a slow main answer beats a wrong fast one.
    order = sorted(order, key=lambda p: (p["name"] in _LAST_RESORT, _slow_until.get(p["name"], 0) > now))
    main_count = sum(1 for p in order if p["name"] not in _LAST_RESORT) or len(order)

    hedge = max(0, getattr(config, "HEDGE_MS", 1200)) / 1000.0
    done: "queue.Queue" = queue.Queue()
    started = 0
    in_flight = {}  # provider name -> t0
    won = threading.Event()  # a provider was chosen: the others are losers
    lock = threading.Lock()

    def drop(prov, stream, exc):
        """A loser: record its failure, or close its stream."""
        if exc is not None:
            _fail(prov, exc)
        else:
            close = getattr(stream, "close", None)
            if close:
                close()

    def report(prov, first, it, exc, t0, stream=None):
        with lock:
            if not won.is_set():
                done.put((prov, first, it, exc, t0, stream))
                return
        drop(prov, stream, exc)

    def launch():
        nonlocal started
        p = order[started]
        started += 1
        t0 = time.perf_counter()
        in_flight[p["name"]] = t0

        def work(prov=p, extra=_extra_for(p, think, effort)):
            try:
                if prov["name"].startswith(("deepseek", "openrouter")):
                    extra["stream_options"] = {"include_usage": True}  # cache hit counts
                if not prov["name"].startswith("deepseek"):
                    msgs = [{k: v for k, v in m.items() if k != "reasoning_content"} if "reasoning_content" in m else m
                            for m in messages]
                elif think:
                    # thinking switched on mid-task: DeepSeek rejects earlier tool steps
                    # without a reasoning field (400) - an empty one is accepted
                    msgs = [dict(m, reasoning_content="") if m.get("role") == "assistant" and m.get("tool_calls")
                            and "reasoning_content" not in m else m for m in messages]
                else:
                    msgs = messages
                stream = _client(prov).chat.completions.create(
                    model=prov["model"], messages=msgs, stream=True,
                    **({"tools": tool_schemas} if tool_schemas else {}),
                    # Without this cap OpenRouter reserves the model's default
                    # max_tokens (65536 for GPT-6 Luna) and rejects the call with
                    # "402 - requires more credits".
                    max_tokens=(min(max_tokens, 8000) if max_tokens and prov["name"].startswith("openrouter") else max_tokens)
                               or (getattr(config, "OPENROUTER_MAX_TOKENS", 1024) if prov["name"].startswith("openrouter")
                                   else getattr(config, "MAX_OUTPUT_TOKENS", 4096)),
                    **extra,
                )
                it = iter(stream)
                first = next(it)
                report(prov, first, it, None, t0, stream)
            except Exception as exc:  # noqa: BLE001
                report(prov, None, None, exc, t0)

        threading.Thread(target=work, daemon=True).start()

    launch()
    next_launch = time.perf_counter() + hedge if hedge > 0 else None
    last_err = None
    while in_flight:
        if cancel.requested():  # "stop" while no provider answers (no internet took over a minute)
            with lock:
                won.set()
            return iter([types.SimpleNamespace(choices=[], usage=None)]), order[0]["name"]
        if started < main_count and next_launch is not None and time.perf_counter() >= next_launch:
            slow_name = order[0]["name"]
            launch()
            next_launch = time.perf_counter() + hedge
            print(f"  [router] {slow_name} slow (> {hedge:.1f}s) — hedging with {order[started - 1]['name']}")
            if started >= main_count:
                next_launch = None
        timeout = 0.2
        if started < main_count and next_launch is not None:
            timeout = min(timeout, max(0.0, next_launch - time.perf_counter()))
        try:
            prov, first, it, exc, t0, _stream = done.get(timeout=timeout)
        except queue.Empty:
            continue
        in_flight.pop(prov["name"], None)
        if exc is not None:
            _fail(prov, exc)
            last_err = exc
            print(f"  [router] {prov['name']} failed ({str(exc)[:60]}) — trying next provider")
            if started < main_count or (started < len(order) and not in_flight):
                launch()
                next_launch = time.perf_counter() + hedge if (hedge > 0 and started < main_count) else None
            continue
        ttft = time.perf_counter() - t0
        _ttft[prov["name"]] = ttft
        if ttft > 2.5:
            _slow_until[prov["name"]] = time.time() + 60
        else:
            _slow_until.pop(prov["name"], None)
        _health[prov["name"]] = (0, 0)
        # Any provider still silent when a hedge won was slower than the hedge
        # window: start the next turn with the fast one instead.
        for _name in list(in_flight):
            _slow_until[_name] = time.time() + 60
        with lock:
            won.set()
        while not done.empty():  # one that answered at the same moment
            other, _first, _it, other_exc, _t0, other_stream = done.get_nowait()
            drop(other, other_stream, other_exc)
        return _chain(first, it), prov["name"]
    raise last_err if last_err else RuntimeError("no model provider configured")


def status() -> str:
    now = time.time()
    parts = []
    for p in providers():
        fails, until = _health.get(p["name"], (0, 0))
        state = "ok" if until <= now else f"cooldown {int(until - now)}s"
        t = _ttft.get(p["name"])
        parts.append(f"{p['name']}={state}" + (f" ttft {t:.2f}s" if t is not None else ""))
    return ", ".join(parts)
