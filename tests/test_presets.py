"""Graphics presets: recommendation, the GameUserSettings.ini edit, before/after play, restore.
AppData and Documents are temp folders; nothing touches the real ones."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from launchpc import app
from launchpc.core import play, presets
from launchpc.core.library import Library, LibraryError, Task

from .helpers import PROFILE, TempLibrary, make_game

GB = 1024**3
INI = ("[ScalabilityGroups]\r\nsg.ResolutionQuality=100.000000\r\nsg.ViewDistanceQuality=1\r\nsg.ShadowQuality=1\r\n\r\n"
       "[/Script/Engine.GameUserSettings]\r\nbUseVSync=False\r\nResolutionSizeX=1920\r\n")


class TextTest(TempLibrary):
    def test_only_scalability_lines_change(self):
        out = presets.set_groups(INI, {"sg.ShadowQuality": "3", "sg.TextureQuality": "3"}, "\r\n")
        self.assertIn("sg.ShadowQuality=3\r\nsg.TextureQuality=3\r\n\r\n[/Script/Engine.GameUserSettings]", out)
        self.assertIn("sg.ResolutionQuality=100.000000\r\nsg.ViewDistanceQuality=1", out)
        self.assertTrue(out.endswith("ResolutionSizeX=1920\r\n"))
        self.assertTrue(presets.set_groups("", {"sg.ShadowQuality": "2"}).startswith("[ScalabilityGroups]\r\nsg.ShadowQuality=2"))

    def test_recommendation(self):
        def rec(req, **extra):
            return presets.recommend(self.lib, self.add(make_game(f"gog-{len(self.lib.games)}", f"G{len(self.lib.games)}",
                                                                  requirements=req, **extra)), PROFILE)["level"]
        self.assertEqual(rec({"source": "s", "recommended": {"gpu": "GTX 1060"}}), "ultra")      # 89 / 40
        self.assertEqual(rec({"source": "s", "recommended": {"gpu": "RTX 2070"}}), "high")       # 89 / 91
        self.assertEqual(rec({"source": "s", "minimum": {"gpu": "RTX 2060"}, "recommended": {"gpu": "RTX 4080"}}), "medium")
        self.assertEqual(rec({"source": "s", "minimum": {"gpu": "RTX 4090"}, "recommended": {"gpu": "RTX 5090"}}), "low")
        self.assertEqual(rec({"source": "s", "minimum": {"vram": 4 * GB},
                              "recommended": {"gpu": "GTX 1060", "vram": 12 * GB}}), "medium")  # VRAM caps it
        self.assertEqual(rec({}), "high")  # tier alone
        self.assertEqual(rec({"source": "s", "minimum": {"gpu": "GeForce 8800 GT"}}, released="2008"), "ultra")


class UnrealTest(TempLibrary):
    def setUp(self) -> None:
        super().setUp()
        self.appdata = self.tmp / "AppData" / "Local"
        self.docs = self.tmp / "Documents"
        self.appdata.mkdir(parents=True)
        patcher = mock.patch.object(presets, "_folders", lambda: {"LocalAppData": self.appdata, "Documents": self.docs})
        patcher.start()
        self.addCleanup(patcher.stop)
        presets._save_state({})  # what was applied lives in the (test) machine settings
        self.addCleanup(presets._save_state, {})
        g = make_game("gog-5", "Fatal Claw", requirements={"source": "s", "recommended": {"gpu": "GTX 1060"}})
        g.tasks = [Task("Fatal Claw", "FatalClaw.exe", "", "", True)]
        self.game = self.add(g, {"FatalClaw.exe": b"MZ", "FatalClaw/Binaries/Win64/FatalClaw-Win64-Shipping.exe": b"MZ",
                                 "Engine/Binaries/Win64/CrashReportClient.exe": b"MZ"})

    def ini(self, folder: str = "FatalClaw", platform: str = "WindowsNoEditor", text: str = INI) -> Path:
        path = self.appdata / folder / "Saved" / "Config" / platform / "GameUserSettings.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_detection(self):
        ue = presets.unreal(self.lib, self.game)
        self.assertEqual((ue["project"], ue["ue5"]), ("FatalClaw", False))
        (self.lib.folder(self.game) / "Engine/Binaries/ThirdParty/MsQuic").mkdir(parents=True)
        self.assertTrue(presets.unreal(self.lib, self.game)["ue5"])
        other = self.add(make_game("gog-6", "Cyberpunk"), {"bin/x64/cp.exe": b"MZ", "engine/tools/x.txt": b""})
        self.assertIsNone(presets.unreal(self.lib, other))  # an Engine folder alone is not Unreal

    def test_apply_backs_up_and_keeps_other_lines(self):
        path = self.ini()
        r = presets.apply(self.lib, self.game)
        self.assertEqual((r["level"], r["path"], r["created"]), ("ultra", str(path), False))
        text = path.read_text(encoding="utf-8")
        self.assertIn("sg.ShadowQuality=3", text)
        self.assertIn("bUseVSync=False", text)
        self.assertNotIn("sg.GlobalIlluminationQuality", text)  # UE4
        self.assertEqual(presets.read_level(path), "ultra")
        backups = sorted(p.name for p in (self.lib.root / "presets" / self.game.id).iterdir())
        self.assertEqual(len(backups), 2)
        self.assertTrue(backups[-1].endswith("-original.ini"))
        self.assertEqual(presets.restore(self.lib, self.game), "The game's own settings are back.")
        self.assertEqual(path.read_bytes(), INI.encode("utf-8"))
        self.assertEqual(presets.applied(self.game.id), {})

    def test_a_game_folder_with_another_name_is_found(self):
        path = self.ini("Fatal Claw Remastered", "Windows")
        self.assertEqual(presets.find_ini(self.lib, self.game), [path])
        self.ini("Unrelated Thing")
        self.assertEqual(presets.find_ini(self.lib, self.game), [path])

    def test_first_play_creates_the_file_and_moves_it_if_the_game_used_another_folder(self):
        with mock.patch.object(play.launch, "play", return_value=123), \
             mock.patch.object(play.launch, "game_pids", return_value=[]):
            play.start(self.lib, self.game)
        made = self.appdata / "FatalClaw/Saved/Config/WindowsNoEditor/GameUserSettings.ini"
        self.assertEqual(presets.read_level(made), "ultra")
        self.assertTrue(presets.applied(self.game.id)["created"])
        # The game wrote its own file in another folder during the session.
        own = self.ini("Fatal Claw Game", "Windows")
        r = presets.after_play(self.lib, self.game)
        self.assertEqual(r["path"], str(own))
        self.assertEqual(presets.read_level(own), "ultra")
        self.assertFalse(made.exists())
        self.assertFalse((self.appdata / "FatalClaw").exists())
        self.assertIsNone(presets.after_play(self.lib, self.game))

    def test_restore_removes_a_created_file_and_its_folders(self):
        presets.apply(self.lib, self.game, "high")
        self.assertTrue((self.appdata / "FatalClaw").is_dir())
        presets.restore(self.lib, self.game)
        self.assertFalse((self.appdata / "FatalClaw").exists())
        self.assertTrue(self.appdata.is_dir())
        (self.appdata / "FatalClaw").mkdir()  # a folder that was there before stays
        presets.apply(self.lib, self.game, "high")
        presets.restore(self.lib, self.game)
        self.assertEqual(list((self.appdata / "FatalClaw").iterdir()), [])

    def test_played_games_and_off_are_left_alone(self):
        path = self.ini()
        self.assertIsNone(presets.before_play(self.lib, self.game))  # the user's own settings stay
        self.assertEqual(path.read_bytes(), INI.encode("utf-8"))
        path.unlink()
        presets.set_choice(self.lib, self.game.id, "off")
        self.assertIsNone(presets.before_play(self.lib, Library.open(self.lib.root).get(self.game.id)))
        self.assertEqual(presets.find_ini(self.lib, self.game), [])

    def test_choice_writes_now(self):
        path = self.ini()
        game, r = presets.set_choice(self.lib, self.game.id, "low")
        self.assertEqual((game.preset, r["level"]), ("low", "low"))
        self.assertEqual(presets.read_level(path), "low")
        presets.set_choice(self.lib, self.game.id, "recommended")
        self.assertEqual(Library.open(self.lib.root).get(self.game.id).preset, "")
        self.assertEqual(presets.read_level(path), "ultra")
        with self.assertRaises(LibraryError):
            presets.set_choice(self.lib, self.game.id, "epic")

    def test_utf16_files_stay_utf16(self):
        path = self.ini()
        path.write_bytes(INI.encode("utf-16"))
        presets.apply(self.lib, self.game, "medium")
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\xff\xfe"))
        self.assertIn("sg.ShadowQuality=1", raw.decode("utf-16"))

    def test_not_unreal_is_refused(self):
        other = self.add(make_game("gog-7", "Other"))
        with self.assertRaises(LibraryError):
            presets.apply(self.lib, other)

    def test_window_api(self):
        self.ini()
        with mock.patch("launchpc.core.shortcut.ensure"), mock.patch.object(app.backup, "due", return_value=False):
            api = app.Api(self.lib.root)
        info = api.preset_info(self.game.id)
        self.assertEqual((info["recommended"], info["unreal"], info["ini_level"]), ("ultra", True, "medium"))
        self.assertTrue(api.set_preset(self.game.id, "low")["ok"])
        self.assertEqual(api.preset_info(self.game.id)["ini_level"], "low")
        self.assertTrue(api.restore_preset(self.game.id)["ok"])
        self.assertFalse(api.restore_preset(self.game.id)["ok"])
