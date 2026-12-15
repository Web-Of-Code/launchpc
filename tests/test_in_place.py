"""Adding a game folder that is already in <library>\\games, where it is (no copy, no move)."""
from __future__ import annotations

from launchpc.core import folder_import, health
from launchpc.core.library import Library, LibraryError

from .helpers import TempLibrary


class InPlaceTest(TempLibrary):
    def put(self, name: str, files: dict[str, bytes]):
        folder = self.lib.games_dir / name
        for rel, data in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(data)
        return folder

    def test_folder_in_games_is_added_where_it_is(self):
        folder = self.put("Some Game", {"bin/game.exe": b"MZ" + b"x" * 100, "data.pak": b"pak"})
        self.assertEqual(folder_import.in_place_candidates(self.lib), [folder.resolve()])
        entry, report = folder_import.register_in_place(self.lib, "Some Game", progress=lambda s: None)
        self.assertEqual(entry.name, "Some Game")
        self.assertEqual(entry.store, "local")
        self.assertEqual(self.lib.folder(entry).resolve(), folder.resolve())
        self.assertEqual(entry.tasks[0].exe, "bin/game.exe")
        self.assertTrue((folder / "data.pak").is_file())  # nothing moved
        self.assertEqual(len(health.load(self.lib, entry)["files"]), 2)
        self.assertIn("added in place; nothing was copied or moved", report)
        self.assertEqual([g.id for g in Library.open(self.lib.root).games], [entry.id])
        self.assertEqual(folder_import.in_place_candidates(self.lib), [])

    def test_name_and_exe_can_be_given(self):
        self.put("RE", {"a.exe": b"MZ" + b"x" * 200, "tools/b.exe": b"MZ"})
        entry, _ = folder_import.register_in_place(self.lib, "RE", name="Resident", exe="tools/b.exe",
                                                   progress=lambda s: None)
        self.assertEqual((entry.name, entry.tasks[0].exe), ("Resident", "tools/b.exe"))

    def test_refusals(self):
        self.put("Game", {"g.exe": b"MZ"})
        folder_import.register_in_place(self.lib, "Game", progress=lambda s: None)
        with self.assertRaises(LibraryError):  # already a library game
            folder_import.register_in_place(self.lib, "Game", progress=lambda s: None)
        outside = self.tmp / "Elsewhere"
        outside.mkdir()
        (outside / "g.exe").write_bytes(b"MZ")
        with self.assertRaises(LibraryError):  # not in <library>\games
            folder_import.register_in_place(self.lib, outside, progress=lambda s: None)
        self.put("NoExe", {"readme.txt": b"hi"})
        with self.assertRaises(LibraryError):
            folder_import.register_in_place(self.lib, "NoExe", progress=lambda s: None)
        with self.assertRaises(LibraryError):  # exe outside the folder
            folder_import.register_in_place(self.lib, "NoExe", exe="../Game/g.exe", progress=lambda s: None)


class ReplaceMissingTest(TempLibrary):
    def test_dropped_folder_takes_the_place_of_a_missing_copy(self):
        import shutil
        from launchpc.core import folder_import as fi

        src = self.tmp / "Drop" / "Game"
        src.mkdir(parents=True)
        (src / "g.exe").write_bytes(b"MZ")
        first, _ = fi.import_folder(self.lib, src, progress=lambda s: None)
        self.lib.update(first.id, lambda g: setattr(g, "playtime", 120.0))
        shutil.rmtree(self.lib.folder(first))  # the user deletes it to reinstall
        info = fi.analyze(self.lib, src)
        self.assertEqual(info["replaces"], first.id)
        self.assertEqual(info["problems"], [])
        entry, report = fi.import_folder(self.lib, src, progress=lambda s: None)
        self.assertEqual(entry.id, first.id)
        games = Library.open(self.lib.root).games
        self.assertEqual([g.id for g in games], [first.id])
        self.assertEqual(games[0].playtime, 120.0)
        self.assertTrue(self.lib.folder(entry).is_dir())
        self.assertIsNotNone(health.load(self.lib, entry))
