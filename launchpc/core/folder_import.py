"""Adding a game from any folder: dropped on the window or chosen with "Choose a folder…".

LaunchPC adds local, DRM-free game folders (the user's choice from M6 on: no more GOG or Steam
store imports from the window). The folder is recognised by what it contains, nothing else:
  GOG    a DRM-free GOG folder (offline installer) with a goggame-<id>.info whose rootGameId is
         its own id: its play tasks, DLC and artwork are read from it (gog_import.import_from).
  Local  anything else with an exe: store "local", one launch task for the exe the user picks.
Nothing is ever patched. A folder with a Steam API DLL is added as Local with a warning: if
the game asks for Steam, it is not DRM-free.

Copy (default) leaves the folder untouched and can leave out the slim categories the user
ticks (installers, symbols, logs...). Move renames the folder into the library (same drive).
In place (register_in_place) adds a folder someone already put in <library>\games as it is.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

from ..engine import gog_library, gog_saves, launch
from ..engine.gog_move import copy_verified, folder_size, remove_tree
from . import gog_import, moves, slim
from .gog_import import HEADROOM, IMPORTING
from .library import Game, Library, LibraryError, Task, format_size, rel

MAX_EXES = 12
API_DLLS = ("steam_api.dll", "steam_api64.dll")


def has_steam_api(folder: Path) -> bool:
    """True when the folder holds a Steam API DLL: the game may ask for Steam to start."""
    return any(p.name.lower() in API_DLLS for p in folder.rglob("steam_api*.dll"))


def _gog_game(folder: Path):
    """The GOG game a folder holds, read from its .info files, or None."""
    for info in sorted(folder.glob("goggame-*.info")):
        try:
            data = gog_library.read_info(info)
        except (OSError, ValueError):
            continue
        gid = str(data.get("gameId", ""))
        if gid and str(data.get("rootGameId", gid)) == gid:
            games = gog_library.build_games({gid: {"path": str(folder)}})
            if games:
                return games[0]
    return None


def exe_choices(folder: Path) -> list[str]:
    """Likely launch exes, relative POSIX paths: root folder first, then by size."""
    found = []
    for exe in folder.rglob("*.exe"):
        if not exe.is_file() or launch._SKIP.search(exe.name) or exe.name.endswith(".unpacked.exe"):
            continue
        r = exe.relative_to(folder)
        if any(p.lower() in slim.REDIST_DIRS for p in r.parts[:-1]):
            continue
        found.append((len(r.parts), -exe.stat().st_size, r.as_posix()))
    return [f[2] for f in sorted(found)[:MAX_EXES]]


def _clean_name(folder: Path) -> str:
    name = re.sub(r"[._]+", " ", folder.name).strip()
    return re.sub(r"\s+", " ", name) or folder.name


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "game"


def _protect(kind: str, folder: Path, gog, exes: list[str]) -> list[str]:
    paths = list(exes[:1])
    if kind == "gog" and gog is not None:
        for t in gog.tasks:
            for p in (t.exe, t.working_dir):
                try:
                    paths.append(Path(os.path.relpath(p, folder)).as_posix())
                except ValueError:
                    pass
    return paths


def analyze(lib: Library, path: str | Path) -> dict:
    """Everything the confirm screen shows for a folder. Never changes anything."""
    folder = Path(path)
    if not folder.is_dir():
        return {"ok": False, "error": f"{folder} is not a folder. Drop the game's folder, not a file or shortcut."}
    folder = folder.resolve()
    problems: list[str] = []
    if gog_saves.is_inside(folder, lib.root) or gog_saves.is_inside(lib.root, folder):
        return {"ok": False, "error": f"{folder} is the library or inside it."}
    if folder.parent == Path(folder.anchor) and folder == Path(folder.anchor):
        return {"ok": False, "error": "Drop a game folder, not a whole drive."}

    gog = _gog_game(folder)
    notes: list[str] = []
    if gog:
        kind, name, store_id = "gog", gog.name, gog.game_id
        if not gog.tasks:
            problems.append("The GOG .info file has no launch task.")
    else:
        kind, name, store_id = "local", _clean_name(folder), ""
        if has_steam_api(folder):
            notes.append("This folder has the Steam API (steam_api.dll). If the game asks for Steam when it "
                         "starts, it is not DRM-free and will not run from the library.")
    exes = exe_choices(folder)
    if kind != "gog" and not exes:
        problems.append("No game exe found in this folder.")
    existing = lib.by_store(kind, store_id) if store_id else None
    dst = lib.games_dir / folder.name
    replaces = _missing_copy(lib, kind, dst)
    if existing:
        missing = "" if lib.folder(existing).is_dir() else (
            " Its folder is missing: remove it from the library (Launch & organise) and add it again.")
        problems.append(f"{existing.name} is already in the library ({existing.folder}).{missing}")
    if dst.exists():
        problems.append(f"{dst} already exists. Rename the folder or remove that one first.")
    if replaces:
        notes.append(f"{replaces.name} is in the library with this folder missing. This copy takes its place: "
                     "playtime, artwork, saves and settings are kept.")
    if launch.game_pids(folder):
        problems.append("A program from this folder is running. Close it first.")

    size, files = folder_size(folder)
    cats = slim.scan(folder, _protect(kind, folder, gog, exes))
    free = shutil.disk_usage(lib.root.anchor or lib.root).free
    move_problems = moves.check(folder, dst)
    return {
        "ok": True, "error": "", "path": str(folder), "kind": kind, "name": name, "store_id": store_id,
        "exes": exes, "exe": exes[0] if exes else "", "dlc": [d.name for d in gog.dlc if d.installed] if gog else [],
        "size": size, "size_text": format_size(size), "files": files, "free": free, "free_text": format_size(free),
        "headroom": HEADROOM, "dst": str(dst), "problems": problems, "notes": notes,
        "replaces": replaces.id if replaces else "",
        "same_drive": not move_problems, "move_problems": move_problems,
        "slim": [c.as_dict() for c in cats],
    }


def import_folder(lib: Library, path: str | Path, *, name: str = "", exe: str = "", move: bool = False,
                  skip: list[str] | tuple[str, ...] = (), progress=print, on_bytes=None) -> tuple[Game, list[str]]:
    """Import a folder analysed by analyze(). skip: slim category ids to leave out of a copy."""
    info = analyze(lib, path)
    if not info["ok"]:
        raise LibraryError(info["error"])
    if info["problems"]:
        raise LibraryError("Cannot add:\n  " + "\n  ".join(info["problems"]))
    folder = Path(info["path"])
    exclude = None
    if skip and not move:
        cats = slim.scan(folder, _protect(info["kind"], folder, _gog_game(folder), [exe or info["exe"]]))
        exclude = slim.exclusions(cats, list(skip)) or None
    hashes: dict = {}
    if info["kind"] == "gog":
        entry, report = gog_import.import_from(lib, _gog_game(folder), progress, move=move, on_bytes=on_bytes,
                                               exclude=exclude, manifest=None if move else hashes)
    else:
        entry, report = _import_local(lib, folder, (name or info["name"]).strip(), exe or info["exe"], move=move,
                                      exclude=exclude, progress=progress, on_bytes=on_bytes, manifest=hashes)
        if info["replaces"]:
            entry = _take_place(lib, info["replaces"], entry)
            report.append(f"took the place of the missing copy ({entry.id}): playtime, artwork, saves and settings kept")
    if hashes:
        from . import health

        health.from_copy(lib, entry, hashes)
        report.append("file check saved: Verify files on the game's page can confirm nothing changes later")
    return entry, report


def _missing_copy(lib: Library, kind: str, dst: Path) -> Game | None:
    """A Local library game whose folder is dst and missing (deleted to reinstall it), or None."""
    if kind != "local" or dst.exists():
        return None
    want = str(dst).lower()
    return next((g for g in lib.games if g.store == "local" and str(lib.folder(g)).lower() == want), None)


def _take_place(lib: Library, old_id: str, new: Game) -> Game:
    """Move a just-added Local game's folder data into the entry it replaces and drop the new one."""
    fresh = Library.open(lib.root)
    old = fresh.get(old_id)
    old.folder, old.tasks, old.size, old.files = new.folder, new.tasks, new.size, new.files
    fresh.games = [g for g in fresh.games if g.id != new.id]
    fresh.save()
    lib.games = fresh.games
    return lib.get(old_id)


