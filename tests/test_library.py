"""library.json: relative paths only, round trips, lookups, formatting."""

from __future__ import annotations

import json
import unittest

from launchpc.core.library import Library, LibraryError, find_task, format_playtime, format_size, rel

from .helpers import TempLibrary, make_game


class RelTest(unittest.TestCase):
    def test_relative_paths_are_kept_with_forward_slashes(self):
        self.assertEqual(rel("games\\Quake III"), "games/Quake III")
        self.assertEqual(rel("."), "")

    def test_absolute_and_climbing_paths_are_refused(self):
        for bad in ("C:\\Games\\x", "/etc", "..\\x", "games/../../x", "D:x"):
            with self.subTest(bad=bad), self.assertRaises(LibraryError):
                rel(bad)


class LibraryFileTest(TempLibrary):
    def test_round_trip_keeps_games_and_unknown_fields_are_ignored(self):
        self.add(make_game("gog-1", "Quake III Gold"))
        data = json.loads(self.lib.file.read_text(encoding="utf-8"))
        data["games"][0]["future_field"] = 1
        self.lib.file.write_text(json.dumps(data), encoding="utf-8")
        again = Library.open(self.lib.root)
        self.assertEqual([g.name for g in again.games], ["Quake III Gold"])
        self.assertEqual(again.games[0].primary_task.exe, "game.exe")

    def test_nothing_absolute_is_written(self):
        self.add(make_game())
        text = self.lib.file.read_text(encoding="utf-8")
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn(":\\\\", text)

    def test_update_rereads_the_file_first(self):
        self.add(make_game("gog-1", "A"))
        other = Library.open(self.lib.root)  # a second process
        other.update("gog-1", lambda g: setattr(g, "playtime", 60.0))
        self.lib.update("gog-1", lambda g: setattr(g, "last_played", "2026-11-27T10:00:00"))
        g = Library.open(self.lib.root).get("gog-1")
        self.assertEqual((g.playtime, g.last_played), (60.0, "2026-11-27T10:00:00"))

    def test_find_prefers_whole_words_and_reports_ambiguity(self):
        self.add(make_game("gog-1", "Quake II RTX"))
        self.add(make_game("gog-2", "Quake III Gold"))
        self.assertEqual(self.lib.find("quake ii").id, "gog-1")
        self.assertEqual(self.lib.find("2").id, "gog-2")
        with self.assertRaises(LibraryError):
            self.lib.find("quake")
        with self.assertRaises(LibraryError):
            self.lib.find("doom")

    def test_missing_library_needs_create(self):
        with self.assertRaises(LibraryError):
            Library.open(self.tmp / "nowhere")


class FormatTest(unittest.TestCase):
    def test_playtime(self):
        self.assertEqual(format_playtime(0), "Not played")
        self.assertEqual(format_playtime(30), "< 1 min")
        self.assertEqual(format_playtime(125 * 60), "2 h 05 min")

    def test_size(self):
        self.assertEqual(format_size(5 * 1024**2), "5 MB")
        self.assertEqual(format_size(int(1.5 * 1024**3)), "1.5 GB")

    def test_find_task(self):
        g = make_game()
        self.assertEqual(find_task(g, None).name, "Play")
        with self.assertRaises(LibraryError):
            find_task(g, "editor")


if __name__ == "__main__":
    unittest.main()
