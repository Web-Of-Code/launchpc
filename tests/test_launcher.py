"""The packaged exe clears the DLL search folder its games would otherwise inherit."""

import os
import sys
import unittest
from unittest import mock

from launchpc import launcher


@unittest.skipUnless(os.name == "nt", "Windows only")
class ResetDllDirectoryTest(unittest.TestCase):
    def test_not_frozen_changes_nothing(self):
        with mock.patch("ctypes.windll.kernel32.SetDllDirectoryW") as set_dir:
            launcher.reset_dll_directory()
        set_dir.assert_not_called()

    def test_frozen_clears_and_keeps_bundle_for_the_app(self):
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", r"C:\Temp\_MEI1", create=True), \
                mock.patch("ctypes.windll.kernel32.SetDllDirectoryW") as set_dir, \
                mock.patch("os.add_dll_directory") as add_dir:
            launcher.reset_dll_directory()
        set_dir.assert_called_once_with(None)
        add_dir.assert_called_once_with(r"C:\Temp\_MEI1")


if __name__ == "__main__":
    unittest.main()