def _import_local(lib: Library, src: Path, name: str, exe: str, *, move: bool, exclude, progress,
                  on_bytes, manifest: dict | None = None) -> tuple[Game, list[str]]:
    if not exe or not (src / Path(exe)).is_file() or not gog_saves.is_inside(src / Path(exe), src):
        raise LibraryError(f"The launch exe {exe!r} is not a file inside {src}.")
    dst = lib.games_dir / src.name
    gid = _new_id(lib, name)
    if move:
        problems = moves.check(src, dst)
        if problems:
            raise LibraryError("Cannot move:\n  " + "\n  ".join(problems))
    else:
        needed, _ = folder_size(src, exclude)
        free = shutil.disk_usage(lib.root.anchor or lib.root).free
        if free < needed + HEADROOM:
            raise LibraryError(f"{lib.root.anchor} has {format_size(free)} free; the game needs "
                               f"{format_size(needed)} plus 1 GB headroom.")
    lib.games_dir.mkdir(parents=True, exist_ok=True)
    report: list[str] = []
    if move:
        progress(f"Moving {name} from {src}")
        disabled = moves.move_in(gid, src, dst)
        report.append(f"moved (renamed) into {dst}")
        if disabled:
            report.append("uninstaller disabled: " + ", ".join(f"{d} -> {d}.disabled" for d in disabled))
        _, files = folder_size(dst)
    else:
        temp = lib.games_dir / (IMPORTING + src.name)
        if temp.exists():
            progress(f"Removing a partial copy from an interrupted import: {temp}")
            remove_tree(temp)
        progress(f"Copying {name} from {src}")
        files = copy_verified(src, temp, progress, on_bytes, exclude, manifest)
        os.rename(temp, dst)
        report.append(f"copied and verified {files} files; the original folder was not changed")
        if exclude:
            report.append(f"left out {len(exclude)} installer/log/symbol item(s); the original folder still has them")
    entry = _add_entry(lib, gid, dst, name, exe, files, progress)
    report.append("launch: " + entry.tasks[0].exe)
    report.append("saves: not known yet. Play once, then use Find saves (launchpc find-saves) to link them.")
    report.append("artwork: none yet. Use Change cover… on the game's page.")
    return entry, report


