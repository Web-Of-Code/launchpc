"""Saves stay in the library on their own, before and after every play.

before_play: every known save folder is made a junction into games\\<Game>\\Saves\\
  (portable.relink_game): created when missing, so the first save lands in the library; moved
  in (verified copy, zip backup) when the game made a real folder there.
after_play: the same again (a game may have replaced a junction with a real folder), then the
  folders the game wrote to during the session that belong to it are added and linked too.

A folder belongs to the game when it is named after it (savefind's name rules), after one of
its Steam App IDs, or after its exe. Writes by anything else during the session (browsers,
chat apps, the launcher) never match, so they are never moved. Searched: Saved Games,
Documents (and My Games), AppData Local, LocalLow and Roaming, and Public Documents: folder
names NAME_DEPTH levels deep (listing only, noisy folders and junctions skipped), then file
times inside the folders that match.

Nothing here raises: a problem becomes a "warn" note, and the game still starts.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from ..engine import gog_saves
from . import portable, savefind, savesweep
from .library import Game, Library

NAME_DEPTH = 3   # Documents\My Games\<Game>, AppData\<Publisher>\<Game>, ...
FILE_DEPTH = 8
SLACK = 2.0  # seconds: file times are rounded on some file systems
ROOT_NAMES = ("SavedGames", "Documents", "LocalLow", "LocalAppData", "RoamingAppData")


def _note(level: str, game: Game, text: str) -> dict:
    return {"level": level, "game": game.name, "text": text}


def _notes(found: list[portable.Note]) -> list[dict]:
    return [{"level": n.level, "game": n.game, "text": n.text} for n in found if n.level != "ok"]


def _known(lib: Library, game: Game, folders: dict[str, Path]) -> set[str]:
    from . import saves

    return {str(l.path).lower() for l in saves.locations(lib, game, folders)}


def _add(lib: Library, game: Game, paths: list[Path], folders: dict[str, Path]) -> list[dict]:
    from . import saves

    out = []
    known = _known(lib, game, folders)
    gog = saves.as_gog_game(lib, game)
    for p in paths:
        if str(p).lower() in known:
            continue
        try:
            gog_saves.add_custom(gog, p, folders)
            known.add(str(p).lower())
        except gog_saves.SaveError as error:
            out.append(_note("warn", game, f"{p}: {error}"))
    return out


def before_play(lib: Library, game: Game, folders: dict[str, Path] | None = None) -> list[dict]:
    try:
        folders = gog_saves.known_folders() if folders is None else folders
        return _notes(portable.relink_game(lib, lib.get(game.id), folders, progress=lambda s: None))
    except Exception as error:  # never block a game over its saves
        return [_note("warn", game, f"Save check before play failed: {error}")]


# ---------------------------------------------------------------- after play

def roots(folders: dict[str, Path]) -> list[Path]:
    out = [folders[n] for n in ROOT_NAMES if n in folders]
    out.append(Path(os.environ.get("PUBLIC", r"C:\Users\Public"), "Documents"))
    seen, unique = set(), []
    for r in out:
        if r.is_dir() and str(r).lower() not in seen:
            seen.add(str(r).lower())
            unique.append(r)
    return unique


def matcher(lib: Library, game: Game):
    """A test for one folder name: does it belong to this game?"""
    install = lib.folder(game)
    keys = savefind.name_keys(game.name, install)
    sets = savefind.word_sets(game.name, install)
    ids = set(savesweep.steam_app_ids(game, install))
    exes = {savefind.compact(Path(t.exe).stem) for t in game.tasks if t.exe}
    exes = {e for e in exes if len(e) >= 3}

    def test(name: str) -> bool:
        if name in ids:
            return True
        if savefind.compact(name) in exes:
            return True
        return savefind.matches(name, keys, sets)
    return test


def _subdirs(path) -> list[os.DirEntry]:
    """Real subfolders from the folder listing alone (junctions and links left out, no extra calls)."""
    out = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False) and                             not e.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        out.append(e)
                except OSError:
                    continue
    except OSError:
        pass
    return out


def named_folders(root: Path, belongs) -> list[Path]:
    """Folders under root, NAME_DEPTH levels at most, that belong to the game (the shallowest one)."""
    out, stack = [], [(root, 0)]
    while stack:
        path, depth = stack.pop()
        for e in _subdirs(path):
            if belongs(e.name):
                out.append(Path(e.path))
            elif depth + 1 < NAME_DEPTH and not gog_saves.NOISY.match(e.name):
                stack.append((e.path, depth + 1))
    return out


def written_since(folder: Path, since: float) -> bool:
    """Any file in folder (FILE_DEPTH levels at most) changed since `since`."""
    stack = [(str(folder), 0)]
    while stack:
        path, depth = stack.pop()
        try:
            with os.scandir(path) as it:
                for e in it:
                    try:
                        if e.is_file(follow_symlinks=False):
                            if e.stat(follow_symlinks=False).st_mtime >= since - SLACK:
                                return True
                        elif depth + 1 < FILE_DEPTH and e.is_dir(follow_symlinks=False) and                                 not e.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            stack.append((e.path, depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def written_folders(lib: Library, game: Game, since: float, folders: dict[str, Path]) -> list[Path]:
    """Folders named after the game that it wrote to since `since`, outside the library."""
    belongs = matcher(lib, game)
    install = lib.folder(game)
    out = []
    for root in roots(folders):
        for folder in named_folders(root, belongs):
            if gog_saves.is_inside(folder, install) or gog_saves.is_inside(folder, lib.root):
                continue
            if written_since(folder, since):
                out.append(folder)
    return sorted(out, key=lambda p: str(p).lower())


def after_play(lib: Library, game: Game, since: float, folders: dict[str, Path] | None = None) -> list[dict]:
    try:
        folders = gog_saves.known_folders() if folders is None else folders
        game = lib.get(game.id)
        new = written_folders(lib, game, since, folders)
        notes = _add(lib, game, new, folders)
        return notes + _notes(portable.relink_game(lib, lib.get(game.id), folders, progress=lambda s: None))
    except Exception as error:
        return [_note("warn", game, f"Save check after play failed: {error}")]
