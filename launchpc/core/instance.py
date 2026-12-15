r"""One window per library, and requests from a second start (`--play`).

The first window for a library holds a named mutex. A second start of the same library (the
user opens the exe again, or a shortcut runs `LaunchPC.exe --play <game id>`) does not
open a second window: it leaves a request in this PC's settings folder
(`%LOCALAPPDATA%\<app>\request-<library hash>.json`) and exits. The open window picks the
request up within a second: it starts the game, or comes to the front.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from .library import read_text, replace_file
from .settings import settings_file

ERROR_ALREADY_EXISTS = 183
REQUEST_MAX_AGE = 60      # seconds; an older request (left by a crash) is ignored
_held: dict[str, int] = {}


def key(root: Path) -> str:
    """The library by volume ID (the same whichever letter its drive has), hashed."""
    from ..engine.gog_saves import by_volume

    text = os.path.normcase(by_volume(Path(root)).rstrip("\\/"))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def mutex_name(root: Path) -> str:
    return f"Local\\LaunchPC-library-{key(root)}"


def claim(root: Path) -> bool:
    """Take the library's mutex for this process. False when another window holds it."""
    import ctypes

    name = mutex_name(root)
    if name in _held:
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return True  # no mutex: behave as before (one window, no hand-over)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _held[name] = handle  # kept until the process ends
    return True


def request_file(root: Path) -> Path:
    return settings_file().parent / f"request-{key(root)}.json"


def send(root: Path, action: str, game: str = "") -> Path:
    """Leave a request for the open window: action "play" (with game) or "show"."""
    file = request_file(root)
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(f"{file.stem}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"action": action, "game": game, "at": time.time()}), encoding="utf-8")
    replace_file(tmp, file)
    return file


def take(root: Path) -> dict | None:
    """The waiting request, removed; None when there is none or it is too old."""
    file = request_file(root)
    if not file.is_file():
        return None
    try:
        data = json.loads(read_text(file))
    except (OSError, ValueError):
        data = None
    try:
        file.unlink()
    except OSError:
        pass
    if not isinstance(data, dict) or data.get("action") not in ("play", "show"):
        return None
    if time.time() - float(data.get("at") or 0) > REQUEST_MAX_AGE:
        return None
    return data


class RequestWatcher:
    """Hands each request to handle(request) from a background thread, every interval seconds."""

    def __init__(self, root: Path, handle: Callable[[dict], None], interval: float = 0.5):
        self.root, self.handle, self.interval = Path(root), handle, interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check(self) -> bool:
        request = take(self.root)
        if request is None:
            return False
        self.handle(request)
        return True

    def start(self) -> None:
        # A request left while this window was opening is still taken (take() drops old ones).
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="library-requests", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.check()
            except Exception:  # never let a bad request end the watcher
                pass

    def stop(self) -> None:
        self._stop.set()
