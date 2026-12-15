"""Start Menu (and optional desktop) shortcut to LaunchPC.exe, so it can be pinned.

Windows does not let a program pin itself to Start or the taskbar; the user pins from the
Start Menu entry (right-click > Pin to Start / Pin to taskbar). This module creates that entry:
%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\LaunchPC.lnk, pointing at the library's
LaunchPC.exe with its icon (the LaunchPC logo built into the exe), plus "LaunchPC Couch",
which starts it full screen for a controller (`--couch`).

`ensure` runs when the packaged app starts: it creates the shortcut if there is none, and
repoints it when its target is gone (the library moved or this is a new PC). A shortcut that
points at another LaunchPC.exe that still exists is left alone (another copy of the library).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..engine.gog_move import NO_WINDOW
from .settings import load_settings, save_settings

NAME = "LaunchPC"


def start_menu_dir() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / \
        "Microsoft" / "Windows" / "Start Menu" / "Programs"


def desktop_dir() -> Path:
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                          "[Environment]::GetFolderPath('Desktop')"],
                         capture_output=True, text=True, creationflags=NO_WINDOW, check=False).stdout.strip()
    return Path(out) if out else Path.home() / "Desktop"


def _ps(script: str) -> str:
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, creationflags=NO_WINDOW, check=False)
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "PowerShell failed")
    return result.stdout.strip()


def _q(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def target_of(link: Path) -> str:
    if not link.is_file():
        return ""
    return _ps(f"(New-Object -ComObject WScript.Shell).CreateShortcut({_q(link)}).TargetPath")


def create(exe: Path, link: Path, arguments: str = "") -> Path:
    exe = Path(exe).resolve()
    link.parent.mkdir(parents=True, exist_ok=True)
    _ps("$s = (New-Object -ComObject WScript.Shell).CreateShortcut(" + _q(link) + "); "
        f"$s.TargetPath = {_q(exe)}; $s.Arguments = {_q(arguments)}; $s.WorkingDirectory = {_q(exe.parent)}; "
        f"$s.IconLocation = {_q(str(exe) + ',0')}; "
        "$s.Description = 'LaunchPC: your offline game library'; $s.Save()")
    return link


def ensure(exe: Path | None = None) -> str:
    """Create or repoint the Start Menu shortcut for the running LaunchPC.exe. Returns a note."""
    exe = Path(exe or sys.executable).resolve()
    if exe.suffix.lower() != ".exe" or exe.name.lower().startswith("python"):
        return ""  # running from source, not the packaged app
    link = start_menu_dir() / f"{NAME}.lnk"
    couch = start_menu_dir() / f"{NAME} Couch.lnk"  # full screen, controller-first
    if link.is_file() and couch.is_file() and load_settings().get("shortcut_exe") == str(exe):
        return ""  # made or checked for this exe before: skip starting PowerShell
    current = target_of(link)
    if current and Path(current).resolve() == exe:
        if not couch.is_file():
            create(exe, couch, "--couch")
        save_settings(shortcut_exe=str(exe))
        return ""
    if current and Path(current).is_file():
        return ""  # points at another existing copy of the library: leave it
    create(exe, link)
    create(exe, couch, "--couch")
    save_settings(shortcut_exe=str(exe))
    return f"Start Menu shortcut {'repointed' if current else 'created'}: {exe}"
