"""Save-like folders on this PC that no game in the library claims.

`find-saves --unclaimed` uses this to show saves that would stay outside every library: a game
added before it first saved, a game that is not in the library, or a folder no search recognises.
Nothing is changed.

Claimed: a folder that any game's save search finds (`savesweep.candidates`, offline), or one
inside such a folder. A junction is already linked into some library and never listed.

Looked at:
  - Saved Games, Documents\\My Games: each folder holding files.
  - Documents, AppData\\Local, LocalLow, Roaming: each folder that looks like saves (a "Saved",
    "SaveGames"... folder or save files such as *.sav within four levels).
  - A folder that holds linked or claimed folders (a publisher folder such as "Rockstar Games")
    is not listed itself; its other subfolders are looked at one by one.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from ..engine import gog_saves
from . import savefind, saves, savesweep
from .library import Library

# Not "profiles": apps keep those too (NordVPN, DroidDeck), and a game's profile folder holds a
# "savegames" folder or save files anyway.
SAVE_DIRS = re.compile(r"^(saved|saves?|savegames?|save ?data|saved ?games?|savedata|gamesaves?)$", re.I)
SAVE_FILES = re.compile(r"\.(sav|save|savegame|sl2|sl3)$", re.I)
WALK_LIMIT = 3000  # entries looked at per folder when deciding if it looks like saves


@dataclass(frozen=True)
class Unclaimed:
    path: Path
    placeholder: str
    files: int
    size: int
    newest: float
    kind: str  # "folder" or "not linked, recorded for <game>"


# ---------------------------------------------------------------- libraries

def find_libraries(own: Library) -> list[Library]:
    """The libraries searched: this one."""
    return [own]


# ---------------------------------------------------------------- claimed

def claimed_paths(libraries: list[Library], folders: dict[str, Path]) -> list[Path]:
    out = []
    for lib in libraries:
        for g in lib.games:
            try:
                r = savesweep.candidates(lib, g, online=False, folders=folders)
            except OSError:
                continue
            out += [Path(f["path"]) for f in r["found"] if not f["inside"]]
    return out


def recorded_unlinked(libraries: list[Library], folders: dict[str, Path]) -> dict[str, tuple[Path, str]]:
    """Save folders a game has recorded that are still outside its library: {key: (path, game name)}."""
    out = {}
    for lib in libraries:
        for g in lib.games:
            try:
                locs = saves.locations(lib, g, folders)
            except OSError:
                continue
            for loc in locs:
                if loc.status not in ("linked", "in game folder") and loc.path.exists():
                    out.setdefault(_key(loc.path), (loc.path, g.name))
    return out


def _key(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _is_claimed(p: Path, claimed: set[str]) -> bool:
    k = _key(p)
    return any(k == c or k.startswith(c + os.sep) for c in claimed)


def _holds_claimed(p: Path, claimed: set[str]) -> bool:
    k = _key(p) + os.sep
    return any(c.startswith(k) for c in claimed)


# ---------------------------------------------------------------- folders

def _is_link(p: Path) -> bool:
    return gog_saves.junction_target(p) is not None or p.is_symlink()


def _subdirs(p: Path) -> list[Path]:
    return savefind.subdirs(p)


def looks_like_saves(folder: Path) -> bool:
    """A "Saved"/"SaveGames"... folder or a save file within four levels (links not followed)."""
    seen = 0
    base = len(folder.parts)
    for here, dirs, files in os.walk(folder):
        depth = len(Path(here).parts) - base
        dirs[:] = [d for d in dirs if not _is_link(Path(here, d))]
        if any(SAVE_DIRS.match(d) for d in dirs) or any(SAVE_FILES.search(f) for f in files):
            return True
        seen += len(dirs) + len(files)
        if seen > WALK_LIMIT or depth >= 3:
            dirs[:] = []
    return False


def _stats(p: Path) -> tuple[int, int, float]:
    files = size = 0
    newest = 0.0
    for here, dirs, names in os.walk(p):
        dirs[:] = [d for d in dirs if not _is_link(Path(here, d))]
        for n in names:
            try:
                st = Path(here, n).stat()
            except OSError:
                continue
            files += 1
            size += st.st_size
            newest = max(newest, st.st_mtime)
    return files, size, newest


def _roots(folders: dict[str, Path]) -> list[tuple[Path, bool]]:
    """(root, every folder counts) pairs: Saved Games and My Games hold only game folders."""
    out = []
    if "SavedGames" in folders:
        out.append((folders["SavedGames"], True))
    if "Documents" in folders:
        out += [(folders["Documents"] / "My Games", True), (folders["Documents"], False)]
    for name in ("LocalAppData", "LocalLow", "RoamingAppData"):
        if name in folders:
            out.append((folders[name], False))
    return [(p, every) for p, every in out if p.is_dir()]


def _skip(name: str) -> bool:
    return bool(savefind.SKIP.match(name) or gog_saves.NOISY.match(name)) or name.lower() == "my games"


def find(libraries: list[Library], folders: dict[str, Path] | None = None) -> list[Unclaimed]:
    with savefind.shared_listings():  # 70+ games search the same folders: list each once
        return _find(libraries, gog_saves.known_folders() if folders is None else folders)


def _find(libraries: list[Library], folders: dict[str, Path]) -> list[Unclaimed]:
    claimed = {_key(p) for p in claimed_paths(libraries, folders)}
    recorded = recorded_unlinked(libraries, folders)
    found: dict[str, tuple[Path, str]] = {}

    def consider(p: Path, every: bool, kind: str = "folder") -> None:
        if _is_link(p) or _is_claimed(p, claimed):
            return
        if _holds_claimed(p, claimed) or any(_is_link(c) for c in _subdirs(p)):
            for c in _subdirs(p):  # a publisher folder: look at its other folders one by one
                consider(c, every, kind)
            return
        if every or looks_like_saves(p):
            found.setdefault(_key(p), (p, kind))

    for root, every in _roots(folders):
        for d in _subdirs(root):
            if not _skip(d.name):
                consider(d, every)

    for key, (p, name) in recorded.items():  # recorded for a game but not linked: listed wherever it is
        found[key] = (p, f"not linked, recorded for {name}")
    out = []
    for p, kind in found.values():
        files, size, newest = _stats(p)
        if files:
            out.append(Unclaimed(p, gog_saves._portable(p, folders), files, size, newest, kind))
    return sorted(out, key=lambda u: str(u.path).lower())
