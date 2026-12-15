"""Slimming games already in the library: holding folder, restore, delete for good, the window API."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from launchpc import app
from launchpc.core import slim
from launchpc.core.library import Library, LibraryError

from .helpers import TempLibrary, make_game

FILES = {
    "game.exe": b"MZ" + os.urandom(2048),
    "data/main.pak": os.urandom(4096),
    "_CommonRedist/DirectX/DXSETUP.exe": b"MZ" + os.urandom(3000),
    "game.pdb": os.urandom(1500),
    "logs/run.log": b"log",
    "Saves/slot.sav": b"save",
    "Saves/autosave.log": b"never touched",
}


class SlimLibraryTest(TempLibrary):
    def setUp(self) -> None:
        super().setUp()
        self.game = self.add(make_game(), FILES)
        self.folder = self.lib.folder(self.game)

    def test_apply_moves_to_the_holding_folder_and_restore_puts_back(self):
        r = slim.apply(self.lib, self.game, ["redist", "symbols", "logs"])
        self.assertEqual(r["moved"], 3)
        self.assertFalse((self.folder / "_CommonRedist").exists() or (self.folder / "game.pdb").exists())
        self.assertTrue((self.folder / "Saves" / "autosave.log").is_file())   # Saves never touched
        self.assertTrue((self.folder / "game.exe").is_file() and (self.folder / "data" / "main.pak").is_file())
        hold = slim.hold_dir(self.lib, self.game)
        self.assertIn("_CommonRedist", os.listdir(hold))   # real casing kept
        self.assertTrue((hold / "_CommonRedist" / "DirectX" / "DXSETUP.exe").is_file())
        st = slim.status(self.lib, self.game)
        self.assertTrue(st["held"]); self.assertEqual(st["files"], 3)
        self.assertEqual(slim.scan(self.folder, slim.protect_paths(self.game)), [])  # nothing left to slim

        back = slim.restore(self.lib, self.game)
        self.assertEqual((back["restored"], back["kept"]), (3, []))
        for rel in ("_CommonRedist/DirectX/DXSETUP.exe", "game.pdb", "logs/run.log"):
            self.assertTrue((self.folder / rel).is_file(), rel)
        self.assertIn("_CommonRedist", os.listdir(self.folder))   # exact name back
        self.assertFalse(hold.exists())
        self.assertFalse(slim.status(self.lib, self.game)["held"])

    def test_two_runs_add_up_and_empty_deletes_only_the_held_files(self):
        slim.apply(self.lib, self.game, ["symbols"])
        slim.apply(self.lib, self.game, ["logs"])
        st = slim.status(self.lib, self.game)
        self.assertEqual(sorted(st["items"]), ["game.pdb", "logs/run.log"])
        r = slim.empty(self.lib, self.game)
        self.assertEqual(r["deleted"], 2)
        self.assertFalse(slim.hold_dir(self.lib, self.game).exists())
        self.assertTrue((self.folder / "_CommonRedist").is_dir())   # not chosen, not touched

    def test_restore_keeps_held_what_exists_again(self):
        slim.apply(self.lib, self.game, ["symbols"])
        (self.folder / "game.pdb").write_bytes(b"new")
        r = slim.restore(self.lib, self.game)
        self.assertEqual(r["kept"], ["game.pdb"])
        self.assertEqual((self.folder / "game.pdb").read_bytes(), b"new")
        self.assertTrue(slim.status(self.lib, self.game)["held"])

    def test_running_game_is_refused(self):
        with mock.patch.object(slim, "_check_closed", side_effect=LibraryError("Test Game is running.")):
            with self.assertRaises(LibraryError):
                slim.apply(self.lib, self.game, ["symbols"])
        self.assertTrue((self.folder / "game.pdb").is_file())

    def test_api_scan_apply_updates_size(self):
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            api = app.Api(self.lib.root)
        scan = api.slim_scan(self.game.id)
        self.assertTrue(scan["ok"]); self.assertEqual({c["id"] for c in scan["slim"]}, {"redist", "symbols", "logs"})
        r = api.slim_apply(self.game.id, ["redist"])
        self.assertTrue(r["ok"], r)
        g = Library.open(self.lib.root).get(self.game.id)
        self.assertEqual(g.files, len(FILES) - 1)
        self.assertTrue(api.slim_status(self.game.id)["held"]["held"])
        self.assertTrue(api.slim_restore(self.game.id)["ok"])
        self.assertEqual(Library.open(self.lib.root).get(self.game.id).files, len(FILES))


if __name__ == "__main__":
    unittest.main()
