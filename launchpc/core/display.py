r"""Per game: the display it opens on.

Written into the game's own settings file right before each launch, for engines whose file
LaunchPC knows. "" (the game decides) writes nothing.

RE Engine (Capcom: a re_chunk_000.pak next to the exe) keeps its settings in
<exe name>_config.ini in the game folder, made by the game on its first start:
  [Render/Display]  DisplayName=\\.\DISPLAYn
Tested with Resident Evil 2: the game opens on that display and keeps the value. Not used:
[Render] Capability and [RenderConfig] FullScreenMode, which the game rewrites at every start
(window mode and DirectX are game options stored elsewhere).
Before the first start there is no file yet, and nothing is written: the choice applies from
the second start on. Only these lines change; other lines, the encoding and the line endings
stay. The file is copied to <library>\presets\<game id>\ before LaunchPC first changes it on a
PC (the same backup folder the graphics presets use).

"main" is Windows' main display at launch time, so it follows the PC the library is on. A
display chosen by name that is not connected leaves the game's own choice.
"""

from __future__ import annotations

import ctypes
import os
import re
from ctypes import wintypes
from pathlib import Path

from .library import Game, Library, LibraryError

VIRTUAL = ("virtual", "indirect", "remote", "parsec", "spacedesk", "tablink", "iddcx", "usb mobile")


# ------------------------------------------------------------ displays

class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class _Device(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]


class _DevMode(ctypes.Structure):
    _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD), ("dmPositionX", wintypes.LONG), ("dmPositionY", wintypes.LONG),
                ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short), ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD), ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD), ("_rest", wintypes.DWORD * 8)]


def _mode_of(name: str) -> tuple[int, int, int]:
    """(width, height, refresh) of a display's current mode in real pixels (not DPI-scaled)."""
    mode = _DevMode()
    mode.dmSize = ctypes.sizeof(mode)
    if ctypes.windll.user32.EnumDisplaySettingsW(name, -1, ctypes.byref(mode)):  # ENUM_CURRENT_SETTINGS
        return mode.dmPelsWidth, mode.dmPelsHeight, mode.dmDisplayFrequency
    return 0, 0, 0


def _adapter_of(name: str) -> str:
    user32 = ctypes.windll.user32
    i = 0
    while True:
        d = _Device()
        d.cb = ctypes.sizeof(d)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(d), 0):
            return ""
        if d.DeviceName.lower() == name.lower():
            return d.DeviceString
        i += 1


def monitors() -> list[dict]:
    """Displays Windows shows now: {"name": "\\\\.\\DISPLAY5", "number", "adapter", "primary",
    "virtual", "x", "y", "width", "height", "hz", "label"} (size in real pixels), the main display first."""
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    found: list[dict] = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                              wintypes.LPARAM)

    def each(hmon, _hdc, _rect, _data):
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            found.append({"name": info.szDevice, "x": r.left, "y": r.top,
                          "width": r.right - r.left, "height": r.bottom - r.top, "primary": bool(info.dwFlags & 1)})
        return True

    user32.EnumDisplayMonitors(None, None, proc(each), 0)
    for m in found:
        m["adapter"] = _adapter_of(m["name"])
        m["virtual"] = any(v in m["adapter"].lower() for v in VIRTUAL)
        digits = "".join(c for c in m["name"] if c.isdigit())
        m["number"] = int(digits) if digits else 0
        w, h, hz = _mode_of(m["name"])
        if w:
            m["width"], m["height"], m["hz"] = w, h, hz
        kind = "main" if m["primary"] else "virtual" if m["virtual"] else m["adapter"] or "display"
        m["label"] = f"Display {m['number']}: {m['width']}x{m['height']} ({kind})"
    return sorted(found, key=lambda m: (not m["primary"], m["number"]))


def resolve(choice: str, found: list[dict] | None = None) -> str:
    """The \\\\.\\DISPLAYn a display choice stands for now ("" when the game decides or it is not connected)."""
    if not choice:
        return ""
    found = monitors() if found is None else found
    if choice == "main":
        return next((m["name"] for m in found if m["primary"]), "")
    return next((m["name"] for m in found if m["name"].lower() == choice.lower()), "")


# ------------------------------------------------------------ engines

def re_engine(lib: Library, game: Game) -> Path | None:
    """The RE Engine settings file (it may not exist yet), or None for other games."""
    task = game.primary_task
    if task is None:
        return None
    exe = lib.folder(game) / Path(task.exe)
    if not (exe.parent / "re_chunk_000.pak").is_file():
        return None
    # Older RE Engine games use <exe>_config.ini; Village and Requiem config.ini, RE4 local_config.ini.
    for name in (f"{exe.stem}_config.ini", "config.ini", "local_config.ini"):
        if (exe.parent / name).is_file():
            return exe.parent / name
    return exe.parent / f"{exe.stem}_config.ini"


