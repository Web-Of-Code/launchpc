"""Library sections: the ordered list in library.json, each game's section, and the CLI."""

from __future__ import annotations

import contextlib
import io
import json

from launchpc.__main__ import main
from launchpc.core import organize
from launchpc.core.library import Library, LibraryError

from .helpers import TempLibrary, make_game


class SectionsTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.a = self.add(make_game("gog-1", "Alpha"))
        self.b = self.add(make_game("gog-2", "Bravo"))
        self.c = self.add(make_game("gog-3", "Charlie"))

    def raw(self) -> dict:
        return json.loads(self.lib.file.read_text(encoding="utf-8"))

    def test_no_sections_leaves_library_json_as_it_was(self):
        self.assertNotIn("sections", self.raw())
        self.assertEqual(self.lib.section_of(self.a), "")
        self.assertEqual(organize.sections(self.lib), [])

    def test_add_set_and_count(self):
        organize.add_section(self.lib, "  Resident   Evil ")
        organize.add_section(self.lib, "Horror")
        self.assertEqual(self.raw()["sections"], ["Resident Evil", "Horror"])
        with self.assertRaises(LibraryError):
            organize.add_section(self.lib, "horror")
        with self.assertRaises(LibraryError):
            organize.add_section(self.lib, "   ")
        organize.set_section(self.lib, self.b.id, "HORROR")  # stored with the section's own spelling
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.get(self.b.id).section, "Horror")
        self.assertEqual(lib.section_of(lib.get(self.a.id)), "Resident Evil")  # none of its own: first
        self.assertEqual(organize.sections(lib), [{"name": "Resident Evil", "games": 2},
                                                  {"name": "Horror", "games": 1}])
        with self.assertRaises(LibraryError):
            organize.set_section(self.lib, self.a.id, "Comedy")
        organize.set_options(self.lib, self.b.id, {"section": ""})
        self.assertEqual(Library.open(self.lib.root).get(self.b.id).section, "")

    def test_rename_remove_and_order(self):
        for name in ("One", "Two", "Three"):
            organize.add_section(self.lib, name)
        organize.set_section(self.lib, self.a.id, "Two")
        organize.set_section(self.lib, self.c.id, "Three")
        organize.rename_section(self.lib, "two", "Second")
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.sections, ["One", "Second", "Three"])
        self.assertEqual(lib.get(self.a.id).section, "Second")
        with self.assertRaises(LibraryError):
            organize.rename_section(self.lib, "One", "three")
        organize.order_sections(self.lib, ["Three", "One", "Second"])
        self.assertEqual(Library.open(self.lib.root).sections, ["Three", "One", "Second"])
        with self.assertRaises(LibraryError):
            organize.order_sections(self.lib, ["Three", "One"])
        name, moved = organize.remove_section(self.lib, "three")
        self.assertEqual((name, moved), ("Three", 1))
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.get(self.c.id).section, "")
        self.assertEqual(lib.section_of(lib.get(self.c.id)), "One")

    def test_game_updates_keep_the_sections(self):
        organize.add_section(self.lib, "Horror")
        organize.set_options(self.lib, self.a.id, {"favorite": True})
        self.assertEqual(Library.open(self.lib.root).sections, ["Horror"])
        self.assertEqual(self.lib.sections, ["Horror"])

    def test_unknown_section_in_the_file_shows_in_the_first(self):
        organize.add_section(self.lib, "Main")
        self.lib.update(self.a.id, lambda g: setattr(g, "section", "Gone"))
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.section_of(lib.get(self.a.id)), "Main")

    def cli(self, *args) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--library", str(self.lib.root), "section", *args]), 0)
        return out.getvalue()

    def test_cli(self):
        self.assertIn("No sections", self.cli())
        self.cli("add", "Resident Evil")
        self.cli("add", "Horror")
        self.assertIn("Bravo is now in \"Horror\"", self.cli("set", "Bravo", "horror"))
        listing = self.cli("list", "--games")
        self.assertIn("Resident Evil", listing)
        self.assertIn("    Bravo", listing)
        self.assertIn("Renamed", self.cli("rename", "Horror", "Scary"))
        self.assertIn("1 game(s) now show in \"Resident Evil\"", self.cli("remove", "Scary"))
        self.assertEqual(Library.open(self.lib.root).sections, ["Resident Evil"])


class WindowSectionsTest(TempLibrary):
    """The page's side: sections in library(), the open section remembered, new games placed in it."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from launchpc import app

        self.a = self.add(make_game("gog-1", "Alpha"))
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            self.api = app.Api(self.lib.root)

    def test_no_sections(self):
        data = self.api.library()
        self.assertEqual((data["sections"], data["open_section"]), ([], ""))
        self.assertEqual(data["games"][0]["section"], "")
        self.assertFalse(self.api.set_open_section("Horror")["ok"])

    def test_open_section_is_remembered_per_library(self):
        from launchpc.core import settings

        organize.add_section(self.lib, "Resident Evil")
        organize.add_section(self.lib, "Horror")
        data = self.api.library()
        self.assertEqual((data["sections"], data["open_section"]), (["Resident Evil", "Horror"], "Resident Evil"))
        self.assertEqual(data["games"][0]["section"], "Resident Evil")  # no section of its own: the first
        self.assertTrue(self.api.set_open_section("horror")["ok"])
        self.assertEqual(self.api.library()["open_section"], "Horror")
        self.assertEqual(settings.load_settings()["last_section"][self.api._section_key(self.lib)], "Horror")
        r = self.api.set_game_options(self.a.id, {"section": "Horror"})
        self.assertEqual(r["game"]["section"], "Horror")
        organize.remove_section(self.lib, "Horror")  # the remembered one is gone: back to the first
        self.assertEqual(self.api.library()["open_section"], "Resident Evil")

    def test_a_game_added_in_the_window_goes_into_the_open_section(self):
        import time

        organize.add_section(self.lib, "One")
        organize.add_section(self.lib, "Two")
        self.api.set_open_section("Two")
        src = self.tmp / "New Game"
        src.mkdir()
        (src / "game.exe").write_bytes(b"MZ")
        self.assertTrue(self.api.folder_import(str(src), "New Game", "game.exe")["ok"])
        end = time.time() + 30
        while self.api._job.status()["running"] and time.time() < end:
            time.sleep(0.05)
        result = self.api._job.status()["result"]
        self.assertTrue(result["ok"], result)
        lib = Library.open(self.lib.root)
        self.assertEqual(lib.get(result["id"]).section, "Two")
