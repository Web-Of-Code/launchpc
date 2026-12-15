"""Start-up dialogs a game shows every time, answered automatically while it runs.

RenderWare games (GTA III, Vice City, San Andreas) show "Device Selection" on a PC with more
than one graphics adapter: a device list (id 1000, the first is Windows' main display), a video
mode list (id 1001, which starts at 640 x 480) and OK (id 1). The watcher (core/fullscreen.py)
calls `answer` each poll: it keeps the device, picks the mode with the main display's size (else
the largest mode of the same shape, else the largest), and presses OK, all by window messages to
the dialog (no mouse or keyboard).
"""

from __future__ import annotations

import ctypes
import re
from ctypes import wintypes

user32 = ctypes.windll.user32
user32.SendMessageTimeoutW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                       wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t))
user32.SendMessageTimeoutW.restype = ctypes.c_size_t
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.GetDlgItem.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetDlgItem.restype = wintypes.HWND

WM_COMMAND = 0x0111
CB_GETCOUNT, CB_GETCURSEL, CB_GETLBTEXT, CB_GETLBTEXTLEN, CB_SETCURSEL = 0x146, 0x147, 0x148, 0x149, 0x14E
CBN_SELCHANGE, BN_CLICKED, IDOK = 1, 0, 1
DEVICE_TITLE = "Device Selection"
MODE_LIST = 1001
TIMEOUT_MS = 500


def _send(hwnd, msg, wparam=0, lparam=0) -> int | None:
    """SendMessage that gives up after TIMEOUT_MS (a busy game must not block the watcher)."""
    out = ctypes.c_size_t()
    if not user32.SendMessageTimeoutW(hwnd, msg, wparam, lparam, 0x2, TIMEOUT_MS, ctypes.byref(out)):
        return None
    return ctypes.c_ssize_t(out.value).value


def _items(combo) -> list[str]:
    n = _send(combo, CB_GETCOUNT) or 0
    out = []
    for i in range(min(n, 500)):
        size = _send(combo, CB_GETLBTEXTLEN, i) or 0
        buf = ctypes.create_unicode_buffer(size + 1)
        _send(combo, CB_GETLBTEXT, i, ctypes.cast(buf, ctypes.c_void_p).value)
        out.append(buf.value)
    return out


def pick_mode(items: list[str], size: tuple[int, int] | None) -> int | None:
    """Index of the mode to use: the display's size at the most colour depth, else the largest of its shape, else the largest."""
    modes = []
    for i, text in enumerate(items):
        m = re.match(r"\s*(\d+)\s*x\s*(\d+)(?:\s*x\s*(\d+))?", text)
        if m:
            modes.append((int(m[1]), int(m[2]), int(m[3] or 0), i))
    if not modes:
        return None
    if size:
        exact = [x for x in modes if (x[0], x[1]) == tuple(size)]
        if exact:
            return max(exact, key=lambda x: x[2])[3]
        shape = [x for x in modes if x[0] * size[1] == x[1] * size[0]]
        if shape:
            return max(shape, key=lambda x: (x[0] * x[1], x[2]))[3]
    return max(modes, key=lambda x: (x[0] * x[1], x[2]))[3]


def answer(hwnd, size: tuple[int, int] | None) -> str:
    """Answer one dialog if it is one we know. Returns what was done ("" when nothing)."""
    from .windowcheck import _text

    if _text(user32.GetClassNameW, hwnd) != "#32770" or _text(user32.GetWindowTextW, hwnd) != DEVICE_TITLE:
        return ""
    ok = user32.GetDlgItem(hwnd, IDOK)
    combo = user32.GetDlgItem(hwnd, MODE_LIST)
    if not ok:
        return ""
    chosen = ""
    if combo:
        items = _items(combo)
        i = pick_mode(items, size)
        if i is not None and _send(combo, CB_SETCURSEL, i) is not None:
            _send(hwnd, WM_COMMAND, (CBN_SELCHANGE << 16) | MODE_LIST, combo)  # as if picked by hand
            chosen = items[i]
    user32.PostMessageW(hwnd, WM_COMMAND, (BN_CLICKED << 16) | IDOK, ok)
    return f"Device Selection: {chosen or 'as it was'}, OK"

