"""Backups leave out what a game rebuilds by itself: shader and pipeline caches, logs, crash files."""

import zipfile
from pathlib import Path

from launchpc.core import backup
from launchpc.core.library import Game, Task

from .helpers import TempLibrary

SAVED = "Saves/LocalAppData/Tiny Tina's Wonderlands/Saved"


class BackupCachesTest(TempLibrary):
    def test_caches_left_out_saves_and_settings_kept(self):
        files = {
            "game.exe": b"MZ",
            f"{SAVED}/SaveGames/1.sav": b"save",
            f"{SAVED}/Config/WindowsNoEditor/GameUserSettings.ini": b"[settings]",
            f"{SAVED}/D3DGraphics_V4318_GBX_1.ushaderprecache": b"x" * 4096,
            f"{SAVED}/D3DCompute_V4318_GBX_1.ushaderprecache": b"x",
            f"{SAVED}/Game_PCD3D_SM6.upipelinecache": b"x",
            f"{SAVED}/Logs/game.log": b"log",
            f"{SAVED}/Config/CrashReportClient/UECC-1/CrashReportClient.ini": b"x",
            "Saves/LocalAppData/Rockstar Games/GTAV Enhanced/CrashLogs/a.dmp": b"x",
        }
        self.add(Game(id="local-tt", store="local", store_id="tt", name="Tiny Tina's Wonderlands",
                      folder="games/TT", tasks=[Task("Play", "game.exe", "", "", True)]), files)
        r = backup.create(self.lib, self.tmp / "backups", progress=lambda s: None)
        with zipfile.ZipFile(r.path) as z:
            names = sorted(n.split("/Saved/")[-1] for n in z.namelist() if "/Saved/" in n)
        self.assertEqual(names, ["Config/WindowsNoEditor/GameUserSettings.ini", "SaveGames/1.sav"])
        self.assertEqual((r.files, r.left_out), (2, 6))

    def test_is_cache_looks_below_the_save_folder_only(self):
        self.assertTrue(backup.is_cache(Path("Saved/Logs/a.txt")))
        self.assertFalse(backup.is_cache(Path("Saved/SaveGames/LogsOfWar.sav")))
        self.assertFalse(backup.is_cache(Path("Profiles/1/profile.dat")))
