"""Package LaunchPC.exe with PyInstaller and put it in the library folder.

One file, windowed, no Python needed on the target PC. The page (ui/index.html) is bundled.
Work files go to a temp folder; only LaunchPC.exe lands in the library. The exe opens the
window for the folder it sits in.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .core.library import Library, LibraryError

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent


def build(lib: Library, progress=print) -> Path:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise LibraryError("PyInstaller is not installed (python -m pip install pyinstaller).") from None
    work = Path(tempfile.mkdtemp(prefix="launchpc-build-"))
    try:
        cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
               "--name", "LaunchPC", "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
               "--specpath", str(work), "--paths", str(REPO),
               "--add-data", f"{PACKAGE / 'ui' / 'index.html'};launchpc/ui",
               "--add-data", f"{PACKAGE / 'core' / 'save_table.json'};launchpc/core",
               "--add-data", f"{PACKAGE / 'assets'};launchpc/assets",
               "--icon", str(PACKAGE / "assets" / "LaunchPC.ico"),
               "--collect-submodules", "launchpc", "--hidden-import", "webview.platforms.edgechromium",
               str(PACKAGE / "launcher.py")]
        progress("Running PyInstaller (a minute or two)...")
        result = subprocess.run(cmd, cwd=work, capture_output=True, text=True, check=False)
        exe = work / "dist" / "LaunchPC.exe"
        if result.returncode != 0 or not exe.is_file():
            tail = "\n".join((result.stderr or result.stdout).splitlines()[-15:])
            raise LibraryError(f"PyInstaller failed (code {result.returncode}):\n{tail}")
        target = lib.root / "LaunchPC.exe"
        tmp = target.with_suffix(".exe.new")
        shutil.copy2(exe, tmp)
        tmp.replace(target)  # fails if LaunchPC.exe is running: close it first
        return target
    finally:
        shutil.rmtree(work, ignore_errors=True)
