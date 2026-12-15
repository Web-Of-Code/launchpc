"""Window check: start a game the way Play does and watch its windows.

For a set time it samples, once a second, the game's main window (the largest visible window
of any process running from the game folder): the display it is on, whether it covers that
display, and whether it has a frame. Every other top-level window that appears while it runs
(a launcher, a settings dialog, a crash reporter, a Windows prompt) is listed as a popup.
The game is closed at the end. last_played and playtime are not touched.
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from pathlib import Path

from ..engine import launch
from .library import Game, Library

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GWL_STYLE = -16
WS_CAPTION, WS_THICKFRAME = 0x00C00000, 0x00040000
WS_EX_TOOLWINDOW = 0x80
MONITOR_DEFAULTTONEAREST = 2

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD))
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEX))

# Windows that come and go on their own and are never the game's doing.
IGNORE_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "tooltips_class32",
                  "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow", "IME", "MSCTFIME UI",
                  "D3DProxyWindow"}  # Direct3D's own helper window in a game process (GTA IV)
# Windows of a game process that are never the game itself: a mod's text console (GTA Vice City's
# SkyGfx opens one) would otherwise be taken for the game, stretched over the display and hide it.
NOT_MAIN_CLASSES = {"ConsoleWindowClass"}
IGNORE_EXES = {"explorer.exe", "textinputhost.exe", "shellexperiencehost.exe",
               "searchhost.exe", "startmenuexperiencehost.exe", "msedgewebview2.exe"}


def _text(fn, hwnd, size=256) -> str:
    buf = ctypes.create_unicode_buffer(size)
    fn(hwnd, buf, size)
    return buf.value


def _pid(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _exe(pid: int) -> str:
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else ""
    finally:
        kernel32.CloseHandle(h)


def top_windows() -> dict[int, dict]:
    """Visible top-level windows: hwnd -> {pid, title, cls, rect}."""
    out: dict[int, dict] = {}

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindowLongW(hwnd, -20) & WS_EX_TOOLWINDOW:
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            if r.right - r.left > 1 and r.bottom - r.top > 1:
                out[int(hwnd)] = {"pid": _pid(hwnd), "title": _text(user32.GetWindowTextW, hwnd),
                                  "cls": _text(user32.GetClassNameW, hwnd),
                                  "rect": (r.left, r.top, r.right, r.bottom)}
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def describe(hwnd: int) -> dict:
    """Where the window is and how it fills its display."""
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    info = MONITORINFOEX()
    info.cbSize = ctypes.sizeof(MONITORINFOEX)
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST), ctypes.byref(info))
    m = info.rcMonitor
    style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    framed = bool(style & WS_CAPTION == WS_CAPTION or style & WS_THICKFRAME)
    covers = r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom
    return {"display": info.szDevice, "size": f"{r.right - r.left}x{r.bottom - r.top}",
            "display_size": f"{m.right - m.left}x{m.bottom - m.top}",
            "minimised": bool(user32.IsIconic(hwnd)),
            "state": "fullscreen" if covers and not framed else "maximised window" if covers else "windowed"}


def check(lib: Library, game: Game, seconds: int = 45, on_tick=None) -> dict:
    """Start the game (as Play does, without recording it), watch, close it. See the module doc."""
    from . import play

    try:  # real pixels: without this a 125 % display reads as 1536x864
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
    except (AttributeError, OSError):
        pass
    folder = lib.folder(game)
    before = set(top_windows())
    me = os.getpid()
    started = time.monotonic()
    play.start(lib, game, record=False)
    from . import fullscreen

    watcher = fullscreen.watch(lib, game)  # as during real play (core/play.track)
    samples, popups, first_full, hung = [], {}, None, 0
    alive_until, names = 0, set()
    try:
        while (t := time.monotonic() - started) < seconds:
            pids = set(launch.game_pids(folder))
            if pids:
                alive_until = round(t)
                names |= {Path(_exe(x)).name for x in pids} - {""}
            wins = top_windows()
            mine = sorted(((w["rect"][2] - w["rect"][0]) * (w["rect"][3] - w["rect"][1]), h)
                          for h, w in wins.items() if w["pid"] in pids and w["cls"] not in NOT_MAIN_CLASSES)
            main = mine[-1][1] if mine else None
            if main:
                d = describe(main)
                d["t"] = round(t)
                samples.append(d)
                if d["state"] == "fullscreen" and first_full is None:
                    first_full = round(t)
            for h, w in wins.items():
                if w["cls"] == "Ghost":  # Windows' stand-in for a window that stopped responding
                    hung = max(hung, round(t))
                    continue
                if h == main or h in before or w["pid"] == me or w["cls"] in IGNORE_CLASSES:
                    continue
                exe = _exe(w["pid"])
                if Path(exe).name.lower() in IGNORE_EXES:
                    continue
                key = (Path(exe).name, w["title"], w["cls"])
                popups.setdefault(key, {"exe": exe, "title": w["title"], "cls": w["cls"], "t": round(t),
                                        "from_game": w["pid"] in pids, "hwnd": h})
            if on_tick:
                on_tick(t)
            time.sleep(1)
    finally:
        if watcher:
            watcher.stop()
        launch._kill(launch.game_pids(folder))
        try:
            from . import vdisplay

            time.sleep(1)
            vdisplay.after_play(lib)
        except Exception:
            pass
    answered = set(watcher.answered) if watcher else set()
    popups = {k: v for k, v in popups.items() if v.pop("hwnd") not in answered}  # handled for the user
    last = samples[-1] if samples else None
    steps = []  # (second, state size display) each time it changes
    for x in samples:
        label = f"{x['state']} {x['size']}" + (" minimised" if x["minimised"] else "")
        if not steps or steps[-1][1] != label:
            steps.append((x["t"], label))
    return {"game": game.name, "final": last, "steps": steps, "first_fullscreen": first_full,
            "states": sorted({s["state"] for s in samples}), "popups": list(popups.values()),
            "seconds": seconds, "not_responding_until": hung,
            "alive_until": alive_until, "processes": sorted(names),
            "answered": list(watcher.notes) if watcher else []}


def verdict(r: dict) -> str:
    f = r["final"]
    if not f:
        alive = r.get("alive_until", 0)
        where = ("no game window" + (f" ({', '.join(r.get('processes', []))} ran until {alive}s)" if alive
                                      else " (no game process ran)"))
    elif f["state"] == "fullscreen":
        where = f"fullscreen {f['size']} on {f['display']}"
    else:
        where = f"{f['state']} {f['size']} on {f['display']} ({f['display_size']})"
    if len(r.get("steps", [])) > 1:
        where += " | " + " -> ".join(f"{t}s {lab}" for t, lab in r["steps"])
    if r.get("not_responding_until"):
        where += f" (not responding until ~{r['not_responding_until']}s)"
    pop = "; ".join(f"{Path(p['exe']).name or '?'}: \"{p['title']}\" [{p['cls']}] at {p['t']}s" for p in r["popups"])
    done = "".join(f" | answered: {a}" for a in r.get("answered", []))
    return where + (f" | popups: {pop}" if pop else " | no popups") + done