def supported(lib: Library, game: Game) -> bool:
    return re_engine(lib, game) is not None


def set_values(text: str, values: dict[str, dict[str, str]], newline: str = "\r\n") -> str:
    """text with each [section] key=value set; other lines untouched, missing ones added."""
    lines = text.splitlines()
    for section, pairs in values.items():
        head = f"[{section}]"
        start = next((i for i, l in enumerate(lines) if l.strip().lower() == head.lower()), None)
        if start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines += [head] + [f"{k}={v}" for k, v in pairs.items()]
            continue
        end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
        left = dict(pairs)
        for i in range(start + 1, end):
            key = lines[i].split("=", 1)[0].strip()
            match = next((k for k in left if k.lower() == key.lower()), None)
            if match and "=" in lines[i]:
                lines[i] = f"{match}={left.pop(match)}"
        insert = end
        while insert > start + 1 and not lines[insert - 1].strip():
            insert -= 1
        lines[insert:insert] = [f"{k}={v}" for k, v in left.items()]
    return newline.join(lines) + newline


def read_values(path: Path) -> dict:
    """What the file holds now: {"display"} ("" when not set)."""
    from .presets import _read

    out = {"display": ""}
    try:
        text = _read(path)[0]
    except OSError:
        return out
    section = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            section = s.strip("[]").lower()
        elif "=" in s and section == "render/display" and s.split("=", 1)[0].strip().lower() == "displayname":
            out["display"] = s.split("=", 1)[1].strip()
    return out


def wanted(game: Game, found: list[dict] | None = None) -> dict[str, dict[str, str]]:
    """The lines the game's choice asks for, by section (empty when it is left to the game)."""
    values: dict[str, dict[str, str]] = {}
    name = resolve(game.display, found)
    if name:
        values.setdefault("Render/Display", {})["DisplayName"] = name
    return values


def apply(lib: Library, game: Game, found: list[dict] | None = None) -> list[str]:
    """Write the game's choices into its settings file. Returns what changed (empty: nothing to do)."""
    from .presets import _backup, _read

    path = re_engine(lib, game)
    if path is None or not path.is_file():
        return []
    values = wanted(game, found)
    if not values:
        return []
    text, enc, newline = _read(path)
    new = set_values(text, values, newline)
    if new == text or new == text + newline:
        return []
    if not os.access(path, os.W_OK):
        raise LibraryError(f"{path} is read-only; LaunchPC left it as it is.")
    _backup(lib, game, path)
    tmp = path.with_name(path.name + ".launchpc.tmp")
    tmp.write_text(new, encoding=enc, newline="")
    os.replace(tmp, path)
    return [f"{k}={v}" for pairs in values.values() for k, v in pairs.items()]


def before_play(lib: Library, game: Game) -> None:
    """Called right before a launch; quiet on any problem (the game then uses its own settings)."""
    try:
        apply(lib, game)
    except (LibraryError, OSError):
        pass


def set_choice(lib: Library, game_id: str, field: str, value: str) -> Game:
    """Store the display choice and write it now when the file exists (and the game is not running)."""
    value = (value or "").strip()
    if field == "display":
        short = re.fullmatch(r"(?i)(?:\\\\\.\\)?(?:display)?(\d+)", value)
        if short:  # "\\.\DISPLAY9", "DISPLAY9" or "9"
            value = "\\\\.\\DISPLAY" + short.group(1)
        if value and value != "main" and not value.lower().startswith("\\\\.\\display"):
            raise LibraryError("Display: main, a display name such as \\\\.\\DISPLAY1, or empty (the game decides).")
    else:
        raise LibraryError(f"Unknown display setting {field!r}.")
    game = lib.update(game_id, lambda g: setattr(g, field, value))
    from ..engine import launch

    if not launch.game_pids(lib.folder(game)):
        apply(lib, game)
    return game


def summary(lib: Library, game: Game) -> dict:
    """What the game page shows."""
    path = re_engine(lib, game)
    found = monitors()
    out = {"supported": path is not None, "engine": "RE Engine" if path else "", "file": str(path or ""),
           "exists": bool(path and path.is_file()), "monitors": found,
           "choice": {"display": game.display},
           "now": read_values(path) if path and path.is_file() else {}}
    out["display_missing"] = bool(game.display and game.display != "main" and not resolve(game.display, found))
    return out
