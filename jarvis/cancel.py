"""Stop the request in progress.

Each thread has a current cancel event. Threads that never set one share the
foreground's, so a spoken "stop" reaches the voice worker and nothing else; a
background task sets its own with use().
"""

import threading

EVENT = threading.Event()  # the foreground request's
_local = threading.local()


def current() -> threading.Event:
    return getattr(_local, "event", None) or EVENT


def use(event: threading.Event) -> None:
    _local.event = event


def request() -> None:
    current().set()


def request_for(event: threading.Event) -> None:
    event.set()


def clear() -> None:
    current().clear()


def requested() -> bool:
    return current().is_set()
