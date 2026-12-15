"""Save folders the name scan used to miss (all found by hand on 2026-12-07): accented names,
and Unreal project folders. Fake folder
trees only; nothing on this PC is read or changed."""

from __future__ import annotations

import io
import os
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from launchpc import __main__ as cli
from launchpc.core import savefind, savesweep
from launchpc.core.library import Game, Task
from launchpc.engine import gog_saves

from .helpers import TempLibrary


class SaveFindMoreTest(TempLibrary):
    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        self.folders = {n: home / n for n in ("Documents", "SavedGames", "LocalAppData", "LocalLow", "RoamingAppData")}
        for p in self.folders.values():
            p.mkdir(parents=True)
        self.public = self.tmp / "Public"
        (self.public / "Documents").mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, {"PUBLIC": str(self.public),
                                                   "LOCALAPPDATA": str(self.folders["LocalAppData"]),
                                                   "APPDATA": str(self.folders["RoamingAppData"])}),
                      mock.patch.object(gog_saves, "known_folders", lambda: self.folders),
                      mock.patch("launchpc.engine.launch.game_pids", lambda folder: [])):
            patch.start()
            self.addCleanup(patch.stop)

    def game(self, name: str, folder: str, source: str = "", files: dict[str, bytes] | None = None) -> Game:
        gid = "local-" + savefind.compact(name)
        return self.add(Game(id=gid, store="local", store_id=gid[6:], name=name, folder=f"games/{folder}",
                             tasks=[Task("Play", "game.exe", "", "", True)], info_source=source), files)

    def dir(self, path: Path, file: str = "save.dat") -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / file).write_bytes(b"x")
        return path

    def found(self, game: Game) -> dict[str, str]:
        return {c.path.name: c.source for c in savefind.find(game.name, self.lib.folder(game), self.folders)}

    # -------------------------------------------------------------- names

    def test_accents_are_ignored(self):
        self.assertEqual(savefind.compact("God of War Ragnarök"), "godofwarragnarok")
        g = self.game("God of War - Ragnarok", "God of War - Ragnarok")
        self.dir(self.folders["SavedGames"] / "God of War Ragnarök")
        self.assertEqual(self.found(g), {"God of War Ragnarök": "name"})

    def test_grand_theft_auto_as_gta(self):
        g = self.game("Grand Theft Auto V Enhanced", "Grand Theft Auto V Enhanced")
        self.dir(self.folders["Documents"] / "Rockstar Games" / "GTAV Enhanced")
        self.assertEqual(self.found(g), {"GTAV Enhanced": "name"})

    def test_ac_as_assassins_creed(self):
        g = self.game("AC Black Flag Resynced", "AC Black Flag Resynced")
        self.dir(self.folders["Documents"] / "Assassin's Creed Black Flag Resynced")
        self.dir(self.folders["LocalAppData"] / "Ubisoft" / "Assassin's Creed Black Flag Resynced")
        found = savefind.find(g.name, self.lib.folder(g), self.folders)
        self.assertEqual(sorted(c.path.parent.name for c in found), ["Documents", "Ubisoft"])
        self.assertEqual({c.source for c in found}, {"name"})

    def test_ee_as_evolved_edition(self):
        g = self.game("Alien - Rogue Incursion EE", "Alien - Rogue Incursion EE")
        self.dir(self.folders["LocalAppData"] / "Alien Rogue Incursion Evolved Edition" / "Saved")
        self.assertEqual(self.found(g), {"Alien Rogue Incursion Evolved Edition": "name"})

    def test_folder_named_after_another_game_is_not_offered(self):
        old = self.game("God of War", "God of War")
        new = self.game("God of War - Ragnarok", "God of War - Ragnarok")
        self.dir(self.folders["SavedGames"] / "God of War")
        self.dir(self.folders["SavedGames"] / "God of War Ragnarök")

        def names(g):
            r = savesweep.candidates(self.lib, g, online=False, folders=self.folders)
            return [Path(f["path"]).name for f in r["found"]]
        self.assertEqual(names(old), ["God of War"])
        self.assertEqual(names(new), ["God of War Ragnarök"])

    def test_shared_listings_list_each_folder_once(self):
        docs = self.folders["Documents"]
        self.dir(docs / "Some Game")
        calls = []
        real = os.scandir

        def counting(path):
            calls.append(str(path))
            return real(path)
        with mock.patch.object(savefind.os, "scandir", counting):
            with savefind.shared_listings():
                self.assertEqual(savefind.subdirs(docs), [docs / "Some Game"])
                self.assertEqual(savefind.subdirs(docs), [docs / "Some Game"])
                self.assertEqual(len(calls), 1)             # listed once inside the block
            savefind.subdirs(docs)
            self.assertEqual(len(calls), 2)                 # nothing kept after it
            (docs / "New Game").mkdir()
            self.assertEqual(len(savefind.subdirs(docs)), 2)

    # -------------------------------------------------------------- Unreal

    def test_unreal_project_folder_by_exact_name(self):
        g = self.game("Halo - Campaign Evolved", "Halo", files={"Meteorite/Binaries/Win64/HaloCampaignEvolved.exe": b"MZ",
                                                                  "Engine/Binaries/Win64/x.dll": b"MZ"})
        self.dir(self.folders["LocalAppData"] / "Meteorite" / "Saved" / "BlamData")
        self.dir(self.folders["LocalAppData"] / "Engine")       # never a project
        self.dir(self.folders["LocalAppData"] / "MeteoriteX")   # not the exact name
        found = savefind.find(g.name, self.lib.folder(g), self.folders)
        self.assertEqual([(c.path.name, c.source) for c in found], [("Meteorite", "unreal")])
        self.assertEqual(found[0].placeholder, "{localappdata}/Meteorite")  # the folder's own case

    def test_generic_project_name_matches_only_exactly(self):
        g = self.game("RoboCop: Rogue City", "Robocop Rogue City", files={"Game/Binaries/Win64/RoboCop.exe": b"MZ"})
        self.dir(self.folders["LocalAppData"] / "Game" / "Saved")
        self.dir(self.folders["LocalAppData"] / "GameSaves")
        self.dir(self.folders["LocalAppData"] / "Games")
        self.assertEqual(self.found(g), {"Game": "unreal"})

    def test_project_two_levels_down(self):
        g = self.game("STAR WARS - Galactic Racer", "SWGR", files={"Win/Griffin/Binaries/Win64/G.exe": b"MZ"})
        self.dir(self.folders["LocalAppData"] / "Griffin" / "Saved")
        self.assertEqual(self.found(g), {"Griffin": "unreal"})

    # -------------------------------------------------------------- sweep and CLI

    def test_sweep_ticks_unreal_hits(self):
        g = self.game("Halo - Campaign Evolved", "Halo", files={"Meteorite/Binaries/Win64/H.exe": b"MZ"})
        self.dir(self.folders["LocalAppData"] / "Meteorite" / "Saved")
        r = savesweep.candidates(self.lib, g, online=False, folders=self.folders)
        self.assertEqual([(Path(f["path"]).name, f["source"], f["tick"]) for f in r["found"]],
                         [("Meteorite", "Unreal project", True)])

    def test_find_saves_command_shows_where_each_hit_came_from(self):
        g = self.game("Halo - Campaign Evolved", "Halo", files={"Meteorite/Binaries/Win64/H.exe": b"MZ"})
        self.dir(self.folders["LocalAppData"] / "Meteorite" / "Saved", "x.sav")
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--library", str(self.lib.root), "find-saves", g.name])
        self.assertEqual(code, 0)
        self.assertIn("new    {localappdata}/Meteorite  (1 files", out.getvalue())
        self.assertIn("[Unreal project]", out.getvalue())
