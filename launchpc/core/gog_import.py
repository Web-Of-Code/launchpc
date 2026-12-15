"""Copy an installed GOG game into the library.

Steps, each safe to stop after:
  1. checks   the game is closed, not already in the library, the target is free, room on disk
  2. copy     into games\\.importing-<Game> with `gog_move.copy_verified` (hash while copying,
              then re-read and compare); renamed to games\\<Game> only once verified
  3. record   the game goes into library.json (relative paths only)
  4. saves    its save folders are linked into games\\<Game>\\Saves\\ (gog_saves)

The original install is only read: it stays where it is, still registered with GOG. Deleting
it is the user's call, outside this step. A save junction that already pointed into the
original's Saves\\ is repointed at the library copy, so both installs then share those saves.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from ..engine import gog_library, gog_saves, launch
from ..engine.gog_library import GogGame
from ..engine.gog_move import copy_verified, folder_size, remove_tree

from . import moves, saves
from .library import Game, Library, LibraryError, Task, rel

IMPORTING = ".importing-"
HEADROOM = 1024 ** 3


def candidates(lib: Library) -> list[tuple[GogGame, Game | None]]:
    """Installed GOG games, each with its library entry if already imported."""
    return [(g, lib.by_store("gog", g.game_id)) for g in gog_library.installed_games()]


def preflight(lib: Library, game: GogGame, dst: Path, *, move: bool = False) -> list[str]:
    problems = []
    existing = lib.by_store("gog", game.game_id)
    if existing:
        problems.append(f"{game.name} is already in the library ({existing.folder}).")
    if gog_saves.is_inside(lib.root, game.install_dir) or gog_saves.is_inside(game.install_dir, lib.root):
        problems.append(f"The library {lib.root} and the game folder {game.install_dir} overlap.")
    if dst.exists():
        problems.append(f"{dst} already exists. Rename or remove it first.")
    if not game.tasks:
        problems.append(f"{game.name} has no launch task in its .info file.")
    for task in game.tasks:
        if not gog_saves.is_inside(task.exe, game.install_dir):
            problems.append(f"Task '{task.name}' runs {task.exe}, outside the game folder.")
    if launch.game_pids(game.install_dir):
        problems.append(f"{game.name} is running. Close it first.")
    if move:
        problems += moves.check(game.install_dir, dst)
    if not problems and not move:
        needed, _ = folder_size(game.install_dir)
        free = shutil.disk_usage(lib.root.anchor or lib.root).free
        if free < needed + HEADROOM:
            problems.append(f"{lib.root.anchor} has {free / 1024**3:.1f} GB free; the game needs "
                            f"{needed / 1024**3:.1f} GB plus 1 GB headroom.")
    return problems


def _tasks(game: GogGame) -> list[Task]:
    src = game.install_dir
    return [Task(t.name, rel(os.path.relpath(t.exe, src)), t.arguments,
                 rel(os.path.relpath(t.working_dir, src)) if t.working_dir != src else "",
                 t.primary)
            for t in game.tasks]


def _save_paths(game: GogGame) -> list[str]:
    folders = gog_saves.known_folders()
    out = []
    for raw, source in gog_saves.declared_paths(game):
        if source == "added by you":
            continue  # lives in Saves\launchpc-saves.json, which is copied with the game
        text = saves.portable(raw, game.install_dir, folders)
        if text and text not in out:
            out.append(text)
    return out


def import_game(lib: Library, query: str, progress=print, *, move: bool = False,
                on_bytes=None, exclude=None) -> tuple[Game, list[str]]:
    """Copy (or, with move, rename) an installed GOG game into the library.

    Returns its entry and report lines. Move mode leaves GOG's registry alone, disables the
    uninstaller and links no saves (fresh start; see moves.py).
    """
    return import_from(lib, gog_library.find_game(query), progress, move=move, on_bytes=on_bytes,
                       exclude=exclude)


def import_from(lib: Library, game: GogGame, progress=print, *, move: bool = False,
                on_bytes=None, exclude=None, manifest: dict | None = None) -> tuple[Game, list[str]]:
    """Import a GOG game read from its folder (installed, or a dropped folder with .info files).

    exclude: relative paths left out of the copy (slim.exclusions); ignored for move.
    """
    dst = lib.games_dir / game.install_dir.name
    problems = preflight(lib, game, dst, move=move)
    if problems:
        raise LibraryError("Cannot add:\n  " + "\n  ".join(problems))
    save_paths = _save_paths(game)  # read GOG's data while the game is still where GOG put it
    tasks = _tasks(game)

    lib.games_dir.mkdir(parents=True, exist_ok=True)
    report: list[str] = []
    if move:
        progress(f"Moving {game.name} from {game.install_dir}")
        disabled = moves.move_in(f"gog-{game.game_id}", game.install_dir, dst)
        report.append(f"moved (renamed) into {dst}; GOG Galaxy will show it as missing")
        report.append("uninstaller disabled: "
                      + (", ".join(f"{n} -> {n}.disabled" for n in disabled) or "none found"))
        size, files = folder_size(dst)
    else:
        temp = lib.games_dir / (IMPORTING + game.install_dir.name)
        if temp.exists():
            progress(f"Removing a partial copy from an interrupted import: {temp}")
            remove_tree(temp)
        progress(f"Copying {game.name} from {game.install_dir}")
        files = copy_verified(game.install_dir, temp, progress, on_bytes, exclude, manifest)
        if exclude:
            report.append(f"left out {len(exclude)} installer/log/symbol item(s); the original folder still has them")
        os.rename(temp, dst)
        size, _ = folder_size(dst)

    entry = Game(
        id=f"gog-{game.game_id}", store="gog", store_id=game.game_id, name=game.name,
        folder=rel(dst.relative_to(lib.root)), tasks=tasks, size=size, files=files,
        added=time.strftime("%Y-%m-%dT%H:%M:%S"), save_paths=save_paths,
        dlc=[d.name for d in game.dlc if d.installed],
    )
    fresh = Library.open(lib.root)
    fresh.games.append(entry)
    fresh.save()
    lib.games = fresh.games
    progress(f"Added to {lib.file}")
    from . import art
    art_lines = art.import_gog_art(lib, entry, source_dir=None if move else game.install_dir)
    entry = lib.get(entry.id)
    report.append("artwork: " + ("; ".join(art_lines) if art_lines else "none found locally "
                                 "(add with `launchpc art set <game> <image>`)"))
    if move:
        entry = saves.adopt_table(lib, entry)
        save_paths = entry.save_paths
        report.append(f"save folders recorded: {', '.join(save_paths) or 'none known yet'} "
                      "(linked by the save-folder step)")
        return entry, report

    if not entry.save_paths and not gog_saves.custom_paths(dst):
        return entry, report + ["saves: no save folder is known for this game. After playing, "
                                "run `launchpc saves <game> --add <folder>` to link it."]
    return entry, report + [f"saves: {line}" for line in
                            saves.link_all(lib, entry, old_root=game.install_dir, progress=progress)]
