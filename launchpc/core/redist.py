"""Visual C++ / DirectX runtimes: check a game, and keep offline installers in the library.

collect: finds Microsoft redistributable installers that games already ship (library games,
  Steam and GOG installs on this PC), keeps the newest of each kind, checks each one carries a
  valid Microsoft Authenticode signature, and copies it to <library>\\redist\\<kind>\\.
  Nothing is downloaded.
check:   `engine.runtime.check_runtimes` on a library game -> which redistributables it
  lacks on this PC, and whether the library holds an installer for each.
install: runs one bundled installer (Windows asks for admin rights). Only on the user's
  explicit request: it changes the system.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..engine import runtime
from ..engine.gog_move import NO_WINDOW, copy_verified

from .library import Game, Library, LibraryError, rel

REDIST_DIR = "redist"
INDEX = "redist.json"


@dataclass(frozen=True)
class Kind:
    key: str
    label: str              # matches engine.runtime's redistributable names
    files: re.Pattern       # installer file name
    major: int | None       # product version major for VC++ (14 = 2015-2022)
    args: tuple[str, ...]   # silent-ish install arguments
    folder: bool = False    # the whole folder is the installer (DirectX)


def _vc(key: str, year: str, major: int, arch: str) -> Kind:
    return Kind(key, f"Microsoft Visual C++ {year} Redistributable ({arch})",
                re.compile(rf"vc_?redist[._]?{arch}\.exe", re.I), major,
                ("/install", "/passive", "/norestart") if major >= 12 else ("/passive", "/norestart"))


KINDS: tuple[Kind, ...] = (
    _vc("vc2015-x64", "2015-2022", 14, "x64"), _vc("vc2015-x86", "2015-2022", 14, "x86"),
    _vc("vc2013-x64", "2013", 12, "x64"), _vc("vc2013-x86", "2013", 12, "x86"),
    _vc("vc2012-x64", "2012", 11, "x64"), _vc("vc2012-x86", "2012", 11, "x86"),
    _vc("vc2010-x64", "2010", 10, "x64"), _vc("vc2010-x86", "2010", 10, "x86"),
    Kind("dx-june2010", runtime.DX_JUNE2010, re.compile(r"dxsetup\.exe", re.I), None, ("/silent",), True),
)
BY_KEY = {k.key: k for k in KINDS}
BY_LABEL = {k.label: k for k in KINDS}


def _ps(script: str, *args: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script, *args],
                          capture_output=True, text=True, creationflags=NO_WINDOW, check=False).stdout


def file_facts(paths: list[Path]) -> dict[Path, tuple[str, str]]:
    """{path: (product version, signature signer or "")} in one PowerShell call.

    The signer is reported only when the Authenticode signature is Valid.
    """
    if not paths:
        return {}
    script = ("$input | ForEach-Object { $f = Get-Item -LiteralPath $_; $s = Get-AuthenticodeSignature -LiteralPath $_; "
              "$n = if ($s.Status -eq 'Valid') { $s.SignerCertificate.Subject } else { '' }; "
              "\"$($_)|$($f.VersionInfo.ProductVersion)|$n\" }")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         input="\n".join(str(p) for p in paths), capture_output=True, text=True,
                         creationflags=NO_WINDOW, check=False).stdout
    facts = {}
    for line in out.splitlines():
        path, _, rest = line.partition("|")
        version, _, signer = rest.partition("|")
        facts[Path(path)] = (version.strip(), signer.strip())
    return facts


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", text)[:4]) or (0,)


def _kind_for(path: Path, version: str) -> Kind | None:
    for kind in KINDS:
        if not kind.files.fullmatch(path.name):
            continue
        if kind.major is None:
            return kind
        if _version_tuple(version)[0] == kind.major:
            return kind
    return None


def search_roots(lib: Library) -> list[Path]:
    roots = [lib.folder(g) for g in lib.games]
    try:
        from ..engine import gog_library
        roots += [g.install_dir for g in gog_library.installed_games()]
        from ..engine.steam_library import find_steam_dir
        roots.append(find_steam_dir() / "steamapps" / "common" / "Steamworks Shared")
    except Exception:  # no Steam or GOG on this PC: library games only
        pass
    return [r for r in dict.fromkeys(roots) if r.is_dir()]


def find_installers(roots: list[Path], max_depth: int = 6) -> list[Path]:
    hits = []
    for root in roots:
        base = len(root.parts)
        for path in root.rglob("*.exe"):
            if len(path.parts) - base <= max_depth and any(k.files.fullmatch(path.name) for k in KINDS):
                hits.append(path)
    return hits


def load_index(lib: Library) -> dict[str, dict]:
    file = lib.root / REDIST_DIR / INDEX
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def collect(lib: Library, progress=print) -> list[str]:
    """Copy the newest signed installer of each kind into the library. Returns report lines."""
    progress("Looking for redistributable installers in game folders...")
    found = find_installers(search_roots(lib))
    facts = file_facts(found)
    best: dict[str, tuple[tuple[int, ...], Path, str]] = {}
    lines = []
    for path in found:
        version, signer = facts.get(path, ("", ""))
        kind = _kind_for(path, version)
        if kind is None:
            continue
        if "O=Microsoft Corporation" not in signer:
            lines.append(f"skipped (no valid Microsoft signature): {path}")
            continue
        if kind.folder and not any(path.parent.glob("*.cab")):
            continue
        v = _version_tuple(version)
        if kind.key not in best or v > best[kind.key][0]:
            best[kind.key] = (v, path, version)
    index = load_index(lib)
    out_root = lib.root / REDIST_DIR
    for key, (v, path, version) in sorted(best.items()):
        kind = BY_KEY[key]
        have = index.get(key)
        if have and _version_tuple(have["version"]) >= v and (lib.root / have["file"]).is_file():
            lines.append(f"{kind.label}: already have {have['version']}")
            continue
        dest = out_root / key
        if dest.exists():
            shutil.rmtree(dest)
        if kind.folder:
            copy_verified(path.parent, dest, lambda s: None)
        else:
            dest.mkdir(parents=True)
            shutil.copy2(path, dest / path.name)
        index[key] = {"label": kind.label, "version": version,
                      "file": rel((dest / path.name).relative_to(lib.root))}
        lines.append(f"{kind.label}: {version} from {path}")
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / INDEX).write_text(json.dumps(index, indent=2), encoding="utf-8")
    missing = [k.label for k in KINDS if k.key not in index]
    if missing:
        lines.append("not found on this PC: " + "; ".join(missing))
    return lines


# ---------------------------------------------------------------- check / install

@dataclass
class Need:
    label: str
    dlls: list[str]
    kind: str | None        # bundled installer key, or None
    bundled: bool


def check(lib: Library, game: Game) -> tuple[list[Need], list[str]]:
    """(missing redistributables, other missing DLLs with no known redistributable)."""
    folder = lib.folder(game)
    exes = [lib.exe(game, t) for t in game.tasks] + sorted(folder.rglob("*-Shipping.exe"))
    exes = list(dict.fromkeys(e for e in exes if e.is_file()))
    working = lib.working_dir(game, game.primary_task) if game.primary_task else None
    report = runtime.check_runtimes(exes, folder, working)
    index = load_index(lib)
    needs: dict[str, Need] = {}
    unknown = []
    for dll, label in sorted(report.missing.items()):
        if label is None:
            unknown.append(dll)
            continue
        kind = BY_LABEL.get(label)
        need = needs.setdefault(label, Need(label, [], kind.key if kind else None,
                                            bool(kind and kind.key in index)))
        need.dlls.append(dll)
    return list(needs.values()), unknown


def install(lib: Library, key: str) -> int:
    """Run a bundled installer elevated and wait. Returns its exit code (0 or 3010 = done)."""
    entry = load_index(lib).get(key)
    if not entry or key not in BY_KEY:
        raise LibraryError(f"No bundled installer for {key}. Run `launchpc redist collect`.")
    exe = lib.root / Path(entry["file"])
    if not exe.is_file():
        raise LibraryError(f"Installer missing: {exe}")
    args = ",".join("'" + a + "'" for a in BY_KEY[key].args)
    exe_text = str(exe).replace("'", "''")
    out = _ps(f"$p = Start-Process -FilePath '{exe_text}' -ArgumentList {args} -Verb RunAs -Wait -PassThru; "
              "Write-Output $p.ExitCode")
    try:
        return int(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise LibraryError("The installer did not run (UAC declined?).") from None
