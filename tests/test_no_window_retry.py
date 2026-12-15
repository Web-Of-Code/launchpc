"""A start that shows no window is ended and started again once (core/play.py, GTA V 2026-12-06)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from launchpc.core import play
from launchpc.core.library import LibraryError

from .helpers import TempLibrary, make_game


class RetryTest(TempLibrary):
    def run_track(self, windows_per_start: list[list[bool]], retry: float = 0.15):
        """windows_per_start[i]: what has_window answers on each poll of start i (then the game exits)."""
        game = self.add(make_game())
        game.no_window_retry = retry
        state = {"start": 0, "poll": 0, "procs": [100]}
        launches, killed, notes = [], [], []

        def pids(folder):
            return list(state["procs"])

        def shown(p):
            answers = windows_per_start[state["start"]]
            i = state["poll"]
            state["poll"] += 1
            if i >= len(answers):
                state["procs"] = []  # the game was played and closed
                return False
            return answers[i]

        def kill(p):
            killed.extend(p)
            state["procs"] = []

        def relaunch(lib, g, task):
            launches.append(task.exe)
            state.update(start=state["start"] + 1, poll=0, procs=[200 + len(launches)])
            return state["procs"][0]

        with mock.patch.object(play.launch, "game_pids", pids), \
                mock.patch.object(play.launch, "_kill", kill), \
                mock.patch.object(play, "has_window", shown), \
                mock.patch.object(play, "_launch", relaunch):
            seconds = play.track(self.lib, game, poll=0.05, on_forced=notes.append)
        log = (Path(self.lib.root) / "play.log").read_text(encoding="utf-8")
        return seconds, launches, killed, notes, log

    def test_a_start_with_no_window_is_started_again_once(self):
        never = [False] * 20
        _, launches, killed, notes, log = self.run_track([never, [True, True, True]])
        self.assertEqual(len(launches), 1)
        self.assertEqual(killed, [100])
        self.assertEqual(notes, [])
        self.assertIn("no window", log)
        self.assertIn("starting it again", log)

    def test_a_second_start_with_no_window_is_ended_with_a_notice(self):
        never = [False] * 20
        _, launches, killed, notes, log = self.run_track([never, never])
        self.assertEqual(len(launches), 1)
        self.assertEqual(killed, [100, 201])
        self.assertEqual(len(notes), 1)
        self.assertIn("also after a second start", notes[0])
        self.assertIn("ended by LaunchPC", log)

    def test_a_start_with_a_window_is_left_alone(self):
        _, launches, killed, notes, _ = self.run_track([[False, True, True, True]])
        self.assertEqual((launches, killed, notes), ([], [], []))

    def test_off_by_default(self):
        _, launches, killed, notes, _ = self.run_track([[False] * 8], retry=0)
        self.assertEqual((launches, killed, notes), ([], [], []))

    def test_setting(self):
        game = self.add(make_game())
        self.assertEqual(play.set_no_window_retry(self.lib, game.id, "30").no_window_retry, 30)
        self.assertEqual(play.set_no_window_retry(self.lib, game.id, "off").no_window_retry, 0)
        with self.assertRaises(LibraryError):
            play.set_no_window_retry(self.lib, game.id, "5")
