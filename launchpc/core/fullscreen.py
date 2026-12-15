r"""Every game borderless fullscreen: no frame, the whole display, nothing to drop out of.

Two parts:

1. Before each launch (`before_play`), settings files that ask for exclusive fullscreen are
   switched to a window, so the game opens as a normal window that part 2 then makes
   borderless. Exclusive fullscreen drops back to a window, or minimises, as soon as anything
   else takes focus (seen with Resident Evil Village, 2026-12-06). Only these files and keys:
     - RE Engine settings next to the exe (`<exe>_config.ini`, `config.ini`, `local_config.ini`):
       [RenderConfig] WindowMode=FullScreen -> Normal.
     - Capcom MT Framework and RE HD Remaster `config.ini` among the game's saves: FullScreen=ON
       -> OFF, and Resolution set to the size of the display the game opens on.
     - Unreal `GameUserSettings.ini` among the game's saves: FullscreenMode,
       LastConfirmedFullscreenMode and PreferredFullscreenMode 0 (exclusive) -> 1 (borderless).
     - Remedy Northlight `renderer.ini` (Control; JSON) next to the exe or among the saves:
       "m_eWindowMode" 1 (exclusive) -> 2 (borderless).
   A file is copied to <library>\presets\<game id>\ before LaunchPC first changes it on a PC.
   Games that keep their display settings in encrypted save data (Resident Evil 2, 3, 7) are
   left to part 2.

2. While the game runs (`Watcher`), once a second, its main window (the largest visible window of a process
   from the game folder, at least half its display, not minimised) loses its frame and is
   placed over the whole display it is on. A game that puts its frame back more than
   `MAX_FIXES` times keeps it: no fight. A window that already covers its display with no
   frame (borderless, or exclusive fullscreen) is left alone.

Per game, `window` = "" (borderless, the default) or "game" (leave the game's own choice).
"""

from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from ctypes import wintypes
from pathlib import Path

from .library import Game, Library, LibraryError

MODES = ("", "game")
MAX_FIXES = 5
POLL = 0.5

GWL_STYLE, GWL_EXSTYLE = -16, -20
FRAME = 0x00C00000 | 0x00040000 | 0x00020000 | 0x00010000 | 0x00080000  # caption, sizing, min, max, sysmenu
EX_FRAME = 0x00000001 | 0x00000200 | 0x00020000 | 0x00000100  # dlgmodal, client, static, window edges
SWP_FRAMECHANGED, SWP_NOOWNERZORDER, SWP_NOACTIVATE, SWP_ASYNCWINDOWPOS = 0x0020, 0x0200, 0x0010, 0x4000
SW_RESTORE = 9

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_long)
user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, wintypes.UINT)
user32.IsZoomed.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
user32.IsHungAppWindow.argtypes = (wintypes.HWND,)
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))


# ------------------------------------------------------------ part 1: settings files

def _set_keys(text: str, wanted: dict[str, str], only_if: dict[str, set[str]] | None = None,
              newline: str = "\r\n") -> str:
    """text with every `key=value` line whose key is in wanted set to it (any section).

    With only_if, a key is changed only when its current value (case ignored) is in only_if[key].
    """
    out = []
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        k = key.strip()
        match = next((w for w in wanted if w.lower() == k.lower()), None) if sep else None
        if match and (only_if is None or match not in only_if or value.strip().lower() in only_if[match]):
            line = f"{key}={wanted[match]}"
        out.append(line)
    return newline.join(out) + (newline if text.endswith(("\n", "\r")) else "")


def re_engine_files(lib: Library, game: Game) -> list[Path]:
    from . import display

    path = display.re_engine(lib, game)
    if path is None:
        return []
    names = (path.name, "config.ini", "local_config.ini")
    return [path.parent / n for n in dict.fromkeys(names) if (path.parent / n).is_file()]


def _saves_files(lib: Library, game: Game, name: str) -> list[Path]:
    saves = lib.folder(game) / "Saves"
    if not saves.is_dir():
        return []
    found = []
    for root, dirs, files in os.walk(saves):
        dirs[:] = [d for d in dirs if d.lower() not in ("remote", "savegames", "savegame", "save")]
        found += [Path(root) / f for f in files if f.lower() == name.lower()]
        if len(found) > 20:
            break
    return found


def _unreal_outside(lib: Library, game: Game) -> list[Path]:
    """Unreal games whose `Saved\\SaveGames` alone is linked into the library keep their
    settings next to it, in `Saved\\Config\\Windows*\\GameUserSettings.ini` outside the library."""
    from . import saves

    found = []
    try:
        locs = saves.locations(lib, game)
    except OSError:
        return []
    for loc in locs:
        p = Path(loc.path)
        if p.name.lower() != "savegames":
            continue
        config = p.parent / "Config"
        if config.is_dir():
            found += sorted(config.glob("Windows*/GameUserSettings.ini"))
    return found


