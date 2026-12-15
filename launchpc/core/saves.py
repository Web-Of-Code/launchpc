"""Saves for library games, kept in `games\\<Game>\\Saves\\` behind directory junctions.

Save folders come from library.json (`save_paths`, placeholder form, recorded at import) plus
`Saves\\launchpc-saves.json` inside the game folder (paths the user added). Neither needs the
GOG registry, so this works on a PC where GOG was never installed. Linking itself is
`engine.gog_saves.link`: verified copy, zip backup, then a junction at the old path.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..engine import gog_saves
from ..engine.gog_library import GogGame
from ..engine.gog_saves import SaveError, SaveLocation, junction_target

from .library import Game, Library


def portable(raw: str, install_dir: Path, folders: dict[str, Path]) -> str | None:
    """A declared save path in portable placeholder form, or None if it cannot be resolved."""
    path = gog_saves.resolve(raw, install_dir, folders)
    if path is None:
        return None
    if gog_saves.is_inside(path, install_dir):
        rest = os.path.relpath(path, install_dir).replace("\\", "/")
        return "{installdir}" if rest == "." else "{installdir}/" + rest
    text = gog_saves._portable(path, folders)
    return text if text.startswith("{") else None  # never store an absolute path


def as_gog_game(lib: Library, game: Game) -> GogGame:
    return GogGame(game.store_id, game.name, lib.folder(game), ())


def locations(lib: Library, game: Game, folders: dict[str, Path] | None = None) -> list[SaveLocation]:
    folders = gog_saves.known_folders() if folders is None else folders
    install = lib.folder(game)
    raws = [(p, "library") for p in game.save_paths]
    raws += [(p, "added by you") for p in gog_saves.custom_paths(install)]
    seen: dict[str, SaveLocation] = {}
    for raw, source in raws:
        path = gog_saves.resolve(raw, install, folders)
        if path is None:
            continue
        seen.setdefault(str(path).lower(),
                        SaveLocation(path, source, gog_saves.target_for(path, install, folders)))
    locs = list(seen.values())
    return [l for l in locs if not any(o is not l and gog_saves.is_inside(l.path, o.path) for o in locs)]


def link_all(lib: Library, game: Game, *, old_root: Path | None = None, progress=print,
             folders: dict[str, Path] | None = None) -> list[str]:
    """Link every known save folder of game into its library folder.

    A junction that points into old_root (the folder the game was imported from, whose
    Saves\\ were copied along) is repointed at the library copy, after checking the copy holds
    that folder. Any other junction is left alone and reported.
    """
    lines = []
    gog = as_gog_game(lib, game)
    for loc in locations(lib, game, folders):
        pointed = junction_target(loc.path)
        if pointed is not None and old_root is not None and gog_saves.is_inside(pointed, old_root):
            if not loc.target.is_dir():
                raise SaveError(f"{loc.path} points into {old_root}, but the library copy has no "
                                f"{loc.target}. Nothing was repointed.")
            os.rmdir(loc.path)  # removes only the junction, never the files
            gog_saves.make_junction(loc.path, loc.target)
            lines.append(f"{loc.path}  ->  {loc.target} (repointed from {pointed})")
            continue
        status = loc.status
        if status.startswith("junction to"):
            lines.append(f"{loc.path}: left alone, it is a {status}")
            continue
        lines.append(gog_saves.link(gog, loc, progress))
    return lines


# ---------------------------------------------------------------- fresh start

def adopt_table(lib: Library, game: Game) -> Game:
    """Copy the confirmed save folders from save_table.json into the game's library entry.

    library.json then carries them itself, so a library on another PC needs no table.
    """
    from . import savefind

    extra = [p for p in savefind.table_paths(game.id) if p not in game.save_paths]
    if not extra:
        return game
    return lib.update(game.id, lambda g: g.save_paths.extend(extra))


def _summary(path: Path) -> tuple[int, int]:
    files = size = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                files += 1
                size += p.stat().st_size
        except OSError:
            continue
    return files, size


def _raw_locations(lib: Library, game: Game, folders: dict[str, Path]) -> list[tuple[str, SaveLocation]]:
    """(raw placeholder path, location) for each known save folder of a game."""
    install = lib.folder(game)
    raws = list(game.save_paths) + list(gog_saves.custom_paths(install))
    out, seen = [], set()
    for raw in raws:
        path = gog_saves.resolve(raw, install, folders)
        if path is None or str(path).lower() in seen:
            continue
        seen.add(str(path).lower())
        out.append((raw, SaveLocation(path, "library", gog_saves.target_for(path, install, folders))))
    # A folder nested in another one is covered by it, except under the game folder itself
    # ({installdir}), which is never cleared or linked as a whole.
    return [(r, l) for r, l in out
            if not any(o is not l and o.path != install and gog_saves.is_inside(l.path, o.path)
                       for _, o in out)]


def fresh_plan(lib: Library, game: Game, folders: dict[str, Path] | None = None, *,
               again: bool = False) -> tuple[list, list]:
    """(deletions, links) for a fresh start: what would be deleted, which junctions made.

    Only save folders not started fresh before are included (all of them with again=True), so
    a save folder added later never costs the saves already made in the others.
    deletions: [(path, what, files, bytes)]. A junction is listed as "link" (only the link
    goes, never its target's files). links: [(save folder path, library target)].
    """
    folders = gog_saves.known_folders() if folders is None else folders
    install = lib.folder(game)
    done = set() if again else set(game.fresh_paths)
    deletions, links = [], []
    for raw, loc in _raw_locations(lib, game, folders):
        if raw in done:
            continue
        if loc.target == loc.path:
            # Saves inside the game folder: nothing to link; clear the old ones in place.
            # Never the game folder itself ({installdir}), only a subfolder of it.
            if loc.path != install and gog_saves.is_inside(loc.path, install) and loc.path.is_dir() \
                    and any(loc.path.iterdir()):
                deletions.append((loc.path, "old saves in the game folder", *_summary(loc.path)))
            continue
        pointed = junction_target(loc.path)
        if pointed is not None:
            if not (gog_saves.is_inside(pointed, loc.target) and gog_saves.is_inside(loc.target, pointed)):
                deletions.append((loc.path, "link", 0, 0))
        elif loc.path.exists():
            deletions.append((loc.path, "old save folder", *_summary(loc.path)))
        if loc.target.exists() and any(loc.target.iterdir()):
            deletions.append((loc.target, "old saves in the library", *_summary(loc.target)))
        links.append((loc.path, loc.target))
    return deletions, links


def fresh_apply(lib: Library, game: Game, progress=print, *, again: bool = False) -> list[str]:
    """Delete what fresh_plan lists, then link each new save folder to an empty library folder.

    The plan is rebuilt from library.json as it is now (never a stale copy), so save folders
    already started fresh are left alone unless again=True.
    """
    import time
    from ..engine import launch
    from ..engine.gog_move import remove_tree

    game = Library.open(lib.root).get(game.id)
    if launch.game_pids(lib.folder(game)):
        raise SaveError(f"{game.name} is running. Close it first.")
    deletions, links = fresh_plan(lib, game, again=again)
    lines = []
    for path, what, _, _ in deletions:
        if what == "link":
            os.rmdir(path)  # the junction only
        elif what == "old saves in the game folder":
            remove_tree(path)
            path.mkdir(parents=True, exist_ok=True)
        else:
            remove_tree(path)
        lines.append(f"deleted {what}: {path}")
    for path, target in links:
        target.mkdir(parents=True, exist_ok=True)
        if junction_target(path) is None:
            if path.exists():
                raise SaveError(f"{path} still exists; nothing linked there.")
            gog_saves.make_junction(path, target)
            lines.append(f"linked {path} -> {target}")
    all_raw = list(game.save_paths) + list(gog_saves.custom_paths(lib.folder(game)))

    def mark(g: Game) -> None:
        g.saves_fresh = g.saves_fresh or time.strftime("%Y-%m-%dT%H:%M:%S")
        g.fresh_paths = sorted(set(g.fresh_paths) | set(all_raw))
    lib.update(game.id, mark)
    return lines
