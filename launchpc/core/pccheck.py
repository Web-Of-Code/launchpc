r"""PC check: this PC's profile, and each game's system requirements compared with it.

Profile (read locally, offline): GPUs (core/gpu.py), CPU name and threads, RAM, Windows version,
the highest Direct3D 12 feature level (DirectX 12 or 11), the Vulkan version, and free space on
the library drive. Every PC the library has started on is kept in <library>\pcs.json under a
short hash of Windows' MachineGuid (the GUID itself is not stored), so the first start on an
unseen PC can say how the games fit it.

Requirements come from Steam's store page (game info fetch, core/gameinfo.py) and are stored on
the game: {"source", "minimum": {...}, "recommended": {...}} with os, cpu, ram, gpu, vram,
directx, storage (bytes) and notes.

Checks: RAM, VRAM and DirectX are exact. GPU and CPU are approximate: names are scored with the
small built-in tier tables below (relative gaming performance, roughly 3DMark-like), so a check
can say "about the same" but never more than that. Disk space only matters for games not in the
library yet; installed games show their size.
"""

from __future__ import annotations

import ctypes
import hashlib
import html
import json
import os
import platform
import re
import shutil
import sys
import time
from pathlib import Path

from . import gpu
from .library import Game, Library, format_size

PCS_FILE = "pcs.json"
GB = 1024**3
CLOSE = 0.85  # an approximate score within 15% below counts as "about the same"
HEADROOM = 1.5  # with only a minimum given, 1.5x of it counts as meeting the recommended level

# ------------------------------------------------------------ tier tables (approximate)

NVIDIA = {
    "gt 1030": 10, "gtx 650": 7, "gtx 650 ti": 9, "gtx 660": 15, "gtx 660 ti": 18, "gtx 670": 21,
    "gtx 680": 24, "gtx 690": 30, "gtx 750": 12, "gtx 750 ti": 14, "gtx 760": 20, "gtx 770": 25,
    "gtx 780": 31, "gtx 780 ti": 37, "gtx 950": 20, "gtx 960": 24, "gtx 970": 34, "gtx 980": 42,
    "gtx 980 ti": 55, "gtx 1050": 18, "gtx 1050 ti": 24, "gtx 1060": 40, "gtx 1070": 60,
    "gtx 1070 ti": 68, "gtx 1080": 73, "gtx 1080 ti": 96, "gtx 1630": 20, "gtx 1650": 36,
    "gtx 1650 super": 48, "gtx 1660": 53, "gtx 1660 super": 59, "gtx 1660 ti": 61, "rtx 2060": 76,
    "rtx 2060 super": 89, "rtx 2070": 91, "rtx 2070 super": 104, "rtx 2080": 110,
    "rtx 2080 super": 118, "rtx 2080 ti": 142, "rtx 3050": 63, "rtx 3060": 88, "rtx 3060 ti": 115,
    "rtx 3070": 137, "rtx 3070 ti": 146, "rtx 3080": 176, "rtx 3080 ti": 192, "rtx 3090": 197,
    "rtx 3090 ti": 217, "rtx 4060": 105, "rtx 4060 ti": 135, "rtx 4070": 178, "rtx 4070 super": 205,
    "rtx 4070 ti": 226, "rtx 4070 ti super": 245, "rtx 4080": 280, "rtx 4080 super": 285,
    "rtx 4090": 360, "rtx 5050": 95, "rtx 5060": 130, "rtx 5060 ti": 160, "rtx 5070": 225,
    "rtx 5070 ti": 300, "rtx 5080": 330, "rtx 5090": 480,
}
AMD = {
    "hd 7770": 10, "hd 7790": 12, "hd 7850": 16, "hd 7870": 20, "hd 7950": 22, "hd 7970": 25,
    "r7 260x": 12, "r7 370": 15, "r9 270": 17, "r9 270x": 18, "r9 280": 22, "r9 280x": 24,
    "r9 285": 23, "r9 290": 32, "r9 290x": 35, "r9 380": 22, "r9 380x": 25, "r9 390": 35,
    "r9 390x": 38, "r9 fury": 45, "r9 fury x": 50, "rx 460": 15, "rx 470": 32, "rx 480": 36,
    "rx 550": 9, "rx 560": 17, "rx 570": 36, "rx 580": 40, "rx 590": 44, "rx vega 56": 58,
    "rx vega 64": 66, "radeon vii": 85, "rx 5500 xt": 42, "rx 5600 xt": 68, "rx 5700": 76,
    "rx 5700 xt": 85, "rx 6400": 25, "rx 6500 xt": 35, "rx 6600": 80, "rx 6600 xt": 92,
    "rx 6650 xt": 97, "rx 6700": 105, "rx 6700 xt": 118, "rx 6750 xt": 126, "rx 6800": 150,
    "rx 6800 xt": 178, "rx 6900 xt": 190, "rx 6950 xt": 200, "rx 7600": 105, "rx 7600 xt": 108,
    "rx 7700 xt": 160, "rx 7800 xt": 195, "rx 7900 gre": 220, "rx 7900 xt": 260, "rx 7900 xtx": 300,
    "rx 9060 xt": 150, "rx 9070": 250, "rx 9070 xt": 290,
    "radeon 680m": 25, "radeon 780m": 30, "radeon 880m": 32, "radeon 890m": 38, "vega 8": 8,
    "vega 11": 10,
}
INTEL = {"arc a310": 22, "arc a380": 30, "arc a580": 70, "arc a750": 90, "arc a770": 98,
         "arc b570": 105, "arc b580": 115, "arc graphics": 25, "iris xe": 12, "uhd": 6, "hd 4000": 3,
         "hd 520": 4, "hd 620": 5, "uhd 620": 5, "uhd 630": 6, "uhd 770": 8}
