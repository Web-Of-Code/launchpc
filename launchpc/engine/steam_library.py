"""Read the local Steam install: library folders and app manifests.

Offline only. Reads the same text files the Steam client writes:
  <Steam>/steamapps/libraryfolders.vdf
  <library>/steamapps/appmanifest_<appid>.acf

A game counts as "yours" here when the Steam client on this PC installed it, so it has a
fully installed app manifest. The AppID and installed DLC are taken from that manifest,
never from user input or the web.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

STATE_FULLY_INSTALLED = 4  # StateFlags bit set by Steam once an app is installed

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')


class LibraryError(Exception):
    """Raised when the Steam install or a game cannot be found."""


def parse_vdf(text: str) -> dict:
    """Parse Valve's text KeyValues format (.vdf / .acf) into nested dicts."""
    root: dict = {}
    stack = [root]
    key: str | None = None
    for match in _TOKEN.finditer(text):
        string, brace = match.groups()
        if brace == "{":
            if key is None:
                raise ValueError("VDF: '{' without a key")
            child: dict = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) == 1:
                raise ValueError("VDF: unbalanced '}'")
            stack.pop()
        elif key is None:
            key = string.replace("\\\\", "\\").replace('\\"', '"')
        else:
            stack[-1][key] = string.replace("\\\\", "\\").replace('\\"', '"')
            key = None
    if len(stack) != 1:
        raise ValueError("VDF: unclosed '{'")
    return root


@dataclass(frozen=True)
class Game:
    app_id: int
    name: str
    install_dir: Path
    installed: bool
    dlc_ids: tuple[int, ...] = field(default=())

    def matches(self, query: str) -> bool:
        query = query.strip().lower()
        return query == str(self.app_id) or query in self.name.lower()


def find_steam_dir() -> Path:
    """Steam's install folder, from the registry or the default location."""
    candidates: list[Path] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            candidates.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
    except OSError:
        pass
    candidates.append(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam")
    for path in candidates:
        if (path / "steamapps" / "libraryfolders.vdf").is_file():
            return path.resolve()
    raise LibraryError("Could not find a Steam install (no steamapps/libraryfolders.vdf).")


def library_dirs(steam_dir: Path) -> list[Path]:
    """Every Steam library folder listed in libraryfolders.vdf."""
    data = parse_vdf((steam_dir / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8"))
    folders = data.get("libraryfolders", {})
    paths = [Path(v["path"]) for v in folders.values() if isinstance(v, dict) and "path" in v]
    return [p for p in dict.fromkeys(paths) if (p / "steamapps").is_dir()] or [steam_dir]


def read_manifest(acf: Path) -> Game:
    state = parse_vdf(acf.read_text(encoding="utf-8")).get("AppState", {})
    depots = state.get("InstalledDepots", {})
    dlc = sorted(
        {int(d["dlcappid"]) for d in depots.values() if isinstance(d, dict) and d.get("dlcappid", "").isdigit()}
    )
    return Game(
        app_id=int(state["appid"]),
        name=state.get("name", f"App {state['appid']}"),
        install_dir=(acf.parent / "common" / state["installdir"]).resolve(),
        installed=bool(int(state.get("StateFlags", "0")) & STATE_FULLY_INSTALLED),
        dlc_ids=tuple(dlc),
    )


def installed_games(steam_dir: Path | None = None) -> list[Game]:
    """All fully installed apps that have an install folder on disk."""
    steam_dir = steam_dir or find_steam_dir()
    games: dict[int, Game] = {}
    for lib in library_dirs(steam_dir):
        for acf in sorted((lib / "steamapps").glob("appmanifest_*.acf")):
            try:
                game = read_manifest(acf)
            except (KeyError, ValueError, OSError):
                continue
            if game.installed and game.install_dir.is_dir():
                games[game.app_id] = game
    return sorted(games.values(), key=lambda g: g.name.lower())


def find_game(query: str, steam_dir: Path | None = None) -> Game:
    """One installed game by exact AppID or unique part of its name."""
    games = installed_games(steam_dir)
    exact = [g for g in games if str(g.app_id) == query.strip()]
    hits = exact or [g for g in games if g.matches(query)]
    if not hits:
        raise LibraryError(f"No installed Steam game matches '{query}'. Is it installed through Steam?")
    if len(hits) > 1:
        names = ", ".join(f"{g.name} ({g.app_id})" for g in hits[:8])
        raise LibraryError(f"'{query}' matches several games: {names}. Use the AppID.")
    return hits[0]
