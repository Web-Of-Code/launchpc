"""Files a game folder can do without, found by rules, never by guessing.

No tool can know every file a game will open (games load data by names built at run time), so
this only names categories that are safe by what they are:

  redist    installers for runtimes and prerequisites (VC++, DirectX, .NET, PhysX, OpenAL, Unreal
            prerequisites). The library keeps one shared copy in redist\\ (`launchpc redist`).
  symbols   debug symbols (*.pdb), used only by debuggers and crash tools.
  logs      log files and crash dumps (*.log, *.dmp, *.mdmp, CrashDumps\\). Games write new ones.
  docs      manuals, read-me and licence texts (off by default: some people want them).
  webcache  GOG installer's webcache.zip (store-page images; LaunchPC reads its artwork at
            import). Off by default.

Never listed: the launch exes and their folders, Saves\\, goggame-*.info, steam_appid.txt, the
Steam API DLLs. A folder that holds a protected file is never listed whole.
Paths are relative POSIX, lower-case, as `copy_verified(exclude=...)` expects.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_DEPTH = 4   # redist folders deeper than this are left alone (they may belong to a mod or tool)

REDIST_DIRS = {"_commonredist", "commonredist", "redist", "redists", "redistributable", "redistributables",
               "__installer", "_installer", "directx", "directx9", "dxsdk", "vcredist", "vc_redist", "_redist",
               "prerequisites", "prereqs", "dotnetfx", "physx_installer"}
REDIST_FILES = re.compile(
    r"^(vc_?redist.*|vcredist.*|dxsetup|dxwebsetup.*|dotnetfx.*|ndp\d+.*|oalinst|physx.*(system|setup).*|"
    r"ue\d?prereqsetup.*|ueprereqsetup.*|xnafx\d*_redist.*|directx_?.*redist.*)\.(exe|msi)$", re.IGNORECASE)
LOG_FILES = re.compile(r"\.(log|dmp|mdmp)$", re.IGNORECASE)
LOG_DIRS = {"crashdumps", "crash dumps", "minidumps"}
DOC_FILES = re.compile(r"^(eula|license|licence|readme|read me|manual|changelog)[^/]*\.(txt|rtf|pdf|html?)$|\.pdf$",
                       re.IGNORECASE)
PROTECTED_NAMES = re.compile(r"^(goggame-\d+\.info|steam_appid\.txt|steam_api(64)?\.dll)$", re.IGNORECASE)

LABELS = {
    "redist": ("Installers and redistributables", True,
               "Setup programs for VC++, DirectX, .NET and similar. The library keeps one shared copy."),
    "symbols": ("Debug symbols (.pdb)", True, "Only used by debuggers and crash tools."),
    "logs": ("Logs and crash dumps", True, "Old log files and crash reports; the game writes new ones."),
    "docs": ("Manuals, artbooks and read-me files", False, "PDFs, documentation and licence texts."),
    "webcache": ("GOG web cache (webcache.zip)", False, "Store-page images; LaunchPC already took the artwork."),
}


@dataclass
class Category:
    id: str
    label: str
    default: bool
    about: str
    paths: list[str] = field(default_factory=list)   # relative POSIX, lower-case
    size: int = 0
    files: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix().lower()


def _dir_stats(path: Path) -> tuple[int, int, bool]:
    """(bytes, files, holds a protected file) for a folder."""
    total = count = 0
    protected = False
    for r, _, files in os.walk(path):
        for n in files:
            if PROTECTED_NAMES.match(n):
                protected = True
            try:
                total += os.path.getsize(os.path.join(r, n))
            except OSError:
                continue
            count += 1
    return total, count, protected


def scan(folder: Path, protect: list[str] | tuple[str, ...] = ()) -> list[Category]:
    """Categories found in folder. protect: relative paths (exes, working folders) to keep."""
    folder = Path(folder)
    keep = {p.lower().strip("/") for p in protect if p} | {"saves"}

    def protected(rel: str) -> bool:
        # rel itself, a parent of rel, or anything below rel is protected
        return any(rel == k or k.startswith(rel + "/") or rel.startswith(k + "/") for k in keep)

    cats = {cid: Category(cid, *LABELS[cid]) for cid in LABELS}

    def add(cid: str, rel: str, size: int, files: int = 1) -> None:
        c = cats[cid]
        c.paths.append(rel); c.size += size; c.files += files

    for root, dirs, files in os.walk(folder):
        here = Path(root)
        depth = len(here.relative_to(folder).parts)
        for d in list(dirs):
            rel = _rel(here / d, folder)
            name = d.lower()
            cid = "redist" if name in REDIST_DIRS and depth < MAX_DEPTH else "logs" if name in LOG_DIRS else None
            if cid and not protected(rel):
                size, count, has_protected = _dir_stats(here / d)
                if not has_protected and count:
                    add(cid, rel, size, count)
                    dirs.remove(d)  # counted whole; do not list its files again
            elif rel == "saves" or rel.startswith("saves/"):
                dirs.remove(d)
        for n in files:
            rel = _rel(here / n, folder)
            if protected(rel) or PROTECTED_NAMES.match(n):
                continue
            try:
                size = os.path.getsize(here / n)
            except OSError:
                continue
            if REDIST_FILES.match(n):
                add("redist", rel, size)
            elif n.lower().endswith(".pdb"):
                add("symbols", rel, size)
            elif LOG_FILES.search(n):
                add("logs", rel, size)
            elif n.lower() == "webcache.zip" and depth == 0:
                add("webcache", rel, size)
            elif DOC_FILES.search(n) and depth <= 2:
                add("docs", rel, size)
    return [c for c in cats.values() if c.files]


def exclusions(categories: list[Category], chosen: list[str]) -> set[str]:
    """The relative paths to leave out for the chosen category ids."""
    return {p for c in categories if c.id in chosen for p in c.paths}


# ---------------------------------------------------------------- slimming a library game

HOLD_DIR = ".slimmed"          # <library>\.slimmed\<game id>\<relative path>
MANIFEST = "manifest.json"


def protect_paths(game) -> list[str]:
    """A library game's launch exes and working folders, relative to its folder."""
    return [p for t in game.tasks for p in (t.exe, t.working_dir) if p]


