"""Xbox controllers read through XInput in a background thread, so they work while LaunchPC is
minimised or a game is in front (the page's Gamepad API only sees input while the window has focus).

Uses xinput1_4.dll's XInputGetStateEx (ordinal 100), the same call as XInputGetState plus the Xbox
(Guide) button. Windows' Game Bar also listens for that button unless the user turns off
Settings > Gaming > Xbox Game Bar > "Open Xbox Game Bar using this button on a controller".

Events passed to on_event(kind, slot):
  "guide"  the Xbox button was pressed
  "chord"  View + Menu held for CHORD_SECONDS (the hub shortcut when Game Bar keeps the Xbox button)
  "connected" / "disconnected"
Connected slots are polled every POLL seconds; empty slots only every IDLE_POLL seconds, because
asking XInput about an empty slot is slow.
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

GUIDE = 0x0400
BACK = 0x0020      # View
START = 0x0010     # Menu
CHORD_SECONDS = 1.5
POLL = 1 / 30
IDLE_POLL = 2.0
BATTERY_EVERY = 30.0
ERROR_DEVICE_NOT_CONNECTED = 1167
BATTERY_TYPES = {0: "disconnected", 1: "wired", 2: "battery", 3: "battery", 0xFF: "unknown"}
BATTERY_LEVELS = {0: "empty", 1: "low", 2: "medium", 3: "full"}


class GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", GAMEPAD)]


class BATTERY(ctypes.Structure):
    _fields_ = [("BatteryType", ctypes.c_ubyte), ("BatteryLevel", ctypes.c_ubyte)]


def _load():
    """(get_state, get_battery) from xinput1_4.dll, or None when XInput is not available."""
    try:
        dll = ctypes.WinDLL("xinput1_4")
    except OSError:
        return None
    get_state = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(STATE))((100, dll))
    get_battery = dll.XInputGetBatteryInformation
    get_battery.argtypes = (wintypes.DWORD, ctypes.c_ubyte, ctypes.POINTER(BATTERY))
    get_battery.restype = wintypes.DWORD
    return get_state, get_battery


class Poller:
    def __init__(self, on_event, *, api=None):
        self._on_event = on_event
        self._api = api if api is not None else _load()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._slots: dict[int, dict] = {}   # slot -> {"buttons", "chord_since", "chord_fired", "battery"}
        self._next_idle = [0.0] * 4
        self._next_battery = 0.0
        self.available = self._api is not None

    def start(self) -> "Poller":
        if self.available:
            threading.Thread(target=self._loop, daemon=True, name="launchpc-xinput").start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        with self._lock:
            return {"available": self.available,
                    "controllers": [{"slot": s, "battery": d.get("battery", "unknown")} for s, d in sorted(self._slots.items())]}

    # ---------------------------------------------------------------- thread

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.tick(time.monotonic())
            time.sleep(POLL)

    def tick(self, now: float) -> None:
        """One poll of all slots (separate from the loop for tests)."""
        get_state, get_battery = self._api
        for slot in range(4):
            connected = slot in self._slots
            if not connected and now < self._next_idle[slot]:
                continue
            state = STATE()
            code = get_state(slot, ctypes.byref(state))
            if code != 0:
                if connected:
                    with self._lock:
                        self._slots.pop(slot, None)
                    self._on_event("disconnected", slot)
                self._next_idle[slot] = now + IDLE_POLL
                continue
            if not connected:
                with self._lock:
                    self._slots[slot] = {"buttons": 0, "chord_since": None, "chord_fired": False, "battery": "unknown"}
                self._on_event("connected", slot)
                self._next_battery = 0.0
            self._buttons(slot, state.Gamepad.wButtons, now)
        if now >= self._next_battery and self._slots:
            self._next_battery = now + BATTERY_EVERY
            for slot in list(self._slots):
                info = BATTERY()
                if get_battery(slot, 0, ctypes.byref(info)) == 0:
                    kind = BATTERY_TYPES.get(info.BatteryType, "unknown")
                    text = kind if kind in ("wired", "unknown") else BATTERY_LEVELS.get(info.BatteryLevel, "unknown")
                    with self._lock:
                        if slot in self._slots:
                            self._slots[slot]["battery"] = text

    def _buttons(self, slot: int, buttons: int, now: float) -> None:
        d = self._slots[slot]
        before = d["buttons"]
        d["buttons"] = buttons
        if buttons & GUIDE and not before & GUIDE:
            self._on_event("guide", slot)
        chord = buttons & BACK and buttons & START
        if chord:
            if d["chord_since"] is None:
                d["chord_since"], d["chord_fired"] = now, False
            elif not d["chord_fired"] and now - d["chord_since"] >= CHORD_SECONDS:
                d["chord_fired"] = True
                self._on_event("chord", slot)
        else:
            d["chord_since"] = None
