"""Edits by hand: the program Play starts, and game info."""

from __future__ import annotations

from datetime import date
from unittest import mock

from launchpc import app
from launchpc.core import edit
from launchpc.core.library import Game, Library, LibraryError, Task

from .helpers import TempLibrary


class ProgramTest(TempLibrary):
    def game(self) -> Game:
        return self.add(Game(id="local-sc", store="local", store_id="sc", name="StarCraft", folder="games/StarCraft",
                             tasks=[Task("StarCraft", "language.changer.exe", "", "", True)]),
                        {"language.changer.exe": b"MZ", "x86_64/StarCraft.exe": b"MZ", "readme.txt": b"hi"})

    def test_new_program_becomes_primary_and_the_old_one_stays(self):
        g = self.game()
        edit.set_program(self.lib, g.id, self.lib.folder(g) / "x86_64" / "StarCraft.exe")
        again = Library.open(self.lib.root).get(g.id)
        self.assertEqual([(t.name, t.exe, t.working_dir, t.primary) for t in again.tasks],
                         [("StarCraft", "x86_64/StarCraft.exe", "x86_64", True),
                          ("language.changer", "language.changer.exe", "", False)])
        self.assertEqual(again.primary_task.exe, "x86_64/StarCraft.exe")

    def test_picking_an_existing_task_just_makes_it_primary(self):
        g = self.game()
        edit.set_program(self.lib, g.id, "x86_64/StarCraft.exe")
        edit.set_program(self.lib, g.id, "language.changer.exe")
        again = self.lib.get(g.id)
        self.assertEqual(len(again.tasks), 2)
        self.assertEqual(again.primary_task.exe, "language.changer.exe")

    def test_outside_or_not_a_program_is_refused(self):
        g = self.game()
        outside = self.tmp / "evil.exe"
        outside.write_bytes(b"MZ")
        for bad in (outside, self.lib.folder(g) / "readme.txt", self.lib.folder(g) / "missing.exe", "../../evil.exe"):
            with self.subTest(bad=str(bad)), self.assertRaises(LibraryError):
                edit.set_program(self.lib, g.id, bad)
        self.assertEqual(self.lib.get(g.id).primary_task.exe, "language.changer.exe")


class InfoTest(TempLibrary):
    def test_dates(self):
        self.assertEqual(edit.check_date(" 2017 "), "2017")
        self.assertEqual(edit.check_date("2017-08-14"), "2017-08-14")
        self.assertEqual(edit.check_date(""), "")
        for bad in ("14/08/2017", "2017-02-30", "1890", f"{date.today().year + 10}-01-01", "soon"):
            with self.subTest(bad=bad), self.assertRaises(LibraryError):
                edit.check_date(bad)

    def test_set_info_writes_only_given_fields(self):
        from .helpers import make_game
        g = self.add(make_game(description="old", developers=["A"], info_source="steam:1"))
        edit.set_info(self.lib, g.id, {"released": "1998", "genres": "Strategy, RTS, Strategy, ",
                                       "description": "  New   text  "})
        again = self.lib.get(g.id)
        self.assertEqual((again.released, again.genres, again.description), ("1998", ["Strategy", "RTS"], "New text"))
        self.assertEqual((again.developers, again.info_source), (["A"], "steam:1"))
        self.assertTrue(again.info_fetched)

    def test_window_api_reports_errors(self):
        from .helpers import make_game
        g = self.add(make_game())
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            api = app.Api(self.lib.root)
        self.assertFalse(api.set_game_info(g.id, {"released": "08/2017"})["ok"])
        self.assertTrue(api.set_game_info(g.id, {"released": "2017-08-14"})["ok"])
        self.assertEqual(api.library()["games"][0]["year"], "2017")
        self.assertFalse(api.set_program(g.id, str(self.tmp / "nope.exe"))["ok"])
