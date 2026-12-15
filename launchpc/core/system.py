r"""PC power actions and "Start with Windows in Couch mode", for the Couch mode power menu.

Power: sleep (powrprof SetSuspendState: sleep, never hibernate when asked for sleep), restart and
shut down (`shutdown /r|/s /t 0`). The page asks the user to confirm every one first; nothing
here runs on its own.

Start with Windows: one value, HKCU\Software\Microsoft\Windows\CurrentVersion\Run\LaunchPC =
"<LaunchPC.exe>" --couch. Only for the packaged exe (a source run has no stable exe to start).
Off unless the user turns it on.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "LaunchPC"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def packaged_exe() -> Path | None:
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False) and exe.suffix.lower() == ".exe":
        return exe.resolve()
    return None


def autostart_command(exe: Path) -> str:
    return f'"{exe}" --couch'


def autostart_status() -> dict:
    import winreg

    exe = packaged_exe()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, VALUE)
    except OSError:
        value = ""
    return {"available": exe is not None, "on": bool(value),
            "current": bool(exe) and value == autostart_command(exe), "command": value}


def set_autostart(on: bool) -> dict:
    import winreg

    exe = packaged_exe()
    if on and exe is None:
        return {**autostart_status(), "error": "Only the packaged LaunchPC.exe can start with Windows."}
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            winreg.SetValueEx(key, VALUE, 0, winreg.REG_SZ, autostart_command(exe))
        else:
            try:
                winreg.DeleteValue(key, VALUE)
            except FileNotFoundError:
                pass
    return {**autostart_status(), "error": ""}


def power(action: str) -> dict:
    """sleep / restart / shutdown. Returns {"ok", "error"}. The caller has confirmed with the user."""
    if action == "sleep":
        import ctypes

        ok = bool(ctypes.WinDLL("powrprof").SetSuspendState(False, False, False))
        return {"ok": ok, "error": "" if ok else "Windows refused to sleep."}
    args = {"restart": ["shutdown", "/r", "/t", "0"], "shutdown": ["shutdown", "/s", "/t", "0"]}.get(action)
    if args is None:
        return {"ok": False, "error": f"Unknown power action {action!r}."}
    r = subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW, check=False)
    return {"ok": r.returncode == 0, "error": (r.stderr or r.stdout).strip() if r.returncode else ""}