def display_size(game: Game) -> tuple[int, int] | None:
    """Pixels of the display the game opens on: its chosen one, else the main one."""
    from . import display

    found = display.monitors()
    name = display.resolve(game.display, found) if game.display else ""
    pick = next((m for m in found if m["name"] == name), None) or next((m for m in found if m["primary"]), None)
    return (pick["width"], pick["height"]) if pick else None


def plan(lib: Library, game: Game) -> list[tuple[Path, dict[str, str], dict[str, set[str]] | None]]:
    """(file, keys to set, only-if-current-value) for each file this game would have changed."""
    out = []
    for f in re_engine_files(lib, game):
        out.append((f, {"WindowMode": "Normal"}, {"WindowMode": {"fullscreen"}}))
    size = display_size(game)
    for f in _saves_files(lib, game, "config.ini"):
        keys = {"FullScreen": "OFF"}
        if size:
            keys["Resolution"] = f"{size[0]}x{size[1]}"
        out.append((f, keys, {"FullScreen": {"on"}, "Resolution": {"*"}}))
    unreal = _saves_files(lib, game, "GameUserSettings.ini")
    unreal += [f for f in _unreal_outside(lib, game) if f not in unreal]
    for f in unreal:
        keys = {"FullscreenMode": "1", "LastConfirmedFullscreenMode": "1", "PreferredFullscreenMode": "1"}
        out.append((f, keys, {k: {"0"} for k in keys}))
    for f in remedy_files(lib, game):
        out.append((f, {"m_eWindowMode": "2"}, {"m_eWindowMode": {"1"}}))
    return out


def remedy_files(lib: Library, game: Game) -> list[Path]:
    """Remedy Northlight `renderer.ini` (JSON, objectType rend::UserRendererSettings): next to the
    exe in the game folder, or among the game's saves."""
    root = lib.folder(game) / "renderer.ini"
    found = [root] if root.is_file() else []
    found += [f for f in _saves_files(lib, game, "renderer.ini") if f not in found]
    return found


def _change_json(text: str, keys: dict[str, str], only_if) -> str:
    """Remedy settings: `"key": value` lines, only in a rend::UserRendererSettings file."""
    if "rend::UserRendererSettings" not in text:
        return text
    for key, value in keys.items():
        allowed = (only_if or {}).get(key)

        def swap(m: re.Match, value=value, allowed=allowed) -> str:
            return m.group(0) if allowed and m.group(2) not in allowed else m.group(1) + value

        text = re.sub(rf'("{re.escape(key)}"\s*:\s*)(-?\d+)', swap, text)
    return text


def _change(text: str, keys: dict[str, str], only_if, newline: str) -> str:
    """Apply one plan entry. Resolution ({"*"}) changes only when FullScreen is being switched."""
    if text.lstrip().startswith("{"):
        return _change_json(text, keys, only_if)
    if only_if and only_if.get("Resolution") == {"*"}:
        if not re.search(r"(?im)^\s*FullScreen\s*=\s*ON\s*$", text):
            return text
        only_if = {k: v for k, v in only_if.items() if k != "Resolution"}
    return _set_keys(text, keys, only_if, newline)


def apply(lib: Library, game: Game) -> list[str]:
    """Switch the game's exclusive-fullscreen settings to a window. Returns what changed."""
    from .presets import _backup, _read

    if game.window == "game":
        return []
    changed = []
    for path, keys, only_if in plan(lib, game):
        try:
            text, enc, newline = _read(path)
        except OSError:
            continue
        new = _change(text, keys, only_if, newline)
        if new == text:
            continue
        if not os.access(path, os.W_OK):
            raise LibraryError(f"{path} is read-only; LaunchPC left it as it is.")
        _backup(lib, game, path)
        tmp = path.with_name(path.name + ".launchpc.tmp")
        tmp.write_text(new, encoding=enc, newline="")
        os.replace(tmp, path)
        changed.append(path.name)
    return changed



def compat_layers(lib: Library, game: Game) -> tuple[str, ...]:
    """Windows compatibility layers to start the game with. Older RE Engine games (RE2, RE3, RE7)
    do not declare DPI awareness, so on a scaled display Windows stretches their window past the
    display (2400x1105 on a 1920x1080 display at 125 %) and the watcher cannot hold it in place.
    HighDpiAware gives them real pixels. Process-only: nothing is written to the registry."""
    if game.window == "game":
        return ()
    try:
        return ("HighDpiAware",) if re_engine_files(lib, game) else ()
    except OSError:
        return ()

def before_play(lib: Library, game: Game) -> None:
    """Called right before a launch; quiet on any problem (the game then uses its own settings)."""
    try:
        apply(lib, game)
    except (LibraryError, OSError):
        pass