LAPTOP = 0.85  # "Laptop GPU": the same chip at lower power


def _clean(text: str) -> str:
    t = html.unescape(text or "").lower()
    t = re.sub(r"\((?:tm|r)\)|[™®]", " ", t)
    t = re.sub(r"\b(nvidia|geforce|amd|ati|radeon(?!\s*(?:vii|\d{3}m))|intel|graphics card|series)\b", " ", t)
    t = t.replace("-", " ")
    return re.sub(r"\s+", " ", t).strip()


GPU_PATTERNS = [
    (re.compile(r"\b(gtx|rtx|gt)\s*(\d{3,4})\s*(ti\s*super|ti|super)?"), "nv"),
    (re.compile(r"\brx\s*(vega)\s*(56|64)\b"), "vega"),
    (re.compile(r"\brx\s*(\d{3,4})\s*(xtx|xt|gre)?"), "rx"),
    (re.compile(r"\b(r[79])\s*(\d{3}x?)\b|\b(r9)\s*(fury)\s*(x)?"), "r"),
    (re.compile(r"\bhd\s*(\d{4})\b"), "hd"),
    (re.compile(r"\barc\s*([ab]\d{3})\b"), "arc"),
    (re.compile(r"\bradeon\s*(vii|\d{3}m)\b"), "radeon"),
    (re.compile(r"(?<![\w.])(\d{3,4})\s*(ti\s*super|ti|super)?(?![\w.])"), "bare"),  # "2070/2060super/1080ti"
]


