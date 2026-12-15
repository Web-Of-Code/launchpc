"""The command line never stops on a name the console cannot show (cp1252 and "\x81")."""

from __future__ import annotations

import io
import sys
from unittest import mock

from launchpc import __main__ as cli
from launchpc.core.library import Game, Task

from .helpers import TempLibrary


class CliEncodingTest(TempLibrary):
    def test_name_outside_cp1252_is_written_not_fatal(self):
        self.add(Game(id="local-re", store="local", store_id="re", name="Resident Evil - biohazard\x81@HD",
                      folder="games/RE", tasks=[Task("Play", "game.exe", "", "", True)]))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="cp1252")
        with mock.patch.object(sys, "stdout", out), \
                mock.patch("launchpc.engine.gog_saves.known_folders", lambda: {}):
            code = cli.main(["--library", str(self.lib.root), "list"])
            out.flush()
        self.assertEqual(code, 0)
        self.assertIn(rb"Resident Evil - biohazard\x81@HD", raw.getvalue())
