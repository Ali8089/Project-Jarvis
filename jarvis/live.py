"""Live streaming speech-to-text over AssemblyAI's websocket.

Audio is pushed in as it arrives; AssemblyAI sends back interim transcripts
while the sentence is still being spoken. The voice loop uses those interims to
fire quick commands mid-sentence instead of waiting for the end of the sentence.
"""

import json
import queue
import threading
import time
from urllib.parse import urlencode

from . import config

URL = "wss://streaming.assemblyai.com/v3/ws"
MODEL = "assemblyai-stt-3-7-realtime-agent"
# names Jarvis acts on: without them "Chrome" comes back as "green" and "Spotify" as "spot ify"
VOCAB = ["Jarvis", "Chrome", "Spotify", "YouTube", "WhatsApp", "Notepad", "Calculator", "File Explorer", "Edge",
         "Gmail", "Telegram", "gana", "chalao"]
# the socket is billed for every minute it is open, so it closes itself when nothing is said
IDLE_CLOSE_S = 60
CHUNK = 1600 * 2  # bytes: the service wants 50-1000 ms of 16 kHz audio per message


def connect_url(language: str = None, words: list = None) -> str:
    lang = (language if language is not None else config.STT_LANG).split("-")[0].lower()
    params = {"speech_model": MODEL, "sample_rate": 16000, "encoding": "pcm_s16le",
              "min_turn_silence": 200, "max_turn_silence": 700, "inactivity_timeout": IDLE_CLOSE_S,
              "keyterms_prompt": json.dumps(words or VOCAB)}
    if lang and lang != "multi":  # unset = it follows the speaker across languages
        params["language_codes"] = json.dumps([lang])
    return URL + "?" + urlencode(params)


class AssemblyStream:
    """One websocket to AssemblyAI, reused while utterances keep coming.

    Opening the socket costs a TLS handshake, so it is not reopened for each
    utterance; it is only reopened after the service closed an idle one.
    """

    def __init__(self, on_event, language: str = None, words: list = None):
        """on_event({"text", "final", "speech_final"}) is called from a reader thread."""
        self.on_event = on_event
        self.language, self.words = language, words  # when not the voice loop's own
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._flushed = threading.Event()  # the forced end of turn was answered
        self._ws = None
        self._started = False
        self._alive = False
        self._turn = -1  # newest turn heard from
        self._skip = -1  # turns up to here belong to earlier utterances

    def alive(self) -> bool:
        """Is the socket open and its reader thread still running?"""
        return bool(self._alive and self._ws is not None and self._ws.connected)

    def start(self) -> None:
        """Open the socket (first call or after a drop) or just reset state."""
        if self._started and self.alive():
            self.reset()
            return
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
        self._started = False
        self._alive = False
        import websocket

        self._ws = websocket.create_connection(
            connect_url(self.language, self.words), header=["Authorization: " + config.ASSEMBLYAI_API_KEY], timeout=5
        )
        self._ws.settimeout(0.3)
        self._started = True
        self._alive = True
        self._q = queue.Queue()
        self._turn = self._skip = -1
        self._flushed.clear()
        self._stop.clear()
        threading.Thread(target=self._send_loop, daemon=True).start()
        threading.Thread(target=self._recv_loop, daemon=True).start()

    def reset(self) -> None:
        """Forget the previous utterance without closing the socket."""
        self._skip = self._turn
        self._flushed.clear()
        self._q = queue.Queue()

    def feed(self, pcm: bytes) -> None:
        if pcm:
            self._q.put(pcm)

    def _send_loop(self) -> None:
        held = b""
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if item is None:  # end of the utterance: send what is left, then end the turn
                    if len(held) >= CHUNK:
                        self._ws.send_binary(held)
                    held = b""
                    self._ws.send(json.dumps({"type": "ForceEndpoint"}))
                    continue
                held += item
                while len(held) >= CHUNK:  # the start of a sentence comes in one piece, longer than one message may be
                    self._ws.send_binary(held[:8 * CHUNK])
                    held = held[8 * CHUNK:]
            except Exception:
                self._alive = False
                return

    def _recv_loop(self) -> None:
        import websocket

        while not self._stop.is_set():
            try:
                raw = self._ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                self._alive = False
                return
            if not raw:
                self._alive = False  # closed by the service (idle or session limit)
                return
            try:
                self._handle(json.loads(raw))
            except Exception:
                continue

    def _handle(self, msg: dict) -> None:
        if msg.get("type") == "Turn":
            order = msg.get("turn_order", 0)
            self._turn = max(self._turn, order)
            final = bool(msg.get("end_of_turn")) and msg.get("turn_is_formatted", True)
            if order > self._skip:
                text = (msg.get("transcript") or "").strip()
                sure = [w["confidence"] for w in msg.get("words") or [] if "confidence" in w]
                if text:
                    self.on_event({"text": text, "final": final, "speech_final": final,
                                   "confidence": sum(sure) / len(sure) if sure else None})
            if final:
                self._flushed.set()
        elif msg.get("type") in ("Error", "Termination"):
            if msg.get("type") == "Error":
                print(f"  (speech service: {str(msg.get('error'))[:100]})")
            self._alive = False
            self._flushed.set()

    def finish(self, grace: float = 0.6) -> None:
        """End the turn now and wait for its final words, keeping the socket open."""
        if not self.alive():
            return
        self._flushed.clear()
        self._q.put(None)  # behind the audio already queued
        deadline = time.time() + grace
        while time.time() < deadline and not self._flushed.is_set():
            time.sleep(0.02)

    def close(self, grace: float = 0.0) -> None:
        """Shut the socket down for good (end of session, or on error)."""
        if grace:
            self.finish(grace)
        self._stop.set()
        self._started = False
        try:
            self._ws.send(json.dumps({"type": "Terminate"}))  # otherwise it is billed until it times out
            self._ws.close()
        except Exception:
            pass