def gpu_scores(text: str) -> list[tuple[str, int]]:
    """Every GPU model named in a requirement line or adapter name, with its approximate score."""
    t = _clean(text).replace("supe r", "super")
    t = re.sub(r"(\d)(ti|super|xt|xtx|gre)\b", r"\1 \2", t)
    out: list[tuple[str, int]] = []
    used: list[tuple[int, int]] = []
    laptop = "laptop" in t or re.search(r"\bmobile\b|\bmax q\b", t)

    def add(key: str, table: dict, span) -> None:
        if key in table and not any(s <= span[0] < e for s, e in used):
            score = table[key] * (LAPTOP if laptop and table is not INTEL else 1)
            out.append((key, round(score)))
        used.append(span)

    for pattern, kind in GPU_PATTERNS:
        for m in pattern.finditer(t):
            if any(s <= m.start() < e for s, e in used):
                continue
            g = [x for x in m.groups() if x]
            suffix = lambda s: (" " + re.sub(r"\s+", " ", s)) if s else ""  # noqa: E731
            if kind == "nv":
                prefix, num, rest = m.group(1), m.group(2), m.group(3)
                key = f"{prefix} {num}{suffix(rest)}"
                if key not in NVIDIA:  # "GTX 2060" written loosely
                    key = next((k for k in (f"gtx {num}{suffix(rest)}", f"rtx {num}{suffix(rest)}") if k in NVIDIA), key)
                add(key, NVIDIA, m.span())
            elif kind == "vega":
                add(f"rx vega {m.group(2)}", AMD, m.span())
            elif kind == "rx":
                add(f"rx {m.group(1)}{suffix(m.group(2))}", AMD, m.span())
            elif kind == "r":
                key = f"{g[0]} {g[1]}" + (" x" if len(g) > 2 else "")
                add(key, AMD, m.span())
            elif kind == "hd":
                add(f"hd {m.group(1)}", AMD if m.group(1)[0] in "57" else INTEL, m.span())
            elif kind == "arc":
                add(f"arc {m.group(1)}", INTEL, m.span())
            elif kind == "radeon":
                add(m.group(1) == "vii" and "radeon vii" or f"radeon {m.group(1)}", AMD, m.span())
            elif kind == "bare":
                num, rest = m.group(1), m.group(2)
                key = next((k for k in (f"gtx {num}{suffix(rest)}", f"rtx {num}{suffix(rest)}") if k in NVIDIA), "")
                if key and int(num) >= 650:
                    add(key, NVIDIA, m.span())
    for key in ("arc graphics", "iris xe", "uhd 770", "uhd 630", "uhd 620", "uhd"):
        if key in t and not out:
            out.append((key, INTEL[key]))
            break
    return out


INTEL_GEN = {2: 40, 3: 44, 4: 50, 5: 52, 6: 56, 7: 60, 8: 66, 9: 70, 10: 74, 11: 80, 12: 95, 13: 105, 14: 108}
RYZEN_GEN = {1: 55, 2: 60, 3: 72, 4: 70, 5: 90, 6: 88, 7: 105, 8: 100, 9: 115}
TIER = {"3": 0.75, "5": 0.9, "7": 1.0, "9": 1.08}


def _mobile(suffix: str) -> float:
    s = (suffix or "").lower()
    if s.startswith("u") or s.startswith("y"):
        return 0.75
    if s.startswith("h") and not s.startswith("hx"):
        return 0.92
    return 1.0


def cpu_scores(text: str) -> list[tuple[str, int]]:
    """Every CPU model named in a requirement line or a CPU name, with an approximate score."""
    t = html.unescape(text or "").lower()
    t = re.sub(r"\((?:tm|r)\)|[™®]", " ", t)
    out: list[tuple[str, int]] = []
    for m in re.finditer(r"\bi([3579])\s*[- ]?\s*(\d{4,5})([a-z]{0,2})", t):
        tier, model, suf = m.group(1), m.group(2), m.group(3)
        gen = int(model[:2]) if len(model) == 5 else int(model[0])
        if gen in INTEL_GEN:
            out.append((f"i{tier}-{model}{suf}", round(INTEL_GEN[gen] * TIER[tier] * _mobile(suf))))
    for m in re.finditer(r"\bcore\s*ultra\s*([579])\s*[- ]?\s*(\d{3})([a-z]{0,2})", t):
        out.append((f"core ultra {m.group(1)} {m.group(2)}", round(105 * TIER[m.group(1)] * _mobile(m.group(3)))))
    for m in re.finditer(r"\bryzen\s*([3579])\s*(?:pro\s*)?(\d{4})\s*(x3d|xt|x|g|ge|hs|hx|h|u)?", t):
        tier, model, suf = m.group(1), m.group(2), m.group(3) or ""
        gen = int(model[0])
        if gen in RYZEN_GEN:
            score = RYZEN_GEN[gen] * TIER[tier] * _mobile(suf) * (1.1 if suf == "x3d" else 1)
            out.append((f"ryzen {tier} {model}{suf}", round(score)))
    for m in re.finditer(r"\bfx\s*-?\s*(\d{4})", t):
        out.append((f"fx-{m.group(1)}", 35 if m.group(1)[0] in "89" else 28))
    if not out:  # loose forms: "Intel i5 4th gen", "Core 2 Duo"
        for m in re.finditer(r"\bi([3579])\b[^,;/]*?\b(\d{1,2})(?:st|nd|rd|th)\s*gen", t):
            gen = int(m.group(2))
            if gen in INTEL_GEN:
                out.append((f"i{m.group(1)} gen {gen}", round(INTEL_GEN[gen] * TIER[m.group(1)])))
        for m in re.finditer(r"\b(core\s*2\s*(?:duo|quad)|athlon|phenom)", t):
            out.append((m.group(1), 22))
    return out


