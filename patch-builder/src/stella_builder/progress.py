"""Publish a consistent snapshot for the CI heartbeat, even during native calls."""
import os
from pathlib import Path
import threading


_path = os.environ.get("PATCH_PROGRESS")
_lock = threading.Lock()
_active: dict[str, str] = {}


def progress(message: str | None) -> None:
    if not _path:
        return
    thread = threading.current_thread()
    key = "stage" if thread is threading.main_thread() else thread.name
    with _lock:
        if message is None:
            _active.pop(key, None)
        else:
            _active[key] = message
        snapshot = " | ".join(f"{name}: {task}" for name, task in _active.items())
        tmp = Path(_path + ".tmp")
        tmp.write_text(snapshot + "\n", encoding="utf-8")
        tmp.replace(_path)
