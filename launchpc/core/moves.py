"""Move mode: a game folder is renamed into the library instead of copied.

Same drive only (a rename: instant, no extra space, nothing rewritten). After the move the
game belongs to LaunchPC: GOG's registry entries and shortcuts are left pointing at the old
path, and GOG's uninstaller is renamed
to `unins000.exe.disabled` so an uninstall started from Galaxy or Windows Settings cannot
delete the game inside the library.

`move_back` undoes one move while the library is still where the move happened. The record
for it is machine-local (%LOCALAPPDATA%\\launchpc\\moves.json, absolute paths), never inside
the library, whose own files hold relative paths only.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from ..engine import launch

from .library import Game, Library, LibraryError

DISABLED = ".disabled"


def record_file() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "launchpc" / "moves.json"


def _load() -> dict[str, dict]:
    try:
        return json.loads(record_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(records: dict[str, dict]) -> None:
    file = record_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, indent=2), encoding="utf-8")
    os.replace(tmp, file)


def same_volume(a: Path, b: Path) -> bool:
    return Path(os.path.abspath(a)).drive.lower() == Path(os.path.abspath(b)).drive.lower()


def check(src: Path, dst: Path) -> list[str]:
    problems = []
    if not same_volume(src, dst):
        problems.append(f"{src} is on another drive than the library; move mode renames within "
                        "one drive. Use `add` without --move to copy instead.")
    return problems


def disable_uninstallers(folder: Path) -> list[str]:
    """Rename the game root's unins*.exe to unins*.exe.disabled. Returns the old names."""
    done = []
    for exe in sorted(folder.glob("unins*.exe")):
        target = exe.with_name(exe.name + DISABLED)
        if not target.exists():
            exe.rename(target)
            done.append(exe.name)
    return done


def move_in(game_id: str, src: Path, dst: Path) -> list[str]:
    """Rename src to dst and record how to undo it. Returns the disabled uninstallers."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError as error:
        raise LibraryError(f"Could not move {src} (is a file in it open?): {error}") from None
    disabled = disable_uninstallers(dst)
    records = _load()
    records[f"{os.path.abspath(dst)}".lower()] = {
        "game_id": game_id, "origin": str(src), "dest": str(dst), "disabled": disabled,
        "moved": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _save(records)
    return disabled


def note_created(dst: Path, paths: list[Path]) -> None:
    """Remember files the move step added to the game folder, so move_back removes them."""
    records = _load()
    record = records.get(os.path.abspath(dst).lower())
    if record is not None:
        record["created"] = sorted(set(record.get("created", [])) |
                                   {os.path.relpath(p, dst) for p in paths})
        _save(records)


def move_record(lib: Library, game: Game) -> dict | None:
    return _load().get(os.path.abspath(lib.folder(game)).lower())


def move_back(lib: Library, game: Game) -> Path:
    """Put a moved game back where it came from and take it out of the library."""
    key = os.path.abspath(lib.folder(game)).lower()
    records = _load()
    record = records.get(key)
    if record is None:
        raise LibraryError(f"No move record for {game.name} at {lib.folder(game)} (copied in, or "
                           "the library moved since). Nothing was changed.")
    src, origin = lib.folder(game), Path(record["origin"])
    if origin.exists():
        raise LibraryError(f"{origin} exists again; move it aside first.")
    if launch.game_pids(src):
        raise LibraryError(f"{game.name} is running. Close it first.")
    os.rename(src, origin)
    for created in reversed(record.get("created", [])):
        path = origin / created
        if path.is_file():
            path.unlink()
        elif path.is_dir() and not any(path.rglob("*")):  # empty folders only
            path.rmdir()
    for name in record.get("disabled", []):
        off = origin / (name + DISABLED)
        if off.exists() and not (origin / name).exists():
            off.rename(origin / name)
    del records[key]
    _save(records)
    fresh = Library.open(lib.root)
    fresh.games = [g for g in fresh.games if g.id != game.id]
    fresh.save()
    lib.games = fresh.games
    shutil.rmtree(lib.root / "art" / game.id, ignore_errors=True)
    return origin
