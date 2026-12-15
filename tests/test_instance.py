"""One window per library, and `--play` from a second start (core/instance.py, app.run)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from launchpc import app
from launchpc.core import instance

from .helpers import TempLibrary, make_game

ROOT = Path(__file__).resolve().parent.parent


class InstanceTest(TempLibrary):
    def other_process_claims(self) -> bool:
        code = ("import sys; from launchpc.core import instance; "
                f"print(instance.claim({str(self.lib.root)!r}))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
        return out.stdout.strip() == "True"

    def test_second_window_for_a_library_is_refused(self):
        other = self.tmp / "Other"
        other.mkdir()
        self.assertTrue(self.other_process_claims())          # nobody holds it yet
        self.assertTrue(instance.claim(self.lib.root))
        self.assertTrue(instance.claim(self.lib.root))         # this process again: still its own
        self.assertFalse(self.other_process_claims())          # another process: refused
        self.assertTrue(instance.claim(other))                 # another library is separate

    def test_request_round_trip_and_old_ones_dropped(self):
        instance.send(self.lib.root, "play", "gog-1")
        req = instance.take(self.lib.root)
        self.assertEqual((req["action"], req["game"]), ("play", "gog-1"))
        self.assertIsNone(instance.take(self.lib.root))        # taken once
        instance.send(self.lib.root, "show")
        file = instance.request_file(self.lib.root)
        data = json.loads(file.read_text(encoding="utf-8"))
        data["at"] -= instance.REQUEST_MAX_AGE + 5
        file.write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(instance.take(self.lib.root))
        self.assertFalse(file.exists())
        file.write_text("not json", encoding="utf-8")
        self.assertIsNone(instance.take(self.lib.root))

    def test_watcher_hands_requests_over(self):
        got = []
        w = instance.RequestWatcher(self.lib.root, got.append)
        self.assertFalse(w.check())
        instance.send(self.lib.root, "show")
        self.assertTrue(w.check())
        self.assertEqual(got[0]["action"], "show")

    def test_run_hands_over_when_the_library_is_open(self):
        with mock.patch.object(instance, "claim", return_value=False), \
                mock.patch.object(app, "Api", side_effect=AssertionError("no second window")):
            app.run(self.lib.root, play="gog-1")
        self.assertEqual(instance.take(self.lib.root)["game"], "gog-1")
        with mock.patch.object(instance, "claim", return_value=False):
            app.run(self.lib.root)
        self.assertEqual(instance.take(self.lib.root)["action"], "show")


class ApiRequestTest(TempLibrary):
    def api(self) -> app.Api:
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            return app.Api(self.lib.root)

    def test_play_request_starts_the_game(self):
        api = self.api()
        with mock.patch.object(api, "play", return_value={"ok": True}) as play, \
                mock.patch.object(api, "_restore_window") as restore:
            api._on_request({"action": "play", "game": "gog-1"})
        play.assert_called_once_with("gog-1")
        restore.assert_not_called()

    def test_failed_play_shows_the_window_and_the_error(self):
        api = self.api()
        with mock.patch.object(api, "play", return_value={"ok": False, "error": "Gone."}), \
                mock.patch.object(api, "_restore_window") as restore, mock.patch.object(api, "_js") as js:
            api._on_request({"action": "play", "game": "gog-1"})
        restore.assert_called_once()
        self.assertIn('toast("Gone.", true)', js.call_args[0][0])

    def test_show_request_brings_the_window_back(self):
        api = self.api()
        with mock.patch.object(api, "_restore_window") as restore, mock.patch.object(api, "play") as play:
            api._on_request({"action": "show"})
        restore.assert_called_once()
        play.assert_not_called()

