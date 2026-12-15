"""Find where a game writes its saves, from folders that already exist on this PC.

Games keep saves in the user's folders (Saved Games, Documents, My Games, AppData), usually in
a folder named after the game, sometimes under the publisher's folder. This module looks one
and two levels deep in those places for folders whose name matches the game's name (or its
install folder's name) and reports each with its size, file count and newest file. Nothing is
changed. The user confirms which candidates are real save folders; confirmed ones go into
`save_table.json` (placeholder form) and are linked by `saves fresh`.

Names are compared with accents removed ("Ragnarök" matches "Ragnarok"). Also found:
  - Unreal Engine games: `<game folder>\\<Project>\\Binaries\\Win64` means the game writes to
    `%LOCALAPPDATA%\\<Project>` ("Meteorite" for Halo), matched on that exact name only.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..engine import gog_saves

TABLE = Path(__file__).with_name("save_table.json")
EDITION = re.compile(r"\b(ultimate|definitive|complete|goty|game of the year|deluxe|gold|enhanced|"
                     r"remastered|redux|edition|collection|legacy of thieves|anniversary)\b")
ROOTS = ("SavedGames", "Documents", "MyGames", "LocalAppData", "LocalLow", "RoamingAppData")
SKIP = re.compile(r"^(steam|gog\.com|gog galaxy|epic games|nvidia|amd|microsoft|packages|temp|"
                  r"unrealengine|unrealenginelauncher|crashreportclient|d3dscache|"
                  r"launchpc|"  # the app's own folder
                  r"my games|programs|google|mozilla|discord)$", re.I)


def fold(text: str) -> str:
    """text without accents: "Ragnarök" -> "Ragnarok"."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def compact(text: str) -> str:
    text = fold(text).lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", text)


def name_keys(name: str, install_dir: Path | None = None) -> set[str]:
    """Compact name variants that a save folder might be called."""
    names = {name}
    if install_dir is not None:
        names.add(install_dir.name.replace(".", " "))
    for n in list(names):
        names |= {re.sub(r"[™®©]", "", n)}
        if ":" in n:
            before, after = n.split(":", 1)
            names |= {after, before}
        names.add(EDITION.sub(" ", n.lower()))
        names.add(re.sub(r"^(marvel'?s|warhammer 40,?000|tom clancy'?s)\s*", "", n.lower()))
        names.add(re.sub(r"\bgrand theft auto\b", "gta", n.lower()))  # "GTAV Enhanced"
        names.add(re.sub(r"^ac\b", "assassins creed", n.lower()))  # "AC Black Flag" -> Assassin's Creed folders
        names.add(re.sub(r"\bee\b", "evolved edition", n.lower()))  # "Alien - Rogue Incursion EE"
    keys = {compact(n) for n in names}
    return {k for k in keys if len(k) >= 5}


