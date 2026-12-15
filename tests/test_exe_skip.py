import unittest

from launchpc.engine import launch


class ExeSkipTest(unittest.TestCase):
    def test_games_named_crash_are_kept(self):
        for name in ("CrashBandicoot4.exe", "CrashTeamRumble.exe", "Game.exe"):
            self.assertIsNone(launch._SKIP.search(name), name)

    def test_crash_helpers_are_skipped(self):
        for name in ("CrashReportClient.exe", "crashpad_handler.exe", "CrashSender1403.exe",
                     "CrashDump.exe", "unins000.exe", "UnityCrashHandler64.exe"):
            self.assertIsNotNone(launch._SKIP.search(name), name)


if __name__ == "__main__":
    unittest.main()
