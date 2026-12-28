"""Fast mode (default, everyday) or work mode (long, careful jobs).

The session mode is flipped by voice ("work mode" / "fast mode"); a background
task keeps the mode it was started in, whatever the session does afterwards.
"""

import contextlib
import threading

_session = {"mode": "fast"}
_local = threading.local()


def set_session(mode: str) -> None:
    _session["mode"] = "work" if mode == "work" else "fast"


def current() -> str:
    return getattr(_local, "mode", None) or _session["mode"]


def is_work() -> bool:
    return current() == "work"


@contextlib.contextmanager
def use(mode: str):
    """This thread runs in `mode` inside the block (background tasks)."""
    before = getattr(_local, "mode", None)
    _local.mode = mode
    try:
        yield
    finally:
        _local.mode = before
