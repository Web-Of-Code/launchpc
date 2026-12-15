"""The save scan never takes LaunchPC's own folder for a game's save folder."""

import unittest

from launchpc.core.savefind import SKIP


class SkipTest(unittest.TestCase):
    def test_own_folder_skipped(self):
        for name in ("launchpc", "LaunchPC", "LAUNCHPC"):
            self.assertTrue(SKIP.match(name), name)

    def test_game_folders_not_skipped(self):
        for name in ("GTA IV", "Red Dead Redemption", "Launch Pad", "Metro Exodus"):
            self.assertIsNone(SKIP.match(name), name)


if __name__ == "__main__":
    unittest.main()