def set_mode(lib: Library, game_id: str, mode: str) -> Game:
    mode = {"borderless": ""}.get((mode or "").strip().lower(), (mode or "").strip().lower())
    if mode not in MODES:
        raise LibraryError("Window: borderless (the default) or game (leave the game's own choice).")
    return lib.update(game_id, lambda g: setattr(g, "window", mode))


# ------------------------------------------------------------ part 2: the window

def monitor_rect(hwnd) -> tuple[int, int, int, int]:
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(_MonitorInfo)
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info))
    m = info.rcMonitor
    return m.left, m.top, m.right, m.bottom


def needs_fix(style: int, rect: tuple[int, int, int, int], mon: tuple[int, int, int, int]) -> bool:
    """A frame, or not exactly the display."""
    return bool(style & FRAME) or rect != mon


def make_borderless(hwnd) -> None:
    if user32.IsZoomed(hwnd):
        user32.ShowWindowAsync(hwnd, SW_RESTORE)  # a maximised window keeps its frame size otherwise
    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    user32.SetWindowLongW(hwnd, GWL_STYLE, style & ~FRAME)
    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex & ~EX_FRAME)
    left, top, right, bottom = monitor_rect(hwnd)
    user32.SetWindowPos(hwnd, None, left, top, right - left, bottom - top,
                        SWP_FRAMECHANGED | SWP_NOOWNERZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS)


class Watcher:
    """Makes the game's main window borderless fullscreen while it runs. start() / stop()."""

    def __init__(self, folder: Path, poll: float = POLL, size: tuple[int, int] | None = None, log=None):
        self.folder, self.poll, self.size = Path(folder), poll, size
        self.log = log  # play.log line for each change (core/playlog.py)
        self.fixes: dict[int, int] = {}
        self.answered: dict[int, int] = {}  # dialog -> times answered (core/dialogs.py)
        self.notes: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="borderless", daemon=True)

    def start(self) -> "Watcher":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def main_window(self):
        from ..engine import launch
        from .windowcheck import NOT_MAIN_CLASSES, top_windows

        pids = set(launch.game_pids(self.folder))
        best = None
        for hwnd, w in top_windows().items():
            if w["pid"] not in pids or w["cls"] in NOT_MAIN_CLASSES or user32.IsIconic(hwnd):
                continue
            l, t, r, b = w["rect"]
            ml, mt, mr, mb = monitor_rect(hwnd)
            area = (r - l) * (b - t)
            if area * 2 < (mr - ml) * (mb - mt):
                continue  # a splash, a launcher or a dialog, not the game
            if best is None or area > best[0]:
                best = (area, hwnd)
        return best[1] if best else None

    def step(self) -> None:
        hwnd = self.main_window()
        if not hwnd or self.fixes.get(hwnd, 0) >= MAX_FIXES or user32.IsHungAppWindow(hwnd):
            return  # a game busy loading would block the style change until it answers
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
        mon = monitor_rect(hwnd)
        if needs_fix(style, (r.left, r.top, r.right, r.bottom), mon):
            make_borderless(hwnd)
            self.fixes[hwnd] = self.fixes.get(hwnd, 0) + 1
            if self.log:
                self.log(f"watcher: window {hwnd} {'framed' if style & FRAME else 'no frame'} "
                         f"{r.right - r.left}x{r.bottom - r.top} at {r.left},{r.top} -> borderless "
                         f"{mon[2] - mon[0]}x{mon[3] - mon[1]} at {mon[0]},{mon[1]} "
                         f"(fix {self.fixes[hwnd]} of {MAX_FIXES})")

    def answer_dialogs(self) -> None:
        """Start-up dialogs the game asks every time (core/dialogs.py), at most 3 tries each."""
        from ..engine import launch
        from . import dialogs
        from .windowcheck import top_windows

        pids = set(launch.game_pids(self.folder))
        for hwnd, w in top_windows().items():
            if w["pid"] in pids and w["cls"] == "#32770" and self.answered.get(hwnd, 0) < 3:
                note = dialogs.answer(hwnd, self.size)
                if note:
                    self.answered[hwnd] = self.answered.get(hwnd, 0) + 1
                    self.notes.append(note)
                    if self.log:
                        self.log(f"dialog answered: {note}")

    def _run(self) -> None:
        try:  # real pixels on a scaled display
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
        while not self._stop.wait(self.poll):
            try:
                self.answer_dialogs()
            except OSError:
                pass
            try:
                self.step()
            except OSError:
                pass


def watch(lib: Library, game: Game, log=None) -> Watcher | None:
    """Start the watcher for this game, unless it is left to its own choice."""
    if game.window == "game":
        return None
    try:
        size = display_size(game)
    except OSError:
        size = None
    return Watcher(lib.folder(game), size=size, log=log).start()
