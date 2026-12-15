"""System and per-game volume through Windows Core Audio, with plain ctypes (no extra package).

System: the default playback device's IAudioEndpointVolume (master level 0..1, mute).
Game:   every audio session (IAudioSessionControl2) whose process belongs to the game gets the
        same ISimpleAudioVolume level and mute; reading returns the first one. A game that has not
        played a sound yet has no session, so it shows as "no sound yet".
Levels are 0..100 at this module's edge.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

HRESULT = ctypes.c_long
CLSCTX_ALL = 23
E_RENDER, E_MULTIMEDIA = 0, 1


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, text: str) -> "GUID":
        g = cls()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
        return g


CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
IID_IAudioEndpointVolume = "{5CDF2C82-841E-4546-9722-0CF74078229A}"
IID_IAudioSessionManager2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
IID_IAudioSessionControl2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"
IID_ISimpleAudioVolume = "{87CE5498-68D6-44E5-9215-6DA47EF883D8}"


def _call(obj, index: int, *args, argtypes=()):
    """Call method `index` of a COM interface pointer; raises OSError on a failed HRESULT."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)(vtbl[index])
    hr = fn(obj, *args)
    if hr < 0:
        raise OSError(hr & 0xFFFFFFFF, f"COM call {index} failed (0x{hr & 0xFFFFFFFF:08X})")
    return hr


def _release(obj) -> None:
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtbl[2])(obj)


def _qi(obj, iid: str) -> ctypes.c_void_p:
    out = ctypes.c_void_p()
    _call(obj, 0, ctypes.byref(GUID.of(iid)), ctypes.byref(out), argtypes=(ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)))
    return out


def _init() -> None:
    ctypes.windll.ole32.CoInitializeEx(None, 0)  # S_FALSE if this thread already did it


def _device():
    _init()
    enum = ctypes.c_void_p()
    hr = ctypes.windll.ole32.CoCreateInstance(ctypes.byref(GUID.of(CLSID_MMDeviceEnumerator)), None, CLSCTX_ALL,
                                              ctypes.byref(GUID.of(IID_IMMDeviceEnumerator)), ctypes.byref(enum))
    if hr < 0:
        raise OSError(hr & 0xFFFFFFFF, "No audio device enumerator")
    dev = ctypes.c_void_p()
    try:
        _call(enum, 4, E_RENDER, E_MULTIMEDIA, ctypes.byref(dev),
              argtypes=(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)))
    finally:
        _release(enum)
    return dev


def _activate(dev, iid: str):
    out = ctypes.c_void_p()
    _call(dev, 3, ctypes.byref(GUID.of(iid)), CLSCTX_ALL, None, ctypes.byref(out),
          argtypes=(ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)))
    return out


def _endpoint():
    dev = _device()
    try:
        return _activate(dev, IID_IAudioEndpointVolume)
    finally:
        _release(dev)


def get_system() -> dict:
    ep = _endpoint()
    try:
        level, mute = ctypes.c_float(), wintypes.BOOL()
        _call(ep, 9, ctypes.byref(level), argtypes=(ctypes.POINTER(ctypes.c_float),))
        _call(ep, 15, ctypes.byref(mute), argtypes=(ctypes.POINTER(wintypes.BOOL),))
        return {"level": round(level.value * 100), "mute": bool(mute.value)}
    finally:
        _release(ep)


def set_system(level: int | None = None, mute: bool | None = None) -> dict:
    ep = _endpoint()
    try:
        if level is not None:
            _call(ep, 7, ctypes.c_float(max(0, min(100, int(level))) / 100), None,
                  argtypes=(ctypes.c_float, ctypes.c_void_p))
        if mute is not None:
            _call(ep, 14, wintypes.BOOL(bool(mute)), None, argtypes=(wintypes.BOOL, ctypes.c_void_p))
    finally:
        _release(ep)
    return get_system()


def _game_volumes(pids) -> list:
    """ISimpleAudioVolume pointers for the audio sessions of these processes (caller releases)."""
    pids = set(pids)
    dev = _device()
    try:
        mgr = _activate(dev, IID_IAudioSessionManager2)
    finally:
        _release(dev)
    out = []
    try:
        enum = ctypes.c_void_p()
        _call(mgr, 5, ctypes.byref(enum), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
        try:
            count = ctypes.c_int()
            _call(enum, 3, ctypes.byref(count), argtypes=(ctypes.POINTER(ctypes.c_int),))
            for i in range(count.value):
                ctl = ctypes.c_void_p()
                _call(enum, 4, i, ctypes.byref(ctl), argtypes=(ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)))
                try:
                    ctl2 = _qi(ctl, IID_IAudioSessionControl2)
                    try:
                        pid = wintypes.DWORD()
                        _call(ctl2, 14, ctypes.byref(pid), argtypes=(ctypes.POINTER(wintypes.DWORD),))
                        if pid.value in pids:
                            out.append(_qi(ctl, IID_ISimpleAudioVolume))
                    finally:
                        _release(ctl2)
                except OSError:
                    pass
                finally:
                    _release(ctl)
        finally:
            _release(enum)
    finally:
        _release(mgr)
    return out


def get_game(pids) -> dict | None:
    """{"level", "mute"} for a game's sound, or None when it has no audio session yet."""
    vols = _game_volumes(pids)
    try:
        if not vols:
            return None
        level, mute = ctypes.c_float(), wintypes.BOOL()
        _call(vols[0], 4, ctypes.byref(level), argtypes=(ctypes.POINTER(ctypes.c_float),))
        _call(vols[0], 6, ctypes.byref(mute), argtypes=(ctypes.POINTER(wintypes.BOOL),))
        return {"level": round(level.value * 100), "mute": bool(mute.value), "sessions": len(vols)}
    finally:
        for v in vols:
            _release(v)


def set_game(pids, level: int | None = None, mute: bool | None = None) -> dict | None:
    vols = _game_volumes(pids)
    try:
        for v in vols:
            if level is not None:
                _call(v, 3, ctypes.c_float(max(0, min(100, int(level))) / 100), None,
                      argtypes=(ctypes.c_float, ctypes.c_void_p))
            if mute is not None:
                _call(v, 5, wintypes.BOOL(bool(mute)), None, argtypes=(wintypes.BOOL, ctypes.c_void_p))
    finally:
        for v in vols:
            _release(v)
    return get_game(pids)
