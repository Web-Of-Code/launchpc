"""Per-game choices and taking a game out of the library.

Options kept in library.json per game: favorite, hidden, collections (names), launch_task (the
play task to start; "" = the primary one), extra_args (added after the task's own arguments) and
section (one of the library's sections; "" = the first one).

Sections: library.json keeps an ordered list of section names. With none, the app shows every
game as before; with some, the window shows one section at a time. A game whose section is empty
or not in the list is shown in the first section.

Remove from library, three ways; every one first puts linked save folders back where the game
expects them (outside the library), so saves survive:
  move_back  a game that was moved in (Move mode): rename it back to where it came from (moves.py).
  move_out   move the game folder to a folder the user picks (rename on one drive, verified copy
             then removal across drives).
  delete     delete the game folder for good (the page asks twice). A save backup is made first
             when a backup folder is reachable.
The entry, its artwork and its file check go; play history stays. Files held by Free up space must
be put back or deleted first.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..engine import gog_saves, launch
from ..engine.gog_move import copy_verified, folder_size, remove_tree
from . import moves, saves, slim
from .library import Game, Library, LibraryError, format_size

OPTIONS = ("favorite", "hidden", "collections", "launch_task", "extra_args", "section")
MOVING = ".launchpc-moving-"


class Cancelled(Exception):
    pass


def clean_collections(names) -> list[str]:
    out = []
    for n in names or []:
        n = " ".join(str(n).split())[:40]
        if n and n.lower() not in {o.lower() for o in out}:
            out.append(n)
    return out[:20]


def set_options(lib: Library, game_id: str, changes: dict) -> Game:
    bad = set(changes) - set(OPTIONS)
    if bad:
        raise LibraryError(f"Unknown option(s): {', '.join(sorted(bad))}.")
    game = lib.get(game_id)
    if "launch_task" in changes and changes["launch_task"]:
        if changes["launch_task"] not in [t.name for t in game.tasks]:
            raise LibraryError(f"{game.name} has no launch task called {changes['launch_task']!r}.")
    if "section" in changes:
        changes = dict(changes, section=_known_section(lib, changes["section"]))

    def apply(g: Game) -> None:
        if "favorite" in changes:
            g.favorite = bool(changes["favorite"])
        if "hidden" in changes:
            g.hidden = bool(changes["hidden"])
        if "collections" in changes:
            g.collections = clean_collections(changes["collections"])
        if "launch_task" in changes:
            g.launch_task = str(changes["launch_task"] or "")
        if "extra_args" in changes:
            g.extra_args = " ".join(str(changes["extra_args"] or "").split())[:300]
        if "section" in changes:
            g.section = changes["section"]

    return lib.update(game_id, apply)


def collections(lib: Library) -> list[str]:
    seen: dict[str, str] = {}
    for g in lib.games:
        for c in g.collections:
            seen.setdefault(c.lower(), c)
    return sorted(seen.values(), key=str.lower)


# ---------------------------------------------------------------- sections

def clean_section(name) -> str:
    return " ".join(str(name or "").split())[:40]


def _known_section(lib: Library, name) -> str:
    """The stored spelling of an existing section, or "" for none; anything else is an error."""
    name = clean_section(name)
    if not name:
        return ""
    hit = next((s for s in lib.sections if s.lower() == name.lower()), None)
    if hit is None:
        names = ", ".join(lib.sections) or "none yet"
        raise LibraryError(f"There is no section called {name!r}. Sections: {names}.")
    return hit


def sections(lib: Library) -> list[dict]:
    """Each section in order with how many games it shows."""
    counts = {s: 0 for s in lib.sections}
    for g in lib.games:
        if lib.sections:
            counts[lib.section_of(g)] += 1
    return [{"name": s, "games": counts[s]} for s in lib.sections]


def add_section(lib: Library, name) -> str:
    name = clean_section(name)
    if not name:
        raise LibraryError("A section needs a name.")

    def change(fresh: Library) -> None:
        if any(s.lower() == name.lower() for s in fresh.sections):
            raise LibraryError(f"There is already a section called {name!r}.")
        if len(fresh.sections) >= 12:
            raise LibraryError("A library can have at most 12 sections.")
        fresh.sections.append(name)

    lib.update_library(change)
    return name


def rename_section(lib: Library, old, new) -> str:
    new = clean_section(new)
    if not new:
        raise LibraryError("A section needs a name.")

    def change(fresh: Library) -> None:
        current = _known_section(fresh, old)
        if not current:
            raise LibraryError("Name the section to rename.")
        if new.lower() != current.lower() and any(s.lower() == new.lower() for s in fresh.sections):
            raise LibraryError(f"There is already a section called {new!r}.")
        fresh.sections[fresh.sections.index(current)] = new
        for g in fresh.games:
            if g.section.lower() == current.lower():
                g.section = new

    lib.update_library(change)
    return new


def remove_section(lib: Library, name) -> tuple[str, int]:
    """Remove a section; its games go back to the first remaining section (their field is cleared)."""
    moved, removed = [], []

    def change(fresh: Library) -> None:
        current = _known_section(fresh, name)
        if not current:
            raise LibraryError("Name the section to remove.")
        removed.append(current)
        fresh.sections.remove(current)
        for g in fresh.games:
            if g.section.lower() == current.lower():
                g.section = ""
                moved.append(g.id)

    lib.update_library(change)
    return removed[0], len(moved)


def order_sections(lib: Library, names) -> list[str]:
    """Put the sections in a new order; names must be exactly the existing sections."""
    def change(fresh: Library) -> None:
        wanted = [_known_section(fresh, n) for n in names]
        if sorted(s.lower() for s in wanted) != sorted(s.lower() for s in fresh.sections):
            raise LibraryError("Give every section once to change their order.")
        fresh.sections = wanted

    lib.update_library(change)
    return lib.sections


def set_section(lib: Library, game_id: str, name) -> Game:
    return set_options(lib, game_id, {"section": name})


# ---------------------------------------------------------------- removing

def _check(lib: Library, game: Game) -> Path:
    folder = lib.folder(game)
    if launch.game_pids(folder):
        raise LibraryError(f"{game.name} is running. Close it first.")
    if slim.status(lib, game)["held"]:
        raise LibraryError(f"{game.name} has files held by Free up space. Put them back or delete them first.")
    return folder


def unlink_saves(lib: Library, game: Game, progress=print) -> list[str]:
    """Put every linked save folder back at the path the game uses (outside the library)."""
    gog = saves.as_gog_game(lib, game)
    lines = []
    for loc in saves.locations(lib, game):
        if loc.status == "linked":
            lines.append("saves back at " + gog_saves.unlink(gog, loc, progress).split("->")[-1].strip())
    return lines


def _forget(lib: Library, game: Game) -> None:
    from . import health

    fresh = Library.open(lib.root)
    fresh.games = [g for g in fresh.games if g.id != game.id]
    fresh.save()
    lib.games = fresh.games
    shutil.rmtree(lib.root / "art" / game.id, ignore_errors=True)
    try:
        health.manifest_path(lib, game).unlink()
    except OSError:
        pass


def removal_plan(lib: Library, game: Game) -> dict:
    """What the page shows before removing: size, linked saves, saves inside the folder, move-back."""
    folder = lib.folder(game)
    size, files = folder_size(folder) if folder.is_dir() else (0, 0)
    locs = saves.locations(lib, game)
    record = moves._load().get(os.path.abspath(folder).lower())
    return {"size": format_size(size), "files": files, "folder": str(folder),
            "linked": [str(l.path) for l in locs if l.status == "linked"],
            "inside": [str(l.path) for l in locs if l.status == "in game folder"] + (
                [str(folder / "Saves")] if (folder / "Saves").is_dir() and not locs else []),
            "move_back": record["origin"] if record and not Path(record["origin"]).exists() else "",
            "held": slim.status(lib, game)["held"]}


def move_back(lib: Library, game: Game, progress=print) -> tuple[Game, list[str]]:
    _check(lib, game)
    report = unlink_saves(lib, game, progress)
    origin = moves.move_back(lib, game)
    from . import health

    try:
        health.manifest_path(lib, game).unlink()
    except OSError:
        pass
    return game, [f"moved back to {origin}"] + report


def move_out(lib: Library, game: Game, dest_parent: Path, progress=print, on_bytes=None) -> tuple[Game, list[str]]:
    folder = _check(lib, game)
    dest_parent = Path(dest_parent)
    dest = dest_parent / folder.name
    if gog_saves.is_inside(dest, lib.root):
        raise LibraryError("Pick a folder outside the library.")
    if dest.exists():
        raise LibraryError(f"{dest} already exists. Pick another folder.")
    same = moves.same_volume(folder, dest_parent)
    if not same:
        need, _ = folder_size(folder)
        if shutil.disk_usage(dest_parent).free < need + 1024 ** 3:
            raise LibraryError(f"{dest_parent} does not have room for {format_size(need)} plus 1 GB.")
    report = unlink_saves(lib, game, progress)
    if same:
        os.rename(folder, dest)
        report.insert(0, f"moved to {dest}")
    else:
        temp = dest_parent / (MOVING + folder.name)
        if temp.exists():
            remove_tree(temp)
        try:
            files = copy_verified(folder, temp, progress, on_bytes)
        except BaseException:
            if temp.exists():
                remove_tree(temp)  # cancelled or failed: nothing half-copied stays behind
            raise
        os.rename(temp, dest)
        remove_tree(folder)
        report.insert(0, f"copied and verified {files} files to {dest}, then removed them from the library")
    _forget(lib, game)
    return game, report


def delete(lib: Library, game: Game, progress=print) -> tuple[Game, list[str]]:
    from . import backup

    folder = _check(lib, game)
    report = []
    try:
        if backup.backup_dir() and backup.backup_dir().is_dir():
            r = backup.create(lib, progress=lambda s: None)
            report.append(f"save backup first: {r.path.name}")
    except (LibraryError, OSError) as error:
        report.append(f"no save backup could be made ({error})")
    report += unlink_saves(lib, game, progress)
    size, _ = folder_size(folder) if folder.is_dir() else (0, 0)
    if folder.is_dir():
        remove_tree(folder)
    _forget(lib, game)
    report.insert(0, f"deleted {format_size(size)} ({folder})")
    return game, report
