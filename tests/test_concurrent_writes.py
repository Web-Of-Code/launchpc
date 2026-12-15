"""Settings and library.json written from several threads at once (start-up threads do this)."""

from __future__ import annotations

from launchpc.core import organize
from launchpc.core.library import Library

from .helpers import TempLibrary, make_game


class ConcurrentWritesTest(TempLibrary):
    """Start-up threads write settings and library.json at the same moment (Windows refused one)."""

    def test_parallel_settings_and_library_writes(self):
        import os
        import tempfile
        import threading
        from unittest import mock

        from launchpc.core import settings

        errors = []
        organize.add_section(self.lib, "Main")
        game = self.add(make_game("gog-9", "Writer"))

        def work(n):
            try:
                for i in range(15):
                    settings.save_settings(**{f"k{n}": i})
                    Library.open(self.lib.root).update(game.id, lambda g: setattr(g, "favorite", bool(i % 2)))
            except Exception as error:  # noqa: BLE001 - any failure fails the test
                errors.append(error)

        with mock.patch.dict(os.environ, {"LOCALAPPDATA": tempfile.mkdtemp(dir=self.tmp)}):
            threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual({k: v for k, v in settings.load_settings().items()}, {f"k{n}": 14 for n in range(6)})
        self.assertEqual(Library.open(self.lib.root).sections, ["Main"])
        self.assertEqual(list(self.lib.root.glob("*.tmp")), [])
