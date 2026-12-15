r"""Adding a game folder from the window: one import at a time, with progress and cancel.

The import itself is `folder_import.import_folder` (local DRM-free folders; GOG offline-installer
folders are read through their .info files). This module runs it in a background thread with
byte-level progress (`copy_verified(on_bytes=...)`) and cancel. Copy mode never changes the
original; cancelling a copy removes the partial `games\.importing-<Game>` folder. Move mode is a
rename on one drive (instant), so it cannot be cancelled halfway.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from ..engine.gog_library import GogError
from ..engine.gog_move import MoveError, remove_tree
from ..engine.steam_library import LibraryError as SteamError
from .gog_import import IMPORTING
from .library import Library, LibraryError

ERRORS = (LibraryError, GogError, SteamError, MoveError, OSError)


def firewall_note(lib: Library, game_id: str) -> str:
    """Block incoming connections for a newly added game's exes (one admin prompt), so Windows
    never asks about networks when it starts. A declined prompt does not fail the add."""
    from . import firewall

    try:
        added = firewall.apply(lib, [lib.get(game_id)])
    except (firewall.FirewallError, LibraryError, OSError) as error:
        return f"Firewall rules not added: {error} Library health can add them later."
    return (f"Firewall: incoming connections blocked for {len(added)} exe{'s' if len(added) != 1 else ''}."
            if added else "Firewall: every exe already has a rule.")


class Cancelled(Exception):
    """Raised from the progress callback when the user cancels a copy."""


class ImportJob:
    """One import at a time, in a thread; status() is polled by the page."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._state = self._idle()

    @staticmethod
    def _idle() -> dict:
        return {"running": False, "key": "", "name": "", "phase": "", "done": 0, "total": 0,
                "lines": [], "result": None, "started": 0.0, "move": False}

    def status(self) -> dict:
        with self._lock:
            s = dict(self._state)
            s["lines"] = list(s["lines"][-8:])
            s["elapsed"] = time.time() - s["started"] if s["started"] else 0
            return s

    def start_folder(self, lib: Library, path: str, *, name: str = "", exe: str = "", move: bool = False,
                     skip=(), section: str = "") -> dict:
        """Import any game folder (folder_import): dropped on the window or chosen. With a section,
        the new game goes into it (the one open in the window)."""
        from . import folder_import

        src = Path(path)

        def work(progress, on_bytes):
            entry, report = folder_import.import_folder(lib, src, name=name, exe=exe, move=move, skip=list(skip),
                                                        progress=progress, on_bytes=on_bytes)
            if section:
                from . import organize

                try:
                    entry = organize.set_section(lib, entry.id, section)
                except LibraryError:
                    pass  # the section was removed meanwhile: the game shows in the first one
            return entry, report

        return self._launch(lib, f"folder:{src}", name or src.name, src, move, work)

    def start_work(self, lib: Library, key: str, name: str, src: Path, move: bool, work, verb: str = "Adding") -> dict:
        """Run any long game-folder job (work(progress, on_bytes) -> (game, report)) with this progress UI."""
        return self._launch(lib, key, name, src, move, work, verb)

    def _launch(self, lib: Library, key: str, name: str, src: Path, move: bool, work, verb: str = "Adding") -> dict:
        with self._lock:
            if self._state["running"]:
                return {"ok": False, "error": f"{self._state['name']} is still being added."}
            self._cancel.clear()
            self._state = {**self._idle(), "running": True, "key": key, "name": name, "phase": "check",
                           "started": time.time(), "move": move, "verb": verb}
        threading.Thread(target=self._run, args=(lib, work, move, src), daemon=True).start()
        return {"ok": True, "error": ""}

    def cancel(self) -> dict:
        with self._lock:
            if not self._state["running"]:
                return {"ok": False}
            if self._state["move"]:
                return {"ok": False, "error": "A move is a single rename and cannot be cancelled."}
        self._cancel.set()
        return {"ok": True}

    def _line(self, text: str) -> None:
        with self._lock:
            self._state["lines"].append(text.strip())
            del self._state["lines"][:-50]

    def _bytes(self, phase: str, done: int, total: int) -> None:
        if self._cancel.is_set():
            raise Cancelled()
        with self._lock:
            self._state.update(phase=phase, done=done, total=total)

    def _run(self, lib: Library, work, move: bool, src: Path) -> None:
        try:
            with self._lock:
                self._state["phase"] = "move" if move else "copy"
            entry, report = work(self._line, self._bytes)
            from . import gpu

            gpu.apply_game(lib, entry.id)  # High performance (or the game's choice) for its exes
            if self._state.get("verb", "Adding") == "Adding":
                report = list(report or []) + [firewall_note(lib, entry.id)]
            result = {"ok": True, "error": "", "id": entry.id, "name": entry.name, "report": report}
        except Cancelled:
            temp = lib.games_dir / (IMPORTING + src.name)
            try:
                if temp.exists():
                    remove_tree(temp)
                note = "the partial copy was removed"
            except OSError as error:
                note = f"remove the partial copy by hand: {temp} ({error})"
            result = {"ok": False, "cancelled": True, "error": f"Cancelled; {note}. The original was not changed."}
        except ERRORS as error:
            result = {"ok": False, "error": str(error)}
        except Exception as error:  # keep the window alive and show what happened
            result = {"ok": False, "error": f"Unexpected error: {error!r}"}
        with self._lock:
            self._state.update(running=False, phase="done", result=result)