def _new_id(lib: Library, name: str) -> str:
    base = f"local-{_slug(name)}"
    gid, n = base, 2
    while any(g.id == gid for g in lib.games):
        gid, n = f"{base}-{n}", n + 1
    return gid


def _add_entry(lib: Library, gid: str, dst: Path, name: str, exe: str, files: int, progress) -> Game:
    """Write a Local game for a folder already at its place in the library."""
    exe_path = dst / Path(exe)
    size, _ = folder_size(dst)
    entry = Game(
        id=gid, store="local", store_id=gid[len("local-"):], name=name,
        folder=rel(dst.relative_to(lib.root)),
        tasks=[Task(name, rel(exe_path.relative_to(dst)), "",
                    rel(exe_path.parent.relative_to(dst)) if exe_path.parent != dst else "", True)],
        size=size, files=files, added=time.strftime("%Y-%m-%dT%H:%M:%S"),
    )
    fresh = Library.open(lib.root)
    fresh.games.append(entry)
    fresh.save()
    lib.games = fresh.games
    progress(f"Added to {lib.file}")
    return entry


def in_place_candidates(lib: Library) -> list[Path]:
    """Folders in <library>\games that no library game uses yet (put there by hand)."""
    if not lib.games_dir.is_dir():
        return []
    used = {lib.folder(g).resolve() for g in lib.games}
    return sorted(p for p in lib.games_dir.iterdir()
                  if p.is_dir() and not p.name.startswith(IMPORTING) and p.resolve() not in used)


def register_in_place(lib: Library, path: str | Path, *, name: str = "", exe: str = "",
                      progress=print) -> tuple[Game, list[str]]:
    """Add a game whose folder is already in <library>\games, where it is: nothing is copied or
    moved. A file check is written from the folder as it is now."""
    folder = Path(path)
    if not folder.is_absolute():
        folder = lib.games_dir / folder
    folder = folder.resolve()
    if not folder.is_dir():
        raise LibraryError(f"{folder} is not a folder.")
    if folder.parent != lib.games_dir.resolve():
        raise LibraryError(f"{folder} is not directly in {lib.games_dir}. Use Add game to copy or move it in.")
    if folder not in in_place_candidates(lib):
        raise LibraryError(f"{folder.name} is already a library game.")
    if launch.game_pids(folder):
        raise LibraryError("A program from this folder is running. Close it first.")
    exes = exe_choices(folder)
    exe = exe or (exes[0] if exes else "")
    if not exe or not (folder / Path(exe)).is_file() or not gog_saves.is_inside(folder / Path(exe), folder):
        raise LibraryError(f"The launch exe {exe!r} is not a file inside {folder}. Choices: {', '.join(exes) or 'none'}")
    name = (name or _clean_name(folder)).strip()
    _, files = folder_size(folder)
    entry = _add_entry(lib, _new_id(lib, name), folder, name, exe, files, progress)
    report = ["added in place; nothing was copied or moved", "launch: " + entry.tasks[0].exe]
    if has_steam_api(folder):
        report.append("this folder has the Steam API: if the game asks for Steam, it will not run from the library")
    from . import health

    progress(f"Writing the file check for {name}")
    r = health.build(lib, entry)
    report.append(f"file check saved ({r['files']} files)")
    return entry, report
