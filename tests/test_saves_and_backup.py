"""Save relinking on a new drive or PC and backups. All inside temp folders."""

from __future__ import annotations

import os
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from launchpc.core import backup, portable
from launchpc.core.library import LibraryError
from launchpc.engine import gog_saves

from .helpers import TempLibrary, make_game


class RelinkTest(TempLibrary):
    def setUp(self) -> None:
        super().setUp()
        self.appdata = self.tmp / "AppData" / "Local"   # stands in for this PC's LocalAppData
        self.appdata.mkdir(parents=True)
        patcher = mock.patch.object(gog_saves, "known_folders", lambda: {"LocalAppData": self.appdata})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.game = self.add(make_game(save_paths=["{localappdata}/Studio/Game"]))
        self.target = self.lib.folder(self.game) / "Saves" / "LocalAppData" / "Studio" / "Game"

    def test_missing_save_folder_becomes_a_junction_into_the_library(self):
        notes = portable.relink(self.lib, progress=lambda s: None)
        link = self.appdata / "Studio" / "Game"
        self.assertEqual([n.level for n in notes], ["fixed"])
        self.assertEqual(gog_saves.junction_target(link), self.target)
        (link / "slot1.sav").write_bytes(b"save")
        self.assertTrue((self.target / "slot1.sav").is_file())  # saves land in the library

    def test_junction_left_by_the_old_drive_is_repointed(self):
        old = self.tmp / "OldDrive" / "Library" / "games" / "Test Game" / "Saves" / "LocalAppData" / "Studio" / "Game"
        old.mkdir(parents=True)
        link = self.appdata / "Studio" / "Game"
        gog_saves.make_junction(link, old)
        os.rmdir(old)  # the old drive is gone
        notes = portable.relink(self.lib, progress=lambda s: None)
        self.assertEqual([n.level for n in notes], ["fixed"])
        self.assertEqual(gog_saves.junction_target(link), self.target)

    def test_new_junction_names_the_drive_by_volume_id(self):
        portable.relink(self.lib, progress=lambda s: None)
        link = self.appdata / "Studio" / "Game"
        self.assertTrue(os.readlink(link).startswith(gog_saves.VOLUME_PREFIX))
        self.assertFalse(gog_saves.points_by_letter(link))
        self.assertEqual(gog_saves.junction_target(link), self.target)  # shown by letter

    def test_junction_by_drive_letter_is_upgraded_to_volume_id(self):
        link = self.appdata / "Studio" / "Game"
        self.target.mkdir(parents=True)
        (self.target / "slot1.sav").write_bytes(b"save")
        link.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.target)],
                       capture_output=True, check=True)
        self.assertTrue(gog_saves.points_by_letter(link))
        notes = portable.relink(self.lib, progress=lambda s: None)
        self.assertEqual([n.level for n in notes], ["fixed"])
        self.assertFalse(gog_saves.points_by_letter(link))
        self.assertEqual((link / "slot1.sav").read_bytes(), b"save")  # files untouched

    def test_volume_id_round_trips_to_the_current_letter(self):
        raw = gog_saves.by_volume(self.target)
        self.assertTrue(raw.startswith(gog_saves.VOLUME_PREFIX))
        self.assertEqual(gog_saves.from_volume(raw), self.target)

    def test_unplugged_volume_is_a_missing_path(self):
        gone = gog_saves.VOLUME_PREFIX + "00000000-0000-0000-0000-000000000000}\\LaunchPC\\games"
        self.assertFalse(gog_saves.from_volume(gone).exists())

    def test_second_run_reports_nothing_to_do(self):
        portable.relink(self.lib, progress=lambda s: None)
        self.assertEqual([n.level for n in portable.relink(self.lib, progress=lambda s: None)], ["ok"])


class BackupTest(TempLibrary):
    def test_backup_inside_the_library_is_refused(self):
        with self.assertRaises(LibraryError):
            backup.check_dest(self.lib, self.lib.root / "backups")

    def test_backup_zip_holds_each_games_saves_and_prunes_old_ones(self):
        g = self.add(make_game(), {"game.exe": b"MZ", "Saves/slot1.sav": b"one"})
        dest = self.tmp / "Backups"
        for _ in range(3):
            r = backup.create(self.lib, dest, keep=2, progress=lambda s: None)
        self.assertEqual(r.games, 1)
        self.assertEqual(len(backup.backups(dest)), 2)
        with zipfile.ZipFile(r.path) as z:
            names = z.namelist()
        self.assertTrue(any(n.endswith("Saves/slot1.sav") for n in names), names)
        self.assertNotIn("game.exe", " ".join(names))
        self.assertEqual(Path(backup.load_settings()["last_backup_file"]), r.path)


if __name__ == "__main__":
    unittest.main()
