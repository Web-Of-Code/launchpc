"""Keep each GOG game's saves inside that game's own folder.

Games choose their own save folders (AppData, Saved Games, Documents...). LaunchPC moves the
saves to `<game folder>\\Saves\\<KnownFolder>\\<path>` and leaves a directory junction at the old
path, so the game keeps writing where it expects while the files live with the game.
Junctions need no admin rights. Nothing here touches the network.

Where a game saves, in order of trust:
  1. GOG's own data: the registry `savegamefolder` value and `goggame-<id>.script` saveFolders
  2. BUILT_IN below, for games GOG records nothing for
  3. Paths added with `saves link <game> --path <folder>`, kept in `Saves\\launchpc-saves.json`
     inside the game folder so they move with it
`saves watch` + `saves find` help discover (3): snapshot before playing, list what changed after.

Link state is read from the junctions themselves; there is no separate state file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .gog_library import GogGame, read_info
from .gog_move import NO_WINDOW, copy_verified, remove_tree, state_dir

SAVES_DIR = "Saves"
CUSTOM_FILE = "launchpc-saves.json"
REPARSE_POINT = 0x400
MOUNT_POINT_TAG = 0xA0000003  # a directory junction

# Windows known folders (FOLDERID_*), resolved live so redirected folders (OneDrive) work.
KNOWN_FOLDERS = {
    "LocalAppData": "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}",
    "LocalLow": "{A520A1A4-1780-4FF6-BD18-167343C5AF16}",
    "RoamingAppData": "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}",
    "SavedGames": "{4C5C32FF-BB9D-43B0-B5B4-2D72E54EAAA4}",
    "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "Profile": "{5E6C858F-0E22-4760-9AFE-EA3317B67173}",
}
# GOG .script / registry placeholders -> known folder name.
PLACEHOLDERS = {
    "localappdata": "LocalAppData", "localappdatalow": "LocalLow", "locallow": "LocalLow",
    "appdata": "RoamingAppData", "roamingappdata": "RoamingAppData",
    "usersavedgames": "SavedGames", "savedgames": "SavedGames",
    "documents": "Documents", "userdocuments": "Documents", "mydocuments": "Documents",
    "userprofile": "Profile",
}
# Save folders for games whose GOG data names none. Only entries confirmed for that game.
BUILT_IN: dict[str, list[str]] = {
    "1423049311": ["{usersavedgames}/CD Projekt Red/Cyberpunk 2077"],  # Cyberpunk 2077
}
# Folders `saves find` never reports: caches, browsers, system and tool data.
NOISY = re.compile(
    r"^(temp|tmp|microsoft|packages|google|mozilla|crashdumps|d3dscache|nvidia( corporation)?|amd|"
    r"intel|launchpc|npm(-cache)?|pip|programs|connecteddevicesplatform|"
    r"comms|publishers|squirreltemp|cache|caches|logs?|shadercache|discord|spotify|steam|"
    r"gog\.com|galaxyclient|epicgameslauncher|unrealengine|onedrive|code|cursor|python|uv)$",
    re.IGNORECASE)


class SaveError(Exception):
    """Raised when saves cannot be linked or unlinked. Nothing past the failed step runs."""


# ---------------------------------------------------------------- folders

def known_folder(name: str) -> Path | None:
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD),
                        ("d4", ctypes.c_ubyte * 8)]

        guid = GUID()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(KNOWN_FOLDERS[name]), ctypes.byref(guid))
        out = ctypes.c_wchar_p()
        ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
        path = out.value
        ctypes.windll.ole32.CoTaskMemFree(out)
        return Path(path) if path else None
    except (OSError, AttributeError, KeyError):
        return None


def known_folders() -> dict[str, Path]:
    return {n: p for n in KNOWN_FOLDERS if (p := known_folder(n)) is not None}


def resolve(text: str, install_dir: Path, folders: dict[str, Path]) -> Path | None:
    """Expand GOG placeholders ({localappdata}, {installdir}...) and %VARS%. None if unknown."""
    text = (text or "").strip().strip('"')
    if not text:
        return None

    def swap(match: re.Match) -> str:
        key = match.group(1).lower()
        if key in ("installdir", "app", "gamedir"):
            return str(install_dir)
        folder = folders.get(PLACEHOLDERS.get(key, ""))
        if folder is None:
            raise KeyError(key)
        return str(folder)

    try:
        text = re.sub(r"\{([A-Za-z]+)\}", swap, text)
    except KeyError:
        return None
    text = os.path.expandvars(text)
    if "%" in text or not Path(text).is_absolute():
        return None
    return Path(os.path.normpath(text.replace("/", "\\")))


def is_inside(path: Path, folder: Path) -> bool:
    a, b = str(path).lower().rstrip("\\"), str(folder).lower().rstrip("\\")
    return a == b or a.startswith(b + "\\")


VOLUME_PREFIX = "\\\\?\\Volume{"


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetVolumePathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    k32.GetVolumeNameForVolumeMountPointW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    k32.GetVolumePathNamesForVolumeNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                                     ctypes.POINTER(wintypes.DWORD))
    return ctypes, k32


def by_volume(path: Path) -> str:
    """path with its drive letter swapped for the drive's volume ID (`\\\\?\\Volume{GUID}\\...`).

    The volume ID stays the same when Windows gives the drive another letter, so a junction
    that points at it keeps working. Falls back to path itself where Windows gives no volume ID
    (network shares, subst drives).
    """
    ctypes, k32 = _kernel32()
    text = os.path.abspath(str(path))
    mount = ctypes.create_unicode_buffer(1024)
    volume = ctypes.create_unicode_buffer(64)
    if not k32.GetVolumePathNameW(text, mount, 1024):
        return text
    if not k32.GetVolumeNameForVolumeMountPointW(mount.value, volume, 64):
        return text
    if not volume.value.startswith(VOLUME_PREFIX):
        return text
    return volume.value + text[len(mount.value):]


def from_volume(raw: str) -> Path:
    """A `\\\\?\\Volume{GUID}\\...` path as the drive letter that volume has now.

    A volume with no letter (drive unplugged) comes back unchanged; that path does not exist.
    """
    if not raw.startswith(VOLUME_PREFIX):
        return Path(raw)
    ctypes, k32 = _kernel32()
    from ctypes import wintypes

    end = raw.index("}") + 1
    volume = raw[:end] + "\\"
    names = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD()
    if not k32.GetVolumePathNamesForVolumeNameW(volume, names, 1024, ctypes.byref(size)):
        return Path(raw)
    mounts = [m for m in names[:size.value].split("\0") if m]
    if not mounts:
        return Path(raw)
    letters = [m for m in mounts if len(m) == 3 and m[1:] == ":\\"]
    return Path((letters or mounts)[0] + raw[len(volume):])


def _raw_junction(path: Path) -> str | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not (getattr(st, "st_file_attributes", 0) & REPARSE_POINT):
        return None
    if getattr(st, "st_reparse_tag", MOUNT_POINT_TAG) != MOUNT_POINT_TAG:
        return None
    raw = os.readlink(path)
    if raw.startswith("\\??\\"):
        raw = "\\\\?\\" + raw[4:]
    return raw


def junction_target(path: Path) -> Path | None:
    """Where a directory junction points, or None if path is not a junction.

    A junction by volume ID is given with the drive letter that volume has now.
    """
    raw = _raw_junction(path)
    if raw is None:
        return None
    if raw.startswith(VOLUME_PREFIX):
        return from_volume(raw)
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return Path(raw)


def points_by_letter(path: Path) -> bool:
    """True if path is a junction that names a drive letter where a volume ID could be used."""
    raw = _raw_junction(path)
    if raw is None or raw.startswith(VOLUME_PREFIX):
        return False
    target = junction_target(path)
    return target is not None and by_volume(target).startswith(VOLUME_PREFIX)


JUNCTION_RETRY_SECONDS = 5.0


def make_junction(link: Path, target: Path) -> None:
    """Create a directory junction at link pointing at target, by the drive's volume ID.

    Retried for a few seconds: right after the old junction or folder at link was removed,
    Windows may still hold it as "delete pending" (another process had a handle open), and
    mklink then fails with "Cannot create a file when that file already exists".
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    where = by_volume(target)
    deadline = time.monotonic() + JUNCTION_RETRY_SECONDS
    while True:
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), where],
                                capture_output=True, text=True, creationflags=NO_WINDOW, check=False)
        if result.returncode == 0 and junction_target(link) is not None:
            return
        if time.monotonic() >= deadline:
            raise SaveError(f"Could not create the junction {link}: "
                            f"{result.stdout.strip() or result.stderr.strip()}")
        time.sleep(0.25)


