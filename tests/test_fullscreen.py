"""Borderless fullscreen: which settings change, and when a window needs its frame taken off."""

from __future__ import annotations

from pathlib import Path
from unittest import TestCase, mock

from launchpc.core import fullscreen
from launchpc.core.library import Library, Task

from .helpers import TempLibrary, make_game

RE_ENGINE = "[Render]\r\nCapability=DirectX12\r\n[RenderConfig]\r\nWindowMode=FullScreen\r\nFullScreenDisplayMode=162\r\n"
MT = "[DISPLAY]\r\nResolution=1280x720\r\nRefreshRate=60Hz\r\nFullScreen=ON\r\nVSYNC=OFF\r\n"
UNREAL = ("[/Script/Engine.GameUserSettings]\r\nResolutionSizeX=1920\r\nFullscreenMode=0\r\n"
          "LastConfirmedFullscreenMode=0\r\nPreferredFullscreenMode=0\r\n")
REMEDY = ('{\n\t"objectType": "rend::UserRendererSettings",\n\t"m_iOutputResolutionX": 1920,\n'
          '\t"m_eWindowMode": 1,\n\t"m_eVSync": 1,\n\t"m_fFOVMultiplier": 1.0\n}\n')


class SettingsTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.size = mock.patch.object(fullscreen, "display_size", lambda game: (1920, 1080))
        self.size.start()
        self.addCleanup(self.size.stop)

    def game_with(self, files: dict[str, str], exe="re8.exe"):
        g = make_game()
        g.tasks = [Task("Play", exe, "", "", True)]
        data = {k: v.encode() for k, v in files.items()}
        data[exe] = b"MZ"
        return self.add(g, data)

    def text(self, game, rel):
        return (self.lib.folder(game) / rel).read_bytes().decode()

    def test_re_engine_exclusive_becomes_a_window(self):
        g = self.game_with({"config.ini": RE_ENGINE, "re_chunk_000.pak": ""})
        self.assertEqual(fullscreen.apply(self.lib, g), ["config.ini"])
        self.assertIn("WindowMode=Normal\r\n", self.text(g, "config.ini"))
        self.assertIn("FullScreenDisplayMode=162\r\n", self.text(g, "config.ini"))  # other lines kept
        self.assertTrue(any((self.lib.root / "presets" / g.id).iterdir()))  # backed up first

    def test_mt_framework_goes_windowed_at_the_display_size(self):
        rel = "Saves/Documents/CAPCOM/RESIDENT EVIL 5/config.ini"
        g = self.game_with({rel: MT}, exe="Launcher.exe")
        fullscreen.apply(self.lib, g)
        t = self.text(g, rel)
        self.assertIn("FullScreen=OFF", t)
        self.assertIn("Resolution=1920x1080", t)
        self.assertIn("VSYNC=OFF", t)

    def test_unreal_exclusive_becomes_borderless(self):
        rel = "Saves/LocalAppData/X/Saved/Config/Windows/GameUserSettings.ini"
        g = self.game_with({rel: UNREAL}, exe="X.exe")
        fullscreen.apply(self.lib, g)
        t = self.text(g, rel)
        self.assertEqual(t.count("FullscreenMode=1"), 3)

    def test_remedy_exclusive_becomes_borderless(self):
        g = self.game_with({"renderer.ini": REMEDY}, exe="Control.exe")
        self.assertEqual(fullscreen.apply(self.lib, g), ["renderer.ini"])
        t = self.text(g, "renderer.ini")
        self.assertIn('"m_eWindowMode": 2,', t)
        self.assertIn('"m_eVSync": 1,', t)  # other keys kept
        self.assertEqual(fullscreen.apply(self.lib, g), [])  # already borderless
        other = self.game_with({"renderer.ini": REMEDY.replace("rend::UserRendererSettings", "x")}, exe="Y.exe")
        self.assertEqual(fullscreen.apply(self.lib, other), [])  # not Remedy's file

    def test_unreal_settings_next_to_linked_savegames_are_found(self):
        from launchpc.core import saves

        g = self.game_with({}, exe="Midnight.exe")
        outside = self.lib.root.parent / "AppData" / "Y" / "Saved"
        (outside / "SaveGames").mkdir(parents=True)
        ini = outside / "Config" / "Windows" / "GameUserSettings.ini"
        ini.parent.mkdir(parents=True)
        ini.write_bytes(UNREAL.encode())
        loc = mock.Mock(path=outside / "SaveGames")
        with mock.patch.object(saves, "locations", lambda lib, game: [loc]):
            self.assertEqual(fullscreen.apply(self.lib, g), ["GameUserSettings.ini"])
        self.assertEqual(ini.read_bytes().decode().count("FullscreenMode=1"), 3)

    def test_re_engine_games_start_dpi_aware(self):
        from launchpc.engine import launch

        g = self.game_with({"config.ini": RE_ENGINE, "re_chunk_000.pak": ""})
        self.assertEqual(fullscreen.compat_layers(self.lib, g), ("HighDpiAware",))
        self.assertEqual(fullscreen.compat_layers(self.lib, self.add(make_game("gog-2", "Other"), {"game.exe": b"MZ"})), ())
        fullscreen.set_mode(self.lib, g.id, "game")
        self.assertEqual(fullscreen.compat_layers(self.lib, Library.open(self.lib.root).get(g.id)), ())
        self.assertEqual(launch.no_admin_env(("HighDpiAware",))["__COMPAT_LAYER"], "RunAsInvoker HighDpiAware")
        self.assertEqual(launch.no_admin_env()["__COMPAT_LAYER"], "RunAsInvoker")

    def test_already_windowed_or_left_to_the_game_is_not_touched(self):
        g = self.game_with({"config.ini": RE_ENGINE.replace("FullScreen", "Normal"), "re_chunk_000.pak": ""})
        self.assertEqual(fullscreen.apply(self.lib, g), [])
        rel = "Saves/Documents/CAPCOM/RESIDENT EVIL 6/config.ini"
        g2 = self.game_with({rel: MT}, exe="BH6.exe")
        fullscreen.set_mode(self.lib, g2.id, "game")
        self.assertEqual(fullscreen.apply(self.lib, Library.open(self.lib.root).get(g2.id)), [])
        self.assertIn("FullScreen=ON", self.text(g2, rel))

    def test_mode_is_checked(self):
        g = self.game_with({})
        with self.assertRaises(Exception):
            fullscreen.set_mode(self.lib, g.id, "exclusive")
        self.assertEqual(fullscreen.set_mode(self.lib, g.id, "borderless").window, "")


