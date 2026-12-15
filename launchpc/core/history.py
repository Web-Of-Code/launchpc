"""Play sessions, kept in <library>\\history.json so they travel with the library.

One entry per session: {"game": "<game id>", "start": "YYYY-MM-DDTHH:MM:SS", "seconds": n}.
library.json keeps the totals (playtime, last_played); this file adds the when, for the
"this week" figure, the per-game session list and the weekly bars. Only the newest
MAX_ENTRIES sessions are kept. No paths are stored.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .library import Library

FILE = "history.json"
MAX_ENTRIES = 5000
MIN_SECONDS = 30   # shorter runs (a crash at start, a launcher that closed) are not sessions
_lock = threading.Lock()


def path(lib: Library) -> Path:
    return lib.root / FILE


def load(lib: Library) -> list[dict]:
    try:
        data = json.loads(path(lib).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [s for s in data.get("sessions", []) if isinstance(s, dict) and "game" in s]


def record(lib: Library, game_id: str, start: float, seconds: float) -> bool:
    """Append one session (start = time.time() at launch). False when too short to count."""
    if seconds < MIN_SECONDS:
        return False
    with _lock:
        sessions = load(lib)
        sessions.append({"game": game_id, "start": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(start)),
                         "seconds": round(seconds)})
        sessions = sessions[-MAX_ENTRIES:]
        tmp = path(lib).with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"version": 1, "sessions": sessions}, indent=1), encoding="utf-8")
        os.replace(tmp, path(lib))
    return True


def _epoch(stamp: str) -> float:
    try:
        return time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def week_start(now: float | None = None) -> float:
    """Monday 00:00 local time of the week holding now."""
    t = time.localtime(now if now is not None else time.time())
    midnight = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return midnight - t.tm_wday * 86400


def summary(lib: Library, game_id: str | None = None, *, weeks: int = 8, recent: int = 6,
            now: float | None = None) -> dict:
    """Seconds this week, per-week totals (oldest first) and the newest sessions."""
    sessions = [s for s in load(lib) if game_id is None or s["game"] == game_id]
    monday = week_start(now)
    starts = [monday - 7 * 86400 * i for i in range(weeks - 1, -1, -1)]
    totals = [0.0] * weeks
    for s in sessions:
        t = _epoch(s.get("start", ""))
        for i in range(weeks - 1, -1, -1):
            if t >= starts[i]:
                if i < weeks - 1 or t < monday + 7 * 86400:
                    totals[i] += s.get("seconds", 0)
                break
    return {
        "week_seconds": totals[-1],
        "weeks": [{"start": time.strftime("%Y-%m-%d", time.localtime(st)), "seconds": v}
                  for st, v in zip(starts, totals)],
        "recent": list(reversed(sessions[-recent:])),
        "count": len(sessions),
    }
