"""Entry point of the packaged LaunchPC.exe: open the window for the library it sits in.

LaunchPC.exe [--library DIR] [--x N --y N --width N --height N] [--couch] [--play GAME_ID]
The library is the exe's own folder unless --library is given.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def reset_dll_directory() -> None:
    """Stop games from loading DLLs out of the one-file exe's temp folder.

    The PyInstaller bootloader points the Windows DLL search at its `_MEI…` temp folder with
    SetDllDirectory, and every process the app starts inherits that. A game then loads
    VCRUNTIME140.dll from there and holds it open, so the folder cannot be removed when the app
    closes ("Failed to remove temporary directory"). Clear it, and keep the temp folder on the
    app's own search path with AddDllDirectory, which child processes do not inherit.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    import ctypes

    ctypes.windll.kernel32.SetDllDirectoryW(None)
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        global _bundle_dlls
        _bundle_dlls = os.add_dll_directory(bundle)  # kept: closing it would drop the folder


_bundle_dlls = None


def main() -> None:
    reset_dll_directory()
    from launchpc import app

    parser = argparse.ArgumentParser(prog="LaunchPC")
    parser.add_argument("--library", type=Path)
    parser.add_argument("--x", type=int)
    parser.add_argument("--y", type=int)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=800)
    parser.add_argument("--couch", action="store_true", help="full screen, controller-first")
    parser.add_argument("--play", default="", help="start this game (its id) once the window is up")
    args, _ = parser.parse_known_args()
    app.run(args.library, x=args.x, y=args.y, width=args.width, height=args.height, couch=args.couch,
            play=args.play)


if __name__ == "__main__":
    main()