class FrameTest(TempLibrary):
    MON = (0, 0, 1920, 1080)

    def test_framed_or_wrong_size_needs_a_fix(self):
        self.assertTrue(fullscreen.needs_fix(0x00C00000, self.MON, self.MON))
        self.assertTrue(fullscreen.needs_fix(0, (-9, -9, 1929, 1089), self.MON))
        self.assertFalse(fullscreen.needs_fix(0x10000000, self.MON, self.MON))  # WS_VISIBLE only

    def test_watcher_never_takes_a_console_for_the_game(self):
        from launchpc.core import windowcheck
        from launchpc.engine import launch

        wins = {1: {"pid": 7, "cls": "ConsoleWindowClass", "title": "gta-vc.exe", "rect": (0, 0, 1920, 1020)},
                2: {"pid": 7, "cls": "Grand theft auto 3", "title": "GTA: Vice City", "rect": (0, 0, 1600, 900)}}
        w = fullscreen.Watcher(Path("."))
        with mock.patch.object(launch, "game_pids", lambda f: [7]),                 mock.patch.object(windowcheck, "top_windows", lambda: wins),                 mock.patch.object(fullscreen, "monitor_rect", lambda h: self.MON),                 mock.patch.object(fullscreen.user32, "IsIconic", lambda h: 0):
            self.assertEqual(w.main_window(), 2)
            del wins[2]
            self.assertIsNone(w.main_window())

    def test_watcher_gives_up_on_a_game_that_keeps_its_frame(self):
        w = fullscreen.Watcher(Path("."))
        fixed = []
        with mock.patch.object(w, "main_window", lambda: 42), \
                mock.patch.object(fullscreen, "make_borderless", fixed.append), \
                mock.patch.object(fullscreen, "monitor_rect", lambda h: self.MON), \
                mock.patch.object(fullscreen.user32, "GetWindowRect", lambda h, r: 1), \
                mock.patch.object(fullscreen.user32, "GetWindowLongW", lambda h, i: 0x00C00000):
            for _ in range(10):
                w.step()
        self.assertEqual(len(fixed), fullscreen.MAX_FIXES)


class DialogTest(TestCase):
    MODES = ["640 x 480 x 32 (FULLSCREEN)", "1280 x 720 x 32 (WIDESCREEN)", "1920 x 1080 x 16 (WIDESCREEN)",
             "1920 x 1080 x 32 (WIDESCREEN)", "2560 x 1600 x 32 (WIDESCREEN)"]

    def test_mode_of_the_display_size_is_picked(self):
        from launchpc.core import dialogs

        self.assertEqual(dialogs.pick_mode(self.MODES, (1920, 1080)), 3)  # the most colours
        self.assertEqual(dialogs.pick_mode(self.MODES, (3840, 2160)), 3)  # largest of the same shape
        self.assertEqual(dialogs.pick_mode(self.MODES, (1920, 1200)), 4)  # same shape: 2560x1600
        self.assertEqual(dialogs.pick_mode(self.MODES, None), 4)          # unknown display: largest
        self.assertIsNone(dialogs.pick_mode(["Default"], (1920, 1080)))
