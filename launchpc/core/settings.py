r"""Machine-local LaunchPC settings: %LOCALAPPDATA%\launchpc\settings.json.

Absolute paths on this PC (backup folder, the exe the Start Menu entry was made for) live
here, never in the library, so the library folder stays portable.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .library import read_text, replace_file

# Several threads write settings at start-up (firewall, relink, backup). One writer at a time,
# each with its own temp file, so no write fails on Windows or loses another's change.
_LOCK = threading.Lock()


def settings_file() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "launchpc" / "settings.json"


def load_settings() -> dict:
    try:
        return json.loads(read_text(settings_file()))
    except (OSError, ValueError):
        return {}


def save_settings(**changes) -> dict:
    with _LOCK:
        data = load_settings()
        data.update(changes)
        file = settings_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_name(f"{file.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        replace_file(tmp, file)
        return data