def folder_has_files(path: Path) -> bool:
    return path.is_dir() and any(p.is_file() for p in path.rglob("*"))


# ---------------------------------------------------------------- locations

@dataclass(frozen=True)
class SaveLocation:
    path: Path          # where the game reads and writes its saves
    source: str         # "GOG registry", "GOG script", "built-in", "added by you"
    target: Path        # where the files live once linked (inside the game folder)

    @property
    def status(self) -> str:
        if self.target == self.path:
            return "in game folder"
        pointed = junction_target(self.path)
        if pointed is not None:
            return "linked" if is_inside(pointed, self.target) and is_inside(self.target, pointed) else f"junction to {pointed}"
        if self.path.is_dir():
            return "not linked" + ("" if folder_has_files(self.path) else " (empty)")
        return "not created yet"


def target_for(path: Path, install_dir: Path, folders: dict[str, Path]) -> Path:
    """`<game>\\Saves\\<KnownFolder>\\<rest>` for path; path itself if already in the game folder."""
    if is_inside(path, install_dir):
        return path
    best = None
    for name, folder in folders.items():
        if is_inside(path, folder) and (best is None or len(str(folder)) > len(str(best[1]))):
            best = (name, folder)
    if best:
        rest = Path(os.path.relpath(path, best[1]))
        return install_dir / SAVES_DIR / best[0] / rest
    return install_dir / SAVES_DIR / "Other" / path.drive.rstrip(":") / Path(*path.parts[1:])


