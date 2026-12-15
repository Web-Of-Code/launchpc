"""Save-folder sweep: candidate save folders for every game that has none recorded.

Sources, per game:
  wiki         PCGamingWiki's "Save game data location" (Windows rows), read through the public
               MediaWiki API (no account, no key). The page is found by the game's Steam App ID
               or GOG ID (from its game info), else by exact name. Placeholders such as
               {{p|localappdata}} or {{p|game}} are expanded for this PC; a path is cut before
               {{p|uid}} (the user ID folder), file patterns become their folder. Only folders
               that exist here are offered, and they start ticked.
  name         folders on this PC named after the game (savefind.find), unticked.
  game folder  save-like folders inside the game folder ("Saves", "SaveGames"...), unticked.
  not created  wiki locations the game has not made yet (never played): unticked; ticking one
               links it now, so the first save already lands in the library.

Nothing changes until `record` is called with the folders the user ticked. Folders outside the
game folder are then linked into the library (moved, with a junction left behind); folders
inside it are recorded as {installdir}/... so backups include them.

A game marked `saves_mode` "game_folder" or "none" is left out of the sweep.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from ..engine import gog_saves
from . import gameinfo, savefind, saves
from .library import Game, Library

API = "https://www.pcgamingwiki.com/w/api.php?"
REDIRECT = {"steam": "https://www.pcgamingwiki.com/api/appid.php?appid={}",
            "gog": "https://www.pcgamingwiki.com/api/gog.php?page={}"}
MODES = ("", "game_folder", "none")
GAME_SAVE_DIRS = re.compile(r"^(saves?|savegames?|save ?data|saved ?games?|savedata|profiles?|userdata|"
                            r"players?|gamesaves?)$", re.I)
GENERIC = {"my games", "saved games", "documents", "appdata", "local", "roaming", "locallow"}
# {{p|...}} placeholder -> known folder name (gog_saves.known_folders keys).
WIKI_FOLDERS = {
    "userprofile": "Profile", "userprofile\\documents": "Documents", "userprofile\\saved games": "SavedGames",
    "appdata": "RoamingAppData", "localappdata": "LocalAppData",
    "userprofile\\appdata\\locallow": "LocalLow",
}


@dataclass
class Found:
    path: str
    source: str        # "wiki", "name", "game folder"
    files: int
    size: int
    newest: float
    tick: bool
    inside: bool       # inside the game folder (recorded, not moved)


# ---------------------------------------------------------------- PCGamingWiki

def final_url(url: str) -> str | None:
    """Where a PCGamingWiki redirect lands, or None when it lands nowhere. Raises Offline."""
    request = urllib.request.Request(url, headers={"User-Agent": gameinfo.USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=gameinfo.TIMEOUT) as response:
            return response.geturl()
    except urllib.error.HTTPError as error:
        if error.code in (400, 404, 410):
            return None
        raise gameinfo.Offline(f"PCGamingWiki answered {error.code}.") from error
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
        raise gameinfo.Offline("No internet connection, or PCGamingWiki did not answer.") from error


def page_title(game: Game) -> str:
    """The PCGamingWiki page for a game: by Steam/GOG ID, else by exact name. "" when none."""
    source = gameinfo.source_for(game)
    store, _, ident = source.partition(":")
    if store in REDIRECT and ident.isdigit():
        url = final_url(REDIRECT[store].format(ident))
        if url and "/wiki/" in url:
            return urllib.parse.unquote(url.split("/wiki/", 1)[1]).replace("_", " ")
    data = gameinfo.http_json(API + urllib.parse.urlencode(
        {"action": "opensearch", "search": gameinfo.search_term(game.name), "limit": 5, "format": "json"}))
    titles = data[1] if isinstance(data, list) and len(data) > 1 else []
    want = {gameinfo.normalize(game.name), gameinfo.core_name(game.name)}
    return next((t for t in titles if gameinfo.normalize(t) in want or gameinfo.core_name(t) in want), "")


def wikitext(title: str) -> str:
    data = gameinfo.http_json(API + urllib.parse.urlencode(
        {"action": "parse", "page": title, "prop": "wikitext", "redirects": 1, "format": "json"}))
    return ((data or {}).get("parse") or {}).get("wikitext", {}).get("*", "")


def _template_args(text: str, start: int) -> tuple[list[str], int]:
    """Top-level |-separated arguments of the {{...}} starting at text[start]; and its end."""
    depth, i, args, cur = 0, start, [], []
    while i < len(text):
        two = text[i:i + 2]
        if two == "{{":
            depth += 1
            if depth > 1:
                cur.append(two)
            i += 2
            continue
        if two == "}}":
            depth -= 1
            if depth == 0:
                args.append("".join(cur))
                return args, i + 2
            cur.append(two)
            i += 2
            continue
        if text[i] == "|" and depth == 1:
            args.append("".join(cur))
            cur = []
        else:
            cur.append(text[i])
        i += 1
    return args, len(text)


def windows_save_paths(text: str) -> list[str]:
    """Raw paths from {{Game data/saves|Windows|...}} rows."""
    out = []
    for m in re.finditer(r"\{\{\s*Game data/saves\s*\|", text, re.I):
        args, _ = _template_args(text, m.start())
        if len(args) >= 3 and args[1].strip().lower() == "windows":
            out += [a.strip() for a in args[2:] if a.strip()]
    return out


def expand(raw: str, install_dir: Path, folders: dict[str, Path]) -> Path | None:
    """A wiki save path as a folder on this PC, or None (registry, other users, unknown)."""
    text = re.split(r"\{\{\s*p\s*\|\s*uid\s*\}\}", raw, maxsplit=1, flags=re.I)[0]
    failed = False

    def swap(m: re.Match) -> str:
        nonlocal failed
        key = m.group(1).strip().lower().replace("/", "\\")
        if key == "game":
            return str(install_dir)
        if key == "programdata":
            return os.environ.get("ProgramData", r"C:\ProgramData")
        if key == "public":
            return os.environ.get("PUBLIC", r"C:\Users\Public")
        name = WIKI_FOLDERS.get(key)
        if name and name in folders:
            return str(folders[name])
        failed = True
        return ""

    text = re.sub(r"\{\{\s*p\s*\|([^}]*)\}\}", swap, text, flags=re.I)
    if failed or "{{" in text or "<" in text or not text.strip():
        return None
    parts = [p for p in re.split(r"[\\/]+", text.strip()) if p]

    def build(ps: list[str]) -> Path:
        return Path(ps[0] + "\\", *ps[1:])

    while len(parts) > 2 and (any(c in parts[-1] for c in "*?")
                              or re.search(r"\.[A-Za-z0-9]{1,6}$", parts[-1]) and not build(parts).is_dir()):
        parts.pop()  # a file name or pattern: keep its folder
    if len(parts) < 2 or any(c in "".join(parts) for c in "*?"):
        return None
    path = build(parts)
    return path if path.is_absolute() else None


def collapse(paths: list[Path], folders: dict[str, Path]) -> list[Path]:
    """Several folders of one game under one game folder -> that folder (one link, not three)."""
    if len(paths) < 2:
        return paths
    try:
        common = Path(os.path.commonpath([str(p) for p in paths]))
    except ValueError:
        return paths
    roots = list(folders.values())
    if any(common == r for r in roots) or common.name.lower() in GENERIC or len(common.parts) < 3:
        return paths
    if not any(gog_saves.is_inside(common, r) for r in roots):
        return paths
    return [common]


def wiki_folders(game: Game, install_dir: Path, folders: dict[str, Path]) -> tuple[str, list[Path]]:
    title = page_title(game)
    if not title:
        return "", []
    found = []
    for raw in windows_save_paths(wikitext(title)):
        path = expand(raw, install_dir, folders)
        if path is not None and path not in found:
            found.append(path)
    outside = [p for p in found if not gog_saves.is_inside(p, install_dir)]
    inside = [p for p in found if gog_saves.is_inside(p, install_dir)]
    return title, collapse(outside, folders) + inside


# ---------------------------------------------------------------- sweep

def needs_sweep(lib: Library, game: Game) -> bool:
    if game.saves_mode in ("game_folder", "none"):
        return False
    try:
        return not saves.locations(lib, game)
    except OSError:
        return False


def game_folder_dirs(install_dir: Path) -> list[Path]:
    """Save-like folders up to two levels inside the game folder (not LaunchPC's own Saves\\)."""
    out = []
    try:
        level1 = [p for p in install_dir.iterdir() if p.is_dir()]
    except OSError:
        return out
    for d in level1:
        if d.name.lower() == gog_saves.SAVES_DIR.lower():
            continue
        if GAME_SAVE_DIRS.match(d.name):
            out.append(d)
            continue
        try:
            out += [d2 for d2 in d.iterdir() if d2.is_dir() and GAME_SAVE_DIRS.match(d2.name)]
        except OSError:
            continue
    return out


APPID_FILES = ("steam_appid.txt",)


def steam_app_ids(game: Game, install_dir: Path | None = None) -> list[str]:
    """Steam App IDs for a game: from its store info, then from steam_appid.txt in the game folder."""
    ids: list[str] = []
    store, _, ident = gameinfo.source_for(game).partition(":")
    if store == "steam" and ident.isdigit():
        ids.append(ident)
    if install_dir is not None:
        for name in APPID_FILES:
            try:
                text = (install_dir / name).read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            first = text.split()[0] if text else ""
            if first.isdigit() and first not in ids:
                ids.append(first)
    return ids


def _found(path: Path, source: str, tick: bool, install_dir: Path) -> Found:
    target = gog_saves.junction_target(path)
    files, size, newest = savefind._stats(target if target is not None and target.exists() else path)
    return Found(str(path), source, files, size, newest, tick, gog_saves.is_inside(path, install_dir))


def candidates(lib: Library, game: Game, *, online: bool = True,
               folders: dict[str, Path] | None = None) -> dict:
    """{"wiki": page title, "found": [Found as dict], "offline": bool} for one game."""
    folders = gog_saves.known_folders() if folders is None else folders
    install = lib.folder(game)
    found: dict[str, Found] = {}
    title, offline = "", False
    if online:
        try:
            title, paths = wiki_folders(game, install, folders)
            for p in paths:
                if p.is_dir():
                    found.setdefault(str(p).lower(), _found(p, "wiki", True, install))
                else:  # the game makes it on first play; linking it now sends those saves to the library
                    found.setdefault(str(p).lower(), Found(str(p), "wiki, not created yet", 0, 0, 0.0, False,
                                                           gog_saves.is_inside(p, install)))
        except gameinfo.Offline:
            offline = True
    others = set().union(*(savefind.name_keys(o.name, lib.folder(o)) for o in lib.games if o.id != game.id))
    for c in savefind.find(game.name, install, folders, others):
        if not any(gog_saves.is_inside(c.path, Path(f.path)) or gog_saves.is_inside(Path(f.path), c.path)
                   for f in found.values() if f.source == "wiki"):
            label, tick = {"unreal": ("Unreal project", True)}.get(c.source, ("name", False))
            found.setdefault(str(c.path).lower(), Found(str(c.path), label, c.files, c.size, c.newest, tick, False))
    for d in game_folder_dirs(install):
        found.setdefault(str(d).lower(), _found(d, "game folder", False, install))
    return {"wiki": title, "found": [asdict(f) for f in found.values()], "offline": offline}


def record(lib: Library, game: Game, paths: list[str], progress=lambda s: None) -> list[str]:
    """Record ticked folders: outside the game folder -> linked into the library; inside ->
    stored as {installdir}/... Returns one line per folder."""
    install = lib.folder(game)
    gog = saves.as_gog_game(lib, game)
    inside = []
    for raw in paths:
        p = Path(os.path.normpath(raw))
        if gog_saves.is_inside(p, install):
            inside.append("{installdir}/" + os.path.relpath(p, install).replace("\\", "/"))
        else:
            gog_saves.add_custom(gog, p)
    if inside:
        gog_saves._store_custom(install, gog_saves.custom_paths(install) + inside)
    return saves.link_all(lib, lib.get(game.id), progress=progress)


def set_mode(lib: Library, game_id: str, mode: str) -> Game:
    if mode not in MODES:
        raise ValueError(f"Unknown saves mode '{mode}'.")
    return lib.update(game_id, lambda g: setattr(g, "saves_mode", mode))
