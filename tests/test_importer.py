"""Adding game folders from the window: analysis, slim rules, copy with exclusions, the job, cancel."""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path

from launchpc.core import folder_import, importer, slim
from launchpc.core.library import Library
from launchpc.engine.gog_move import copy_verified

from .helpers import TempLibrary


def wait(job: importer.ImportJob, timeout: float = 30) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        s = job.status()
        if not s["running"]:
            return s
        time.sleep(0.05)
    raise AssertionError("import did not finish")


def make_folder(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


GAME = {
    "Game.exe": b"MZ" + os.urandom(4096),
    "data/level1.pak": os.urandom(9 * 1024 * 1024),        # more than one 8 MB chunk
    "_CommonRedist/vcredist/2019/VC_redist.x64.exe": b"MZ" + os.urandom(2048),
    "DirectX/DXSETUP.exe": b"MZ" + os.urandom(512),
    "Game.pdb": os.urandom(1024),
    "crash.log": b"old log",
    "Manual.pdf": b"%PDF-1.4",
    "Saves/slot1.sav": b"keep me",
    "Saves/session.log": b"inside Saves: never touched",
}


class SlimTest(TempLibrary):
    def test_categories_and_protection(self):
        folder = make_folder(self.tmp / "Some Game", GAME)
        cats = {c.id: c for c in slim.scan(folder, ["Game.exe"])}
        self.assertEqual(set(cats), {"redist", "symbols", "logs", "docs"})
        self.assertEqual(sorted(cats["redist"].paths), ["_commonredist", "directx"])
        self.assertEqual(cats["symbols"].paths, ["game.pdb"])
        self.assertEqual(cats["logs"].paths, ["crash.log"])          # Saves/session.log is protected
        self.assertTrue(cats["redist"].default and not cats["docs"].default)

    def test_a_redist_folder_holding_the_launch_exe_is_never_listed(self):
        folder = make_folder(self.tmp / "Odd", {"Redist/game.exe": b"MZ", "Redist/data.bin": b"x"})
        self.assertEqual(slim.scan(folder, ["Redist/game.exe"]), [])

    def test_copy_leaves_out_exactly_the_excluded_paths(self):
        folder = make_folder(self.tmp / "Some Game", GAME)
        exclude = slim.exclusions(slim.scan(folder, ["Game.exe"]), ["redist", "symbols"])
        dst = self.tmp / "copy"
        files = copy_verified(folder, dst, lambda s: None, exclude=exclude)
        self.assertEqual(files, len(GAME) - 3)
        self.assertFalse((dst / "_CommonRedist").exists() or (dst / "DirectX").exists() or (dst / "Game.pdb").exists())
        self.assertTrue((dst / "Saves" / "session.log").is_file() and (dst / "crash.log").is_file())
        self.assertTrue((folder / "Game.pdb").is_file())  # original complete


class FolderImportTest(TempLibrary):
    def test_local_folder_analysis(self):
        folder = make_folder(self.tmp / "Cool_Game.v1", GAME)
        info = folder_import.analyze(self.lib, folder)
        self.assertTrue(info["ok"], info)
        self.assertEqual((info["kind"], info["name"], info["exe"]), ("local", "Cool Game v1", "Game.exe"))
        self.assertNotIn("_CommonRedist/vcredist/2019/VC_redist.x64.exe", info["exes"])
        self.assertEqual(info["problems"], [])
        self.assertTrue(info["same_drive"])
        self.assertTrue(json.dumps(info))

    def test_refusals(self):
        self.assertFalse(folder_import.analyze(self.lib, self.tmp / "missing")["ok"])
        self.assertFalse(folder_import.analyze(self.lib, self.lib.root)["ok"])
        empty = make_folder(self.tmp / "NoExe", {"readme.txt": b"hi"})
        self.assertIn("No game exe found in this folder.", folder_import.analyze(self.lib, empty)["problems"])

    def test_steam_api_folder_is_local_with_a_warning(self):
        folder = make_folder(self.tmp / "Maybe Steam", {"Game.exe": b"MZ", "steam_api64.dll": b"MZ", "steam_appid.txt": b"480"})
        info = folder_import.analyze(self.lib, folder)
        self.assertEqual(info["kind"], "local")
        self.assertTrue(any("not DRM-free" in n for n in info["notes"]))

    def test_gog_offline_folder_is_read_from_its_info_file(self):
        folder = make_folder(self.tmp / "GOG Game", {"bin/game.exe": b"MZ"})
        (folder / "goggame-77.info").write_text(json.dumps({
            "gameId": "77", "rootGameId": "77", "name": "Offline GOG Game",
            "playTasks": [{"type": "FileTask", "path": "bin\\game.exe", "isPrimary": True, "name": "Play"}]}),
            encoding="utf-8")
        info = folder_import.analyze(self.lib, folder)
        self.assertEqual((info["kind"], info["name"], info["store_id"]), ("gog", "Offline GOG Game", "77"))

    def test_job_copies_a_local_folder_without_the_skipped_files(self):
        folder = make_folder(self.tmp / "Cool Game", GAME)
        job = importer.ImportJob()
        r = job.start_folder(self.lib, str(folder), name="Cool Game", exe="Game.exe", skip=["redist", "symbols", "logs"])
        self.assertTrue(r["ok"], r)
        self.assertFalse(job.start_folder(self.lib, str(folder))["ok"])  # one job at a time
        s = wait(job)
        self.assertTrue(s["result"]["ok"], s["result"])
        lib = Library.open(self.lib.root)
        g = lib.get("local-cool-game")
        self.assertEqual((g.store, g.primary_task.exe), ("local", "Game.exe"))
        dst = lib.folder(g)
        self.assertTrue((dst / "data" / "level1.pak").is_file() and (dst / "Saves" / "slot1.sav").is_file())
        self.assertFalse((dst / "_CommonRedist").exists() or (dst / "Game.pdb").exists() or (dst / "crash.log").exists())
        self.assertTrue((folder / "_CommonRedist").is_dir())  # original untouched
        # the same folder again is refused: its library folder now exists
        self.assertTrue(folder_import.analyze(lib, folder)["problems"])

    def test_move_renames_the_folder_into_the_library(self):
        folder = make_folder(self.tmp / "Mover", {"Mover.exe": b"MZ", "data.bin": b"x"})
        g, report = folder_import.import_folder(self.lib, folder, move=True, progress=lambda s: None)
        self.assertFalse(folder.exists())
        self.assertTrue((self.lib.folder(g) / "Mover.exe").is_file())

    def test_cancel_removes_the_partial_copy(self):
        folder = make_folder(self.tmp / "Big Game", GAME)
        job = importer.ImportJob()
        job._cancel.set()
        job._cancel.clear = lambda: None  # stays set through start: cancelled at the first chunk
        job.start_folder(self.lib, str(folder), exe="Game.exe")
        s = wait(job)
        self.assertTrue(s["result"].get("cancelled"), s["result"])
        self.assertEqual(list(self.lib.games_dir.iterdir()), [])
        self.assertEqual(Library.open(self.lib.root).games, [])
        self.assertTrue((folder / "data" / "level1.pak").is_file())

    def test_two_local_games_with_the_same_name_get_distinct_ids(self):
        a = make_folder(self.tmp / "A" / "Same", {"x.exe": b"MZ"})
        b = make_folder(self.tmp / "B" / "Same2", {"x.exe": b"MZ"})
        g1, _ = folder_import.import_folder(self.lib, a, name="Same", progress=lambda s: None)
        g2, _ = folder_import.import_folder(self.lib, b, name="Same", progress=lambda s: None)
        self.assertEqual((g1.id, g2.id), ("local-same", "local-same-2"))


if __name__ == "__main__":
    unittest.main()