def custom_paths(install_dir: Path) -> list[str]:
    file = install_dir / SAVES_DIR / CUSTOM_FILE
    if not file.is_file():
        return []
    try:
        return list(json.loads(file.read_text(encoding="utf-8")).get("paths", []))
    except (OSError, ValueError):
        return []


def _store_custom(install_dir: Path, paths: list[str]) -> None:
    file = install_dir / SAVES_DIR / CUSTOM_FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"paths": sorted(set(paths))}, indent=2), encoding="utf-8")


def _portable(path: Path, folders: dict[str, Path]) -> str:
    """Store a path as {placeholder}/rest when it is under a known folder (survives renames)."""
    reverse = {"LocalAppData": "localappdata", "LocalLow": "localappdatalow", "RoamingAppData": "appdata",
               "SavedGames": "usersavedgames", "Documents": "documents", "Profile": "userprofile"}
    for name in ("SavedGames", "Documents", "LocalLow", "LocalAppData", "RoamingAppData", "Profile"):
        folder = folders.get(name)
        if folder and is_inside(path, folder) and path != folder:
            return "{" + reverse[name] + "}/" + os.path.relpath(path, folder).replace("\\", "/")
    return str(path)


def declared_paths(game: GogGame, registry: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """(raw path, source) pairs from GOG's data, the built-in table and user-added paths."""
    found: list[tuple[str, str]] = []
    if registry is None:
        from .gog_library import registry_entries
        registry = registry_entries().get(game.game_id, {})
    if registry.get("savegamefolder"):
        found.append((registry["savegamefolder"], "GOG registry"))
    script = game.install_dir / f"goggame-{game.game_id}.script"
    if script.is_file():
        try:
            for action in read_info(script).get("actions", []):
                if str(action.get("name", "")).lower() == "savefolders":
                    path = (action.get("install", {}).get("arguments", {}) or {}).get("savePath")
                    if path:
                        found.append((path, "GOG script"))
        except (OSError, ValueError, AttributeError):
            pass
    found += [(p, "built-in") for p in BUILT_IN.get(game.game_id, [])]
    found += [(p, "added by you") for p in custom_paths(game.install_dir)]
    return found


def save_locations(game: GogGame, registry: dict[str, str] | None = None,
                   folders: dict[str, Path] | None = None) -> list[SaveLocation]:
    folders = known_folders() if folders is None else folders
    seen: dict[str, SaveLocation] = {}
    for raw, source in declared_paths(game, registry):
        path = resolve(raw, game.install_dir, folders)
        if path is None:
            continue
        key = str(path).lower()
        if key not in seen:
            seen[key] = SaveLocation(path, source, target_for(path, game.install_dir, folders))
    # Drop a location nested inside another one (linking the parent covers it).
    locs = list(seen.values())
    return [l for l in locs if not any(o is not l and is_inside(l.path, o.path) for o in locs)]


# ---------------------------------------------------------------- link / unlink

def _check_closed(game: GogGame) -> None:
    from . import launch
    if launch.game_pids(game.install_dir):
        raise SaveError(f"{game.name} is running. Close it first.")


def backup(location: SaveLocation, game: GogGame) -> Path | None:
    if not folder_has_files(location.path):
        return None
    out = state_dir().parent / "save-backups"
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = out / f"{game.game_id}-{location.path.name}-{stamp}"
    return Path(shutil.make_archive(str(base), "zip", location.path))


def link(game: GogGame, location: SaveLocation, progress=print) -> str:
    """Move a save folder into the game folder and leave a junction at the old path."""
    status = location.status
    if status in ("in game folder", "linked"):
        return f"{location.path}: already {status}"
    if status.startswith("junction to"):
        raise SaveError(f"{location.path} is already a {status}; unlink it there first.")
    _check_closed(game)
    src, dst = location.path, location.target
    if folder_has_files(dst) and folder_has_files(src):
        raise SaveError(f"Both {src} and {dst} hold files. Merge them by hand, then run link again.")
    if src.is_dir() and folder_has_files(src):
        zipped = backup(location, game)
        progress(f"  backup: {zipped}")
        copy_verified(src, dst, progress=lambda line: progress("  " + line.strip()))
        remove_tree(src)
    else:
        if src.is_dir():  # no files, but maybe empty subfolders the game expects
            shutil.copytree(src, dst, dirs_exist_ok=True)
            remove_tree(src)
        dst.mkdir(parents=True, exist_ok=True)
    make_junction(src, dst)
    return f"{src}  ->  {dst}"


def unlink(game: GogGame, location: SaveLocation, progress=print) -> str:
    """Put a linked save folder back at its original path."""
    if location.status != "linked":
        return f"{location.path}: not linked ({location.status})"
    _check_closed(game)
    src, dst = location.path, location.target
    os.rmdir(src)  # removes only the junction, never the files it points to
    if folder_has_files(dst):
        copy_verified(dst, src, progress=lambda line: progress("  " + line.strip()))
        remove_tree(dst)
    else:
        src.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            remove_tree(dst)
    return f"{dst}  ->  {src}"


def add_custom(game: GogGame, folder: Path, folders: dict[str, Path] | None = None) -> SaveLocation:
    folders = known_folders() if folders is None else folders
    folder = Path(os.path.normpath(str(folder)))
    if not folder.is_absolute():
        raise SaveError("Give the full path of the save folder.")
    if any(folder == f for f in folders.values()) or folder == Path(folder.anchor):
        raise SaveError(f"{folder} is a whole system folder, not one game's save folder.")
    _store_custom(game.install_dir, custom_paths(game.install_dir) + [_portable(folder, folders)])
    return SaveLocation(folder, "added by you", target_for(folder, game.install_dir, folders))


def retarget(game: GogGame, old_root: Path, new_root: Path) -> list[str]:
    """After a game folder moved, point its save junctions at the new folder."""
    done = []
    moved = GogGame(game.game_id, game.name, new_root, game.tasks, game.dlc)
    for loc in save_locations(moved):
        pointed = junction_target(loc.path)
        if pointed is not None and is_inside(pointed, old_root):
            os.rmdir(loc.path)
            make_junction(loc.path, Path(str(new_root) + str(pointed)[len(str(old_root).rstrip("\\")):]))
            done.append(str(loc.path))
    return done


# ---------------------------------------------------------------- discovery

def _watch_file(game_id: str) -> Path:
    return state_dir().parent / "save-watch" / f"{game_id}.json"


def watch(game: GogGame) -> float:
    path = _watch_file(game.game_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    path.write_text(json.dumps({"since": started}), encoding="utf-8")
    return started


def find(game: GogGame, max_depth: int = 5) -> list[tuple[Path, int]]:
    """Folders with files changed since `watch`, most changes first: [(folder, changed files)]."""
    path = _watch_file(game.game_id)
    if not path.is_file():
        raise SaveError("Run `saves watch` before playing, then play and save, then `saves find`.")
    since = json.loads(path.read_text(encoding="utf-8"))["since"]
    folders = known_folders()
    roots = [folders[n] for n in ("SavedGames", "Documents", "LocalLow", "LocalAppData", "RoamingAppData")
             if n in folders]
    if "Documents" in folders:
        roots.insert(2, folders["Documents"] / "My Games")
    roots.append(game.install_dir)
    counts: dict[Path, int] = {}
    for root in roots:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            depth = len(here.parts) - base_depth
            dirnames[:] = [d for d in dirnames if not NOISY.match(d)] if depth < max_depth else []
            if here != game.install_dir and junction_target(here) is not None:
                dirnames[:] = []
            for name in filenames:
                try:
                    if (here / name).stat().st_mtime >= since:
                        top = root / Path(*here.parts[base_depth:base_depth + 2]) if depth else root
                        counts[top] = counts.get(top, 0) + 1
                except OSError:
                    continue
    skip_root = {r for r in roots}
    return sorted(((f, n) for f, n in counts.items() if f not in skip_root),
                  key=lambda x: -x[1])[:12]