def words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", re.sub(r"[™®©']", "", fold(text).lower().replace("&", " and "))))


def word_sets(name: str, install_dir: Path | None = None) -> set[frozenset[str]]:
    """Word sets of the game's name variants with at least three words. A folder whose name holds
    every word of one ("Resident Evil - biohazard@HD REMASTER" for "Resident Evil HD Remaster")
    matches; fewer words would match too much ("Resident Evil" in "Resident Evil 2")."""
    names = {name, EDITION.sub(" ", name.lower())}
    if install_dir is not None:
        names |= {install_dir.name, EDITION.sub(" ", install_dir.name.lower())}
    return {w for w in map(words, names) if len(w) >= 3}


def matches(folder_name: str, keys: set[str], sets: set[frozenset[str]] = frozenset(),
            others: frozenset[str] | set[str] = frozenset()) -> bool:
    """others: name keys of the library's other games. A folder named exactly after another game
    is that game's, even when it starts like this one ("God of War" for "God of War Ragnarok")."""
    f = compact(folder_name)
    if len(f) < 4 or (f in others and f not in keys):
        return False
    for k in keys:
        if f == k:
            return True
        if len(k) >= 8 and len(f) >= 8 and (f.startswith(k) or k.startswith(f)):
            return True
    have = words(folder_name)
    return any(s <= have for s in sets)


def roots(folders: dict[str, Path]) -> list[tuple[str, Path]]:
    out = []
    for name in ROOTS:
        if name == "MyGames":
            if "Documents" in folders:
                out.append(("Documents", folders["Documents"] / "My Games"))
        elif name in folders:
            out.append((name, folders[name]))
    return [(n, p) for n, p in out if p.is_dir()]


@dataclass(frozen=True)
class Candidate:
    path: Path
    placeholder: str
    files: int
    size: int
    newest: float
    source: str = "name"   # "name" or "unreal"


def _stats(path: Path) -> tuple[int, int, float]:
    files = size = 0
    newest = 0.0
    for root, dirs, names in os.walk(path):
        for n in names:
            try:
                st = (Path(root) / n).stat()
            except OSError:
                continue
            files += 1
            size += st.st_size
            newest = max(newest, st.st_mtime)
    return files, size, newest


_LISTINGS: dict[str, list[Path]] | None = None


@contextmanager
def shared_listings():
    """Within this block, each folder is listed once and reused (a scan over many games)."""
    global _LISTINGS
    outer, _LISTINGS = _LISTINGS, ({} if _LISTINGS is None else _LISTINGS)
    try:
        yield
    finally:
        _LISTINGS = outer


def subdirs(folder: Path) -> list[Path]:
    """Folders (and junctions to folders) in folder; [] if it cannot be read. os.scandir gives
    the folder flag with the listing, so no extra disk call per entry."""
    key = str(folder).lower()
    if _LISTINGS is not None and key in _LISTINGS:
        return _LISTINGS[key]
    try:
        with os.scandir(folder) as it:
            out = [Path(e.path) for e in it if e.is_dir()]
    except OSError:
        out = []
    if _LISTINGS is not None:
        _LISTINGS[key] = out
    return out


NOT_PROJECTS = {"engine", "binaries", "plugins", "content", "redist", "_commonredist"}


def unreal_projects(install_dir: Path | None) -> set[str]:
    """Unreal project names in a game folder (one or two levels down): each `<Project>` that has
    `Binaries\\Win64`. The game keeps its saves and settings in `%LOCALAPPDATA%\\<Project>`."""
    out: set[str] = set()
    if install_dir is None:
        return out
    for d in subdirs(install_dir):
        for p in [d] + subdirs(d):
            if p.name.lower() not in NOT_PROJECTS and (p / "Binaries" / "Win64").is_dir():
                out.add(p.name.lower())
    return out


def find(name: str, install_dir: Path | None = None,
         folders: dict[str, Path] | None = None, others: frozenset[str] | set[str] = frozenset()) -> list[Candidate]:
    """Folders that look like this game's saves. others: name keys of the library's other games."""
    folders = gog_saves.known_folders() if folders is None else folders
    keys = name_keys(name, install_dir)
    sets = word_sets(name, install_dir)
    found: dict[str, tuple[Path, str]] = {}
    projects = unreal_projects(install_dir)
    local = folders.get("LocalAppData")
    if local is not None and projects:
        for p in subdirs(local):  # listed rather than joined, so the path keeps the folder's own case
            if p.name.lower() in projects:
                found.setdefault(str(p).lower(), (p, "unreal"))
    for _, root in roots(folders):
        for d in subdirs(root):
            if SKIP.match(d.name):
                continue
            if matches(d.name, keys, sets, others):
                found.setdefault(str(d).lower(), (d, "name"))
                continue
            for d2 in subdirs(d):
                if matches(d2.name, keys, sets, others):
                    found.setdefault(str(d2).lower(), (d2, "name"))
    out = []
    for path, source in found.values():
        if install_dir is not None and gog_saves.is_inside(path, install_dir):
            continue
        target = gog_saves.junction_target(path)
        real = target if target is not None and target.exists() else path
        files, size, newest = _stats(real)
        out.append(Candidate(path, gog_saves._portable(path, folders), files, size, newest, source))
    return sorted(out, key=lambda c: str(c.path).lower())


# ---------------------------------------------------------------- confirmed table

def load_table() -> dict[str, list[str]]:
    """{"gog-<id>" / "steam-<appid>": [placeholder paths]} confirmed by the user."""
    try:
        return json.loads(TABLE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def table_paths(game_id: str) -> list[str]:
    return list(load_table().get(game_id, []))
