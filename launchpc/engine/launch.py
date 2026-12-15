"""Start games: `play`, and the launch test (does a game start with its store client closed?).

Launch test, Steam: starts the game's exe while Steam is not running, watches it, then closes it.
  - Steam starts by itself  -> the game asked Steam to relaunch it: it needs Steam.
  - The game exits quickly  -> it probably could not reach Steam (or it is only a launcher).
  - Still running at the end, Steam never started -> it runs without Steam.

Launch test, GOG: the same with GOG Galaxy closed. GOG games are DRM-free, so Galaxy starting is
not a failure: the test keeps watching and reports that the game asked for Galaxy (usually for
achievements or online features through Galaxy64.dll).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
_CONSOLE_SUBSYSTEM = 3  # IMAGE_SUBSYSTEM_WINDOWS_CUI
# Crash helpers are matched by their full role (CrashReportClient, crashpad_handler, CrashSender):
# a bare "crash" would also skip games such as CrashBandicoot4.exe.
_SKIP = re.compile(
    r"unins|crash_?(pad|handler|sender|dump|uploader|monitor|reporter)|redist|vc_?redist|dxsetup|dotnet|setup|install|report|helper|easyanticheat|be(service|launcher)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Client:
    name: str     # shown to the user
    process: str  # image name of the client's main process


STEAM = Client("Steam", "steam.exe")
GALAXY = Client("GOG Galaxy", "GalaxyClient.exe")


def process_running(image: str) -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, creationflags=NO_WINDOW, check=False,
    ).stdout
    return f'"{image.lower()}"' in out.lower()


def steam_running() -> bool:
    return process_running(STEAM.process)


def galaxy_running() -> bool:
    return process_running(GALAXY.process)


def pick_exe(game_dir: Path) -> Path | None:
    """Best guess at the game's main exe: the largest non-helper exe, root folder first."""
    def candidates(paths):
        return [p for p in paths if p.is_file() and not _SKIP.search(p.name)
                and not p.name.endswith(".unpacked.exe")]

    for pool in (candidates(game_dir.glob("*.exe")), candidates(game_dir.rglob("*.exe"))):
        if pool:
            return max(pool, key=lambda p: p.stat().st_size)
    return None


def command_line(exe: Path, arguments: str = "") -> str:
    """The exe quoted, then the raw argument text exactly as the store wrote it."""
    line = subprocess.list2cmdline([str(exe)])
    return f"{line} {arguments}" if arguments.strip() else line


@dataclass
class LaunchResult:
    outcome: str  # "runs", "started_steam", "exited"
    seconds: float
    exit_code: int | None = None
    client: str = STEAM.name
    galaxy_started: bool = False  # GOG only: Galaxy came up while the game ran

    @property
    def verdict(self) -> str:
        if self.client == GALAXY.name:
            return self._gog_verdict()
        if self.outcome == "runs":
            return f"Ran {self.seconds:.0f}s with Steam closed: it works without Steam."
        if self.outcome == "started_steam":
            return "The game started Steam to relaunch itself: it needs Steam and is not DRM-free."
        return (
            f"The game exited after {self.seconds:.0f}s (code {self.exit_code}). It likely needs "
            "Steam, or this exe is only a launcher; try --exe with the real game exe."
        )

    def _gog_verdict(self) -> str:
        if self.outcome == "runs":
            text = f"Started with GOG Galaxy closed and ran {self.seconds:.0f}s: it runs without Galaxy."
        else:
            text = (f"The game exited after {self.seconds:.0f}s (code {self.exit_code}). "
                    "This task may only be a launcher, or the game failed to start; "
                    "try playing it to see any error.")
        if self.galaxy_started:
            text += (" GOG Galaxy started during the test: the game asked for it, usually for "
                     "achievements or online features. Galaxy was left running; quit it if "
                     "you do not want it.")
        return text


def process_paths() -> list[tuple[int, str]]:
    """(PID, exe path) of every process this user can query, via the Win32 API (no child process).

    Uses EnumProcesses and QueryFullProcessImageNameW with PROCESS_QUERY_LIMITED_INFORMATION,
    which also works for most elevated processes. Processes that refuse are skipped.
    """
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    size = 4096
    while True:
        pids = (wintypes.DWORD * size)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "EnumProcesses failed")
        if needed.value < ctypes.sizeof(pids):
            break
        size *= 2
    out = []
    buf = ctypes.create_unicode_buffer(32768)
    for pid in pids[:needed.value // ctypes.sizeof(wintypes.DWORD)]:
        if not pid:
            continue
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            length = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(length)):
                out.append((int(pid), buf.value))
        finally:
            k32.CloseHandle(handle)
    return out


def _process_paths_powershell() -> list[tuple[int, str]]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "Get-CimInstance Win32_Process | Where-Object ExecutablePath | "
         "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)\" }"],
        capture_output=True, text=True, creationflags=NO_WINDOW, check=False,
    ).stdout
    found = []
    for line in out.splitlines():
        pid, _, path = line.partition("|")
        if pid.isdigit():
            found.append((int(pid), path))
    return found


