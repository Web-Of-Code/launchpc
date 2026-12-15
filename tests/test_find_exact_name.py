"""A game's exact name picks it even when another game's name starts the same way."""

from launchpc.core.library import Game, LibraryError, Task

from .helpers import TempLibrary


class FindExactNameTest(TempLibrary):
    def setUp(self):
        super().setUp()
        for gid, name in (("local-hk", "Hollow Knight"), ("local-hks", "Hollow Knight - Silksong")):
            self.add(Game(id=gid, store="local", store_id=gid[6:], name=name, folder=f"games/{name}",
                          tasks=[Task("Play", "game.exe", "", "", True)]))

    def test_exact_name_wins(self):
        self.assertEqual(self.lib.find("Hollow Knight").id, "local-hk")
        self.assertEqual(self.lib.find("hollow knight - silksong").id, "local-hks")

    def test_part_of_a_name_still_needs_to_be_unique(self):
        with self.assertRaises(LibraryError):
            self.lib.find("Hollow")
        self.assertEqual(self.lib.find("silksong").id, "local-hks")
