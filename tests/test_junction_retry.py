"""make_junction retries while Windows still holds the removed folder as delete pending."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from launchpc.engine import gog_saves
from launchpc.engine.gog_saves import SaveError


def _result(code: int, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout=out, stderr="")


class JunctionRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.link, self.target = self.tmp / "link", self.tmp / "target"

    def test_retries_after_already_exists(self):
        runs = [_result(1, "Cannot create a file when that file already exists."), _result(0)]
        with mock.patch.object(gog_saves.subprocess, "run", side_effect=runs) as run, \
                mock.patch.object(gog_saves, "junction_target", return_value=self.target), \
                mock.patch.object(gog_saves.time, "sleep"):
            gog_saves.make_junction(self.link, self.target)
        self.assertEqual(run.call_count, 2)

    def test_gives_up_after_the_deadline(self):
        with mock.patch.object(gog_saves.subprocess, "run", return_value=_result(1, "already exists")), \
                mock.patch.object(gog_saves, "JUNCTION_RETRY_SECONDS", 0.0):
            with self.assertRaises(SaveError) as caught:
                gog_saves.make_junction(self.link, self.target)
        self.assertIn("already exists", str(caught.exception))

    def test_real_junction_first_time(self):
        self.target.mkdir()
        gog_saves.make_junction(self.link, self.target)
        self.assertEqual(gog_saves.junction_target(self.link), self.target)


if __name__ == "__main__":
    unittest.main()
