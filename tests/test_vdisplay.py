"""Virtual displays off while an old game runs, and back after it (core/vdisplay.py)."""

from __future__ import annotations

from unittest import mock

from launchpc.core import vdisplay
from launchpc.core.library import Library
from launchpc.engine import launch

from .helpers import TempLibrary, make_game


def path(name: str) -> bytes:
    return name.encode().ljust(vdisplay.PATH_SIZE, b"\0")


PATHS = path("main") + path("virtual") + path("intel")
MODES = b"m" * vdisplay.MODE_SIZE * 6


def name_of(p: bytes) -> str:
    return p.rstrip(b"\0").decode()


class VirtualDisplayTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.applied = []
        for target, value in (("query", lambda: (PATHS, MODES)),
                              ("apply", lambda p, m: self.applied.append((p, m))),
                              ("source_name", name_of),
                              ("virtual_names", lambda: {"VIRTUAL"})):
            p = mock.patch.object(vdisplay, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(vdisplay.os, "name", "nt")
        p.start()
        self.addCleanup(p.stop)
        self.game = self.add(make_game(no_virtual=True), {"game.exe": b"MZ"})

    def test_paths_of_virtual_displays_are_left_out(self):
        kept, gone = vdisplay.without(PATHS, {"Virtual"}, name_of)
        self.assertEqual(kept, path("main") + path("intel"))
        self.assertEqual(gone, ["virtual"])

    def test_off_for_the_game_and_back_after(self):
        self.assertEqual(vdisplay.before_play(self.lib, self.game), ["virtual"])
        self.assertEqual(self.applied[-1], (path("main") + path("intel"), MODES))
        self.assertEqual(vdisplay.saved(self.lib)["game"], self.game.id)
        self.assertEqual(vdisplay.after_play(self.lib), ["virtual"])
        self.assertEqual(self.applied[-1], (PATHS, MODES))  # the setup as it was
        self.assertIsNone(vdisplay.saved(self.lib))
        self.assertEqual(vdisplay.after_play(self.lib), [])  # nothing saved: nothing changed
        self.assertEqual(len(self.applied), 2)

    def test_only_games_that_ask_and_only_when_a_virtual_display_is_on(self):
        other = self.add(make_game("gog-2", "Other"), {"game.exe": b"MZ"})
        self.assertEqual(vdisplay.before_play(self.lib, other), [])
        with mock.patch.object(vdisplay, "virtual_names", lambda: set()):
            self.assertEqual(vdisplay.before_play(self.lib, self.game), [])
        self.assertEqual(self.applied, [])

    def test_a_setup_left_by_a_crash_comes_back_unless_its_game_runs(self):
        vdisplay.before_play(self.lib, self.game)
        with mock.patch.object(launch, "game_pids", lambda folder: [5]):
            self.assertEqual(vdisplay.restore_leftover(self.lib), [])
        with mock.patch.object(launch, "game_pids", lambda folder: []):
            self.assertEqual(vdisplay.restore_leftover(self.lib), ["virtual"])
        self.assertIsNone(vdisplay.saved(self.lib))

    def test_a_failed_switch_leaves_nothing_saved(self):
        with mock.patch.object(vdisplay, "apply", mock.Mock(side_effect=OSError("no"))):
            with self.assertRaises(OSError):
                vdisplay.before_play(self.lib, self.game)
        self.assertIsNone(vdisplay.saved(self.lib))

    def test_flag_is_stored(self):
        vdisplay.set_flag(self.lib, self.game.id, "off")
        self.assertFalse(Library.open(self.lib.root).get(self.game.id).no_virtual)
        with self.assertRaises(Exception):
            vdisplay.set_flag(self.lib, self.game.id, "maybe")
