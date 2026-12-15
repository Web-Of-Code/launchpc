"""The library folder and its `library.json`.

Layout (the root can sit on any drive and be moved as a whole):
  <root>\\library.json         games, playtime, last played, sections
  <root>\\art\\                 covers
  <root>\\games\\<Game>\\        game files
  <root>\\games\\<Game>\\Saves\\  that game's saves

Every path stored in library.json is relative: game folders to the root, exes and working
folders to the game folder, save folders as GOG-style placeholders ({usersavedgames}/...,
{installdir}/...). Nothing absolute is ever written, so the folder works from any drive letter.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

LIBRARY_FILE = "library.json"
GAMES_DIR = "games"
ART_DIR = "art"
VERSION = 1


class LibraryError(Exception):
    """Raised when the library cannot be opened or a game cannot be found."""


def default_root() -> Path:
    """LAUNCHPC_LIBRARY, else the packaged exe's own folder, else %USERPROFILE%\\LaunchPC Library.

    The packaged LaunchPC.exe makes the folder it sits in the library, so the whole folder can
    be moved to any drive or PC. The last fallback is only for running from source.
    """
    if os.environ.get("LAUNCHPC_LIBRARY"):
        return Path(os.environ["LAUNCHPC_LIBRARY"])
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path.home() / "LaunchPC Library"


def replace_file(tmp: Path, dest: Path, tries: int = 40) -> None:
    """os.replace(tmp, dest), retried for up to 2 s.

    Windows refuses to replace a file while another thread or process has it open (the page
    reading library.json, a start-up thread reading settings); that lasts milliseconds.
    """
    for attempt in range(tries):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == tries - 1:
                Path(tmp).unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def read_text(path: Path, tries: int = 40) -> str:
    """Path.read_text, retried for up to 2 s while another thread is replacing the file."""
    for attempt in range(tries):
        try:
            return Path(path).read_text(encoding="utf-8")
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(0.05)
    raise AssertionError("unreachable")


def rel(path: str | Path) -> str:
    """A stored relative path: forward slashes, never absolute, never climbing out with '..'."""
    text = str(path).replace("\\", "/")
    pure = PurePosixPath(text)
    if pure.is_absolute() or Path(text).drive or ".." in pure.parts:
        raise LibraryError(f"Refusing to store a non-relative path: {path}")
    return "" if text in (".", "") else str(pure)


@dataclass
class Task:
    name: str
    exe: str          # relative to the game folder
    arguments: str    # raw command-line text, passed through unchanged
    working_dir: str  # relative to the game folder; "" is the game folder itself
    primary: bool = False


@dataclass
class Game:
    id: str           # "gog-<product id>" or "steam-<appid>"
    store: str        # "gog" or "steam"
    store_id: str
    name: str
    folder: str       # relative to the library root, e.g. "games/Quake III"
    tasks: list[Task]
    size: int = 0
    files: int = 0
    added: str = ""
    playtime: float = 0.0   # seconds
    last_played: str = ""   # ISO local time
    art: str = ""           # relative to the library root
    save_paths: list[str] = field(default_factory=list)  # placeholder form
    dlc: list[str] = field(default_factory=list)          # installed DLC names
    saves_fresh: str = ""   # when fresh-saves first ran for this game
    fresh_paths: list[str] = field(default_factory=list)  # save folders already started fresh
    favorite: bool = False
    hidden: bool = False
    collections: list[str] = field(default_factory=list)  # the user's own shelves
    launch_task: str = ""   # play task to start ("" = the primary one)
    extra_args: str = ""    # added after the task's own arguments
    # Game info (core/gameinfo.py), filled from Steam's or GOG's store when online.
    released: str = ""      # "YYYY-MM-DD", or "YYYY" when only the year is known
    description: str = ""   # short plain-text summary
    developers: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    info_source: str = ""   # "steam:<appid>" or "gog:<product id>" the info came from
    info_fetched: str = ""  # ISO local time of the last fetch
    saves_mode: str = ""    # "" (look for save folders), "game_folder" (saves stay in it), "none"
    gpu: str = ""           # "" (High performance), "power" (Power saving), "windows" (Let Windows decide)
    requirements: dict = field(default_factory=dict)  # Steam's {"source", "minimum", "recommended"} (pccheck)
    preset: str = ""        # graphics: "" (recommended level), "low".."ultra", "off" (game's own settings)
    display: str = ""       # display the game opens on: "" (game decides), "main", "\.\DISPLAYn" (core/display.py)
    section: str = ""       # the library section the game is shown in ("" = the first section)
    window: str = ""        # "" borderless fullscreen (core/fullscreen.py), "game" = the game's own choice
    no_virtual: bool = False  # virtual displays off the desktop while it runs (core/vdisplay.py)
    no_window_retry: int = 0  # seconds: no window by then -> end it, start it again once (core/play.py)

    @property
    def year(self) -> str:
        return self.released[:4]

    @classmethod
    def from_dict(cls, data: dict) -> Game:
        data = dict(data)
        data["tasks"] = [Task(**t) for t in data.get("tasks", [])]
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def primary_task(self) -> Task | None:
        return next((t for t in self.tasks if t.primary), self.tasks[0] if self.tasks else None)

    def matches(self, query: str) -> bool:
        q = query.strip().lower()
        return q in (self.id.lower(), self.store_id.lower()) or q in self.name.lower()


class Library:
    def __init__(self, root: Path, games: list[Game], sections: list[str] | None = None):
        self.root = Path(root)
        self.games = games
        self.sections = list(sections or [])  # ordered section names; empty = no sections

    # ------------------------------------------------------------ open / save

    @property
    def file(self) -> Path:
        return self.root / LIBRARY_FILE

    @classmethod
    def open(cls, root: Path | None = None, *, create: bool = False) -> Library:
        root = Path(root or default_root())
        file = root / LIBRARY_FILE
        if not file.is_file():
            if not create:
                raise LibraryError(f"No library at {root}. Run `launchpc init` or `launchpc add` first.")
            lib = cls(root, [])
            for sub in (GAMES_DIR, ART_DIR):
                (root / sub).mkdir(parents=True, exist_ok=True)
            lib.save()
            return lib
        try:
            data = json.loads(read_text(file))
        except (OSError, ValueError) as error:
            raise LibraryError(f"Cannot read {file}: {error}") from error
        sections = [s for s in data.get("sections", []) if isinstance(s, str) and s.strip()]
        return cls(root, [Game.from_dict(g) for g in data.get("games", [])], sections)

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        data = {"version": VERSION}
        if self.sections:  # written only when used, so a library without sections stays as it was
            data["sections"] = list(self.sections)
        data["games"] = [asdict(g) for g in sorted(self.games, key=lambda g: g.name.lower())]
        # Own temp file per writer: two threads saving at once must not share one (Windows refuses).
        tmp = self.file.with_name(f"{LIBRARY_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        replace_file(tmp, self.file)

    def update(self, game_id: str, change: Callable[[Game], None]) -> Game:
        """Re-read library.json, apply change to one game, write it back.

        Re-reading first keeps edits from another LaunchPC process (a second game running).
        """
        fresh = Library.open(self.root)
        game = fresh.get(game_id)
        change(game)
        fresh.save()
        self.games, self.sections = fresh.games, fresh.sections
        return game

    def update_library(self, change: Callable[[Library], None]) -> Library:
        """Re-read library.json, apply a library-wide change (sections and games), write it back."""
        fresh = Library.open(self.root)
        change(fresh)
        fresh.save()
        self.games, self.sections = fresh.games, fresh.sections
        return self

    def section_of(self, game: Game) -> str:
        """The section a game is shown in: its own when it names a known one, else the first.

        "" when the library has no sections.
        """
        if not self.sections:
            return ""
        wanted = game.section.lower()
        return next((s for s in self.sections if s.lower() == wanted), self.sections[0])

    # ------------------------------------------------------------ games

    @property
    def games_dir(self) -> Path:
        return self.root / GAMES_DIR

    def get(self, game_id: str) -> Game:
        for g in self.games:
            if g.id == game_id:
                return g
        raise LibraryError(f"{game_id} is not in the library.")

    def find(self, query: str) -> Game:
        q = query.strip().lower()
        # The ID, the store ID, then the exact name ("Hollow Knight" is not also "Hollow Knight - Silksong").
        exact = ([g for g in self.games if q in (g.id.lower(), g.store_id.lower())]
                 or [g for g in self.games if g.name.strip().lower() == q])
        hits = exact or [g for g in self.games if g.matches(query)]
        if len(hits) > 1:  # "quake ii" should pick "Quake II RTX" over "Quake III Gold"
            word = re.compile(r"(?<!\w)" + re.escape(query.strip().lower()) + r"(?!\w)")
            hits = [g for g in hits if word.search(g.name.lower())] or hits
        if not hits:
            raise LibraryError(f"No game in the library matches '{query}'. Try `launchpc list`.")
        if len(hits) > 1:
            names = ", ".join(f"{g.name} ({g.id})" for g in hits[:8])
            raise LibraryError(f"'{query}' matches several games: {names}. Use the ID.")
        return hits[0]

    def by_store(self, store: str, store_id: str) -> Game | None:
        return next((g for g in self.games if g.store == store and g.store_id == store_id), None)

    def folder(self, game: Game) -> Path:
        return self.root / Path(game.folder)

    def exe(self, game: Game, task: Task) -> Path:
        return self.folder(game) / Path(task.exe)

    def working_dir(self, game: Game, task: Task) -> Path:
        return self.folder(game) / Path(task.working_dir) if task.working_dir else self.folder(game)


def find_task(game: Game, name: str | None) -> Task:
    if not name:
        if game.primary_task is None:
            raise LibraryError(f"{game.name} has no launch task.")
        return game.primary_task
    hits = [t for t in game.tasks if name.strip().lower() in t.name.lower()]
    if len(hits) != 1:
        names = ", ".join(t.name for t in game.tasks) or "none"
        raise LibraryError(f"'{name}' matches {len(hits)} tasks of {game.name}. Tasks: {names}.")
    return hits[0]


def format_size(size: int) -> str:
    return f"{size / 1024**3:.1f} GB" if size >= 1024**3 else f"{size / 1024**2:.0f} MB"


def format_playtime(seconds: float) -> str:
    if seconds <= 0:
        return "Not played"
    minutes = int(seconds // 60)
    if minutes == 0:
        return "< 1 min"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"
