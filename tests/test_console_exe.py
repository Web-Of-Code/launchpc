import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from launchpc.engine import launch


def _pe(subsystem: int) -> bytes:
    """A minimal PE header: MZ stub pointing at a PE signature with the given Subsystem."""
    data = bytearray(512)
    data[:2] = b"MZ"
    pe = 0x80
    data[0x3C:0x40] = pe.to_bytes(4, "little")
    data[pe:pe + 4] = b"PE\0\0"
    at = pe + 24 + 68
    data[at:at + 2] = subsystem.to_bytes(2, "little")
    return bytes(data)


class ConsoleExeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def _exe(self, name: str, content: bytes) -> Path:
        p = self.root / name
        p.write_bytes(content)
        return p

    def test_detects_console_subsystem(self):
        self.assertTrue(launch.is_console_exe(self._exe("SOR4.exe", _pe(3))))
        self.assertFalse(launch.is_console_exe(self._exe("Game.exe", _pe(2))))

    def test_not_a_pe_file(self):
        self.assertFalse(launch.is_console_exe(self._exe("bad.exe", b"not an exe")))
        self.assertFalse(launch.is_console_exe(self.root / "missing.exe"))

    def test_console_game_gets_its_own_hidden_console(self):
        exe = self._exe("SOR4.exe", _pe(3))
        with mock.patch.object(launch, "_popen") as popen:
            popen.return_value.pid = 42
            self.assertEqual(launch.play(exe), 42)
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["creationflags"] & launch.NEW_CONSOLE)
        self.assertEqual(kwargs["startupinfo"].wShowWindow, 0)
        self.assertNotIn("stdout", kwargs)

    def test_gui_game_keeps_nul_handles(self):
        exe = self._exe("Game.exe", _pe(2))
        with mock.patch.object(launch, "_popen") as popen:
            popen.return_value.pid = 7
            launch.play(exe)
        kwargs = popen.call_args.kwargs
        self.assertFalse(kwargs["creationflags"] & launch.NEW_CONSOLE)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
