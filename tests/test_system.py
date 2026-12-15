"""Couch mode power menu and "Start with Windows": Windows calls are mocked, nothing really runs."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

from launchpc.core import system


class FakeKey:
    store: dict = {}

    def __enter__(self): return self
    def __exit__(self, *a): return False


class FakeWinreg:
    HKEY_CURRENT_USER = object()
    REG_SZ = 1

    def __init__(self): self.values = {}
    def OpenKey(self, root, path): return FakeKey()
    def CreateKey(self, root, path): return FakeKey()
    def QueryValueEx(self, key, name):
        if name not in self.values: raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ
    def SetValueEx(self, key, name, _r, _t, value): self.values[name] = value
    def DeleteValue(self, key, name):
        if name not in self.values: raise FileNotFoundError(name)
        del self.values[name]


class AutostartTest(unittest.TestCase):
    def setUp(self):
        self.reg = FakeWinreg()
        p = mock.patch.dict(sys.modules, {"winreg": self.reg}); p.start(); self.addCleanup(p.stop)

    def test_source_runs_cannot_turn_it_on(self):
        with mock.patch.object(system, "packaged_exe", lambda: None):
            r = system.set_autostart(True)
        self.assertFalse(r["available"]); self.assertTrue(r["error"]); self.assertEqual(self.reg.values, {})

    def test_on_and_off_for_the_packaged_exe(self):
        exe = Path(r"D:\Games\LaunchPC.exe")
        with mock.patch.object(system, "packaged_exe", lambda: exe):
            r = system.set_autostart(True)
            self.assertTrue(r["on"] and r["current"])
            self.assertEqual(self.reg.values["LaunchPC"], f'"{exe}" --couch')
            r = system.set_autostart(False)
            self.assertFalse(r["on"]); self.assertEqual(self.reg.values, {})
            self.assertFalse(system.set_autostart(False)["on"])  # off twice is fine


class PowerTest(unittest.TestCase):
    def test_restart_and_shutdown_commands(self):
        calls = []
        fake = lambda args, **kw: (calls.append(args), mock.Mock(returncode=0, stdout="", stderr=""))[1]
        with mock.patch.object(system.subprocess, "run", fake):
            self.assertTrue(system.power("restart")["ok"])
            self.assertTrue(system.power("shutdown")["ok"])
        self.assertEqual(calls, [["shutdown", "/r", "/t", "0"], ["shutdown", "/s", "/t", "0"]])

    def test_sleep_asks_for_sleep_not_hibernate(self):
        dll = mock.Mock(); dll.SetSuspendState.return_value = 1
        with mock.patch("ctypes.WinDLL", return_value=dll):
            self.assertTrue(system.power("sleep")["ok"])
        dll.SetSuspendState.assert_called_once_with(False, False, False)

    def test_unknown_action_is_refused(self):
        with mock.patch.object(system.subprocess, "run") as run:
            self.assertFalse(system.power("format c:")["ok"])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
