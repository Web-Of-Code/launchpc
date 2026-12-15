"""Save backups: every game's saves in one dated zip, in a folder the user picks.

Saves live only in the library (no GOG, Steam or OneDrive copy any more), so a backup on
another drive is the only second copy. One backup is one file:
  <backup folder>\\LaunchPC-saves-YYYYMMDD-HHMMSS.zip
holding, per game, `<game folder>\\Saves\\...` (linked save folders) and
save folders that sit inside the game folder (e.g. Serious Sam 4 `UserData`), plus a
manifest.json. Caches a game rebuilds by itself (Unreal shader and pipeline caches, logs, crash
reports and dumps; see `is_cache`) are left out. The newest `keep` backups are kept; older
LaunchPC-saves-*.zip files in that
folder are deleted (only files with that name).

The backup folder and options are machine-local (%LOCALAPPDATA%\\launchpc\\settings.json):
an absolute path on this PC, never stored in the library.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ..engine import gog_saves, launch

from .library import Game, Library, LibraryError
from .settings import load_settings, save_settings, settings_file  # noqa: F401 (re-exported)

PREFIX = "LaunchPC-saves-"
DEFAULT_KEEP = 10
AUTO_EVERY = 24 * 3600
# Not saves: the game rebuilds these. A 189 MB D3DGraphics shader cache (Tiny Tina's Wonderlands)
# made every daily zip about 35 MB larger.
CACHE_DIRS = {"logs", "crashes", "crashlogs", "crashreportclient", "crashdumps", "shadercache", "gpucache",
              "dxcache", "webcache", "d3dscache"}
CACHE_FILES = re.compile(r"^(d3dgraphics|d3dcompute|d3ddriverbytecodeblob|pipelinecache)"
                         r"|\.(upipelinecache|ushaderprecache|ushadercache|dmp)$", re.I)


# ---------------------------------------------------------------- settings

def backup_dir() -> Path | None:
    value = load_settings().get("backup_dir")
    return Path(value) if value else None


# ---------------------------------------------------------------- what to back up

def is_cache(rel: Path) -> bool:
    """True for a file under a save folder that is a cache, log or crash report (rel: its path
    below the save folder)."""
    return any(p.lower() in CACHE_DIRS for p in rel.parts[:-1]) or bool(CACHE_FILES.search(rel.name))


def save_roots(lib: Library, game: Game) -> list[Path]:
    """Folders holding a game's saves, all inside its library folder."""
    install = lib.folder(game)
    roots = []
    if (install / "Saves").is_dir():
        roots.append(install / "Saves")
    folders = gog_saves.known_folders()
    for raw in list(game.save_paths) + gog_saves.custom_paths(install):
        path = gog_saves.resolve(raw, install, folders)
        # Save folders inside the game folder (never the whole game folder) are backed up too.
        if path and path != install and gog_saves.is_inside(path, install) and path.is_dir() \
                and not gog_saves.is_inside(path, install / "Saves"):
            roots.append(path)
    return roots


@dataclass
class Result:
    path: Path
    games: int
    files: int
    size: int
    skipped: list[str]
    removed: list[Path]
    left_out: int = 0      # cache, log and crash files not backed up
    left_out_size: int = 0


def check_dest(lib: Library, dest: Path) -> None:
    if gog_saves.is_inside(dest, lib.root):
        raise LibraryError(f"{dest} is inside the library. Pick a folder outside it, ideally on "
                           "another drive: a backup next to the saves does not survive the drive.")


def create(lib: Library, dest: Path | None = None, *, keep: int | None = None, prune_old: bool = True,
           progress=print) -> Result:
    """Write one backup zip of every game's saves into dest (default: the configured folder)."""
    dest = Path(dest) if dest else backup_dir()
    if dest is None:
        raise LibraryError("No backup folder set. Run `launchpc backup --to <folder>` once.")
    check_dest(lib, dest)
    dest.mkdir(parents=True, exist_ok=True)
    keep = keep or int(load_settings().get("backup_keep", DEFAULT_KEEP))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    final = dest / f"{PREFIX}{stamp}.zip"
    n = 2
    while final.exists():  # never overwrite: a restore backs up first, often in the same second
        final = dest / f"{PREFIX}{stamp}-{n}.zip"
        n += 1
    tmp = final.with_suffix(".zip.partial")
    manifest = {"created": time.strftime("%Y-%m-%dT%H:%M:%S"), "library": lib.root.name, "games": []}
    files = size = games = left_out = left_out_size = 0
    skipped: list[str] = []
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for game in lib.games:
            install = lib.folder(game)
            entries = []
            for root in save_roots(lib, game):
                for path in sorted(root.rglob("*")):
                    if not path.is_file():
                        continue
                    if is_cache(path.relative_to(root)):
                        left_out += 1
                        left_out_size += path.stat().st_size
                        continue
                    arc = f"{game.folder}/{path.relative_to(install).as_posix()}"
                    try:
                        z.write(path, arc)
                    except OSError as error:  # a file the running game holds open
                        skipped.append(f"{arc}: {error.strerror or error}")
                        continue
                    entries.append(arc)
                    files += 1
                    size += path.stat().st_size
            if entries:
                games += 1
            manifest["games"].append({"id": game.id, "name": game.name, "folder": game.folder,
                                      "files": len(entries)})
        z.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
    os.replace(tmp, final)
    removed = prune(dest, keep) if prune_old else []
    save_settings(last_backup=manifest["created"], last_backup_file=str(final))
    return Result(final, games, files, size, skipped, removed, left_out, left_out_size)


