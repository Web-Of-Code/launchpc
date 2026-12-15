"""Save safety from the game page: link, find, add, restore from a backup, backup settings."""

from __future__ import annotations

import os
import shutil
import unittest
from unittest import mock

from launchpc import app
from launchpc.core import backup, savefind
from launchpc.core.library import Library
from launchpc.engine import gog_saves

from .helpers import TempLibrary, make_game


class SaveSafetyTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.appdata = self.tmp / "AppData" / "Local"
        self.appdata.mkdir(parents=True)
        p = mock.patch.object(gog_saves, "known_folders", lambda: {"LocalAppData": self.appdata})
        p.start(); self.addCleanup(p.stop)
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: [])
        p.start(); self.addCleanup(p.stop)
        p = mock.patch("launchpc.core.savesweep.wiki_folders", lambda game, install, folders: ("", []))
        p.start(); self.addCleanup(p.stop)  # never online in tests
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            self.api = app.Api(self.lib.root)

    def test_link_moves_existing_saves_into_the_library(self):
        g = self.add(make_game(save_paths=["{localappdata}/Studio/Game"]))
        old = self.appdata / "Studio" / "Game"
        old.mkdir(parents=True); (old / "slot.sav").write_bytes(b"progress")
        st = self.api.game_status(g.id)
        self.assertFalse(st["saves"][0]["ok"])
        r = self.api.saves_link(g.id)
        self.assertTrue(r["ok"], r)
        target = self.lib.folder(g) / "Saves" / "LocalAppData" / "Studio" / "Game"
        self.assertEqual(gog_saves.junction_target(old), target)
        self.assertEqual((target / "slot.sav").read_bytes(), b"progress")
        self.assertTrue(self.api.game_status(g.id)["saves"][0]["ok"])

    def test_find_lists_only_new_folders_and_add_links_them(self):
        g = self.add(make_game(name="Comet Run"))
        found = self.appdata / "CometRun"
        found.mkdir(); (found / "save1.dat").write_bytes(b"x")
        cand = savefind.Candidate(found, "{localappdata}/CometRun", 1, 1, 0.0)
        with mock.patch.object(savefind, "find", lambda name, install=None, folders=None, others=frozenset(): [cand]):
            r = self.api.saves_find(g.id)
            self.assertEqual([c["path"] for c in r["candidates"]], [str(found)])
            added = self.api.saves_add(g.id, [str(found)])
            self.assertTrue(added["ok"], added)
            self.assertEqual(self.api.saves_find(g.id)["candidates"], [])  # now known
        self.assertIsNotNone(gog_saves.junction_target(found))

    def test_restore_one_game_from_a_backup(self):
        g = self.add(make_game(), {"game.exe": b"MZ", "Saves/slot.sav": b"old"})
        dest = self.tmp / "Backups"
        backup.save_settings(backup_dir=str(dest))
        backup.create(self.lib, dest, progress=lambda s: None)
        (self.lib.folder(g) / "Saves" / "slot.sav").write_bytes(b"broken")
        listed = self.api.backups_for(g.id)["backups"]
        self.assertEqual(len(listed), 1)
        r = self.api.saves_restore(g.id, listed[0]["path"])
        self.assertTrue(r["ok"], r)
        self.assertEqual((self.lib.folder(g) / "Saves" / "slot.sav").read_bytes(), b"old")
        self.assertEqual(len(backup.backups(dest)), 2)  # the broken state was backed up first

    def test_restore_refuses_a_zip_outside_the_backup_folder(self):
        g = self.add(make_game(), {"game.exe": b"MZ", "Saves/slot.sav": b"old"})
        dest = self.tmp / "Backups"
        backup.save_settings(backup_dir=str(dest))
        r = backup.create(self.lib, dest, progress=lambda s: None)
        stray = self.tmp / "elsewhere.zip"; shutil.copy(r.path, stray)
        self.assertFalse(self.api.saves_restore(g.id, str(stray))["ok"])

    def test_backup_settings_are_clamped(self):
        self.assertEqual(self.api.set_backup_settings(keep=0)["keep"], 1)
        self.assertEqual(self.api.set_backup_settings(keep=500)["keep"], 100)
        self.assertTrue(self.api.set_backup_settings(auto=True)["auto"])
        self.assertEqual(self.api.backups_for("gog-missing")["ok"], False)


if __name__ == "__main__":
    unittest.main()
