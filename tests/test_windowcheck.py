"""Window check report: how a run is summed up in one line."""

from __future__ import annotations

import unittest

from launchpc.core import windowcheck


def run(final, steps=(), popups=(), hung=0):
    return {"game": "G", "final": final, "steps": list(steps), "popups": list(popups),
            "not_responding_until": hung, "seconds": 45}


FULL = {"state": "fullscreen", "size": "1920x1080", "display": r"\\.\DISPLAY5", "display_size": "1920x1080"}
WIN = {"state": "maximised window", "size": "1938x1127", "display": r"\\.\DISPLAY5", "display_size": "1920x1080"}


class VerdictTest(unittest.TestCase):
    def test_clean_fullscreen(self):
        self.assertEqual(windowcheck.verdict(run(FULL, [(2, "fullscreen 1920x1080")])),
                         r"fullscreen 1920x1080 on \\.\DISPLAY5 | no popups")

    def test_changes_hangs_and_popups_are_listed(self):
        line = windowcheck.verdict(run(WIN, [(1, "a"), (3, "b")], hung=16,
                                       popups=[{"exe": r"D:\g\Launcher.exe", "title": "Setup", "cls": "#32770", "t": 2}]))
        self.assertIn("maximised window 1938x1127", line)
        self.assertIn("1s a -> 3s b", line)
        self.assertIn("not responding until ~16s", line)
        self.assertIn('Launcher.exe: "Setup" [#32770] at 2s', line)

    def test_no_window(self):
        self.assertTrue(windowcheck.verdict(run(None)).startswith("no game window"))


if __name__ == "__main__":
    unittest.main()
