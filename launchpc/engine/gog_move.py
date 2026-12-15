"""Move an installed GOG game to another folder or drive without reinstalling it.

Steps, each safe to stop after:
  1. checks    GOG Galaxy and the game are closed, the target is free, the drive has room
  2. copy      every file, hashing as it goes; then the copy is re-read and compared
  3. repoint   the game's registry entries (and its DLC's) and its shortcuts move to the new
               folder in one elevated step; the old entries are saved to a .reg backup first
  4. keep      the old folder is renamed to "<name>.launchpc-old", never deleted here

`cleanup` deletes the old copy later; `undo` restores the backup and renames the old folder
back. Galaxy's own database is never written: after a move, use Galaxy's
"Scan and import folders" on the new folder.

State lives in %LOCALAPPDATA%\\launchpc\\moves\\<game id>.json, outside the game folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .gog_library import REG_PATH, GogGame

OLD_SUFFIX = ".launchpc-old"
CHUNK = 8 * 1024 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REG_KEY = r"HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\GOG.com\Games"
Progress = Callable[[str], None]


class MoveError(Exception):
    """Raised when a move cannot start or a step fails. Nothing past the failed step runs."""


# ---------------------------------------------------------------- paths and state

def state_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    path = base / "launchpc" / "moves"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class MoveState:
    game_id: str
    name: str
    src: str
    dst: str
    stage: str = "planned"  # planned -> copying -> verified -> done
    reg_backup: str = ""
    entry_ids: list[str] = field(default_factory=list)
    same_drive: bool = False  # renamed in place: no copy, no old folder kept

    @property
    def old_dir(self) -> Path:
        return Path(self.src + OLD_SUFFIX)

    def save(self) -> None:
        (state_dir() / f"{self.game_id}.json").write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, game_id: str) -> MoveState | None:
        path = state_dir() / f"{game_id}.json"
        if not path.is_file():
            return None
        return cls(**json.loads(path.read_text(encoding="utf-8")))

    def forget(self) -> None:
        (state_dir() / f"{self.game_id}.json").unlink(missing_ok=True)


def replace_prefix(value: str, src: str, dst: str) -> str:
    """Swap a leading src folder for dst, case-insensitively, at a path boundary only."""
    src = src.rstrip("\\/")
    head = value[: len(src)]
    if head.lower() != src.lower():
        return value
    rest = value[len(src):]
    if rest and rest[0] not in "\\/":
        return value  # "D:\Games\Metro" must not match "D:\Games\Metro Exodus"
    return dst.rstrip("\\/") + rest


def target_for(game: GogGame, dest_root: Path) -> Path:
    return Path(dest_root) / game.install_dir.name


# ---------------------------------------------------------------- checks

def process_running(image: str) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, creationflags=NO_WINDOW, check=False).stdout
    return image.lower() in out.lower()


def folder_size(path: Path, exclude=None) -> tuple[int, int]:
    """(bytes, files) under path, leaving out what `excluded` matches for this exclude set."""
    total = count = 0
    for root, dirs, files in os.walk(path):
        rel_root = Path(root).relative_to(path)
        if exclude:
            dirs[:] = [d for d in dirs if not excluded(rel_root / d, exclude)]
        for name in files:
            if exclude and excluded(rel_root / name, exclude):
                continue
            total += (Path(root) / name).stat().st_size
            count += 1
    return total, count


def excluded(rel: Path, exclude) -> bool:
    """True when rel (relative to the copy's root) or one of its folders is in exclude.

    exclude holds relative POSIX paths, lower-case: whole folders or single files.
    """
    parts = rel.as_posix().lower().split("/")
    return any("/".join(parts[:i]) in exclude for i in range(1, len(parts) + 1))


def preflight(game: GogGame, dst: Path, *, check_processes: bool = True) -> list[str]:
    """Problems that stop a move from starting. Empty list means go."""
    from . import launch

    src = game.install_dir
    problems = []
    if check_processes and process_running("GalaxyClient.exe"):
        problems.append("GOG Galaxy is running. Quit it (tray icon > Quit) first.")
    if check_processes and launch.game_pids(src):
        problems.append(f"{game.name} is running. Close it first.")
    if dst.resolve() == src.resolve():
        problems.append("The game is already in that folder.")
    elif str(dst.resolve()).lower().startswith(str(src.resolve()).lower() + "\\"):
        problems.append("The target folder is inside the game folder.")
    elif dst.exists():
        problems.append(f"{dst} already exists. Pick another folder or remove it.")
    if Path(str(src) + OLD_SUFFIX).exists():
        problems.append(f"{src}{OLD_SUFFIX} exists from an earlier move. Run cleanup or undo first.")
    anchor = Path(dst.anchor or dst)
    if not anchor.exists():
        problems.append(f"Drive {anchor} does not exist.")
    else:
        needed, _ = folder_size(src)
        free = shutil.disk_usage(anchor).free
        if not same_volume(src, dst) and free < needed + 1024 ** 3:
            problems.append(f"{anchor} has {free / 1024**3:.1f} GB free; the game needs "
                            f"{needed / 1024**3:.1f} GB plus 1 GB headroom.")
    return problems


def same_volume(a: Path, b: Path) -> bool:
    return Path(a).resolve().drive.lower() == Path(b).resolve().drive.lower()


# ---------------------------------------------------------------- copy + verify

def _hash_file(path: Path) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def copy_verified(src: Path, dst: Path, progress: Progress = print, on_bytes=None, exclude=None,
                  manifest: dict | None = None) -> int:
    """Copy src to dst, hashing each file while copying, then re-read and compare the copy.

    Returns the number of files. Raises MoveError on any mismatch; src is only ever read.
    on_bytes(phase, done, total), phase "copy" or "verify", runs after every chunk (copy) and
    every file (verify), for a progress bar; an exception it raises stops the copy (cancel).
    exclude (relative POSIX paths, lower-case) leaves those files and folders out of the copy.
    manifest, when given, is filled with {relative POSIX path: [size, blake2b hex]} of the copy
    (the same hashes the verification used), for a later "verify files".
    """
    exclude = {e.lower().strip("/") for e in exclude} if exclude else None
    total, count = folder_size(src, exclude)
    hashes: dict[str, str] = {}
    done = 0
    next_report = 0
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        if exclude:
            dirs[:] = [d for d in dirs if not excluded(rel_root / d, exclude)]
        (dst / rel_root).mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = rel_root / name
            if exclude and excluded(rel, exclude):
                continue
            h = hashlib.blake2b(digest_size=32)
            with open(src / rel, "rb") as fin, open(dst / rel, "wb") as fout:
                while chunk := fin.read(CHUNK):
                    h.update(chunk)
                    fout.write(chunk)
                    done += len(chunk)
                    if on_bytes:
                        on_bytes("copy", done, total)
                    if done >= next_report:
                        progress(f"  copying {done / 1024**3:6.1f} / {total / 1024**3:.1f} GB")
                        next_report += 5 * 1024 ** 3
            shutil.copystat(src / rel, dst / rel)
            hashes[str(rel)] = h.hexdigest()
    progress(f"  copied {count} files; verifying the copy...")
    checked = verified = 0
    for rel, digest in hashes.items():
        if _hash_file(dst / rel) != digest:
            raise MoveError(f"Copy does not match the original: {rel}")
        checked += 1
        if on_bytes:
            verified += os.path.getsize(dst / rel)
            on_bytes("verify", verified, total)
    _, copied = folder_size(dst)
    if copied != count:
        raise MoveError(f"Copy has {copied} files; the original has {count}.")
    progress(f"  verified {checked} files: the copy matches byte for byte")
    if manifest is not None:
        for rel, digest in hashes.items():
            manifest[Path(rel).as_posix()] = [os.path.getsize(dst / rel), digest]
    return count


def _force_remove(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, onerror=_force_remove)


# ---------------------------------------------------------------- registry + shortcuts

def raw_entries() -> dict[str, dict[str, tuple[object, int]]]:
    """GOG registry entries with original value names and types: {id: {name: (value, type)}}."""
    import winreg

    out: dict[str, dict[str, tuple[object, int]]] = {}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            values = {}
            with winreg.OpenKey(root, sub) as key:
                j = 0
                while True:
                    try:
                        name, value, kind = winreg.EnumValue(key, j)
                    except OSError:
                        break
                    values[name] = (value, kind)
                    j += 1
            out[sub] = values
    return out


def registry_changes(game: GogGame, src: Path, dst: Path,
                     entries: dict[str, dict[str, tuple[object, int]]]) -> dict[str, dict[str, str]]:
    """{entry id: {value name: new text}} for the game and its DLC entries; strings only."""
    import winreg

    text_kinds = {winreg.REG_SZ, winreg.REG_EXPAND_SZ}
    ids = {game.game_id} | {d.game_id for d in game.dlc}
    def depends_on(values: dict[str, tuple[object, int]]) -> str:
        return next((str(v).strip() for n, (v, _) in values.items() if n.lower() == "dependson"), "")

    ids |= {i for i, v in entries.items() if depends_on(v) == game.game_id}
    changes: dict[str, dict[str, str]] = {}
    for entry_id in sorted(ids & entries.keys()):
        for name, (value, kind) in entries[entry_id].items():
            if kind not in text_kinds or not isinstance(value, str):
                continue
            new = replace_prefix(value, str(src), str(dst))
            if new != value:
                changes.setdefault(entry_id, {})[name] = new
    return changes


def _reg_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def reg_file_text(changes: dict[str, dict[str, str]]) -> str:
    lines = ["Windows Registry Editor Version 5.00", ""]
    for entry_id, values in changes.items():
        lines.append(f"[{REG_KEY}\\{entry_id}]")
        lines += [f'"{_reg_escape(n)}"="{_reg_escape(v)}"' for n, v in values.items()]
        lines.append("")
    return "\r\n".join(lines) + "\r\n"


def shortcut_folders(entries: dict[str, dict[str, tuple[object, int]]], entry_ids: list[str]) -> list[str]:
    folders = []
    for entry_id in entry_ids:
        for name, (value, _) in entries.get(entry_id, {}).items():
            if name.lower() == "startmenulink" and isinstance(value, str) and value:
                folders.append(str(Path(value).parent))
    return sorted(set(folders))


_SHORTCUT_PS = r"""
param([string]$Src, [string]$Dst, [string]$Reg, [string]$FolderList)
$ErrorActionPreference = 'Stop'
$Folders = @($FolderList -split '\|' | Where-Object { $_ -and $_ -ne 'none' })
# reg.exe prints its success message on stderr; Windows PowerShell 5.1 turns redirected stderr
# into a terminating error under 'Stop', so run it through Start-Process instead.
if ($Reg -and $Reg -ne 'none') {
  $r = Start-Process reg.exe -ArgumentList @('import', ('"' + $Reg + '"'), '/reg:64') -Wait -PassThru -WindowStyle Hidden
  if ($r.ExitCode) { exit 10 }
}
function Swap([string]$v) {
  $s = $Src.TrimEnd('\')
  if ($v.Length -ge $s.Length -and $v.Substring(0, $s.Length) -ieq $s -and
      ($v.Length -eq $s.Length -or $v[$s.Length] -eq '\')) { return $Dst.TrimEnd('\') + $v.Substring($s.Length) }
  return $v
}
$roots = @($Folders) + @([Environment]::GetFolderPath('CommonDesktopDirectory'), [Environment]::GetFolderPath('DesktopDirectory'))
$sh = New-Object -ComObject WScript.Shell
foreach ($root in $roots) {
  if (-not $root -or -not (Test-Path -LiteralPath $root)) { continue }
  $recurse = $Folders -contains $root
  foreach ($f in Get-ChildItem -LiteralPath $root -Filter *.lnk -File -Recurse:$recurse) {
    $l = $sh.CreateShortcut($f.FullName)
    $t = Swap $l.TargetPath
    if ($t -eq $l.TargetPath) { continue }
    $l.TargetPath = $t
    $l.WorkingDirectory = Swap $l.WorkingDirectory
    $l.IconLocation = Swap $l.IconLocation
    $l.Save()
  }
}
exit 0
"""


def run_elevated(src: Path, dst: Path, reg_file: Path | None, folders: list[str],
                 *, elevate: bool = True) -> None:
    """Import reg_file and retarget shortcuts from src to dst in one UAC-elevated PowerShell."""
    work = Path(tempfile.mkdtemp(prefix="launchpc-move-"))
    try:
        script = work / "repoint.ps1"
        script.write_text(_SHORTCUT_PS, encoding="utf-8-sig")
        inner = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                 "-Src", str(src), "-Dst", str(dst), "-Reg", str(reg_file) if reg_file else "none",
                 "-FolderList", "|".join(folders) or "none"]  # a bare "-" reads as a parameter name
        # Start-Process joins -ArgumentList without quoting, so pass one pre-quoted string.
        # No value ends in a backslash (folders are never drive roots), so "..." is safe.
        command_line = " ".join('"' + a.rstrip("\\") + '"' for a in inner)
        ps_literal = "'" + command_line.replace("'", "''") + "'"
        outer = (f"$p = Start-Process powershell {'-Verb RunAs ' if elevate else ''}-Wait -PassThru -WindowStyle Hidden "
                 f"-ArgumentList {ps_literal}; exit $p.ExitCode")
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", outer],
                                capture_output=True, text=True, creationflags=NO_WINDOW, check=False)
        if result.returncode != 0:
            raise MoveError("The admin step did not finish (UAC declined, or the registry import "
                            f"failed; code {result.returncode}). Nothing was repointed.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def export_backup(state: MoveState) -> Path:
    """reg export of every touched entry into one .reg file in the state folder."""
    backup = state_dir() / f"{state.game_id}-before-move.reg"
    parts = []
    for entry_id in state.entry_ids:
        tmp = state_dir() / f"{entry_id}.tmp.reg"
        subprocess.run(["reg", "export", f"{REG_KEY}\\{entry_id}", str(tmp), "/y", "/reg:64"],
                       capture_output=True, creationflags=NO_WINDOW, check=True)
        text = tmp.read_text(encoding="utf-16")
        tmp.unlink()
        parts.append(text if not parts else text.split("\n", 1)[1])
    backup.write_text("".join(parts), encoding="utf-16")
    return backup


# ---------------------------------------------------------------- commands

@dataclass
class MovePlan:
    game: GogGame
    src: Path
    dst: Path
    size: int
    files: int
    changes: dict[str, dict[str, str]]
    shortcut_folders: list[str]
    problems: list[str]


def plan_move(game: GogGame, dest_root: Path) -> MovePlan:
    src, dst = game.install_dir, target_for(game, dest_root)
    entries = raw_entries()
    changes = registry_changes(game, src, dst, entries)
    size, files = folder_size(src)
    return MovePlan(game, src, dst, size, files, changes,
                    shortcut_folders(entries, list(changes)), preflight(game, dst))


def move_game(game: GogGame, dest_root: Path, progress: Progress = print) -> MoveState:
    """Copy, verify, repoint, keep the old folder. Resumes a move stopped after its copy."""
    plan = plan_move(game, dest_root)
    state = MoveState.load(game.game_id)
    resuming = state is not None and state.stage == "verified" and Path(state.dst) == plan.dst
    if state is not None and state.stage == "copying" and Path(state.dst).exists():
        progress(f"Removing the partial copy from an interrupted move: {state.dst}")
        remove_tree(Path(state.dst))
        state.forget()
        plan = plan_move(game, dest_root)
    elif state is not None and state.stage == "done":
        raise MoveError(f"{game.name} was already moved to {state.dst}. Run cleanup or undo first.")
    if not resuming and plan.problems:
        raise MoveError("Cannot move:\n  " + "\n  ".join(plan.problems))

    if not resuming:
        state = MoveState(game.game_id, game.name, str(plan.src), str(plan.dst), "copying",
                          entry_ids=sorted(plan.changes))
        state.save()
        state.same_drive = same_volume(plan.src, plan.dst)
        if state.same_drive:
            progress("Same drive: the folder will be renamed in place, no copy needed.")
        else:
            copy_verified(plan.src, plan.dst, progress)
        state.stage = "verified"
        state.save()
    else:
        progress("Resuming: the copy was already verified.")

    if state.reg_backup and Path(state.reg_backup).is_file():
        progress("Keeping the registry backup from the first attempt.")  # entries may already point at dst
    else:
        progress("Saving the current registry entries to a backup...")
        state.reg_backup = str(export_backup(state))
        state.save()
    # From here on, use the saved state: after a half-finished admin step the registry may
    # already point at dst, so the game's current install folder is no longer the source.
    src, dst = Path(state.src), Path(state.dst)
    entries = raw_entries()
    changes = registry_changes(game, src, dst, entries)  # empty if the registry is already updated
    folders = shortcut_folders(entries, state.entry_ids)
    progress("Updating the registry and shortcuts (Windows will ask for admin rights)...")
    reg_file = None
    if changes:
        reg_file = state_dir() / f"{game.game_id}-after-move.reg"
        reg_file.write_text(reg_file_text(changes), encoding="utf-16")
    run_elevated(src, dst, reg_file, folders)

    if state.same_drive:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        state.stage = "done"
        state.save()
        progress(f"Renamed to {dst}")
        _retarget_saves(game, src, dst, progress)
        return state
    os.rename(src, state.old_dir)
    state.stage = "done"
    state.save()
    progress(f"Old copy kept as {state.old_dir}")
    _retarget_saves(game, src, dst, progress)
    return state


def _retarget_saves(game: GogGame, old_root: Path, new_root: Path, progress: Progress) -> None:
    """Point the game's save junctions (see gog_saves) at the moved folder."""
    from . import gog_saves

    try:
        for path in gog_saves.retarget(game, old_root, new_root):
            progress(f"Save folder {path} now points into {new_root}")
    except (OSError, gog_saves.SaveError) as error:
        progress(f"Warning: could not repoint the save junctions ({error}). Run `saves link` again.")


def galaxy_path(game_id: str) -> str | None:
    """Galaxy's recorded install folder for a game, read from a temp copy of its database."""
    import sqlite3

    db = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db"
    if not db.is_file():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "g.db"
        shutil.copy2(db, copy)
        for extra in ("-wal", "-shm"):
            if Path(str(db) + extra).is_file():
                shutil.copy2(str(db) + extra, str(copy) + extra)
        con = sqlite3.connect(copy)
        try:
            row = con.execute("SELECT installationPath FROM InstalledBaseProducts WHERE productId = ?",
                              (int(game_id),)).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
    return row[0] if row else None


def cleanup(game_id: str) -> tuple[Path, int]:
    """Delete the old copy of a finished move. Returns (folder, bytes freed)."""
    state = MoveState.load(game_id)
    if state is None or state.stage != "done":
        raise MoveError("No finished move to clean up for that game.")
    old = state.old_dir
    size = folder_size(old)[0] if old.exists() and not state.same_drive else 0
    if old.exists() and not state.same_drive:
        remove_tree(old)
    state.forget()
    return old, size


def pending(game_id: str) -> MoveState | None:
    return MoveState.load(game_id)


def undo(game_id: str, progress: Progress = print) -> MoveState:
    """Put a finished (not yet cleaned up) move back: registry, shortcuts, folder."""
    state = MoveState.load(game_id)
    if state is None or state.stage != "done":
        raise MoveError("No finished move to undo for that game.")
    if not state.same_drive and not state.old_dir.exists():
        raise MoveError(f"The old copy {state.old_dir} is gone; the move cannot be undone.")
    if Path(state.src).exists():
        raise MoveError(f"{state.src} exists again; move it aside first.")
    progress("Restoring the registry entries and shortcuts (Windows will ask for admin rights)...")
    run_elevated(Path(state.dst), Path(state.src), Path(state.reg_backup) if state.reg_backup else None,
                 shortcut_folders(raw_entries(), state.entry_ids))
    if state.same_drive:
        os.rename(state.dst, state.src)
    else:
        os.rename(state.old_dir, state.src)
        new_saves, old_saves = Path(state.dst) / "Saves", Path(state.src) / "Saves"
        if new_saves.is_dir() and not old_saves.exists():
            progress("Carrying the Saves folder (linked after the move) back first...")
            copy_verified(new_saves, old_saves, progress)
        progress(f"Removing the new copy {state.dst}...")
        remove_tree(Path(state.dst))
    _retarget_saves(GogGame(state.game_id, state.name, Path(state.src), ()), Path(state.dst),
                    Path(state.src), progress)
    state.forget()
    return state