def backups(dest: Path | None = None) -> list[Path]:
    dest = Path(dest) if dest else backup_dir()
    if dest is None or not dest.is_dir():
        return []
    return sorted(dest.glob(f"{PREFIX}*.zip"), key=lambda p: (p.stat().st_mtime, p.name))


def prune(dest: Path, keep: int) -> list[Path]:
    """Delete all but the newest `keep` LaunchPC-saves-*.zip files in dest."""
    old = backups(dest)[:-keep] if keep > 0 else []
    for path in old:
        path.unlink()
    return old


def due() -> bool:
    """True when automatic backups are on, a folder is set and the last backup is a day old."""
    s = load_settings()
    if not s.get("auto_backup") or not s.get("backup_dir"):
        return False
    last = s.get("last_backup", "")
    try:
        then = time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return True
    return time.time() - then >= AUTO_EVERY


# ---------------------------------------------------------------- restore

def contents(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as z:
        return json.loads(z.read("manifest.json").decode("utf-8"))


def restore(lib: Library, zip_path: Path, game_query: str | None = None, progress=print) -> list[str]:
    """Put saves from a backup back into the library: one game, or all games in it.

    The current saves are backed up first (a normal backup in the same folder). Only the save
    folders inside the backup are replaced; game files are never touched.
    """
    zip_path = Path(zip_path)
    manifest = contents(zip_path)
    wanted = {g["folder"]: g for g in manifest["games"] if g["files"]}
    if game_query:
        game = lib.find(game_query)
        if game.folder not in wanted:
            raise LibraryError(f"{zip_path.name} holds no saves for {game.name}.")
        wanted = {game.folder: wanted[game.folder]}
    by_folder = {g.folder: g for g in lib.games}
    targets = [by_folder[f] for f in wanted if f in by_folder]
    running = [g.name for g in targets if launch.game_pids(lib.folder(g))]
    if running:
        raise LibraryError("Close these games first: " + ", ".join(running))
    lines = []
    first = create(lib, zip_path.parent, prune_old=False)  # never prunes the zip being restored
    lines.append(f"current saves backed up first: {first.path.name}")
    with zipfile.ZipFile(zip_path) as z, tempfile.TemporaryDirectory() as tmp:
        for game in targets:
            prefix = game.folder.rstrip("/") + "/"
            names = [n for n in z.namelist() if n.startswith(prefix) and not n.endswith("/")]
            for name in names:
                rel = Path(name[len(prefix):])
                if rel.is_absolute() or ".." in rel.parts:
                    raise LibraryError(f"Unsafe path in backup: {name}")
            # Replace each top-level save folder present in the backup (e.g. Saves, UserData).
            tops = sorted({Path(n[len(prefix):]).parts[0] for n in names})
            install = lib.folder(game)
            for top in tops:
                staged = Path(tmp) / game.id / top
                for name in names:
                    if Path(name[len(prefix):]).parts[0] == top:
                        out = Path(tmp) / game.id / Path(name[len(prefix):])
                        out.parent.mkdir(parents=True, exist_ok=True)
                        with z.open(name) as src, open(out, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                current = install / top
                if current.is_dir():
                    # Empty it but keep the folder: save junctions point at paths inside it.
                    for child in current.iterdir():
                        shutil.rmtree(child) if child.is_dir() else child.unlink()
                shutil.copytree(staged, current, dirs_exist_ok=True)
            # Every linked save folder must exist again, even one the backup did not have.
            from . import saves
            for loc in saves.locations(lib, game):
                if loc.target != loc.path:
                    loc.target.mkdir(parents=True, exist_ok=True)
            lines.append(f"{game.name}: restored {len(names)} files ({', '.join(tops)})")
    for folder in wanted:
        if folder not in by_folder:
            lines.append(f"{wanted[folder]['name']}: in the backup but not in this library; skipped")
    return lines