# ------------------------------------------------------------ requirements (from Steam's HTML)

FIELDS = {"os": "os", "processor": "cpu", "cpu": "cpu", "memory": "ram", "ram": "ram", "graphics": "gpu",
          "video card": "gpu", "video": "gpu", "gpu": "gpu", "directx": "directx", "storage": "storage",
          "hard drive": "storage", "hard disk space": "storage", "disk space": "storage",
          "additional notes": "notes"}


def size_bytes(text: str) -> int:
    """'8 GB RAM' / '8192 MB' / '70 GB available space' -> bytes (0 when no size is given)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb|g\b|m\b)", (text or "").lower())
    if not m:
        return 0
    value = float(m.group(1).replace(",", "."))
    unit = m.group(2)[0]
    return int(value * {"t": 1024**4, "g": GB, "m": 1024**2}[unit])


VRAM_STATED = re.compile(r"(\d+(?:\.\d+)?)\s*gb\s*(?:of\s*)?(?:vram|video|dedicated|gddr|memory)|"
                         r"vram\s*:?\s*(\d+(?:\.\d+)?)\s*gb")


def vram_bytes(text: str, notes: str = "") -> int:
    """Video memory a requirement asks for: "(6GB VRAM)", "VRAM 6 GB" (also in the notes), or
    "GTX 1060 6GB / RX 580 6GB" when every GPU named has a size (one size on one of several
    GPUs says nothing about the others)."""
    t = (text or "").lower()
    for source in (t, (notes or "").lower()):
        m = VRAM_STATED.search(source)
        if m:
            return int(float(m.group(1) or m.group(2)) * GB)
    sizes = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*gb", t) if 0 < float(x) <= 32]
    if not sizes or len(sizes) < max(1, len(gpu_scores(t))):
        return 0
    return int(min(sizes) * GB)


def parse_block(raw: str) -> dict:
    """One Steam requirements block (HTML) -> {os, cpu, ram, gpu, vram, directx, storage, notes}."""
    text = re.sub(r"(?i)<br\s*/?>|</li>", "\n", raw or "")
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    out: dict = {}
    for line in text.splitlines():
        label, sep, value = line.partition(":")
        key = FIELDS.get(label.strip().lower())
        if not sep or not key or not value.strip():
            continue
        out[key] = value.strip()[:300]
    if "ram" in out:
        out["ram"] = size_bytes(out["ram"])
    if "storage" in out:
        out["storage"] = size_bytes(out["storage"])
    if "gpu" in out or "notes" in out:
        out["vram"] = vram_bytes(out.get("gpu", ""), out.get("notes", ""))
    if "directx" in out:
        m = re.search(r"(\d{1,2})", out["directx"])
        out["directx"] = int(m.group(1)) if m and 7 <= int(m.group(1)) <= 12 else 0
    return {k: v for k, v in out.items() if v}


def parse_requirements(data) -> dict:
    """Steam's pc_requirements ({"minimum": html, "recommended": html}, or [] when none)."""
    if not isinstance(data, dict):
        return {}
    out = {}
    for level in ("minimum", "recommended"):
        block = parse_block(data.get(level, ""))
        if block:
            out[level] = block
    return out


# ------------------------------------------------------------ this PC

class _MEMSTATUS(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64)]


