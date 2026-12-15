"""Shared test setup: a throwaway library in a temp folder, machine settings kept out of the real
%LOCALAPPDATA%. Nothing here touches a real library or the user's save folders."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from launchpc.core import autosaves, firewall, gpu, pccheck
from launchpc.core.library import Game, Library, Task
from launchpc.engine.gog_saves import junction_target

# Every test run gets its own LOCALAPPDATA, so settings.json (backup folder, shortcut) is never the user's.
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="launchpc-test-appdata-")

# No test reads or changes the real Windows Firewall: a fake firewall. It starts with no rules; an
# elevated batch "runs" without an admin prompt and its -Program paths become rules, as in Windows.
FAKE_RULES: set[str] = set()


def _fake_ps(script: str) -> subprocess.CompletedProcess:
    import re

    out = ""
    if "RunAs" in script:
        m = re.search(r"'-File','\"(.+?)\"'", script)
        if m and Path(m.group(1)).is_file():
            batch = Path(m.group(1)).read_text(encoding="utf-8-sig")
            FAKE_RULES.update(p.replace("''", "'") for p in re.findall(r"-Program '((?:[^']|'')*)'", batch))
    elif "Get-NetFirewallApplicationFilter" in script:
        out = "\n".join(sorted(FAKE_RULES))
    return subprocess.CompletedProcess([], 0, stdout=out, stderr="")


firewall._run_ps = _fake_ps



class MemoryStore:
    """UserGpuPreferences as a dict, so no test ever writes the real registry."""

    def __init__(self, values: dict[str, str] | None = None):
        self.values = dict(values or {})

    def _key(self, name: str) -> str | None:
        return next((k for k in self.values if k.lower() == name.lower()), None)

    def get(self, name: str) -> str | None:
        key = self._key(name)
        return self.values[key] if key else None

    def set(self, name: str, value: str) -> None:
        self.values[self._key(name) or name] = value

    def delete(self, name: str) -> None:
        key = self._key(name)
        if key:
            del self.values[key]


# Every test run: the registry is a dict and this PC has a fixed hybrid pair of GPUs.
gpu.STORE = MemoryStore()
HYBRID = gpu.from_descs([("Intel(R) UHD Graphics", 0x8086, (0xA78B,), 128 * 1024**2, 0, 1),
                         ("NVIDIA GeForce RTX 4060 Laptop GPU", 0x10DE, (0x28E0,), 8 * 1024**3, 0, 2)])
gpu._detected = HYBRID
# ... and a fixed profile for the PC check (no DXGI, D3D12 or registry reads in tests).
PROFILE = {"id": "testpc0000000000", "name": "TESTPC", "cpu": "13th Gen Intel(R) Core(TM) i7-13650HX",
           "cpu_score": 105, "threads": 20, "ram": 16 * 1024**3, "gpus": [a.to_dict() for a in HYBRID],
           "gpu": HYBRID[0].name, "gpu_score": 89, "vram": 8342470656, "feature_level": "12_2", "directx": 12,
           "vulkan": "1.3", "windows": "Windows 11 24H2 (build 26100)", "checked": "2026-11-30T12:00:00"}
pccheck._profile = dict(PROFILE)

# ... and no play in a test links real save folders: the save step before and after play is off,
# except in tests/test_autosaves.py, which turns the real functions back on over temp folders.
REAL_AUTOSAVES = {"before_play": autosaves.before_play, "after_play": autosaves.after_play}
autosaves.before_play = lambda *a, **k: []
autosaves.after_play = lambda *a, **k: []

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f"
       b"\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND"
       b"\xaeB`\x82")


def make_game(gid: str = "gog-1", name: str = "Test Game", **extra) -> Game:
    return Game(id=gid, store="gog", store_id=gid.split("-", 1)[1], name=name,
                folder=f"games/{name}", tasks=[Task("Play", "game.exe", "", "", True)], **extra)


class TempLibrary(unittest.TestCase):
    """setUp gives self.tmp (a temp folder) and self.lib (an empty library inside it)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="launchpc-test-"))
        self.addCleanup(self._cleanup)
        self.lib = Library.open(self.tmp / "Library", create=True)
        # No borderless watcher thread: it would call the tests' faked game_pids from its own thread.
        from unittest import mock as _mock

        from launchpc.core import fullscreen
        patcher = _mock.patch.object(fullscreen, "watch", lambda lib, game, log=None: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cleanup(self) -> None:
        # Remove junctions first (rmdir only, never their targets), then the tree.
        for root, dirs, _ in os.walk(self.tmp, topdown=True):
            for d in list(dirs):
                p = Path(root) / d
                if junction_target(p) is not None:
                    os.rmdir(p)
                    dirs.remove(d)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, game: Game, files: dict[str, bytes] | None = None) -> Game:
        folder = self.lib.root / Path(game.folder)
        folder.mkdir(parents=True, exist_ok=True)
        for rel, data in (files or {"game.exe": b"MZ"}).items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(data)
        self.lib.games.append(game)
        self.lib.save()
        return game
