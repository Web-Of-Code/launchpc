"""find-saves --unclaimed: save-like folders no game in the library claims.
Fake folder trees only; nothing on this PC is read or changed."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from launchpc import __main__ as cli
from launchpc.core import unclaimed
from launchpc.core.library import Game, Library, Task
from launchpc.engine import gog_saves

from .helpers import TempLibrary


class UnclaimedTest(TempLibrary):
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

    @staticmethod
    def put(lib: Library, name: str, folder: str, source: str = "", files: dict[str, bytes] | None = None) -> Game:
        game = Game(id="local-" + folder.lower().replace(" ", "-"), store="local", store_id=folder.lower(), name=name,
                    folder=f"games/{folder}", tasks=[Task("Play", "game.exe", "", "", True)], info_source=source)
        target = lib.root / game.folder
        target.mkdir(parents=True, exist_ok=True)
        for rel, data in (files or {"game.exe": b"MZ"}).items():
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            (target / rel).write_bytes(data)
        lib.games.append(game)
        lib.save()
        return game

    @staticmethod
    def dir(path: Path, file: str = "save.dat") -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / file).write_bytes(b"x")
        return path

    def names(self) -> list[str]:
        libs = unclaimed.find_libraries(self.lib)
        return [u.placeholder for u in unclaimed.find(libs, self.folders)]

    def test_unreal_folder_of_a_game_in_no_library(self):
        self.dir(self.folders["LocalAppData"] / "TekkenGame" / "Saved" / "Config", "Engine.ini")
        self.assertEqual(self.names(), ["{localappdata}/TekkenGame"])

    def test_publisher_folder_lists_only_its_unclaimed_games(self):
        self.put(self.lib, "Red Dead Redemption 2", "Red Dead Redemption 2")
        rockstar = self.folders["Documents"] / "Rockstar Games"
        self.dir(rockstar / "Red Dead Redemption 2", "SRDR30000")
        self.dir(rockstar / "GTA III Definitive Edition" / "SaveGames", "save.sav")
        self.assertEqual(self.names(), ["{documents}/Rockstar Games/GTA III Definitive Edition"])

    def test_saved_games_folder_next_to_a_linked_one(self):
        ids = self.folders["SavedGames"] / "id Software"
        self.dir(ids / "DOOM" / "base", "profile.bin")
        target = self.dir(self.lib.root / "games" / "x" / "Saves" / "DOOMTheDarkAges")
        gog_saves.make_junction(ids / "DOOMTheDarkAges", target)
        self.assertEqual(self.names(), ["{usersavedgames}/id Software/DOOM"])

    def test_app_data_without_save_signs_and_empty_folders_are_left_out(self):
        self.dir(self.folders["RoamingAppData"] / "Zoom" / "data", "zoom.json")
        self.dir(self.folders["RoamingAppData"] / "DroidDeck" / "profiles", "default.json")
        self.dir(self.folders["LocalAppData"] / "NordVPN" / "ProfileOptimization", "Startup.profile")
        self.dir(self.folders["LocalAppData"] / "Microsoft" / "Saved", "x.sav")   # system folder
        (self.folders["SavedGames"] / "Empty Game").mkdir()
        self.assertEqual(self.names(), [])

    def test_recorded_but_unlinked_folder_is_listed_with_its_game(self):
        g = self.put(self.lib, "Alien - Rogue Incursion EE", "Alien")
        outside = self.dir(self.folders["LocalAppData"] / "Alien Rogue Incursion Evolved Edition" / "Saved", "x.ini").parent
        gog_saves._store_custom(self.lib.folder(g), ["{localappdata}/Alien Rogue Incursion Evolved Edition"])
        rows = unclaimed.find(unclaimed.find_libraries(self.lib), self.folders)
        self.assertEqual([(u.path, u.kind) for u in rows],
                         [(outside, "not linked, recorded for Alien - Rogue Incursion EE")])

    def test_command_line(self):
        self.dir(self.folders["LocalAppData"] / "TekkenGame" / "Saved", "x.ini")
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--library", str(self.lib.root), "find-saves", "--unclaimed"])
        self.assertEqual(code, 0)
        self.assertIn("1 save-like folder(s) no game claims", out.getvalue())
        self.assertIn("{localappdata}/TekkenGame  (1 files", out.getvalue())
