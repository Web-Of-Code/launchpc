"""Runtime check: which Visual C++ / DirectX DLLs does a game need that this PC lacks?

Reads the PE import tables (normal and delay-load) of the game's start exes, follows imports
into DLLs shipped in the game folder, and looks up every other DLL the way the Windows
loader would: the exe's folder, the working folder, the system folder for the exe's
architecture (System32 or SysWOW64), the Windows folder, and WinSxS for the old side-by-side
VC++ 2005/2008 runtimes. A DLL found anywhere else in the game folder also counts as present:
engines such as Unreal load their third-party DLLs from subfolders themselves.
Report only: nothing is installed or changed.
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

VC2015 = "Microsoft Visual C++ 2015-2022 Redistributable"
DX_JUNE2010 = "DirectX End-User Runtimes (June 2010)"

# (pattern on the lowercase DLL name, redistributable that installs it)
REDISTS: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(p), r) for p, r in (
    (r"(msvcp|vcruntime|concrt|vccorlib|vcomp)140(_\d|_atomic_wait|_codecvt_ids)?\.dll", VC2015),
    (r"(msvcp|msvcr|vcomp|vccorlib)120\.dll", "Microsoft Visual C++ 2013 Redistributable"),
    (r"(msvcp|msvcr|vcomp|vccorlib)110\.dll", "Microsoft Visual C++ 2012 Redistributable"),
    (r"(msvcp|msvcr|vcomp)100\.dll", "Microsoft Visual C++ 2010 Redistributable"),
    (r"(msvcp|msvcr|vcomp|msvcm)90\.dll", "Microsoft Visual C++ 2008 Redistributable"),
    (r"(msvcp|msvcr|vcomp|msvcm)80\.dll", "Microsoft Visual C++ 2005 Redistributable"),
    (r"d3dx(9|10|11)_\d+\.dll|d3dx11d?_\d+\.dll", DX_JUNE2010),
    (r"d3dcompiler_(3[3-9]|4[0-3])\.dll", DX_JUNE2010),
    (r"xinput1_[123]\.dll", DX_JUNE2010),
    (r"xaudio2_[0-7]\.dll|x3daudio1_\d+\.dll|xapofx1_\d+\.dll", DX_JUNE2010),
    (r"physxloader\.dll|physxcore\.dll|physxcooking\.dll|physxextensions\.dll", "NVIDIA PhysX System Software (legacy)"),
    (r"openal32\.dll", "OpenAL (oalinst)"),
))

# Old VC++ runtimes live in WinSxS, not System32; folder names start with these.
SXS = {"msvcr90.dll": "microsoft.vc90.crt", "msvcp90.dll": "microsoft.vc90.crt",
       "msvcr80.dll": "microsoft.vc80.crt", "msvcp80.dll": "microsoft.vc80.crt"}

X86, X64 = 0x14C, 0x8664


class PeError(Exception):
    """Raised when a file is not a readable PE image."""


@dataclass(frozen=True)
class PeInfo:
    machine: int
    imports: tuple[str, ...]  # DLL names as written, normal + delay-load
    delayed: tuple[str, ...] = ()  # the delay-load ones: loaded only when first used


def read_imports(path: Path) -> PeInfo:
    data = path.read_bytes()
    try:
        if data[:2] != b"MZ":
            raise PeError(f"{path.name}: not an exe or DLL")
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            raise PeError(f"{path.name}: no PE header")
        machine, sections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe + 4)
        opt = pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        if magic == 0x20B:
            image_base = struct.unpack_from("<Q", data, opt + 24)[0]
            dirs = opt + 112
        elif magic == 0x10B:
            image_base = struct.unpack_from("<I", data, opt + 28)[0]
            dirs = opt + 96
        else:
            raise PeError(f"{path.name}: unknown optional header {magic:#x}")
        count = struct.unpack_from("<I", data, dirs - 4)[0]
        table = []
        for i in range(sections):
            s = opt + opt_size + 40 * i
            vsize, va, rsize, raw = struct.unpack_from("<IIII", data, s + 8)
            table.append((va, max(vsize, rsize), raw))

        def offset(rva: int) -> int | None:
            for va, size, raw in table:
                if va <= rva < va + size:
                    return rva - va + raw
            return None

        def cstr(rva: int) -> str | None:
            at = offset(rva)
            if at is None:
                return None
            end = data.find(b"\0", at, at + 260)
            return data[at:end].decode("ascii", "replace") if end > at else None

        names: list[str] = []
        delayed: list[str] = []
        if count > 1:
            rva, _ = struct.unpack_from("<II", data, dirs + 8)
            at = offset(rva) if rva else None
            while at is not None and at + 20 <= len(data):
                name_rva = struct.unpack_from("<I", data, at + 12)[0]
                if not name_rva:
                    break
                if (name := cstr(name_rva)):
                    names.append(name)
                at += 20
        if count > 13:
            rva, _ = struct.unpack_from("<II", data, dirs + 13 * 8)
            at = offset(rva) if rva else None
            while at is not None and at + 32 <= len(data):
                attrs, name_rva = struct.unpack_from("<II", data, at)
                if not name_rva:
                    break
                if not attrs & 1:  # very old linkers store a VA instead of an RVA
                    name_rva -= image_base
                if (name := cstr(name_rva)):
                    names.append(name)
                    delayed.append(name)
                at += 32
    except struct.error as error:
        raise PeError(f"{path.name}: truncated PE ({error})") from None
    return PeInfo(machine, tuple(dict.fromkeys(names)), tuple(dict.fromkeys(delayed)))


def _windows() -> Path:
    return Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")


def system_dirs(machine: int) -> list[Path]:
    win = _windows()
    if machine == X86 and (win / "SysWOW64").is_dir():
        return [win / "SysWOW64", win]
    native = win / "Sysnative"  # seen only by 32-bit processes; the real System32
    return [native if native.is_dir() else win / "System32", win]


def _in_sxs(dll: str, machine: int) -> bool:
    prefix = SXS.get(dll)
    if not prefix:
        return False
    arch = "x86" if machine == X86 else "amd64"
    sxs = _windows() / "WinSxS"
    try:
        return any((d / dll).is_file() for d in sxs.glob(f"{arch}_{prefix}_*"))
    except OSError:
        return False


def _bits(path: Path | None) -> int | None:
    """Machine type of a DLL, or None when there is no file or it cannot be read."""
    if path is None:
        return -1
    try:
        return read_imports(path).machine
    except (PeError, OSError):
        return None


def redist_for(dll: str) -> str | None:
    low = dll.lower()
    return next((r for p, r in REDISTS if p.fullmatch(low)), None)


@dataclass
class RuntimeReport:
    scanned: list[Path] = field(default_factory=list)       # exes and game DLLs read
    missing: dict[str, str | None] = field(default_factory=dict)  # dll -> redist (None: unknown)
    optional: set[str] = field(default_factory=set)  # missing, unknown, delay-loaded only
    arch: dict[Path, str] = field(default_factory=dict)
    unreadable: list[str] = field(default_factory=list)

    def lines(self, root: Path) -> list[str]:
        def rel(p: Path) -> str:
            try:
                return str(p.relative_to(root))
            except ValueError:
                return str(p)

        out = [f"Runtimes:       scanned {', '.join(f'{rel(p)} ({self.arch[p]})' for p in self.scanned if p.suffix.lower() == '.exe') or 'nothing'}"
               f" + {sum(p.suffix.lower() == '.dll' for p in self.scanned)} game DLLs"]
        if not self.scanned:
            return ["Runtimes:       no game exe found to scan"]
        if not self.missing:
            out.append("                every Visual C++ / DirectX / system DLL it needs is present")
        need: dict[str, list[str]] = {}
        for dll, redist in sorted(self.missing.items()):
            need.setdefault(redist or "", []).append(dll)
        if self.optional:
            out.append(f"                not shipped, delay-loaded only (an optional feature, "
                       f"usually harmless): {', '.join(sorted(self.optional))}")
        for redist, dlls in sorted(need.items(), key=lambda kv: kv[0] == ""):
            if redist:
                out.append(f"  MISSING {', '.join(dlls)}  -> install {redist}")
            else:
                out.append(f"  MISSING {', '.join(dlls)}  (not from a known redistributable)")
        for problem in self.unreadable:
            out.append(f"  could not read {problem}")
        return out


def check_runtimes(exes: list[Path], game_dir: Path, working_dir: Path | None = None,
                   max_files: int = 200) -> RuntimeReport:
    """Follow imports from each exe through game-folder DLLs; collect DLLs found nowhere."""
    report = RuntimeReport()
    seen: set[Path] = set()
    shipped: dict[str, Path] = {}
    for dll in game_dir.rglob("*.dll"):
        shipped.setdefault(dll.name.lower(), dll)
    for exe in exes:
        if not exe.is_file():
            continue
        try:
            info = read_imports(exe)
        except (PeError, OSError) as error:
            report.unreadable.append(str(error))
            continue
        machine = info.machine
        report.arch[exe] = {X86: "x86", X64: "x64"}.get(machine, f"machine {machine:#x}")
        local = [exe.parent] + ([working_dir] if working_dir and working_dir != exe.parent else [])
        system = system_dirs(machine)
        queue: list[tuple[Path, PeInfo]] = [(exe, info)]
        while queue and len(seen) < max_files:
            path, pe = queue.pop()
            if path in seen:
                continue
            seen.add(path)
            report.scanned.append(path)
            for name in pe.imports:
                low = name.lower()
                if low.startswith(("api-ms-win-", "ext-ms-")):
                    continue  # API sets, resolved by the loader itself
                hit = next((d / name for d in local if (d / name).is_file()), None)
                if hit is None and _bits(shipped.get(low)) in (None, machine):
                    hit = shipped.get(low)
                if hit is not None:
                    if hit.resolve().is_relative_to(game_dir.resolve()) and hit not in seen:
                        try:
                            queue.append((hit, read_imports(hit)))
                        except (PeError, OSError) as error:
                            report.unreadable.append(str(error))
                    continue
                if any((d / name).is_file() for d in system) or _in_sxs(low, machine):
                    continue
                redist = redist_for(low)
                if redist and redist.startswith("Microsoft Visual C++"):
                    redist += " (x86)" if machine == X86 else " (x64)"  # one install per architecture
                if redist is None and name in pe.delayed:
                    report.optional.add(low)
                else:
                    report.missing[low] = redist
    report.optional -= report.missing.keys()
    return report


def game_targets(game) -> tuple[list[Path], Path | None]:
    """Exes to scan for a Steam or GOG game, and the working folder of its main task.

    GOG: every play-task exe. Steam: the best-guess exe. Both: Unreal `*-Shipping.exe` files,
    since the root exe of an Unreal game is often only a stub that starts them.
    """
    from .gog_library import GogGame
    from .launch import pick_exe

    working = None
    if isinstance(game, GogGame):
        exes = [t.exe for t in game.tasks]
        working = game.primary_task.working_dir if game.primary_task else None
    else:
        exes = [e for e in [pick_exe(game.install_dir)] if e]
    exes += sorted(game.install_dir.rglob("*-Shipping.exe"))
    return list(dict.fromkeys(e for e in exes if e.is_file())), working


def report_game(game) -> list[str]:
    exes, working = game_targets(game)
    return check_runtimes(exes, game.install_dir, working).lines(game.install_dir)
