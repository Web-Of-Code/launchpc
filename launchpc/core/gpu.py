r"""Which GPU each library game runs on.

Detection: this PC's graphics adapters through DXGI (the list Direct3D games themselves see):
name, vendor, dedicated video memory, integrated or dedicated. Software and virtual adapters
(Microsoft Basic Render Driver, "Virtual Display Driver", remote displays) are left out.
High performance runs a game on the strongest dedicated GPU, Power saving on the integrated one.
(DXGI's EnumAdapterByGpuPreference is not used: its order follows the calling exe's own
preference, so from LaunchPC, which is set to High performance, both orders start with the
dedicated GPU.)

Choice: Windows' per-app graphics preference, the same setting as Settings > System > Display >
Graphics. It lives in HKCU\Software\Microsoft\DirectX\UserGpuPreferences: one string value per
absolute exe path, like "GpuPreference=2;AutoHDREnable=2097;". GpuPreference 2 is High
performance, 1 Power saving; without it Windows decides. Only the GpuPreference part is changed;
every other flag in the value is kept.

Every game defaults to High performance. Paths are absolute, so the preference is written again
at every app start (the library may have moved or have a new drive letter), after an import,
after "Change program…" and when the user changes the choice. Only exes inside the library (and
LaunchPC's own exe) are ever written; values for other paths are never touched.

The preference is written on every PC, also ones with a single GPU: it is harmless there and is
already in place when a second GPU (an eGPU dock) appears.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from .library import Game, Library, LibraryError

KEY = r"Software\Microsoft\DirectX\UserGpuPreferences"
CHOICES = {"": 2, "high": 2, "power": 1, "windows": None}  # Game.gpu -> GpuPreference (None: removed)
LABELS = {"": "High performance", "high": "High performance", "power": "Power saving",
          "windows": "Let Windows decide"}
VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x1022: "AMD", 0x8086: "Intel", 0x5143: "Qualcomm",
           0x1414: "Microsoft"}
SKIP_NAMES = re.compile(r"virtual|basic render|basic display|remote|indirect|parsec|spacedesk|"
                        r"meta(?:-| )?vdd", re.I)
# Unreal Engine games start a small stub exe that runs <Project>\Binaries\Win64\<Game>-Win64-Shipping.exe
# (or another exe there); the preference has to be on the exe that draws. Engine\Binaries (crash
# reporter, web helper) is left out.
UNREAL_GLOBS = ("*/Binaries/Win64/*.exe", "*/Binaries/WinGDK/*.exe")


@dataclass
class Adapter:
    name: str
    vendor: str          # "NVIDIA", "AMD", "Intel", ... or "0x1234"
    vram: int            # dedicated video memory, bytes
    integrated: bool
    luid: int = 0
    high_performance: bool = False  # the GPU "High performance" apps run on
    power_saving: bool = False      # ... and "Power saving" ones

    @property
    def vram_text(self) -> str:
        return f"{self.vram / 1024**3:.0f} GB" if self.vram >= 1024**3 else f"{self.vram // 1024**2} MB"

    def to_dict(self) -> dict:
        return {**asdict(self), "vram_text": self.vram_text,
                "kind": "integrated" if self.integrated else "dedicated"}


# ------------------------------------------------------------ detection (DXGI through ctypes)

class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16),
                ("d4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, text: str) -> _GUID:
        h = text.replace("-", "")
        return cls(int(h[:8], 16), int(h[8:12], 16), int(h[12:16], 16),
                   (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:])))


class _DESC1(ctypes.Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", ctypes.c_uint), ("DeviceId", ctypes.c_uint),
                ("SubSysId", ctypes.c_uint), ("Revision", ctypes.c_uint), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("LuidLow", ctypes.c_uint32), ("LuidHigh", ctypes.c_int32), ("Flags", ctypes.c_uint)]


IID_FACTORY1 = "770aae78-f26f-4dba-a829-253c83d1b387"
DXGI_ADAPTER_FLAG_SOFTWARE = 2


def _method(obj: ctypes.c_void_p, index: int, *argtypes):
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])


def _release(obj: ctypes.c_void_p) -> None:
    if obj:
        _method(obj, 2)(obj)


def _desc(adapter: ctypes.c_void_p) -> _DESC1:
    desc = _DESC1()
    _method(adapter, 10, ctypes.POINTER(_DESC1))(adapter, ctypes.byref(desc))  # IDXGIAdapter1::GetDesc1
    return desc


def _dxgi() -> list[_DESC1]:
    """Every adapter DXGI lists, in its own order."""
    dxgi = ctypes.WinDLL("dxgi")
    create = dxgi.CreateDXGIFactory1
    create.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    factory = ctypes.c_void_p()
    if create(ctypes.byref(_GUID.parse(IID_FACTORY1)), ctypes.byref(factory)) < 0:
        raise OSError("CreateDXGIFactory1 failed")
    descs: list[_DESC1] = []
    try:
        enum1 = _method(factory, 12, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))  # EnumAdapters1
        i = 0
        while True:
            adapter = ctypes.c_void_p()
            if enum1(factory, i, ctypes.byref(adapter)) < 0:  # DXGI_ERROR_NOT_FOUND ends the list
                break
            try:
                descs.append(_desc(adapter))
            finally:
                _release(adapter)
            i += 1
    finally:
        _release(factory)
    return descs


def _luid(d: _DESC1) -> int:
    return (d.LuidHigh << 32) | d.LuidLow


def _usable(name: str, flags: int = 0) -> bool:
    return not flags & DXGI_ADAPTER_FLAG_SOFTWARE and not SKIP_NAMES.search(name or "")


def is_integrated(name: str, vendor_id: int, vram: int) -> bool:
    """Best guess from the name and memory, for when Windows' own order cannot tell (one GPU)."""
    n = name.lower()
    if vendor_id == 0x10DE:
        return False
    if vendor_id == 0x8086:  # Intel: Arc A/B cards are dedicated; "Arc Graphics" and UHD/Iris are not
        return not re.search(r"arc\(tm\)\s+[ab]\d{3}|arc\s+[ab]\d{3}", n)
    if vendor_id in (0x1002, 0x1022):  # AMD: RX / Pro cards are dedicated; "Radeon Graphics", 780M are not
        if re.search(r"\brx\b|radeon pro|firepro|instinct", n):
            return False
        return bool(re.search(r"radeon\(tm\) graphics|radeon graphics|vega \d|\d{3}m\b", n)) or vram < 1024**3
    if vendor_id == 0x5143:
        return True
    return vram < 1024**3


