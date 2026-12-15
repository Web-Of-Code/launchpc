"""Virtual displays off while an old game runs (per game `no_virtual`).

GTA III and Vice City (GTA: The Original Trilogy) hang at start, window hidden and not
responding, when a virtual display (a virtual display driver) is part of the desktop;
with only physical displays they start. For a game with `no_virtual`:

- `before_play` takes every virtual display off the desktop with SetDisplayConfig (no admin
  rights, and not saved to Windows' display database, so a restart brings it back too). The
  display setup as it was is written first to `<library>/display-setup.json`.
- `after_play` (the game has ended) puts that setup back and removes the file.
- `restore_leftover` puts back a setup a crash left saved, unless its game still runs: at
  LaunchPC's start and before any game starts.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import struct
from ctypes import wintypes
from pathlib import Path

from .library import Game, Library, LibraryError

FILE = "display-setup.json"
PATH_SIZE, MODE_SIZE = 72, 64
PATH_ACTIVE = 0x1
QDC_ONLY_ACTIVE_PATHS = 0x2
SDC_APPLY, SDC_USE_SUPPLIED, SDC_ALLOW_CHANGES = 0x80, 0x20, 0x400
GET_SOURCE_NAME = 1


def _api():
    return ctypes.windll.user32


def query() -> tuple[bytes, bytes]:
    """The active display paths and modes, as Windows' raw arrays."""
    user32 = _api()
    for _ in range(5):  # the setup can change between the two calls
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        if user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes)):
            raise OSError("Windows did not give the display setup.")
        paths = ctypes.create_string_buffer(PATH_SIZE * n_paths.value)
        modes = ctypes.create_string_buffer(MODE_SIZE * n_modes.value)
        rc = user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths,
                                       ctypes.byref(n_modes), modes, None)
        if rc == 0:
            return paths.raw[:PATH_SIZE * n_paths.value], modes.raw[:MODE_SIZE * n_modes.value]
        if rc != 122:  # ERROR_INSUFFICIENT_BUFFER: try again
            raise OSError(f"Windows did not give the display setup (error {rc}).")
    raise OSError("The display setup kept changing.")


def apply(paths: bytes, modes: bytes) -> None:
    n_paths, n_modes = len(paths) // PATH_SIZE, len(modes) // MODE_SIZE
    p = ctypes.create_string_buffer(paths, len(paths) or 1)
    m = ctypes.create_string_buffer(modes, len(modes) or 1)
    rc = _api().SetDisplayConfig(n_paths, p, n_modes, m, SDC_APPLY | SDC_USE_SUPPLIED | SDC_ALLOW_CHANGES)
    if rc:
        raise OSError(f"Windows did not change the displays (error {rc}).")


def split(paths: bytes) -> list[bytes]:
    return [paths[i:i + PATH_SIZE] for i in range(0, len(paths), PATH_SIZE)]


def source_name(path: bytes) -> str:
    """The \\\\.\\DISPLAYn of one path's source."""
    adapter_low, adapter_high, source_id = struct.unpack_from("<IiI", path, 0)
    size = 20 + 64
    buf = ctypes.create_string_buffer(size)
    struct.pack_into("<iIIiI", buf, 0, GET_SOURCE_NAME, size, adapter_low, adapter_high, source_id)
    if _api().DisplayConfigGetDeviceInfo(buf):
        return ""
    return buf.raw[20:].decode("utf-16-le").split("\0", 1)[0]


def without(paths: bytes, drop: set[str], name_of=None) -> tuple[bytes, list[str]]:
    """The paths minus those whose source is in drop (names, case ignored); and the names dropped."""
    name_of = name_of or source_name
    drop = {d.lower() for d in drop}
    kept, gone = [], []
    for p in split(paths):
        name = name_of(p)
        if name.lower() in drop:
            gone.append(name)
        else:
            kept.append(p)
    return b"".join(kept), gone


def virtual_names() -> set[str]:
    from . import display

    return {m["name"] for m in display.monitors() if m["virtual"]}


def _file(lib: Library) -> Path:
    return lib.root / FILE


def saved(lib: Library) -> dict | None:
    try:
        return json.loads(_file(lib).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def set_flag(lib: Library, game_id: str, value: str) -> Game:
    v = (value or "").strip().lower()
    if v not in ("on", "off"):
        raise LibraryError("no-virtual: on (virtual displays off while the game runs) or off.")
    return lib.update(game_id, lambda g: setattr(g, "no_virtual", v == "on"))


def before_play(lib: Library, game: Game) -> list[str]:
    """Take virtual displays off the desktop for this game. Returns the displays taken off."""
    if not game.no_virtual or os.name != "nt":
        return []
    restore_leftover(lib)
    names = virtual_names()
    if not names:
        return []
    paths, modes = query()
    kept, gone = without(paths, names)
    if not gone or not kept:  # never leave the desktop with no display
        return []
    data = {"game": game.id, "displays": gone,
            "paths": base64.b64encode(paths).decode(), "modes": base64.b64encode(modes).decode()}
    tmp = _file(lib).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, _file(lib))
    try:
        apply(kept, modes)
    except OSError:
        _file(lib).unlink(missing_ok=True)
        raise
    return gone


def after_play(lib: Library) -> list[str]:
    """Put back the display setup saved by before_play. Returns the displays put back."""
    data = saved(lib)
    if not data:
        return []
    apply(base64.b64decode(data["paths"]), base64.b64decode(data["modes"]))
    _file(lib).unlink(missing_ok=True)
    return data.get("displays", [])


def restore_leftover(lib: Library) -> list[str]:
    """Put back a setup a crash left saved, unless its game is still running."""
    from ..engine import launch

    data = saved(lib)
    if not data:
        return []
    game = lib.get(data.get("game", "")) if any(g.id == data.get("game") for g in lib.games) else None
    if game is not None and launch.game_pids(lib.folder(game)):
        return []
    return after_play(lib)
