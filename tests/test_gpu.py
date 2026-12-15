"""GPU choice: detection rules, the UserGpuPreferences value, and when LaunchPC writes it.
The registry is a dict (helpers.MemoryStore); nothing touches the real one."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest import mock

from launchpc import app
from launchpc.core import edit, gpu, importer
from launchpc.core.library import Game, Library, LibraryError, Task

from .helpers import HYBRID, MemoryStore, TempLibrary, make_game


def name(path: Path) -> str:
    return os.path.normpath(os.path.abspath(str(path)))


class DetectTest(TempLibrary):
    def test_virtual_and_software_adapters_and_mirror_copies_are_left_out(self):
        found = gpu.from_descs([
            ("NVIDIA GeForce RTX 4060 Laptop GPU", 0x10DE, (0x28E0, 1), 8 * 1024**3, 0, 10),
            ("Intel(R) UHD Graphics", 0x8086, (0xA78B, 1), 128 * 1024**2, 0, 11),
            ("NVIDIA GeForce RTX 4060 Laptop GPU", 0x10DE, (0x28E0, 1), 8 * 1024**3, 0, 12),  # VDD's copy
            ("Virtual Display Driver", 0x1234, (1,), 0, 0, 13),
            ("Microsoft Basic Render Driver", 0x1414, (0x8C,), 0, 2, 14),
        ])
        self.assertEqual([(a.name, a.integrated) for a in found],
                         [("NVIDIA GeForce RTX 4060 Laptop GPU", False), ("Intel(R) UHD Graphics", True)])
        self.assertTrue(found[0].high_performance and found[1].power_saving)
        self.assertTrue(gpu.hybrid(found))
        self.assertEqual(found[0].vram_text, "8 GB")

    def test_integrated_guesses(self):
        self.assertTrue(gpu.is_integrated("Intel(R) Arc(TM) Graphics", 0x8086, 128 * 1024**2))
        self.assertFalse(gpu.is_integrated("Intel(R) Arc(TM) A770 Graphics", 0x8086, 16 * 1024**3))
        self.assertTrue(gpu.is_integrated("AMD Radeon(TM) Graphics", 0x1002, 2 * 1024**3))
        self.assertTrue(gpu.is_integrated("AMD Radeon 780M", 0x1002, 512 * 1024**2))
        self.assertFalse(gpu.is_integrated("AMD Radeon RX 7800 XT", 0x1002, 16 * 1024**3))
        self.assertFalse(gpu.is_integrated("NVIDIA GeForce GTX 1060", 0x10DE, 6 * 1024**3))

    def test_gpu_for_each_choice(self):
        self.assertEqual(gpu.gpu_for("", HYBRID).name, "NVIDIA GeForce RTX 4060 Laptop GPU")
        self.assertEqual(gpu.gpu_for("power", HYBRID).name, "Intel(R) UHD Graphics")
        self.assertIsNone(gpu.gpu_for("windows", HYBRID))
        single = HYBRID[:1]
        self.assertEqual(gpu.gpu_for("windows", single).name, "NVIDIA GeForce RTX 4060 Laptop GPU")
        self.assertIsNone(gpu.gpu_for("", []))


class ValueTest(TempLibrary):
    def test_only_the_gpu_part_changes(self):
        self.assertEqual(gpu.merged("AutoHDREnable=2097;", 2), "GpuPreference=2;AutoHDREnable=2097;")
        self.assertEqual(gpu.merged("GpuPreference=1;AppStatus=0;", 2), "GpuPreference=2;AppStatus=0;")
        self.assertEqual(gpu.merged("AppStatus=0;GpuPreference=2;", None), "AppStatus=0;")
        self.assertEqual(gpu.merged("GpuPreference=2;", None), "")
        self.assertEqual(gpu.merged(None, 1), "GpuPreference=1;")

    def test_write_keeps_flags_and_removes_an_empty_value(self):
        store = MemoryStore({r"C:\G\a.exe": "AutoHDREnable=2097;", r"C:\G\b.exe": "GpuPreference=2;"})
        self.assertTrue(gpu.write(r"C:\G\a.exe", 2, store))
        self.assertFalse(gpu.write(r"C:\G\a.exe", 2, store))  # already set: nothing written
        self.assertEqual(store.values[r"C:\G\a.exe"], "GpuPreference=2;AutoHDREnable=2097;")
        self.assertEqual(gpu.read(r"C:\G\a.exe", store), 2)
        gpu.write(r"C:\G\b.exe", None, store)
        self.assertNotIn(r"C:\G\b.exe", store.values)
        self.assertIsNone(gpu.read(r"C:\G\b.exe", store))


class ApplyTest(TempLibrary):
    def setUp(self) -> None:
        super().setUp()
        self.store = MemoryStore()
        patcher = mock.patch.object(gpu, "STORE", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def unreal(self) -> Game:
        g = make_game("gog-7", "Boltgun")
        g.tasks = [Task("Boltgun", "Boltgun.exe", "", "", True)]
        return self.add(g,
                        {"Boltgun.exe": b"MZ", "Boltgun/Binaries/Win64/Boltgun-Win64-Shipping.exe": b"MZ",
                         "Boltgun/Binaries/Win64/Boltgun-Win64-Shippingarm64ec.exe": b"MZ",
                         "Engine/Binaries/Win64/CrashReportClient.exe": b"MZ",
                         "Boltgun/Binaries/Win64/Readme.txt": b"hi"})

    def test_every_game_exe_gets_high_performance_and_outside_paths_are_untouched(self):
        g = self.unreal()
        outside = r"S:\SteamLibrary\steamapps\common\Boltgun\Boltgun.exe"
        self.store.values[outside] = "GpuPreference=1;"
        stub = name(self.lib.exe(g, g.tasks[0]))
        self.store.values[stub] = "AutoHDREnable=2097;"
        changed = gpu.apply(self.lib)
        shipping = name(self.lib.folder(g) / "Boltgun/Binaries/Win64/Boltgun-Win64-Shipping.exe")
        self.assertEqual(sorted(changed), sorted([stub, shipping]))
        self.assertEqual(self.store.values[stub], "GpuPreference=2;AutoHDREnable=2097;")
        self.assertEqual(self.store.values[shipping], "GpuPreference=2;")
        self.assertEqual(self.store.values[outside], "GpuPreference=1;")
        self.assertEqual(len(self.store.values), 3)  # no CrashReportClient, no arm64ec copy
        self.assertEqual(gpu.apply(self.lib), [])  # second start: nothing to write

    def test_launchpc_exe_in_the_library_is_set_too(self):
        (self.lib.root / "LaunchPC.exe").write_bytes(b"MZ")
        gpu.apply(self.lib)
        self.assertEqual(self.store.values[name(self.lib.root / "LaunchPC.exe")], "GpuPreference=2;")

    def test_choices_power_and_windows(self):
        g = self.add(make_game())
        exe = name(self.lib.exe(g, g.tasks[0]))
        self.store.values[exe] = "GpuPreference=2;AutoHDREnable=2097;"
        gpu.set_choice(self.lib, g.id, "power")
        self.assertEqual(Library.open(self.lib.root).get(g.id).gpu, "power")
        self.assertEqual(self.store.values[exe], "GpuPreference=1;AutoHDREnable=2097;")
        gpu.set_choice(self.lib, g.id, "windows")
        self.assertEqual(self.store.values[exe], "AutoHDREnable=2097;")
        gpu.set_choice(self.lib, g.id, "high")
        self.assertEqual(Library.open(self.lib.root).get(g.id).gpu, "")
        self.assertEqual(self.store.values[exe], "GpuPreference=2;AutoHDREnable=2097;")
        with self.assertRaises(LibraryError):
            gpu.set_choice(self.lib, g.id, "fast")

    def test_moved_library_writes_the_new_paths(self):
        g = self.add(make_game())
        gpu.apply(self.lib)
        old = name(self.lib.exe(g, g.tasks[0]))
        new_root = self.tmp / "Moved"
        os.rename(self.lib.root, new_root)
        gpu.apply(Library.open(new_root))
        self.assertEqual(self.store.values[name(new_root / "games/Test Game/game.exe")], "GpuPreference=2;")
        self.assertIn(old, self.store.values)  # old path: outside the library now, left alone

    def test_change_program_applies_to_the_new_exe(self):
        g = self.add(make_game(), {"game.exe": b"MZ", "bin/real.exe": b"MZ"})
        gpu.set_choice(self.lib, g.id, "power")
        edit.set_program(self.lib, g.id, "bin/real.exe")
        self.assertEqual(self.store.values[name(self.lib.folder(g) / "bin/real.exe")], "GpuPreference=1;")

    def test_import_job_applies_to_the_added_game(self):
        g = self.add(make_game())
        job = importer.ImportJob()
        job._run(self.lib, lambda progress, on_bytes: (g, []), False, self.tmp)
        self.assertTrue(job.status()["result"]["ok"])
        self.assertEqual(self.store.values[name(self.lib.exe(g, g.tasks[0]))], "GpuPreference=2;")

    def test_app_start_and_window_api(self):
        g = self.add(make_game())
        with mock.patch("launchpc.core.shortcut.ensure"), mock.patch.object(app.backup, "due", return_value=False):
            api = app.Api(self.lib.root)
            for _ in range(500):
                if api._startup["done"]:
                    break
                time.sleep(0.01)
        self.assertEqual(self.store.values[name(self.lib.exe(g, g.tasks[0]))], "GpuPreference=2;")
        card = api.library()["games"][0]
        self.assertEqual((card["gpu"], card["gpu_name"]), ("high", "NVIDIA GeForce RTX 4060 Laptop GPU"))
        r = api.set_gpu(g.id, "power")
        self.assertTrue(r["ok"])
        self.assertEqual((r["game"]["gpu"], r["game"]["gpu_name"]), ("power", "Intel(R) UHD Graphics"))
        self.assertEqual(api.set_gpu(g.id, "windows")["game"]["gpu_name"], "Windows decides")
        self.assertFalse(api.set_gpu(g.id, "nope")["ok"])
        self.assertEqual(len(api.gpus()["adapters"]), 2)
