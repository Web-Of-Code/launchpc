"""Save-folder sweep: wiki parsing, path expansion, candidates, recording (no network)."""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from unittest import mock

from launchpc import app
from launchpc.core import gameinfo, savefind, savesweep
from launchpc.core.library import Game, Library, Task
from launchpc.engine import gog_saves

from .helpers import TempLibrary, make_game

WIKI = """
===Save game data location===
{{Game data|
{{Game data/saves|Windows|{{P|userprofile\\Documents}}\\Starcraft\\Characters\\{{P|uid}}|{{P|userprofile\\Documents}}\\Starcraft\\Save\\{{P|uid}}|{{P|userprofile\\Documents}}\\Starcraft\\maps\\replays\\}}
{{Game data/saves|Steam|{{p|steam}}\\userdata\\{{p|uid}}\\1}}
{{Game data/saves|OS X|{{p|osxhome}}/Library/StarCraft}}
}}
"""


class ParseTest(unittest.TestCase):
    def test_only_windows_rows(self):
        paths = savesweep.windows_save_paths(WIKI)
        self.assertEqual(len(paths), 3)
        self.assertTrue(all("Starcraft" in p for p in paths))

    def test_expand(self):
        docs = Path("C:/Users/x/Documents")
        folders = {"Documents": docs, "LocalAppData": Path("C:/Users/x/AppData/Local")}
        install = Path("D:/Library/games/G")
        cases = {
            "{{P|userprofile\\Documents}}\\Starcraft\\Save\\{{P|uid}}": docs / "Starcraft" / "Save",
            "{{p|localappdata}}\\Ori\\*.bindata": Path("C:/Users/x/AppData/Local/Ori"),
            "{{p|game}}\\baseq2\\save": install / "baseq2" / "save",
            "{{p|hkcu}}\\Software\\Game": None,
            "{{p|steam}}\\userdata\\{{p|uid}}\\1": None,
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(savesweep.expand(raw, install, folders), want)

    def test_sibling_folders_collapse_to_the_game_folder(self):
        docs = Path("C:/Users/x/Documents")
        paths = [docs / "Starcraft" / "Characters", docs / "Starcraft" / "Save", docs / "Starcraft" / "maps" / "replays"]
        self.assertEqual(savesweep.collapse(paths, {"Documents": docs}), [docs / "Starcraft"])
        # Two games' worth of folders directly under Documents never collapse to Documents itself.
        self.assertEqual(savesweep.collapse([docs / "A", docs / "B"], {"Documents": docs}), [docs / "A", docs / "B"])


class NameMatchTest(unittest.TestCase):
    def check(self, name, folder):
        return savefind.matches(folder, savefind.name_keys(name), savefind.word_sets(name))

    def test_folder_holding_every_word_of_the_name(self):
        self.assertTrue(self.check("Resident Evil HD Remaster", "Resident Evil - biohazard\x81@HD REMASTER"))
        self.assertTrue(self.check("Resident Evil 5 - Gold Edition", "RESIDENT EVIL 5"))

    def test_missing_word_or_short_name_does_not_match(self):
        self.assertFalse(self.check("Resident Evil 2", "Resident Evil 3"))
        self.assertFalse(self.check("Resident Evil HD Remaster", "Resident Evil Remaster"))
        self.assertEqual(savefind.word_sets("Prey"), set())


class SweepTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.docs = self.tmp / "Documents"
        self.docs.mkdir()
        self.folders = {"Documents": self.docs}
        for target, value in ((gog_saves, "known_folders"),):
            p = mock.patch.object(target, value, lambda: self.folders)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: [])
        p.start(); self.addCleanup(p.stop)

    def local(self, name="Star Game", source="steam:42") -> Game:
        return self.add(Game(id="local-star", store="local", store_id="star", name=name, folder="games/Star Game",
                             tasks=[Task("Play", "game.exe", "", "", True)], info_source=source))

    def test_candidates_from_every_source(self):
        g = self.local()
        (self.docs / "Starcraft" / "Save").mkdir(parents=True)
        (self.docs / "Starcraft" / "Save" / "s1.dat").write_bytes(b"x")
        (self.lib.folder(g) / "SaveGames").mkdir()
        with mock.patch.object(savesweep, "page_title", lambda game: "StarCraft"), \
                mock.patch.object(savesweep, "wikitext", lambda title: WIKI):
            r = savesweep.candidates(self.lib, g, folders=self.folders)
        by = {Path(f["path"]).name: f for f in r["found"]}
        self.assertEqual(r["wiki"], "StarCraft")
        self.assertTrue(by["Starcraft"]["tick"])           # collapsed wiki folder, exists
        self.assertEqual(by["Starcraft"]["source"], "wiki")
        self.assertFalse(by["SaveGames"]["tick"])          # save-like folder in the game folder
        self.assertTrue(by["SaveGames"]["inside"])

    def test_app_id_from_files_in_the_game_folder(self):
        g = self.local(source="")
        folder = self.lib.folder(g)
        self.assertEqual(savesweep.steam_app_ids(g, folder), [])
        (folder / "steam_appid.txt").write_text("304240\n")
        self.assertEqual(savesweep.steam_app_ids(g, folder), ["304240"])

    def test_wiki_folder_not_created_yet_is_offered_unticked(self):
        g = self.local()
        with mock.patch.object(savesweep, "wiki_folders",
                               lambda game, install, folders: ("X", [self.docs / "Later" / "Saves"])):
            r = savesweep.candidates(self.lib, g, folders=self.folders)
        f = r["found"][0]
        self.assertEqual((f["source"], f["tick"]), ("wiki, not created yet", False))

    def test_offline_still_gives_local_results(self):
        g = self.local()
        (self.lib.folder(g) / "Saves2").mkdir()
        (self.lib.folder(g) / "save").mkdir()
        def offline(*a, **k):
            raise gameinfo.Offline("down")
        with mock.patch.object(savesweep, "wiki_folders", offline):
            r = savesweep.candidates(self.lib, g, folders=self.folders)
        self.assertTrue(r["offline"])
        self.assertEqual([Path(f["path"]).name for f in r["found"]], ["save"])

    def test_record_links_outside_and_keeps_inside_portable(self):
        g = self.local()
        outside = self.docs / "Starcraft"
        outside.mkdir(); (outside / "s.dat").write_bytes(b"progress")
        inside = self.lib.folder(g) / "SaveGames"
        inside.mkdir()
        later = self.docs / "Later" / "Saves"
        savesweep.record(self.lib, g, [str(outside), str(inside), str(later)])
        target = self.lib.folder(g) / "Saves" / "Documents" / "Starcraft"
        self.assertEqual(gog_saves.junction_target(outside), target)
        self.assertEqual((target / "s.dat").read_bytes(), b"progress")
        self.assertIsNotNone(gog_saves.junction_target(later))  # linked before the game made it
        self.assertIn("{installdir}/SaveGames", gog_saves.custom_paths(self.lib.folder(g)))
        self.assertFalse(savesweep.needs_sweep(self.lib, self.lib.get(g.id)))

    def test_marked_games_are_left_out(self):
        g = self.local()
        self.assertTrue(savesweep.needs_sweep(self.lib, g))
        savesweep.set_mode(self.lib, g.id, "game_folder")
        self.assertFalse(savesweep.needs_sweep(self.lib, self.lib.get(g.id)))
        with self.assertRaises(ValueError):
            savesweep.set_mode(self.lib, g.id, "bogus")

    def test_window_sweep_and_apply(self):
        g = self.local()
        self.add(make_game("gog-2", "Other"))
        found = self.docs / "StarSave"
        found.mkdir()
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            api = app.Api(self.lib.root)
        with mock.patch.object(savesweep, "wiki_folders", lambda game, install, folders:
                               ("W", [found] if game.id == g.id else [])):
            self.assertEqual(api.saves_sweep_start()["total"], 2)
            end = time.time() + 5
            while api.saves_sweep_status()["running"] and time.time() < end:
                time.sleep(0.02)
        st = api.saves_sweep_status()
        rows = {r["id"]: r for r in st["results"]}
        self.assertEqual([f["path"] for f in rows[g.id]["found"]], [str(found)])
        r = api.saves_sweep_apply({g.id: [str(found)]}, {"gog-2": "none"})
        self.assertTrue(r["ok"], r)
        self.assertIsNotNone(gog_saves.junction_target(found))
        self.assertEqual(Library.open(self.lib.root).get("gog-2").saves_mode, "none")