def detect() -> list[Adapter]:
    """This PC's hardware GPUs, dedicated first. [] where DXGI is not available."""
    if sys.platform != "win32":
        return []
    try:
        descs = _dxgi()
    except (OSError, AttributeError, ValueError):
        return []
    return from_descs([(d.Description, d.VendorId, (d.DeviceId, d.SubSysId, d.Revision),
                        int(d.DedicatedVideoMemory), d.Flags, _luid(d)) for d in descs])


def from_descs(rows: list[tuple]) -> list[Adapter]:
    """(name, vendor id, device key, dedicated memory, flags, luid) rows -> adapters.

    A virtual display (Virtual Display Driver, IddCx) shows up as a second copy of the GPU that
    draws it, with its own LUID: copies of one device are kept once."""
    seen: set = set()
    out: list[Adapter] = []
    for name, vendor_id, device, vram, flags, luid in rows:
        key = (vendor_id, device)
        if key in seen or not _usable(name, flags) or vendor_id == 0x1414:
            continue
        seen.add(key)
        out.append(Adapter(name.strip(), VENDORS.get(vendor_id, f"0x{vendor_id:04x}"), vram,
                           is_integrated(name, vendor_id, vram), luid))
    out.sort(key=lambda a: (a.integrated, -a.vram))
    if out:  # Windows gives High performance to the strongest GPU, Power saving to the integrated one
        out[0].high_performance = True
        out[-1].power_saving = True
    return out


_detected: list[Adapter] | None = None


def adapters(refresh: bool = False) -> list[Adapter]:
    """detect(), cached for this process (GPUs do not change while the app runs)."""
    global _detected
    if _detected is None or refresh:
        _detected = detect()
    return _detected


def hybrid(found: list[Adapter] | None = None) -> bool:
    found = adapters() if found is None else found
    return any(a.integrated for a in found) and any(not a.integrated for a in found)


def gpu_for(choice: str, found: list[Adapter] | None = None) -> Adapter | None:
    """The adapter a game with this choice runs on; None for "windows" on a hybrid PC (Windows picks)."""
    found = adapters() if found is None else found
    if not found:
        return None
    if len(found) == 1:
        return found[0]
    if choice == "windows":
        return None
    flag = "power_saving" if choice == "power" else "high_performance"
    return next((a for a in found if getattr(a, flag)), found[0])


# ------------------------------------------------------------ the registry value

class RegistryStore:
    """HKCU\\...\\UserGpuPreferences through winreg. Tests swap in a dict-backed store."""

    def get(self, name: str) -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
                value, kind = winreg.QueryValueEx(key, name)
        except OSError:
            return None
        return value if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else None

    def set(self, name: str, value: str) -> None:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete(self, name: str) -> None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


STORE = RegistryStore()


def parse(value: str | None) -> list[tuple[str, str]]:
    """"GpuPreference=2;AutoHDREnable=2097;" -> [("GpuPreference", "2"), ("AutoHDREnable", "2097")]."""
    out = []
    for part in (value or "").split(";"):
        part = part.strip()
        if part:
            key, _, val = part.partition("=")
            out.append((key.strip(), val.strip()))
    return out