def ram_total() -> int:
    if sys.platform != "win32":
        return 0
    status = _MEMSTATUS()
    status.dwLength = ctypes.sizeof(status)
    return int(status.ullTotalPhys) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else 0


def _reg(path: str, name: str, hive: str = "HKLM") -> str:
    try:
        import winreg

        root = winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER
        with winreg.OpenKey(root, path) as key:
            return str(winreg.QueryValueEx(key, name)[0]).strip()
    except (OSError, ImportError):
        return ""


def cpu_name() -> str:
    return (_reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
            or platform.processor() or "Unknown CPU")


def windows_version() -> str:
    key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    build = _reg(key, "CurrentBuild") or platform.version().rsplit(".", 1)[-1]
    name = "Windows 11" if build.isdigit() and int(build) >= 22000 else "Windows 10" if build.isdigit() and int(build) >= 10240 else platform.release()
    edition = _reg(key, "DisplayVersion")
    return " ".join(x for x in (name, edition, f"(build {build})" if build else "") if x)


D3D12_LEVELS = ((0xC200, "12_2"), (0xC100, "12_1"), (0xC000, "12_0"), (0xB100, "11_1"), (0xB000, "11_0"))
IID_D3D12_DEVICE = "189819f1-1db6-4b57-be54-1821339b85f7"


def d3d12_level() -> str:
    """The highest Direct3D 12 feature level of the default adapter ("" without Direct3D 12)."""
    if sys.platform != "win32":
        return ""
    try:
        create = ctypes.WinDLL("d3d12").D3D12CreateDevice
    except (OSError, AttributeError):
        return ""
    create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(gpu._GUID), ctypes.c_void_p]
    create.restype = ctypes.c_long
    iid = gpu._GUID.parse(IID_D3D12_DEVICE)
    for value, name in D3D12_LEVELS:  # a NULL device pointer only tests support (S_FALSE = 1)
        if create(None, value, ctypes.byref(iid), None) >= 0:
            return name
    return ""


def vulkan_version() -> str:
    if sys.platform != "win32":
        return ""
    try:
        lib = ctypes.WinDLL("vulkan-1")
    except OSError:
        return ""
    try:
        version = ctypes.c_uint32()
        if lib.vkEnumerateInstanceVersion(ctypes.byref(version)) == 0:
            v = version.value
            return f"{(v >> 22) & 0x7F}.{(v >> 12) & 0x3FF}"
    except AttributeError:
        pass
    return "1.0"


def machine_id() -> str:
    guid = _reg(r"SOFTWARE\Microsoft\Cryptography", "MachineGuid") or platform.node()
    return hashlib.sha256(guid.encode("utf-8")).hexdigest()[:16]


