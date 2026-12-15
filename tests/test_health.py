"""Library health: file checks (create, verify, from import), the job, and the report."""

from __future__ import annotations

import os
import time
import unittest
from collections import namedtuple
from unittest import mock

from launchpc import app
from launchpc.core import backup, folder_import, health
from launchpc.core.library import Library
from launchpc.engine import gog_saves

from .helpers import TempLibrary, make_game

FILES = {"game.exe": b"MZ" + os.urandom(3000), "data/level.pak": os.urandom(9 * 1024 * 1024),
         "settings.ini": b"[video]\nw=1920", "Saves/slot.sav": b"save", "debug.log": b"log"}


def wait(job, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        s = job.status()
        if not s["running"]:
            return s
        time.sleep(0.05)
    raise AssertionError("job did not finish")


class FileCheckTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.game = self.add(make_game(), FILES)
        self.folder = self.lib.folder(self.game)
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: []); p.start(); self.addCleanup(p.stop)

    def test_build_skips_saves_and_logs(self):
        r = health.build(self.lib, self.game)
        self.assertEqual(r["files"], 3)
        self.assertEqual(sorted(health.load(self.lib, self.game)["files"]), ["data/level.pak", "game.exe", "settings.ini"])

    def test_build_refreshes_library_size(self):
        # A reinstall into the same folder leaves old numbers in library.json.
        self.lib.update(self.game.id, lambda g: (setattr(g, "size", 1), setattr(g, "files", 1)))
        (self.folder / "data" / "patch.pak").write_bytes(b"x" * 500)
        health.build(self.lib, self.game)
        g = Library.open(self.lib.root).get(self.game.id)
        size = sum(p.stat().st_size for p in self.folder.rglob("*") if p.is_file())
        self.assertEqual((g.size, g.files), (size, len(FILES) + 1))

    def test_verify_reports_missing_changed_settings_and_extra(self):
        health.build(self.lib, self.game)
        self.assertTrue(health.verify(self.lib, self.game)["ok"])
        (self.folder / "data" / "level.pak").write_bytes(b"damaged")
        (self.folder / "settings.ini").write_bytes(b"[video]\nw=2560")
        (self.folder / "game.exe").unlink()
        (self.folder / "new.dat").write_bytes(b"x")
        (self.folder / "Saves" / "slot.sav").write_bytes(b"newer save")   # ignored
        r = health.verify(self.lib, self.game)
        self.assertFalse(r["ok"])
        self.assertEqual((r["missing"], r["changed"], r["settings"], r["extra"]),
                         (["game.exe"], ["data/level.pak"], ["settings.ini"], 1))
        self.assertEqual(health.load(self.lib, self.game)["last"]["missing"], ["game.exe"])

    def test_only_settings_changed_still_counts_as_ok(self):
        health.build(self.lib, self.game)
        (self.folder / "settings.ini").write_bytes(b"[video]\nw=800")
        r = health.verify(self.lib, self.game)
        self.assertTrue(r["ok"]); self.assertEqual(r["settings"], ["settings.ini"])

    def test_job_verify_and_cancel(self):
        job = health.Job()
        self.assertTrue(job.start(self.lib, "create", [self.game.id])["ok"])
        s = wait(job)
        self.assertTrue(s["results"][0]["ok"])
        job._cancel.set(); job._cancel.clear = lambda: None
        job.start(self.lib, "verify", [self.game.id])
        self.assertEqual(wait(job)["error"], "Cancelled.")

    def test_api_status_and_job(self):
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            api = app.Api(self.lib.root)
        self.assertFalse(api.files_status(self.game.id)["exists"])
        self.assertFalse(api.files_job("verify")["ok"])            # nothing has a check yet
        self.assertTrue(api.files_job("create")["ok"])
        wait(api._files)
        st = api.files_status(self.game.id)
        self.assertTrue(st["exists"]); self.assertEqual(st["files"], 3); self.assertIsNone(st["last"])


class ImportCheckTest(TempLibrary):
    def test_copying_a_folder_in_writes_its_file_check(self):
        src = self.tmp / "Comet"
        for rel, data in FILES.items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True); (src / rel).write_bytes(data)
        g, report = folder_import.import_folder(self.lib, src, name="Comet", exe="game.exe", progress=lambda s: None)
        m = health.load(self.lib, g)
        self.assertEqual(m["source"], "import")
        self.assertEqual(sorted(m["files"]), ["data/level.pak", "game.exe", "settings.ini"])
        self.assertTrue(health.verify(Library.open(self.lib.root), g)["ok"])
        self.assertTrue(any("file check saved" in line for line in report))


class ReportTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.appdata = self.tmp / "AppData"; self.appdata.mkdir()
        p = mock.patch.object(gog_saves, "known_folders", lambda: {"LocalAppData": self.appdata}); p.start(); self.addCleanup(p.stop)

    def rows(self, **kw):
        return {(r["level"], r["area"]) for r in health.report(self.lib, runtimes=False, **kw)["rows"]}

    def test_problems_are_reported(self):
        self.add(make_game("gog-1", "Here"))
        gone = make_game("gog-2", "Gone"); self.lib.games.append(gone); self.lib.save()
        self.add(make_game("gog-3", "Unlinked", save_paths=["{localappdata}/Studio/Unlinked"]))
        (self.appdata / "Studio" / "Unlinked").mkdir(parents=True)
        backup.save_settings(backup_dir=str(self.tmp / "offline-drive" / "Backups"))
        rows = self.rows()
        self.assertIn(("bad", "Games"), rows)
        self.assertIn(("warn", "Saves"), rows)
        self.assertIn(("bad", "Backups"), rows)
        self.assertIn(("info", "Files"), rows)

    def test_save_link_that_relink_cannot_fix_says_what_to_do(self):
        self.add(make_game("gog-4", "Moved", save_paths=["{localappdata}/Studio/Moved"]))
        link = self.appdata / "Studio" / "Moved"
        elsewhere = self.tmp / "Other Library" / "Saves"; elsewhere.mkdir(parents=True)
        gog_saves.make_junction(link, elsewhere)
        text = lambda: next(r["text"] for r in health.report(self.lib, runtimes=False)["rows"] if r["area"] == "Saves")
        self.assertIn("outside this library", text())
        self.assertIn(str(link), text())
        os.rmdir(link)
        gog_saves.make_junction(link, self.tmp / "gone")  # its target vanishes, like an old drive letter
        self.assertIn("restart the app to repoint it", text())

    def test_healthy_library_and_low_space(self):
        self.add(make_game())
        dest = self.tmp / "Backups"; dest.mkdir()
        backup.save_settings(backup_dir=str(dest), last_backup=time.strftime("%Y-%m-%dT%H:%M:%S"))
        rows = self.rows()
        self.assertIn(("ok", "Backups"), rows); self.assertIn(("ok", "Games"), rows)
        du = namedtuple("du", "total used free")(100 * 1024**3, 99 * 1024**3, 1 * 1024**3)
        with mock.patch("shutil.disk_usage", lambda p: du):
            self.assertIn(("bad", "Drive"), self.rows())


if __name__ == "__main__":
    unittest.main()
