"""Windows and processes for the Quick menu: bring LaunchPC or a game to the front, send the game an
Esc key (its own pause menu), freeze and unfreeze a game, find a game's main window.

Bringing a window forward from the background uses AttachThreadInput to the current foreground
window's thread, so Windows allows SetForegroundWindow; no keys are simulated for that. The only
input LaunchPC ever sends is the Esc key when the user picks "Open game menu".
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

SW_RESTORE, SW_MINIMIZE = 9, 6
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
PROCESS_SUSPEND_RESUME = 0x0800
INPUT_KEYBOARD, KEYEVENTF_SCANCODE, KEYEVENTF_KEYUP = 1, 0x0008, 0x0002
ESC_SCAN = 0x01

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.BringWindowToTop.argtypes = (wintypes.HWND,)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
ntdll.NtSuspendProcess.argtypes = (wintypes.HANDLE,)
ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def window_pid(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def windows_of(pids) -> list[int]:
    """Visible, titled, non-tool top-level windows of these processes, largest first."""
    pids = set(pids)
    found: list[tuple[int, int]] = []

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and window_pid(hwnd) in pids and _title(hwnd) \
                and not user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            found.append(((r.right - r.left) * (r.bottom - r.top), hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return [h for _, h in sorted(found, reverse=True)]


def own_window(title: str = "LaunchPC"):
    """LaunchPC's own main window (this process, this title), or None."""
    for hwnd in windows_of([os.getpid()]):
        if _title(hwnd) == title:
            return hwnd
    return None


def bring_to_front(hwnd) -> bool:
    if not hwnd:
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    fg = user32.GetForegroundWindow()
    this = kernel32.GetCurrentThreadId()
    other = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = bool(other and other != this and user32.AttachThreadInput(this, other, True))
    try:
        user32.BringWindowToTop(hwnd)
        ok = bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached:
            user32.AttachThreadInput(this, other, False)
    return ok


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT)]


def is_maximized(hwnd) -> bool:
    return bool(hwnd and user32.IsZoomed(hwnd))


def is_minimized(hwnd) -> bool:
    return bool(hwnd and user32.IsIconic(hwnd))


def placement(hwnd) -> WINDOWPLACEMENT | None:
    """A window's normal-size rectangle and whether it is maximized, to put back later."""
    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(wp)
    return wp if hwnd and user32.GetWindowPlacement(hwnd, ctypes.byref(wp)) else None


def set_placement(hwnd, wp: WINDOWPLACEMENT | None) -> None:
    if hwnd and wp is not None:
        user32.SetWindowPlacement(hwnd, ctypes.byref(wp))


def minimize(hwnd) -> None:
    if hwnd:
        user32.ShowWindow(hwnd, SW_MINIMIZE)


def is_foreground(hwnd) -> bool:
    return bool(hwnd) and user32.GetForegroundWindow() == hwnd


def send_escape(hwnd) -> bool:
    """Bring the game forward and press Esc once (scan code, which games read)."""
    if not bring_to_front(hwnd):
        return False
    time.sleep(0.25)
    down = INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=KEYBDINPUT(0, ESC_SCAN, KEYEVENTF_SCANCODE, 0, 0)))
    up = INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=KEYBDINPUT(0, ESC_SCAN, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, 0)))
    arr = (INPUT * 2)(down, up)
    return user32.SendInput(2, arr, ctypes.sizeof(INPUT)) == 2


def _each_process(pids, fn) -> int:
    done = 0
    for pid in pids:
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
        if not handle:
            continue
        try:
            if fn(handle) == 0:
                done += 1
        finally:
            kernel32.CloseHandle(handle)
    return done


def freeze(pids) -> int:
    """Suspend every process of a game. Returns how many were frozen."""
    return _each_process(pids, ntdll.NtSuspendProcess)


def unfreeze(pids) -> int:
    return _each_process(pids, ntdll.NtResumeProcess)
