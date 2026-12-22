"""File operations that keep working while other requests use the same file."""

from __future__ import annotations

import os
import time
from typing import Any, Callable


def whenFree(action: Callable[[], Any]) -> Any:
    """Run a file operation. Windows refuses to replace, delete or open a file at the moment another
    thread or process has it open, so there it is tried again for up to two seconds."""
    if os.name != "nt":
        return action()
    deadline = time.monotonic() + 2
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.001)
