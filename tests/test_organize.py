"""Per-game options (favourite, hidden, collections, launch task and arguments) and removing games."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from launchpc import app
from launchpc.core import backup, folder_import, health, organize, play, portable, slim
from launchpc.core.library import Library, LibraryError, Task
from launchpc.engine import gog_saves

from .helpers import TempLibrary, make_game


def wait(job, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        s = job.status()
        if not s["running"]:
            return s
        time.sleep(0.05)
    raise AssertionError("job did not finish")


class OptionsTest(TempLibrary):
    def setUp(self):
        super().setUp()
        g = make_game()
        g.tasks.append(Task("Editor", "editor.exe", "-edit", "", False))
        self.game = self.add(g, {"game.exe": b"MZ", "editor.exe": b"MZ"})

    def test_options_are_stored_and_cleaned(self):
        organize.set_options(self.lib, self.game.id, {"favorite": True, "hidden": True,
                                                      "collections": [" Co-op  ", "co-op", "Retro"], "extra_args": "  -windowed   -nosound "})
        g = Library.open(self.lib.root).get(self.game.id)
        self.assertEqual((g.favorite, g.hidden, g.collections, g.extra_args), (True, True, ["Co-op", "Retro"], "-windowed -nosound"))
        self.assertEqual(organize.collections(self.lib), ["Co-op", "Retro"])
        with self.assertRaises(LibraryError):
            organize.set_options(self.lib, self.game.id, {"launch_task": "Nope"})
        with self.assertRaises(LibraryError):
            organize.set_options(self.lib, self.game.id, {"colour": "red"})

    def test_play_uses_the_chosen_task_and_extra_arguments(self):
        organize.set_options(self.lib, self.game.id, {"launch_task": "Editor", "extra_args": "-windowed"})
        calls = []
        with mock.patch.object(play.launch, "game_pids", lambda f: []), \
                mock.patch.object(play.launch, "play", lambda exe, args, wd, layers=(): calls.append((exe.name, args)) or 1):
            play.start(self.lib, Library.open(self.lib.root).get(self.game.id))
        self.assertEqual(calls, [("editor.exe", "-edit -windowed")])

    def test_old_library_files_load_with_defaults(self):
        g = Library.open(self.lib.root).get(self.game.id)
        self.assertEqual((g.favorite, g.hidden, g.collections, g.launch_task, g.extra_args), (False, False, [], "", ""))


class RemoveTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.appdata = self.tmp / "AppData"; self.appdata.mkdir()
        for target, value in ((gog_saves, "known_folders"),):
            p = mock.patch.object(target, value, lambda: {"LocalAppData": self.appdata}); p.start(); self.addCleanup(p.stop)
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: []); p.start(); self.addCleanup(p.stop)
        self.game = self.add(make_game(save_paths=["{localappdata}/Studio/Game"]), {"game.exe": b"MZ", "data.pak": b"x" * 5000})
        portable.relink(self.lib, progress=lambda s: None)    # save folder linked into the library
        self.save_path = self.appdata / "Studio" / "Game"
        (self.save_path / "slot.sav").write_bytes(b"progress")
        health.build(self.lib, self.game)

    def assert_gone_but_saves_kept(self):
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.games, [])
        self.assertIsNone(health.load(lib, self.game))
        self.assertIsNone(gog_saves.junction_target(self.save_path))           # a real folder again
        self.assertEqual((self.save_path / "slot.sav").read_bytes(), b"progress")

    def test_move_out_on_the_same_drive(self):
        dest = self.tmp / "Elsewhere"; dest.mkdir()
        organize.move_out(self.lib, self.game, dest, progress=lambda s: None)
        self.assertTrue((dest / "Test Game" / "data.pak").is_file())
        self.assertFalse(self.lib.folder(self.game).exists())
        self.assert_gone_but_saves_kept()

    def test_move_out_across_drives_copies_then_removes(self):
        dest = self.tmp / "OtherDrive"; dest.mkdir()
        with mock.patch.object(organize.moves, "same_volume", lambda a, b: False):
            organize.move_out(self.lib, self.game, dest, progress=lambda s: None)
        self.assertTrue((dest / "Test Game" / "game.exe").is_file())
        self.assertFalse(any(p.name.startswith(organize.MOVING) for p in dest.iterdir()))
        self.assert_gone_but_saves_kept()

    def test_cancelled_move_leaves_nothing_behind(self):
        dest = self.tmp / "OtherDrive"; dest.mkdir()

        def stop(*a):
            raise organize.Cancelled()
        with mock.patch.object(organize.moves, "same_volume", lambda a, b: False), self.assertRaises(organize.Cancelled):
            organize.move_out(self.lib, self.game, dest, progress=lambda s: None, on_bytes=stop)
        self.assertEqual(list(dest.iterdir()), [])
        self.assertTrue(self.lib.folder(self.game).is_dir())

    def test_delete_backs_up_and_keeps_saves(self):
        backups = self.tmp / "Backups"; backups.mkdir()
        backup.save_settings(backup_dir=str(backups))
        g, report = organize.delete(self.lib, self.game, progress=lambda s: None)
        self.assertFalse(self.lib.folder(self.game).exists())
        self.assertEqual(len(backup.backups(backups)), 1)
        self.assertTrue(report[0].startswith("deleted"))
        self.assert_gone_but_saves_kept()

    def test_held_files_block_removal(self):
        (self.lib.folder(self.game) / "x.pdb").write_bytes(b"sym")
        slim.apply(self.lib, self.game, ["symbols"])
        with self.assertRaises(LibraryError):
            organize.delete(self.lib, self.game, progress=lambda s: None)
        self.assertTrue(organize.removal_plan(self.lib, self.game)["held"])

    def test_move_back_for_a_moved_in_game(self):
        src = self.tmp / "Mover"; src.mkdir(); (src / "mover.exe").write_bytes(b"MZ")
        g, _ = folder_import.import_folder(self.lib, src, move=True, progress=lambda s: None)
        plan = organize.removal_plan(self.lib, g)
        self.assertEqual(plan["move_back"], str(src))
        organize.move_back(self.lib, g, progress=lambda s: None)
        self.assertTrue((src / "mover.exe").is_file())
        self.assertNotIn(g.id, [x.id for x in Library.open(self.lib.root).games])

    def test_api_remove_runs_as_a_job(self):
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            api = app.Api(self.lib.root)
        self.assertTrue(api.set_game_options(self.game.id, {"favorite": True})["game"]["favorite"])
        dest = self.tmp / "Out"; dest.mkdir()
        r = api.remove_game(self.game.id, "out", str(dest))
        self.assertTrue(r["ok"], r)
        s = wait(api._job)
        self.assertTrue(s["result"]["ok"], s["result"]); self.assertEqual(s["verb"], "Moving out")
        self.assertEqual(api.library()["games"], [])


if __name__ == "__main__":
    unittest.main()
