"""Playtime tracking, the window API (library cache, covers), process listing."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from launchpc import app
from launchpc.core import art, play
from launchpc.core.library import Library
from launchpc.engine import launch

from .helpers import PNG, TempLibrary, make_game


class TrackTest(TempLibrary):
    def test_playtime_is_credited_until_the_last_process_is_gone(self):
        game = self.add(make_game())
        alive = iter([[1], [1], [1], []])  # three polls see the game, then it exits
        with mock.patch.object(play.launch, "game_pids", lambda folder: next(alive)):
            seconds = play.track(self.lib, game, poll=0.05)
        self.assertGreater(seconds, 0.1)
        self.assertAlmostEqual(Library.open(self.lib.root).get(game.id).playtime, seconds, places=3)

    def test_a_game_that_never_starts_ends_after_the_grace_period(self):
        game = self.add(make_game())
        with mock.patch.object(play.launch, "game_pids", lambda folder: []), \
                mock.patch.object(play, "STARTUP_GRACE", 0.1):
            seconds = play.track(self.lib, game, poll=0.05)
        self.assertEqual(seconds, 0)
        self.assertEqual(Library.open(self.lib.root).get(game.id).playtime, 0)


class HangTest(TempLibrary):
    """A game whose window closed but whose process stays (GTA V hung on quit, 2026-12-06)."""

    def run_track(self, windows):
        game = self.add(make_game())
        killed, notes = [], []
        shown = iter(windows)
        with mock.patch.object(play.launch, "game_pids", lambda folder: [] if killed else [7]), \
                mock.patch.object(play.launch, "_kill", killed.extend), \
                mock.patch.object(play, "has_window", lambda pids: next(shown, False)), \
                mock.patch.object(play, "HANG_LIMIT", 0.2):
            seconds = play.track(self.lib, game, poll=0.05, on_forced=notes.append)
        return seconds, killed, notes

    def test_a_game_left_without_a_window_is_ended(self):
        seconds, killed, notes = self.run_track([True] * 4)
        self.assertEqual(killed, [7])
        self.assertEqual(len(notes), 1)
        self.assertIn("ended it", notes[0])
        self.assertLess(seconds, 0.4)  # playtime stops when the window went away

    def test_a_game_that_never_had_a_window_is_not_ended(self):
        game = self.add(make_game())
        alive = iter([[7]] * 8 + [[]])
        killed = []
        with mock.patch.object(play.launch, "game_pids", lambda folder: next(alive)), \
                mock.patch.object(play.launch, "_kill", killed.extend), \
                mock.patch.object(play, "has_window", lambda pids: False), \
                mock.patch.object(play, "HANG_LIMIT", 0.1):
            play.track(self.lib, game, poll=0.05)
        self.assertEqual(killed, [])

    def test_a_failed_window_look_never_ends_the_game(self):
        game = self.add(make_game())
        alive = iter([[7]] * 8 + [[]])
        killed = []

        def broken(pids):
            raise OSError("no access")
        with mock.patch.object(play.launch, "game_pids", lambda folder: next(alive)), \
                mock.patch.object(play.launch, "_kill", killed.extend), \
                mock.patch.object(play, "has_window", broken), \
                mock.patch.object(play, "HANG_LIMIT", 0.1):
            play.track(self.lib, game, poll=0.05)
        self.assertEqual(killed, [])


class ApiTest(TempLibrary):
    def api(self) -> app.Api:
        with mock.patch.object(app.Api, "_relink", lambda self: None):  # no startup thread work
            return app.Api(self.lib.root)

    def test_window_comes_back_the_size_the_user_chose(self):
        api = self.api()
        window = mock.Mock()
        with mock.patch.object(api, "_window", lambda: window):
            api._restore_window()  # default: maximized, never shrunk
            window.maximize.assert_called_once(); window.restore.assert_not_called()
            app.remember_window_state("normal")  # the user un-maximized it
            window.reset_mock(); api._restore_window()
            window.restore.assert_called_once(); window.maximize.assert_not_called()
            app.remember_window_state("maximized")
            window.reset_mock(); api._restore_window()
            window.maximize.assert_called_once()

    def test_window_size_is_read_before_minimising_but_not_in_full_screen(self):
        from launchpc import winctl

        api = self.api()
        with mock.patch.object(winctl, "own_window", lambda: 1),                 mock.patch.object(winctl, "is_minimized", lambda h: False),                 mock.patch.object(winctl, "is_maximized", lambda h: False):
            api._fullscreen = True
            api._note_window_size()
            self.assertEqual(app.window_state(), "maximized")
            api._fullscreen = False
            api._note_window_size()
            self.assertEqual(app.window_state(), "normal")
        app.remember_window_state("maximized")

    def test_logo_menu_minimises_maximises_and_closes_the_window(self):
        from launchpc import winctl

        api = self.api()
        window = mock.Mock()
        zoomed = {"on": False}
        window.maximize.side_effect = lambda: zoomed.update(on=True)
        window.restore.side_effect = lambda: zoomed.update(on=False)
        with mock.patch.object(api, "_window", lambda: window), \
                mock.patch.object(winctl, "own_window", lambda: 1), \
                mock.patch.object(winctl, "is_minimized", lambda h: False), \
                mock.patch.object(winctl, "is_maximized", lambda h: zoomed["on"]):
            self.assertEqual(api.window_toggle_maximize(), {"maximized": True, "fullscreen": False})
            self.assertEqual(app.window_state(), "maximized")  # remembered like any other choice
            self.assertEqual(api.window_toggle_maximize()["maximized"], False)
            self.assertEqual(app.window_state(), "normal")
            api._fullscreen = True  # no maximise or restore in full screen
            window.reset_mock(); api.window_toggle_maximize()
            window.maximize.assert_not_called(); window.restore.assert_not_called()
            api._fullscreen = False
            api.window_minimize(); window.minimize.assert_called_once()
            with mock.patch("threading.Timer") as timer:
                api.window_close()
                timer.assert_called_once_with(0.15, window.destroy)
        app.remember_window_state("maximized")

    def test_library_is_parsed_again_only_after_library_json_changes(self):
        self.add(make_game())
        api = self.api()
        first = api._lib()
        self.assertIs(api._lib(), first)
        time.sleep(0.02)
        first.update("gog-1", lambda g: setattr(g, "playtime", 5.0))
        self.assertIsNot(api._lib(), first)
        self.assertEqual(api.library()["games"][0]["playtime_seconds"], 5.0)

    def test_covers_sends_only_covers(self):
        g = self.add(make_game())
        self.add(make_game("gog-2", "No Art"))
        art.save_image(self.lib, g, "cover", PNG)
        art.save_image(self.lib, g, "hero", PNG)
        covers = self.api().covers()
        self.assertTrue(covers["gog-1"].startswith("data:image/png;base64,"))
        self.assertEqual(covers["gog-2"], "")
        self.assertEqual(set(self.api().art("gog-1")), {"cover", "hero"})

    def wait(self, check, seconds=5.0):
        end = time.time() + seconds
        while not check() and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(check())

    def test_fetch_info_runs_in_background_and_bumps_activity(self):
        from launchpc.core import gameinfo
        self.add(make_game())
        api = self.api()
        result = gameinfo.Result("choose", "Pick", candidates=[{"source": "steam:1", "name": "X", "year": "", "image": ""}])
        with mock.patch.object(gameinfo, "fetch", return_value=result) as fetch:
            self.assertTrue(api.fetch_info("gog-1", query="Other name")["ok"])
            self.wait(lambda: not api.info_status("gog-1")["running"])
        self.assertEqual(fetch.call_args.kwargs["query"], "Other name")
        st = api.info_status("gog-1")
        self.assertEqual((st["status"], st["candidates"][0]["source"]), ("choose", "steam:1"))
        self.assertIn("info", st["missing"])
        self.assertEqual(api.info_activity()["done"], 1)

    def test_added_game_is_fetched_once_automatically(self):
        from launchpc.core import gameinfo
        self.add(make_game())
        api = self.api()
        done = {"running": False, "result": {"ok": True, "id": "gog-1", "name": "Test Game"}}
        with mock.patch.object(api._job, "status", return_value=done), \
                mock.patch.object(gameinfo, "fetch", return_value=gameinfo.Result("offline", "No internet")) as fetch:
            api.import_status()
            api.import_status()
            self.wait(lambda: api.info_activity()["done"] == 1)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(api.info_status("gog-1")["status"], "offline")

    def test_fill_all_skips_complete_games_and_stops_offline(self):
        from launchpc.core import gameinfo
        self.add(make_game("gog-1", "A"))
        self.add(make_game("gog-2", "B"))
        self.add(make_game("gog-3", "C", released="2000", description="x"))
        art.save_image(self.lib, self.lib.get("gog-3"), "cover", PNG)
        art.save_image(self.lib, self.lib.get("gog-3"), "hero", PNG)
        api = self.api()
        with mock.patch.object(gameinfo, "fetch", return_value=gameinfo.Result("offline", "No internet")) as fetch:
            self.assertEqual(api.fetch_info_all()["total"], 2)
            self.wait(lambda: not api.info_activity()["all"]["running"])
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue(api.info_activity()["all"]["offline"])

    def test_art_changed_outside_the_window_is_picked_up(self):
        g = self.add(make_game())
        api = self.api()
        art.save_image(self.lib, g, "cover", PNG)
        first, ver = api.art("gog-1")["cover"], api.art_version()
        self.assertNotIn("", api.art("gog-1"))  # the signature key never reaches the page
        time.sleep(0.02)
        jpg = b"\xff\xd8\xff\xe0" + b"0" * 30
        art.save_image(Library.open(self.lib.root), g, "cover", jpg)  # e.g. `launchpc art set`
        self.assertNotEqual(api.art_version(), ver)
        self.assertTrue(api.art("gog-1")["cover"].startswith("data:image/jpeg"))
        self.assertNotEqual(api.covers()["gog-1"], first)

    def test_last_played_text(self):
        self.assertEqual(app.last_played_text(""), "Never")
        today = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.assertTrue(app.last_played_text(today).startswith("Today"))
        self.assertEqual(app.last_played_text("2020-01-02T03:04:05"), "2020-01-02")


class ProcessTest(unittest.TestCase):
    def test_native_listing_finds_this_python(self):
        paths = dict(launch.process_paths())
        self.assertIn(Path(sys.executable).resolve(), {Path(p) for p in paths.values()})
        self.assertIn(__import__("os").getpid(), launch.game_pids(Path(sys.executable).parent))


    def test_admin_only_exe_gets_a_plain_message(self):
        error = OSError(22, "The requested operation requires elevation")
        error.winerror = 740
        with mock.patch("subprocess.Popen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "run as administrator"):
                launch.play(Path(sys.executable))

    def test_games_start_without_admin_rights(self):
        with mock.patch("subprocess.Popen") as popen:
            launch.play(Path(sys.executable))
        self.assertEqual(popen.call_args.kwargs["env"]["__COMPAT_LAYER"], "RunAsInvoker")

if __name__ == "__main__":
    unittest.main()