def hold_dir(lib, game) -> Path:
    return lib.root / HOLD_DIR / game.id


def _manifest(lib, game) -> dict:
    import json

    try:
        return json.loads((hold_dir(lib, game) / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": [], "size": 0, "files": 0, "since": ""}


def _write_manifest(lib, game, data: dict) -> None:
    import json

    folder = hold_dir(lib, game)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, folder / MANIFEST)


def status(lib, game) -> dict:
    """What a game has in the holding folder: {held, size, files, since, items}."""
    m = _manifest(lib, game)
    return {"held": bool(m["items"]), "size": m["size"], "files": m["files"], "since": m.get("since", ""),
            "items": m["items"]}


def _check_closed(lib, game) -> None:
    from ..engine import launch
    from .library import LibraryError

    if launch.game_pids(lib.folder(game)):
        raise LibraryError(f"{game.name} is running. Close it first.")


def _real(folder: Path, rel: str) -> str:
    """rel (lower-case) with each part's real casing on disk, so restore() puts back exact names."""
    here, parts = folder, []
    for part in rel.split("/"):
        try:
            name = next((n for n in os.listdir(here) if n.lower() == part), part)
        except OSError:
            name = part
        parts.append(name)
        here = here / name
    return "/".join(parts)


def apply(lib, game, chosen: list[str]) -> dict:
    """Move the chosen categories' files into the holding folder (a rename: same drive).

    Nothing is deleted. The manifest lists every moved path so restore() puts each back.
    """
    import time

    from .library import LibraryError

    _check_closed(lib, game)
    folder = lib.folder(game)
    cats = scan(folder, protect_paths(game))
    paths = sorted(exclusions(cats, chosen))
    if not paths:
        return {"moved": 0, "size": 0, "files": 0}
    hold = hold_dir(lib, game)
    m = _manifest(lib, game)
    moved_size = moved_files = 0
    moved: list[str] = []
    try:
        for rel in paths:
            rel = _real(folder, rel)
            src = folder / Path(rel)
            if not src.exists():
                continue
            dst = hold / Path(rel)
            if dst.exists():
                raise LibraryError(f"{dst} is already in the holding folder. Restore or delete the held files first.")
            size, files, _ = _dir_stats(src) if src.is_dir() else (src.stat().st_size, 1, False)
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)  # a file in use raises here; what moved so far is still recorded
            moved.append(rel); moved_size += size; moved_files += files
    finally:
        if moved:
            m["items"] = sorted(set(m["items"]) | set(moved))
            m["size"] = m.get("size", 0) + moved_size
            m["files"] = m.get("files", 0) + moved_files
            m["since"] = m.get("since") or time.strftime("%Y-%m-%dT%H:%M:%S")
            _write_manifest(lib, game, m)
    return {"moved": len(moved), "size": moved_size, "files": moved_files}


def restore(lib, game) -> dict:
    """Put every held file back where it was. Files that exist again in the game are left held."""
    import shutil

    _check_closed(lib, game)
    folder, hold = lib.folder(game), hold_dir(lib, game)
    m = _manifest(lib, game)
    back, kept = [], []
    for rel in m["items"]:
        src, dst = hold / Path(rel), folder / Path(rel)
        if not src.exists():
            continue
        if dst.exists():
            kept.append(rel)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        back.append(rel)
    if kept:
        m["items"] = kept
        _write_manifest(lib, game, m)
    else:
        shutil.rmtree(hold, ignore_errors=True)
        _drop_empty_root(lib)
    return {"restored": len(back), "kept": kept}


def _drop_empty_root(lib) -> None:
    try:
        (lib.root / HOLD_DIR).rmdir()  # only succeeds when no game has anything held
    except OSError:
        pass


def empty(lib, game) -> dict:
    """Delete a game's held files for good. Only after the user confirms; cannot be undone."""
    from ..engine.gog_move import remove_tree

    hold = hold_dir(lib, game)
    m = _manifest(lib, game)
    if hold.exists():
        remove_tree(hold)
    _drop_empty_root(lib)
    return {"deleted": len(m["items"]), "size": m.get("size", 0), "files": m.get("files", 0)}
