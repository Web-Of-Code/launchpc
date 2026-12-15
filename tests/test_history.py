"""Play history (history.json) and the window API built on it."""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from launchpc import app
from launchpc.core import history, play

from .helpers import TempLibrary, make_game


class HistoryTest(TempLibrary):
    def test_short_runs_are_not_sessions(self):
        self.assertFalse(history.record(self.lib, "gog-1", time.time(), 5))
        self.assertEqual(history.load(self.lib), [])

    def test_sessions_are_kept_newest_last_and_capped(self):
        with mock.patch.object(history, "MAX_ENTRIES", 3):
            for i in range(5):
                history.record(self.lib, f"gog-{i}", time.time(), 60 + i)
        self.assertEqual([s["game"] for s in history.load(self.lib)], ["gog-2", "gog-3", "gog-4"])
        self.assertNotIn(str(self.tmp), history.path(self.lib).read_text(encoding="utf-8"))

    def test_summary_splits_weeks_and_filters_by_game(self):
        now = time.mktime((2026, 11, 26, 12, 0, 0, 0, 0, -1))   # a Thursday
        monday = history.week_start(now)
        self.assertEqual(time.localtime(monday).tm_wday, 0)
        history.record(self.lib, "gog-1", monday + 3600, 1800)               # this week
        history.record(self.lib, "gog-1", monday - 2 * 86400, 600)           # last week
        history.record(self.lib, "gog-2", monday + 7200, 900)                # another game
        history.record(self.lib, "gog-1", monday - 60 * 86400, 900)          # older than 8 weeks
        s = history.summary(self.lib, "gog-1", now=now)
        self.assertEqual(s["week_seconds"], 1800)
        self.assertEqual([w["seconds"] for w in s["weeks"]][-2:], [600, 1800])
        self.assertEqual(sum(w["seconds"] for w in s["weeks"]), 2400)
        self.assertEqual(s["count"], 3)
        self.assertEqual(history.summary(self.lib, now=now)["week_seconds"], 2700)

    def test_track_writes_a_session(self):
        game = self.add(make_game())
        alive = iter([[1], [1], []])
        with mock.patch.object(play.launch, "game_pids", lambda folder: next(alive)), \
                mock.patch.object(history, "MIN_SECONDS", 0):
            play.track(self.lib, game, poll=0.05)
        sessions = history.load(self.lib)
        self.assertEqual([s["game"] for s in sessions], [game.id])

    def test_broken_history_file_reads_as_empty(self):
        history.path(self.lib).write_text("{not json", encoding="utf-8")
        self.assertEqual(history.load(self.lib), [])


class ApiStatusTest(TempLibrary):
    def api(self, **kw) -> app.Api:
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            return app.Api(self.lib.root, **kw)

    def test_overview_and_game_status(self):
        g = self.add(make_game())
        history.record(self.lib, g.id, time.time(), 3600)
        api = self.api(couch=True)
        self.assertEqual(api.config(), {"couch": True})
        o = api.overview()
        self.assertEqual(o["week"], "1 h 00 min")
        self.assertGreater(o["free_ratio"], 0)
        st = api.game_status(g.id)
        self.assertEqual(st["error"], "")
        self.assertEqual(st["saves"], [])
        self.assertEqual(st["history"]["recent"][0]["text"], "1 h 00 min")
        self.assertIn("error", api.game_status("gog-missing"))
        self.assertTrue(json.dumps(st))  # plain JSON for the page

    def test_cards_carry_added(self):
        self.add(make_game(added="2026-11-27T12:00:00"))
        self.assertEqual(self.api().library()["games"][0]["added"], "2026-11-27T12:00:00")


if __name__ == "__main__":
    unittest.main()
