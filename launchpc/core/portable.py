"""Make the library work wherever it is: relink saves, and move the whole library.

relink: run at every start. For each game's known save folder (library.json `save_paths` and
  `Saves\\launchpc-saves.json`), resolved for the current Windows user:
    - missing           -> a junction is created pointing into games\\<Game>\\Saves\\
    - a junction to the right place -> nothing to do
    - a junction to a folder that is gone (old drive letter) or to the same game's Saves\\
      in another copy of the library -> repointed here
    - a real folder     -> moved in with `gog_saves.link` (verified copy + zip backup), unless
      the library already holds saves there too: then it is reported, never merged

move_library: copies the whole library folder with `copy_verified`, renames the copy into
  place, relinks saves to it and leaves a MOVED.txt in the old folder. The old folder is never
  deleted here.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..engine import gog_saves, launch
from ..engine.gog_move import copy_verified, folder_size, remove_tree
from ..engine.gog_saves import SaveError, junction_target

from . import saves
from .library import Library, LibraryError

MOVED_FILE = "MOVED.txt"
MOVING = ".launchpc-moving-"


@dataclass(frozen=True)
class Note:
    level: str  # "ok", "fixed", "warn"
    game: str
    text: str


def moved_notice(lib: Library) -> str:
    file = lib.root / MOVED_FILE
    return file.read_text(encoding="utf-8").strip() if file.is_file() else ""


def _tail(path: Path, marker: str) -> str:
    """The part of path from `games\\` on, lowercased: the same in every copy of the library."""
    parts = [p.lower() for p in path.parts]
    return "\\".join(parts[parts.index(marker):]) if marker in parts else ""


def relink(lib: Library, progress=print) -> list[Note]:
    notes: list[Note] = []
    stale = moved_notice(lib)
    if stale:
        return [Note("warn", "", "This copy of the library was moved: " + stale.splitlines()[0])]
    folders = gog_saves.known_folders()
    for game in lib.games:
        folder = lib.folder(game)
        if not folder.is_dir():
            notes.append(Note("warn", game.name, f"game folder missing: {folder}"))
            continue
        notes += relink_game(lib, game, folders, progress)
    return notes


def relink_game(lib: Library, game, folders: dict[str, Path] | None = None, progress=print) -> list[Note]:
    """relink for one game whose folder exists (also run before every play, core.autosaves)."""
    folders = gog_saves.known_folders() if folders is None else folders
    locs = [l for l in saves.locations(lib, game, folders) if l.target != l.path]
    if not locs:
        return []
    if launch.game_pids(lib.folder(game)):
        return [Note("warn", game.name, "running; saves not checked")]
    notes = []
    for loc in locs:
        try:
            notes.append(_relink_one(lib, game, loc, progress))
        except (OSError, SaveError) as error:
            notes.append(Note("warn", game.name, f"{loc.path}: {error}"))
    return notes


def _relink_one(lib: Library, game, loc, progress) -> Note:
    status = loc.status
    if status == "linked":
        if not gog_saves.points_by_letter(loc.path):
            return Note("ok", game.name, f"{loc.path} linked")
        os.rmdir(loc.path)  # the junction only
        gog_saves.make_junction(loc.path, loc.target)
        return Note("fixed", game.name, f"{loc.path} now linked by drive ID, not drive letter")
    pointed = junction_target(loc.path)
    if pointed is not None:
        same_game = _tail(pointed, "games") and _tail(pointed, "games") == _tail(loc.target, "games")
        if not pointed.exists() or same_game:
            loc.target.mkdir(parents=True, exist_ok=True)
            os.rmdir(loc.path)  # the junction only
            gog_saves.make_junction(loc.path, loc.target)
            return Note("fixed", game.name, f"{loc.path} repointed from {pointed}")
        return Note("warn", game.name, f"{loc.path} is a junction to {pointed}; left alone")
    if not loc.path.exists():
        loc.target.mkdir(parents=True, exist_ok=True)
        gog_saves.make_junction(loc.path, loc.target)
        return Note("fixed", game.name, f"{loc.path} created, linked into the library")
    # A real folder: the game ran here before the link existed.
    if gog_saves.folder_has_files(loc.path) and gog_saves.folder_has_files(loc.target):
        return Note("warn", game.name, f"saves both in {loc.path} and {loc.target}; merge by hand")
    line = gog_saves.link(saves.as_gog_game(lib, game), loc, progress)
    return Note("fixed", game.name, line)


# ---------------------------------------------------------------- move

def plan_move(lib: Library, dest: Path) -> list[str]:
    dest = Path(os.path.abspath(dest))
    problems = []
    if moved_notice(lib):
        problems.append("This library was already moved (MOVED.txt).")
    if dest.exists():
        problems.append(f"{dest} already exists. Pick a new folder.")
    if gog_saves.is_inside(dest, lib.root) or gog_saves.is_inside(lib.root, dest):
        problems.append("The new folder and the library overlap.")
    anchor = Path(dest.anchor)
    if not anchor.exists():
        problems.append(f"Drive {anchor} does not exist.")
    running = [g.name for g in lib.games if lib.folder(g).is_dir() and launch.game_pids(lib.folder(g))]
    if running:
        problems.append("Close these games first: " + ", ".join(running))
    if not problems:
        needed, _ = folder_size(lib.root)
        free = shutil.disk_usage(anchor).free
        if free < needed + 1024 ** 3:
            problems.append(f"{anchor} has {free / 1024**3:.1f} GB free; the library needs "
                            f"{needed / 1024**3:.1f} GB plus 1 GB headroom.")
    return problems


def move_library(lib: Library, dest: Path, progress=print) -> tuple[Library, list[Note]]:
    """Verified copy of the library to dest, then relink saves there. The old folder stays."""
    dest = Path(os.path.abspath(dest))
    problems = plan_move(lib, dest)
    if problems:
        raise LibraryError("Cannot move the library:\n  " + "\n  ".join(problems))
    temp = dest.parent / (MOVING + dest.name)
    if temp.exists():
        progress(f"Removing a partial copy from an interrupted move: {temp}")
        remove_tree(temp)
    temp.parent.mkdir(parents=True, exist_ok=True)
    progress(f"Copying the library {lib.root} -> {dest}")
    copy_verified(lib.root, temp, progress)
    os.rename(temp, dest)
    new = Library.open(dest)
    notes = relink(new, progress)
    (lib.root / MOVED_FILE).write_text(
        f"Moved to {dest} (verified copy).\n"
        "Saves now link to the new folder. Play from there. This old folder can be deleted once "
        "you have checked the new one; LaunchPC never deletes it for you.\n", encoding="utf-8")
    return new, notes
