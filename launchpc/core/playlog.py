r"""play.log: what happened during each game start, one line per event, in the library folder.

Written so a start that shows no screen can be traced afterwards (GTA V, 2026-12-06). Each line:
`<date> <time>  <game name>: <event>`. Events:
  - start: exe, arguments, process ID, window mode, compatibility layers.
  - process started / ended (exe name, process ID, exit code) for every process from the game folder.
  - window shown / gone (class, title, size, fullscreen or windowed) for the game's top-level windows.
  - watcher changes (frame removed, window resized) and answered dialogs (core/fullscreen.py).
  - a new crash dump (Rockstar's CrashLogs folders, Windows' CrashDumps, the game folder).
  - session end: seconds, and whether LaunchPC ended the game.
A `Tracker` thread looks once a second while the game runs. The file is moved to play.log.old
once it passes MAX_BYTES. Logging never stops or slows a game: every error is swallowed.
"""

from __future__ import annotations

import ctypes
import glob
import os
import threading
import time
from ctypes import wintypes
from pathlib import Path

from .library import Game, Library

LOG_FILE = "play.log"
MAX_BYTES = 1_000_000
POLL = 1.0
STILL_ACTIVE = 259

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
QUERY_AND_WAIT = 0x1000 | 0x100000  # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE

_lock = threading.Lock()
_early: dict[int, tuple[int, str]] = {}  # pid -> (handle, exe name), opened right at the launch


def write(lib: Library, game: Game | None, message: str) -> None:
    """Append one line to <library>/play.log. Never raises."""
    try:
        path = Path(lib.root) / LOG_FILE
        with _lock:
            try:
                if path.stat().st_size > MAX_BYTES:
                    os.replace(path, path.with_name(LOG_FILE + ".old"))
            except OSError:
                pass
            name = game.name if game else "-"
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {name}: {message}\n")
    except Exception:
        pass


def _open(pid: int):
    try:
        return kernel32.OpenProcess(QUERY_AND_WAIT, False, pid) or None
    except Exception:
        return None


def exit_code(handle) -> int | None:
    """The process's exit code, or None while it still runs (or when it cannot be read)."""
    code = wintypes.DWORD()
    try:
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
    except Exception:
        return None
    return None if code.value == STILL_ACTIVE else code.value


def code_text(code: int | None) -> str:
    if code is None:
        return "exit code unknown"
    return f"exit code {code}" if code < 0x10000 else f"exit code 0x{code:08X}"


def started(lib: Library, game: Game, exe: Path, arguments: str, pid: int, layers: tuple[str, ...]) -> None:
    """The launch line; the launched process is opened at once, so a quick exit still has a code."""
    handle = _open(pid)
    if handle:
        with _lock:
            _early[pid] = (handle, exe.name)
    write(lib, game, f"start {exe} {arguments}".rstrip()
          + f" (pid {pid}, window {game.window or 'borderless'}"
          + (f", layers {' '.join(layers)}" if layers else "") + ")")


def dump_folders(game_folder: Path) -> list[str]:
    """Glob patterns of folders where crash dumps land."""
    local = os.environ.get("LOCALAPPDATA", "")
    pats = [str(Path(game_folder) / "*.dmp")]
    if local:
        pats += [os.path.join(local, "Rockstar Games", "*", "CrashLogs", "*.dmp"),
                 os.path.join(local, "CrashDumps", "*.dmp")]
    return pats


def _dumps(patterns: list[str]) -> dict[str, int]:
    found = {}
    for pat in patterns:
        for p in glob.glob(pat):
            try:
                found[p] = os.path.getsize(p)
            except OSError:
                pass
    return found


def describe_window(w: dict) -> str:
    l, t, r, b = w["rect"]
    title = (w.get("title") or "").strip()
    return f"{w['cls']}" + (f' "{title}"' if title else "") + f" {r - l}x{b - t} at {l},{t}"


class Tracker:
    """Logs processes, windows and crash dumps of one game while it runs. start() / stop()."""

    def __init__(self, lib: Library, game: Game, poll: float = POLL):
        self.lib, self.game, self.poll = lib, game, poll
        self.folder = lib.folder(game)
        self.began = time.monotonic()
        self.procs: dict[int, tuple[object, str]] = {}  # pid -> (handle or None, exe name)
        self.windows: dict[int, str] = {}  # hwnd -> description
        self.patterns = dump_folders(self.folder)
        self.dumps = _dumps(self.patterns)  # there before the start
        self.new_dumps: dict[str, int] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="playlog", daemon=True)

    def log(self, message: str) -> None:
        write(self.lib, self.game, f"[{time.monotonic() - self.began:5.0f}s] {message}")

    def start(self) -> "Tracker":
        self._thread.start()
        return self

    def stop(self, seconds: float | None = None, forced: bool = False) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
        try:
            self.step(final=True)
        except Exception:
            pass
        for pid, (handle, _) in self.procs.items():
            if handle:
                kernel32.CloseHandle(handle)
        self.procs.clear()
        end = f"session ended after {seconds:.0f} s" if seconds is not None else "session ended"
        self.log(end + (", ended by LaunchPC" if forced else ""))

    # ---------------------------------------------------------------- one look

    def _processes(self) -> dict[int, str]:
        from ..engine import launch

        prefix = str(self.folder.resolve()).lower().rstrip("\\") + "\\"
        try:
            procs = launch.process_paths()
        except (OSError, AttributeError):
            procs = launch._process_paths_powershell()
        return {pid: os.path.basename(path) for pid, path in procs if path.lower().startswith(prefix)}

    def step(self, final: bool = False) -> None:
        running = {} if final else self._processes()
        for pid, name in running.items():
            if pid not in self.procs:
                with _lock:
                    early = _early.pop(pid, None)
                handle = early[0] if early else _open(pid)
                self.procs[pid] = (handle, name)
                self.log(f"process started: {name} (pid {pid})")
        for pid in [p for p in self.procs if p not in running]:
            handle, name = self.procs[pid]
            code = exit_code(handle) if handle else None
            if final and code is None and handle:
                continue  # still running at the end: left as it is
            self.log(f"process ended: {name} (pid {pid}, {code_text(code)})")
            if handle:
                kernel32.CloseHandle(handle)
            del self.procs[pid]
        if not final:
            self._windows(set(running))
        self._check_dumps()

    def _windows(self, pids: set[int]) -> None:
        from .windowcheck import top_windows

        now = {h: w for h, w in top_windows().items() if w["pid"] in pids}
        for hwnd, w in now.items():
            text = describe_window(w)
            if hwnd not in self.windows:
                self.log(f"window shown: {text}")
            elif self.windows[hwnd] != text:
                self.log(f"window changed: {text}")
            self.windows[hwnd] = text
        for hwnd in [h for h in self.windows if h not in now]:
            self.log(f"window gone: {self.windows.pop(hwnd)}")

    def _check_dumps(self) -> None:
        """A dump that was not there at the start: logged when it appears and when its size changes."""
        for path, size in _dumps(self.patterns).items():
            if path in self.dumps:
                continue  # from an earlier session
            if self.new_dumps.get(path) != size:
                self.log(f"crash dump: {path} ({size} bytes)")
                self.new_dumps[path] = size

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                self.step()
            except Exception:
                pass


def track(lib: Library, game: Game) -> Tracker | None:
    try:
        return Tracker(lib, game).start()
    except Exception:
        return None