def game_pids(game_dir: Path) -> list[int]:
    """PIDs of running processes whose exe lives inside the game folder."""
    prefix = str(game_dir.resolve()).lower().rstrip("\\") + "\\"
    try:
        procs = process_paths()
    except (OSError, AttributeError):
        procs = _process_paths_powershell()
    return [pid for pid, path in procs if path.lower().startswith(prefix)]


def _kill(pids: list[int]) -> None:
    for pid in pids:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, creationflags=NO_WINDOW, check=False)


def no_admin_env(layers: tuple[str, ...] = ()) -> dict:
    """This process's environment plus RunAsInvoker: Windows starts the game with normal rights
    and no admin prompt, even when its exe is set to "Run as administrator" or asks for it.
    Extra compatibility layers (such as HighDpiAware) are added after it."""
    return {**os.environ, "__COMPAT_LAYER": " ".join(("RunAsInvoker", *layers))}


def _popen(exe: Path, args: list | str, layers: tuple[str, ...] = (), **kwargs) -> subprocess.Popen:
    """subprocess.Popen without elevation; a plain message if Windows still asks for admin."""
    try:
        return subprocess.Popen(args, env=no_admin_env(layers), **kwargs)
    except OSError as error:
        if getattr(error, "winerror", None) == 740:
            raise RuntimeError(f"{exe.name} is set to run as administrator, so Windows will not start it from here. "
                               "In its Properties > Compatibility, untick \"Run this program as an administrator\".") from error
        raise


def is_console_exe(exe: Path) -> bool:
    """True when exe is built for the console subsystem (its PE header says so)."""
    try:
        with open(exe, "rb") as f:
            head = f.read(1024)
        if head[:2] != b"MZ":
            return False
        pe = int.from_bytes(head[0x3C:0x40], "little")
        if head[pe:pe + 4] != b"PE\0\0":
            return False
        # optional header starts after the 4-byte signature and 20-byte file header;
        # Subsystem is at offset 68 in both PE32 and PE32+.
        at = pe + 24 + 68
        return int.from_bytes(head[at:at + 2], "little") == _CONSOLE_SUBSYSTEM
    except (OSError, ValueError):
        return False


def play(exe: Path, arguments: str = "", working_dir: Path | None = None,
         layers: tuple[str, ...] = ()) -> int:
    """Start a game and leave it running. Returns its process ID.

    A console-subsystem game (Streets of Rage 4) gets its own console, hidden, as it would when
    a store client starts it: with its standard handles sent to NUL, a call such as
    Console.Clear fails and the game exits at once. Other games keep NUL handles.
    """
    if not exe.is_file():
        raise RuntimeError(f"Game exe not found: {exe}")
    if is_console_exe(exe):
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        hidden.wShowWindow = 0  # SW_HIDE: applies to the new console window
        proc = _popen(exe, command_line(exe, arguments), layers, cwd=working_dir or exe.parent,
                      creationflags=NEW_GROUP | NEW_CONSOLE, startupinfo=hidden)
        return proc.pid
    proc = _popen(
        exe, command_line(exe, arguments), layers, cwd=working_dir or exe.parent, creationflags=NEW_GROUP,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return proc.pid


def launch_test(exe: Path, game_dir: Path, seconds: int = 20, *, arguments: str = "",
                working_dir: Path | None = None, client: Client = STEAM,
                hidden: bool = False) -> LaunchResult:
    """Start exe with the store client closed and report whether the game keeps running.

    Any process running from game_dir counts as the game, so stub launchers that start the
    real exe and exit (common with Unreal games) are handled. Everything started from
    game_dir is closed at the end; a client the game started is left alone.
    """
    if process_running(client.process):
        raise RuntimeError(f"{client.name} is running. Exit it completely (tray icon > Exit) "
                           "and try again.")
    if game_pids(game_dir):
        raise RuntimeError("The game is already running. Close it and try again.")
    gog = client is GALAXY
    proc = _popen(exe, command_line(exe, arguments), cwd=working_dir or exe.parent,
                  creationflags=NO_WINDOW if hidden else 0)
    start = time.monotonic()
    galaxy = False

    def result(outcome: str, elapsed: float, code: int | None = None) -> LaunchResult:
        return LaunchResult(outcome, elapsed, code, client.name, galaxy)

    try:
        while (elapsed := time.monotonic() - start) < seconds:
            if process_running(client.process):
                if not gog:
                    return result("started_steam", elapsed)
                galaxy = True
            code = proc.poll()
            if code is not None and not game_pids(game_dir):
                # Give a relaunch through the client a moment to show up.
                time.sleep(2)
                if process_running(client.process):
                    if not gog:
                        return result("started_steam", elapsed)
                    galaxy = True
                if not game_pids(game_dir):
                    return result("exited", time.monotonic() - start, code)
            time.sleep(1)
        return result("runs", seconds)
    finally:
        if proc.poll() is None:
            _kill([proc.pid])
        _kill(game_pids(game_dir))
