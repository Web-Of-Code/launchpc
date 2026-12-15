"""play.log: one line per event of each game start (core/playlog.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest import mock

from launchpc.core import play, playlog

from .helpers import TempLibrary, make_game


class PlayLogTest(TempLibrary):
    def read(self) -> str:
        path = Path(self.lib.root) / playlog.LOG_FILE
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_lines_name_the_game_and_the_file_rolls_over(self):
        game = self.add(make_game())
        playlog.write(self.lib, game, "hello")
        self.assertIn(f"{game.name}: hello", self.read())
        with mock.patch.object(playlog, "MAX_BYTES", 10):
            playlog.write(self.lib, game, "next")
        self.assertNotIn("hello", self.read())
        self.assertIn("hello", (Path(self.lib.root) / "play.log.old").read_text(encoding="utf-8"))

    def test_processes_windows_and_exit_codes(self):
        game = self.add(make_game())
        proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
        tracker = playlog.Tracker(self.lib, game)
        window = {"pid": proc.pid, "title": "Game", "cls": "GameWnd", "rect": (0, 0, 1920, 1080)}
        with mock.patch.object(tracker, "_processes", lambda: {proc.pid: "game.exe"}), \
                mock.patch("launchpc.core.windowcheck.top_windows", lambda: {11: window}):
            tracker.step()
        proc.wait()
        with mock.patch.object(tracker, "_processes", lambda: {}), \
                mock.patch("launchpc.core.windowcheck.top_windows", lambda: {}):
            tracker.step()
        tracker.stop(12.0, forced=True)
        log = self.read()
        self.assertIn(f"process started: game.exe (pid {proc.pid})", log)
        self.assertIn('window shown: GameWnd "Game" 1920x1080 at 0,0', log)
        self.assertIn("window gone: GameWnd", log)
        self.assertIn(f"process ended: game.exe (pid {proc.pid}, exit code 3)", log)
        self.assertIn("session ended after 12 s, ended by LaunchPC", log)

    def test_only_new_crash_dumps_are_logged(self):
        game = self.add(make_game())
        dumps = Path(self.lib.root) / "dumps"
        dumps.mkdir()
        (dumps / "old.dmp").write_bytes(b"x")
        with mock.patch.object(playlog, "dump_folders", lambda folder: [str(dumps / "*.dmp")]):
            tracker = playlog.Tracker(self.lib, game)
        with mock.patch.object(tracker, "_processes", lambda: {}):
            (dumps / "new.dmp").write_bytes(b"")
            tracker.step()
            tracker.step()  # same size: no second line
            (dumps / "new.dmp").write_bytes(b"1234")
            tracker.step()
        log = self.read()
        self.assertNotIn("old.dmp", log)
        self.assertEqual(log.count("new.dmp (0 bytes)"), 1)
        self.assertIn("new.dmp (4 bytes)", log)

    def test_exit_codes_over_16_bits_are_hex(self):
        self.assertEqual(playlog.code_text(0xC0000005), "exit code 0xC0000005")
        self.assertEqual(playlog.code_text(4919), "exit code 4919")
        self.assertEqual(playlog.code_text(None), "exit code unknown")

    def test_a_tracked_session_ends_with_a_line(self):
        game = self.add(make_game())
        alive = iter([[1], [1], []])
        with mock.patch.object(play.launch, "game_pids", lambda folder: next(alive)), \
                mock.patch.object(play, "has_window", lambda pids: True):
            play.track(self.lib, game, poll=0.05)
        self.assertIn("session ended after", self.read())