def profile(lib: Library | None = None) -> dict:
    """This PC, read now. Everything is local; nothing goes online."""
    adapters = gpu.adapters()
    main = gpu.gpu_for("", adapters)
    level = d3d12_level()
    cpu = cpu_name()
    cpu_hits = cpu_scores(cpu)
    gpu_hits = gpu_scores(main.name) if main else []
    out = {
        "id": machine_id(), "name": os.environ.get("COMPUTERNAME", platform.node()),
        "cpu": re.sub(r"\s+", " ", cpu), "cpu_score": cpu_hits[0][1] if cpu_hits else 0,
        "threads": os.cpu_count() or 0, "ram": ram_total(),
        "gpus": [a.to_dict() for a in adapters], "gpu": main.name if main else "",
        "gpu_score": gpu_hits[0][1] if gpu_hits else 0, "vram": main.vram if main else 0,
        "feature_level": level, "directx": 12 if level else 11 if sys.platform == "win32" else 0,  # DirectX 12 games need FL 11_0+
        "vulkan": vulkan_version(), "windows": windows_version(),
        "checked": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if lib is not None:
        try:
            out["free"] = shutil.disk_usage(lib.root).free
        except OSError:
            out["free"] = 0
    return out


_profile: dict | None = None


def current(lib: Library | None = None, refresh: bool = False) -> dict:
    """profile(), cached for this process (free space is read again each time)."""
    global _profile
    if _profile is None or refresh:
        _profile = profile()
    out = dict(_profile)
    if lib is not None:
        try:
            out["free"] = shutil.disk_usage(lib.root).free
        except OSError:
            out["free"] = 0
    return out


def load_pcs(lib: Library) -> dict:
    try:
        return json.loads((lib.root / PCS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(lib: Library, prof: dict) -> bool:
    """Store this PC's profile in pcs.json. True when the library had never started on it."""
    pcs = load_pcs(lib)
    new = prof["id"] not in pcs
    entry = pcs.get(prof["id"]) or {"first_seen": prof["checked"]}
    entry.update({k: v for k, v in prof.items() if k not in ("id", "free")})
    entry["last_seen"] = prof["checked"]
    pcs[prof["id"]] = entry
    tmp = lib.root / (PCS_FILE + ".tmp")
    try:
        tmp.write_text(json.dumps(pcs, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, lib.root / PCS_FILE)
    except OSError:
        pass
    return new


# ------------------------------------------------------------ one game against this PC

RANK = {"rec": 3, "min": 2, "below": 1, "unknown": 0}
TEXT = {"rec": "Meets recommended", "min": "Meets minimum", "below": "Below minimum",
        "unknown": "No requirements"}


def _against(have: float, need_min: float, need_rec: float, *, approx: bool) -> str:
    """'rec', 'min', 'below' or 'unknown' for one item (approximate items get the CLOSE margin)."""
    if not have or not (need_min or need_rec):
        return "unknown"
    slack = CLOSE if approx else 1.0
    if need_rec and have >= need_rec * slack:
        return "rec"
    if not need_rec and have >= need_min * HEADROOM:  # only a minimum is given, and far above it
        return "rec"
    if need_min and have >= need_min * slack:
        return "min"
    if not need_min:  # only a recommended value, and we are under it
        return "min" if have >= need_rec * 0.6 else "below"
    return "below"


def _gb(value: int) -> float:
    """GB the way stores and boxes count it: 7.8 GB of usable VRAM is an 8 GB card; under 1 GB
    stays a fraction (128 MB of integrated video memory is not 0)."""
    exact = value / GB
    return max(round(exact), exact) if exact >= 0.75 else exact


def _gb_text(value: int) -> str:
    g = _gb(value)
    return f"{g:.0f} GB" if g >= 1 else f"{value // 1024**2} MB"


def _min_score(hits: list[tuple[str, int]]) -> int:
    return min(s for _, s in hits) if hits else 0


def check(lib: Library, game: Game, prof: dict) -> dict:
    """{"level", "text", "rows": [...]} for a game on the PC described by prof."""
    req = game.requirements or {}
    mn, rc = req.get("minimum") or {}, req.get("recommended") or {}
    if not mn and not rc:
        return {"level": "unknown", "text": TEXT["unknown"], "rows": [], "source": ""}
    target = gpu.gpu_for(game.gpu, [gpu.Adapter(**{k: a[k] for k in ("name", "vendor", "vram", "integrated", "luid",
                                                                     "high_performance", "power_saving")})
                                    for a in prof.get("gpus", [])])
    gpu_name = target.name if target else prof.get("gpu", "")
    gpu_vram = target.vram if target else prof.get("vram", 0)
    gpu_hits = gpu_scores(gpu_name)
    rows = []

    def row(item: str, need_min: str, need_rec: str, have: str, result: str, approx: bool = False) -> None:
        rows.append({"item": item, "minimum": need_min, "recommended": need_rec, "have": have,
                     "result": result, "approx": approx})

    # exact
    have_ram = _gb(prof.get("ram", 0))
    row("Memory", _gb_text(mn["ram"]) if mn.get("ram") else "", _gb_text(rc["ram"]) if rc.get("ram") else "",
        _gb_text(prof["ram"]) if have_ram else "?", _against(have_ram, _gb(mn.get("ram", 0)), _gb(rc.get("ram", 0)), approx=False))
    if mn.get("vram") or rc.get("vram"):
        have_vram = _gb(gpu_vram)
        row("Video memory", _gb_text(mn["vram"]) if mn.get("vram") else "",
            _gb_text(rc["vram"]) if rc.get("vram") else "", _gb_text(gpu_vram) if have_vram else "?",
            _against(have_vram, _gb(mn.get("vram", 0)), _gb(rc.get("vram", 0)), approx=False))
    if mn.get("directx") or rc.get("directx"):
        dx = prof.get("directx", 0)
        row("DirectX", f"{mn['directx']}" if mn.get("directx") else "", f"{rc['directx']}" if rc.get("directx") else "",
            f"{dx}" + (f" (feature level {prof['feature_level'].replace('_', '.')})" if prof.get("feature_level") else ""),
            _against(dx, mn.get("directx", 0), rc.get("directx", 0) or mn.get("directx", 0), approx=False))
    # approximate
    gmin, grec = _min_score(gpu_scores(mn.get("gpu", ""))), _min_score(gpu_scores(rc.get("gpu", "")))
    if mn.get("gpu") or rc.get("gpu"):
        row("Graphics", mn.get("gpu", ""), rc.get("gpu", ""), gpu_name or "?",
            _against(gpu_hits[0][1] if gpu_hits else 0, gmin, grec, approx=True), approx=True)
    cmin, crec = _min_score(cpu_scores(mn.get("cpu", ""))), _min_score(cpu_scores(rc.get("cpu", "")))
    if mn.get("cpu") or rc.get("cpu"):
        row("Processor", mn.get("cpu", ""), rc.get("cpu", ""), prof.get("cpu", "?"),
            _against(prof.get("cpu_score", 0), cmin, crec, approx=True), approx=True)
    # disk: installed games only show their size; others need the space
    need = max(mn.get("storage", 0), rc.get("storage", 0))
    if need:
        if lib.folder(game).is_dir():
            row("Storage", format_size(mn["storage"]) if mn.get("storage") else "",
                format_size(rc["storage"]) if rc.get("storage") else "", f"installed ({format_size(game.size)})", "rec")
        else:
            free = prof.get("free", 0)
            row("Storage", format_size(mn.get("storage", 0)) if mn.get("storage") else "",
                format_size(rc.get("storage", 0)) if rc.get("storage") else "", f"{format_size(free)} free",
                _against(free, mn.get("storage", 0), rc.get("storage", 0), approx=False))
    known = [r for r in rows if r["result"] != "unknown"]
    if not known:
        return {"level": "unknown", "text": "Requirements could not be compared", "rows": rows,
                "source": req.get("source", "")}
    level = min((r["result"] for r in known), key=lambda x: RANK[x])
    text = TEXT[level]
    if level == "below":
        names = [r["item"] + (" (approx.)" if r["approx"] else "") for r in known if r["result"] == "below"]
        text += ": " + ", ".join(names)
    elif any(r["approx"] for r in known if r["result"] == level):
        text += " (approx.)"
    return {"level": level, "text": text, "rows": rows, "source": req.get("source", "")}


def summary(lib: Library, prof: dict) -> dict:
    """Counts over the library: {"rec": [...names], "min": [...], "below": [...], "unknown": [...]}."""
    out: dict[str, list[str]] = {k: [] for k in RANK}
    for g in lib.games:
        out[check(lib, g, prof)["level"]].append(g.name)
    return out


def describe(prof: dict) -> str:
    """One line: 'RTX 4060 Laptop GPU (8 GB), i7-13620H, 16 GB RAM, DirectX 12, Vulkan 1.3, Windows 11 ...'."""
    cpu = re.sub(r"^\d+th Gen |Intel\(R\) |Core\(TM\) |AMD |\s+Processor$|\s+\d+-Core.*$", "", prof.get("cpu", ""))
    parts = [f"{prof['gpu']} ({_gb_text(prof.get('vram', 0))})" if prof.get("gpu") else "no GPU found", cpu.strip(),
             f"{_gb_text(prof.get('ram', 0))} RAM", f"DirectX {prof.get('directx') or '?'}"]
    if prof.get("vulkan"):
        parts.append(f"Vulkan {prof['vulkan']}")
    parts.append(prof.get("windows", ""))
    return ", ".join(p for p in parts if p)
