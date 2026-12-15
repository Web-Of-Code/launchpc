"""Xbox controller layer: XInput poller events, Quick menu routing and actions (Windows calls mocked)."""

from __future__ import annotations

import ctypes
import unittest
from unittest import mock

from launchpc import app, xinput

from .helpers import TempLibrary, make_game


class FakeXInput:
    """Stands in for xinput1_4: per-slot button words; None = not connected."""

    def __init__(self):
        self.buttons = {0: None, 1: None, 2: None, 3: None}
        self.calls = {0: 0, 1: 0, 2: 0, 3: 0}
        self.battery = (2, 1)  # battery-powered, low

    def get_state(self, slot, ptr):
        self.calls[slot] += 1
        b = self.buttons[slot]
        if b is None:
            return xinput.ERROR_DEVICE_NOT_CONNECTED
        ptr._obj.Gamepad.wButtons = b
        return 0

    def get_battery(self, slot, _devtype, ptr):
        ptr._obj.BatteryType, ptr._obj.BatteryLevel = self.battery
        return 0


class PollerTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeXInput()
        self.events = []
        self.p = xinput.Poller(lambda k, s: self.events.append((k, s)), api=(self.fake.get_state, self.fake.get_battery))

    def test_connect_guide_and_disconnect(self):
        self.p.tick(0.0)
        self.fake.buttons[1] = 0
        self.p.tick(2.1)                      # empty slots are only re-checked every IDLE_POLL
        self.fake.buttons[1] = xinput.GUIDE
        self.p.tick(2.2); self.p.tick(2.3)    # held: one event, not two
        self.fake.buttons[1] = None
        self.p.tick(2.4)
        self.assertEqual(self.events, [("connected", 1), ("guide", 1), ("disconnected", 1)])

    def test_view_and_menu_must_be_held_for_the_chord(self):
        self.fake.buttons[0] = 0
        self.p.tick(0.0)
        both = xinput.BACK | xinput.START
        self.fake.buttons[0] = both
        self.p.tick(1.0); self.p.tick(2.0)            # 1.0 s held: nothing yet
        self.assertNotIn(("chord", 0), self.events)
        self.p.tick(2.6); self.p.tick(3.5)            # 1.6 s: once
        self.assertEqual(self.events.count(("chord", 0)), 1)
        self.fake.buttons[0] = 0; self.p.tick(3.6)    # released and held again: fires again
        self.fake.buttons[0] = both; self.p.tick(3.7); self.p.tick(5.3)
        self.assertEqual(self.events.count(("chord", 0)), 2)

    def test_battery_and_status(self):
        self.fake.buttons[2] = 0
        self.p.tick(0.0)
        self.assertEqual(self.p.status()["controllers"], [{"slot": 2, "battery": "low"}])
        self.fake.battery = (1, 0)
        self.p.tick(xinput.BATTERY_EVERY + 1)
        self.assertEqual(self.p.status()["controllers"][0]["battery"], "wired")

    def test_empty_slots_are_polled_rarely(self):
        for i in range(30):
            self.p.tick(i * xinput.POLL)
        self.assertEqual(self.fake.calls[3], 1)

    def test_structures_match_xinput(self):
        self.assertEqual(ctypes.sizeof(xinput.STATE), 16)
        self.assertEqual(ctypes.sizeof(xinput.BATTERY), 2)


class HubTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.game = self.add(make_game())
        with mock.patch.object(app.Api, "_relink", lambda self: None):
            self.api = app.Api(self.lib.root)
        self.js = []
        self.api._js = self.js.append
        self.winctl = mock.MagicMock()
        self.winctl.own_window.return_value = 100
        self.winctl.windows_of.return_value = [200]
        self.winctl.freeze.return_value = 2
        self.winctl.unfreeze.return_value = 2
        p = mock.patch.dict("sys.modules", {"launchpc.winctl": self.winctl}); p.start(); self.addCleanup(p.stop)
        import launchpc
        p2 = mock.patch.object(launchpc, "winctl", self.winctl, create=True); p2.start(); self.addCleanup(p2.stop)

    def run_game(self):
        self.api._sessions[self.game.id] = {"seconds": 75, "running": True, "error": "", "name": self.game.name, "before": 0}
        p = mock.patch("launchpc.engine.launch.game_pids", lambda folder: [11, 12]); p.start(); self.addCleanup(p.stop)

    def test_xbox_button_without_a_game_toggles_the_hub(self):
        self.winctl.is_foreground.return_value = False
        self.api._xbox_event("guide", 0)
        self.winctl.bring_to_front.assert_called_with(100)
        self.assertIn("window.openHub && window.openHub()", self.js)
        self.api.hub_opened(); self.winctl.is_foreground.return_value = True
        self.api._xbox_event("guide", 0)
        self.assertIn("window.closeHub && window.closeHub()", self.js)

    def test_xbox_button_during_a_game_opens_then_resumes(self):
        self.run_game()
        self.winctl.is_foreground.return_value = False
        self.api._xbox_event("chord", 0)
        self.assertIn("window.openHub && window.openHub()", self.js)
        self.api.hub_opened(); self.winctl.is_foreground.return_value = True
        self.api._xbox_event("guide", 0)              # pressed again: back to the game
        self.winctl.bring_to_front.assert_called_with(200)
        self.assertFalse(self.api._hub_open)

    def test_freeze_resume_unfreezes(self):
        self.run_game()
        r = self.api.hub_freeze(True)
        self.assertTrue(r["frozen"]); self.winctl.freeze.assert_called_with([11, 12])
        self.api.hub_resume()
        self.winctl.unfreeze.assert_called_with([11, 12])
        self.assertEqual(self.api._frozen, set())

    def test_close_game_unfreezes_then_kills(self):
        self.run_game()
        self.api.hub_freeze(True)
        with mock.patch("launchpc.engine.launch._kill") as kill:
            r = self.api.hub_close_game()
        self.assertTrue(r["ok"]); kill.assert_called_once_with([11, 12])
        self.winctl.unfreeze.assert_called()

    def test_shutdown_never_leaves_a_game_frozen(self):
        self.run_game()
        self.api.hub_freeze(True)
        self.api.shutdown()
        self.assertEqual(self.api._frozen, set())

    def test_hub_state_and_prefs(self):
        with mock.patch("launchpc.core.audio.get_system", return_value={"level": 40, "mute": False}):
            s = self.api.hub_state()
        self.assertIsNone(s["game"]); self.assertEqual(s["volume"]["system"]["level"], 40)
        self.assertTrue(s["prefs"]["rumble"])
        self.assertFalse(self.api.set_pref("rumble", False)["rumble"])
        self.assertFalse(self.api.set_pref("nonsense", 1)["ok"])

    def test_folder_listing(self):
        top = self.api.list_dir("")
        self.assertIsNone(top["parent"]); self.assertTrue(top["dirs"])
        (self.tmp / "Games" / "One").mkdir(parents=True)
        (self.tmp / "Games" / "One" / "one.exe").write_bytes(b"MZ")
        r = self.api.list_dir(str(self.tmp / "Games"))
        self.assertEqual([d["name"] for d in r["dirs"]], ["One"])
        self.assertEqual(self.api.list_dir(str(self.tmp / "Games" / "One"))["exes"], 1)
        self.assertTrue(self.api.list_dir(str(self.tmp / "missing"))["error"])


if __name__ == "__main__":
    unittest.main()
