"""File operations that keep working while other requests use the same file."""

from __future__ import annotations

import os
import threading
import time
import zlib
from typing import Any, Callable

# One lock for every 64th file, so threads working on different files rarely wait for each other
_turns = [threading.RLock() for _ in range(64)]


def whenFree(action: Callable[[], Any], path: Any) -> Any:
    """Run a file operation. Windows refuses to replace, delete or open a file at the moment another
    thread or process has it open. Threads of this process take turns on a file, so one that saves is
    never kept out by many that read; against another process it is tried again for up to two seconds."""
    if os.name != "nt":
        return action()
    with _turns[zlib.crc32(os.fsencode(path)) % len(_turns)]:
        return _tryUntilFree(action)


def _tryUntilFree(action: Callable[[], Any]) -> Any:
    deadline = time.monotonic() + 2
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.001)
