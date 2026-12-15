"""Saves linked on their own before and after every play (core/autosaves.py)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest import mock

from launchpc.core import autosaves, play, savesweep
from launchpc.core.library import Game, Task
from launchpc.engine import gog_saves

from .helpers import REAL_AUTOSAVES, TempLibrary


class AutoSavesTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.local = self.tmp / "AppData" / "Local"
        self.docs = self.tmp / "Documents"
        self.local.mkdir(parents=True); self.docs.mkdir()
        self.folders = {"LocalAppData": self.local, "Documents": self.docs}
        p = mock.patch.object(gog_saves, "known_folders", lambda: self.folders)
        p.start(); self.addCleanup(p.stop)
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: [])
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"PUBLIC": str(self.tmp / "Public")})
        p.start(); self.addCleanup(p.stop)
        for name, real in REAL_AUTOSAVES.items():
            p = mock.patch.object(autosaves, name, real)
            p.start(); self.addCleanup(p.stop)

    def game(self, name="Comet Run", exe="comet.exe") -> Game:
        g = self.add(Game(id="local-comet", store="local", store_id="comet", name=name, folder=f"games/{name}",
                          tasks=[Task("Play", exe, "", "", True)]))
        (self.lib.folder(g) / "steam_appid.txt").write_text("4242\n")
        return g

    def linked(self, path: Path, g: Game) -> bool:
        t = gog_saves.junction_target(path)
        return t is not None and gog_saves.is_inside(t, self.lib.folder(g) / "Saves")

    def test_before_play_links_a_known_folder_the_game_has_not_made_yet(self):
        g = self.game()
        later = self.local / "Comet Run"
        savesweep.record(self.lib, g, [])  # nothing yet
        gog_saves._store_custom(self.lib.folder(g), ["{localappdata}/Comet Run"])
        autosaves.before_play(self.lib, g)
        self.assertTrue(self.linked(later, g))

    def test_after_play_links_only_folders_of_this_game_written_during_play(self):
        g = self.game()
        old = self.docs / "My Games" / "Comet Run Old"   # matches, but untouched this session
        old.mkdir(parents=True); (old / "a.sav").write_bytes(b"x")
        os.utime(old / "a.sav", (time.time() - 3600, time.time() - 3600))
        since = time.time()
        mine = self.local / "Studio" / "Comet Run" / "Saved"
        mine.mkdir(parents=True); (mine / "slot1.sav").write_bytes(b"new")
        other = self.local / "Chat App" / "cache"
        other.mkdir(parents=True); (other / "log.txt").write_bytes(b"busy")
        by_exe = self.docs / "comet"
        by_exe.mkdir(); (by_exe / "settings.ini").write_bytes(b"x")
        by_id = self.tmp / "Public" / "Documents" / "Emu" / "4242" / "remote"
        by_id.mkdir(parents=True); (by_id / "data.bin").write_bytes(b"x")
        notes = autosaves.after_play(self.lib, g, since)
        self.assertTrue(self.linked(self.local / "Studio" / "Comet Run", g), notes)
        self.assertTrue(self.linked(by_exe, g))
        self.assertTrue(self.linked(by_id.parent, g))
        self.assertIsNone(gog_saves.junction_target(other))         # another app's folder stays
        self.assertIsNone(gog_saves.junction_target(self.local / "Studio"))
        self.assertIsNone(gog_saves.junction_target(old))           # not written this session
        self.assertEqual((self.local / "Studio" / "Comet Run" / "Saved" / "slot1.sav").read_bytes(), b"new")
        self.assertEqual(autosaves.after_play(self.lib, self.lib.get(g.id), since), [])

    def test_track_reports_what_after_play_linked(self):
        g = self.game()
        got = []
        with mock.patch.object(autosaves, "after_play", lambda lib, game, since: [{"level": "fixed"}]), \
                mock.patch.object(play, "STARTUP_GRACE", 0):
            play.track(self.lib, g, poll=0.01, on_saves=got.extend)
        self.assertEqual(got, [{"level": "fixed"}])

    def test_a_failure_never_stops_the_game(self):
        g = self.game()
        with mock.patch.object(autosaves.portable, "relink_game", side_effect=OSError("disk gone")):
            notes = autosaves.before_play(self.lib, g)
        self.assertEqual(notes[0]["level"], "warn")