def merged(value: str | None, preference: int | None) -> str:
    """value with only its GpuPreference part set to preference (removed when None)."""
    parts = [(k, v) for k, v in parse(value) if k.lower() != "gpupreference"]
    if preference is not None:
        parts.insert(0, ("GpuPreference", str(preference)))
    return "".join(f"{k}={v};" for k, v in parts)


def read(path: str | Path, store=None) -> int | None:
    """The GpuPreference Windows has for this exe (None: not set, Windows decides)."""
    store = store or STORE
    for k, v in parse(store.get(_name(path))):
        if k.lower() == "gpupreference":
            try:
                return int(v)
            except ValueError:
                return None
    return None


def _name(path: str | Path) -> str:
    return os.path.normpath(os.path.abspath(str(path)))


def write(path: str | Path, preference: int | None, store=None) -> bool:
    """Set (or remove, for None) only the GpuPreference part of the exe's value. True if it changed."""
    store = store or STORE
    name = _name(path)
    old = store.get(name)
    new = merged(old, preference)
    if (old or "") == new:
        return False
    if new:
        store.set(name, new)
    else:
        store.delete(name)
    return True


# ------------------------------------------------------------ library games

def own_exes(lib: Library) -> list[Path]:
    """LaunchPC itself: the packaged exe that is running, and the library's LaunchPC.exe."""
    out = [lib.root / "LaunchPC.exe"]
    if getattr(sys, "frozen", False):
        out.insert(0, Path(sys.executable))
    seen, result = set(), []
    for p in out:
        key = _name(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            result.append(p)
    return result


def game_exes(lib: Library, game: Game) -> list[Path]:
    """Every launch task's exe plus the exes in an Unreal project's Binaries folder, existing ones only."""
    folder = lib.folder(game)
    found = [lib.exe(game, t) for t in game.tasks]
    for pattern in UNREAL_GLOBS:
        try:
            found += [p for p in folder.glob(pattern)
                      if p.parent.parent.parent.name.lower() != "engine" and "arm64" not in p.name.lower()]
        except OSError:
            pass
    seen, out = set(), []
    for p in found:
        key = _name(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            out.append(p)
    return out


def _inside(lib: Library, path: Path) -> bool:
    try:
        Path(_name(path)).relative_to(_name(lib.root))
        return True
    except ValueError:
        return False


def apply(lib: Library, games: list[Game] | None = None, *, own: bool = True, store=None) -> list[str]:
    """Write each game's choice for its exes (and High performance for LaunchPC). Returns the
    exe paths whose value changed."""
    changed = []
    targets: list[tuple[Path, int | None]] = []
    for g in lib.games if games is None else games:
        pref = CHOICES.get(g.gpu, 2)
        targets += [(p, pref) for p in game_exes(lib, g) if _inside(lib, p)]
    if own:
        targets += [(p, 2) for p in own_exes(lib)]
    for path, pref in targets:
        try:
            if write(path, pref, store):
                changed.append(_name(path))
        except OSError:
            pass
    return changed


def apply_game(lib: Library, game_id: str, store=None) -> list[str]:
    """apply() for one game, read fresh from library.json (after an import or a program change)."""
    try:
        fresh = Library.open(lib.root)
        return apply(fresh, [fresh.get(game_id)], own=False, store=store)
    except (LibraryError, OSError):
        return []


def set_choice(lib: Library, game_id: str, choice: str, store=None) -> Game:
    """Store the game's choice ("" / "high", "power", "windows") and write it for its exes."""
    choice = (choice or "").strip().lower()
    if choice not in CHOICES:
        raise LibraryError(f"GPU choice must be one of: high, power, windows (not '{choice}').")
    choice = "" if choice == "high" else choice

    def change(g: Game) -> None:
        g.gpu = choice

    game = lib.update(game_id, change)
    apply(lib, [game], own=False, store=store)
    return game


def summary(lib: Library, game: Game, found: list[Adapter] | None = None, store=None) -> dict:
    """What the game page shows: the choice, the GPU it gives, and what Windows has for each exe."""
    found = adapters() if found is None else found
    target = gpu_for(game.gpu, found)
    exes = []
    for p in game_exes(lib, game):
        try:
            pref = read(p, store)
        except OSError:
            pref = None
        exes.append({"exe": str(p.relative_to(lib.folder(game))).replace("\\", "/"), "preference": pref})
    if target is not None:
        chip = target.name
    elif found:
        chip = "Windows decides"
    else:
        chip = ""
    return {"choice": game.gpu or "high", "label": LABELS.get(game.gpu, LABELS[""]), "chip": chip,
            "adapter": target.to_dict() if target else None, "hybrid": hybrid(found),
            "adapters": [a.to_dict() for a in found], "exes": exes}
