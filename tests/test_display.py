"""The display a game opens on, written into RE Engine settings files."""
from __future__ import annotations

from unittest import mock

from launchpc.core import display
from launchpc.core.library import LibraryError, Task

from .helpers import TempLibrary, make_game

MONITORS = [
    {"name": "\\\\.\\DISPLAY5", "primary": True, "virtual": False},
    {"name": "\\\\.\\DISPLAY1", "primary": False, "virtual": False},
    {"name": "\\\\.\\DISPLAY9", "primary": False, "virtual": True},
]
CONFIG = ("[Render]\r\nCapability=DirectX12\r\nMainMenu=False\r\n[RenderConfig]\r\nFullScreenMode=false\r\n"
          "[Render/Display]\r\nDisplayName=\\\\.\\DISPLAY5\r\nDisplayModeCount=2\r\n")


class DisplayTest(TempLibrary):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(display, "monitors", lambda: MONITORS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def re_game(self, config: str | None = CONFIG):
        files = {"re2.exe": b"MZ", "re_chunk_000.pak": b"pak"}
        if config is not None:
            files["re2_config.ini"] = config.encode()
        g = make_game("local-re2", "RE2")
        g.store, g.tasks = "local", [Task("RE2", "re2.exe", "", "", True)]
        return self.add(g, files)

    def path(self, g):
        return self.lib.folder(g) / "re2_config.ini"

    def test_set_values_changes_only_the_keys_given(self):
        out = display.set_values(CONFIG, {"Render/Display": {"DisplayName": "\\\\.\\DISPLAY1"}})
        self.assertEqual(out, CONFIG.replace("DISPLAY5", "DISPLAY1"))
        added = display.set_values("[Other]\nA=1\n", {"Render/Display": {"DisplayName": "x"}}, "\n")
        self.assertEqual(added, "[Other]\nA=1\n\n[Render/Display]\nDisplayName=x\n")

    def test_only_re_engine_games_are_supported(self):
        self.assertTrue(display.supported(self.lib, self.re_game()))
        other = self.add(make_game("gog-2", "Other"), {"game.exe": b"MZ"})
        self.assertFalse(display.supported(self.lib, other))

    def test_display_is_written_with_a_backup_and_read_back(self):
        g = self.re_game()
        self.assertEqual(display.read_values(self.path(g)), {"display": "\\\\.\\DISPLAY5"})
        g = display.set_choice(self.lib, g.id, "display", "DISPLAY9")  # short forms are accepted
        self.assertEqual(g.display, "\\\\.\\DISPLAY9")
        self.assertEqual(display.read_values(self.path(g)), {"display": "\\\\.\\DISPLAY9"})
        originals = list((self.lib.root / "presets" / g.id).glob("*-original.ini"))
        self.assertEqual(len(originals), 1)
        self.assertEqual(originals[0].read_bytes().decode(), CONFIG)
        self.assertEqual(display.apply(self.lib, g), [])  # already right: nothing written
        self.assertEqual(display.set_choice(self.lib, g.id, "display", "1").display, "\\\\.\\DISPLAY1")

    def test_main_follows_the_main_display_and_missing_displays_are_left_alone(self):
        g = self.re_game(CONFIG.replace("DISPLAY5", "DISPLAY1"))
        g = display.set_choice(self.lib, g.id, "display", "main")
        self.assertEqual(display.read_values(self.path(g))["display"], "\\\\.\\DISPLAY5")
        g = display.set_choice(self.lib, g.id, "display", "\\\\.\\DISPLAY7")
        self.assertEqual(display.wanted(g), {})
        self.assertTrue(display.summary(self.lib, g)["display_missing"])

    def test_game_decides_and_no_file_write_nothing(self):
        g = self.re_game()
        g = display.set_choice(self.lib, g.id, "display", "")
        self.assertEqual(display.apply(self.lib, g), [])
        g2 = make_game("local-re3", "RE3")
        g2.store, g2.tasks, g2.display = "local", [Task("RE3", "re3.exe", "", "", True)], "main"
        g2 = self.add(g2, {"re3.exe": b"MZ", "re_chunk_000.pak": b"pak"})
        self.assertEqual(display.apply(self.lib, g2), [])
        self.assertFalse((self.lib.folder(g2) / "re3_config.ini").exists())

    def test_bad_values_are_refused(self):
        g = self.re_game()
        for field, value in (("display", "left"), ("window", "fullscreen"), ("renderer", "dx11")):
            with self.assertRaises(LibraryError):
                display.set_choice(self.lib, g.id, field, value)
