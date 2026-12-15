"""Read local GOG installs: games, their DLC and how to launch them.

Offline only. GOG games are DRM-free, so nothing here changes game files. Sources:
  HKLM\\SOFTWARE\\WOW6432Node\\GOG.com\\Games\\<id>   written by GOG Galaxy and offline installers
  <install folder>\\goggame-<id>.info              launch tasks, written next to every install

A GOG game counts as "yours" when it has a registry entry and a matching .info file in an
existing install folder. DLC is listed under its base game and never as a game of its own.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

REG_PATH = r"SOFTWARE\GOG.com\Games"  # 32-bit view, i.e. WOW6432Node on 64-bit Windows


class GogError(Exception):
    """Raised when a GOG game cannot be found or read."""


@dataclass(frozen=True)
class PlayTask:
    name: str
    exe: Path
    arguments: str  # raw Windows command-line text, passed through unchanged
    working_dir: Path
    primary: bool


@dataclass(frozen=True)
class GogDlc:
    game_id: str
    name: str
    installed: bool  # its goggame-<id>.info file is present in the base game folder


@dataclass(frozen=True)
class GogGame:
    game_id: str
    name: str
    install_dir: Path
    tasks: tuple[PlayTask, ...]
    dlc: tuple[GogDlc, ...] = field(default=())

    @property
    def primary_task(self) -> PlayTask | None:
        return next((t for t in self.tasks if t.primary), self.tasks[0] if self.tasks else None)

    def matches(self, query: str) -> bool:
        query = query.strip().lower()
        return query == self.game_id or query in self.name.lower()


def read_info(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def play_tasks(info: dict, install_dir: Path) -> tuple[PlayTask, ...]:
    """The runnable file tasks of a .info file. An empty workingDir means the install root."""
    tasks = []
    for task in info.get("playTasks", []):
        if task.get("type") != "FileTask" or not task.get("path"):
            continue
        working = (task.get("workingDir") or "").strip()
        tasks.append(PlayTask(
            name=task.get("name") or info.get("name", ""),
            exe=install_dir / Path(task["path"].replace("\\", "/")),
            arguments=(task.get("arguments") or "").strip(),
            working_dir=install_dir / Path(working.replace("\\", "/")) if working else install_dir,
            primary=bool(task.get("isPrimary")),
        ))
    return tuple(tasks)


def registry_entries() -> dict[str, dict[str, str]]:
    """Every GOG registry entry: {game id: {lowercase value name: value}}. Empty off Windows.

    Value names are lowercased because installers differ (`path` vs `PATH`).
    """
    try:
        import winreg
    except ImportError:
        return {}
    entries: dict[str, dict[str, str]] = {}
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0,
                              winreg.KEY_READ | winreg.KEY_WOW64_32KEY)
    except OSError:
        return {}
    with root:
        index = 0
        while True:
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            values: dict[str, str] = {}
            try:
                with winreg.OpenKey(root, sub) as key:
                    i = 0
                    while True:
                        try:
                            name, value, _ = winreg.EnumValue(key, i)
                        except OSError:
                            break
                        values[name.lower()] = str(value)
                        i += 1
            except OSError:
                continue
            entries[sub] = values
    return entries


def _ids(text: str) -> list[str]:
    return re.findall(r"\d+", text or "")


def build_games(entries: dict[str, dict[str, str]]) -> list[GogGame]:
    """Turn registry entries into games with grouped DLC. Separate from the registry for tests."""
    games: list[GogGame] = []
    for game_id, values in entries.items():
        if values.get("dependson", "").strip():
            continue  # a DLC entry; picked up under its base game below
        install_dir = Path(values.get("path", "")) if values.get("path") else None
        if install_dir is None or not install_dir.is_dir():
            continue
        info_path = install_dir / f"goggame-{game_id}.info"
        if not info_path.is_file():
            continue
        try:
            info = read_info(info_path)
        except (OSError, ValueError):
            continue
        if str(info.get("rootGameId", game_id)) != game_id:
            continue  # the .info says this is someone else's DLC

        dlc: dict[str, GogDlc] = {}
        for other in sorted(install_dir.glob("goggame-*.info")):
            if other == info_path:
                continue
            try:
                data = read_info(other)
            except (OSError, ValueError):
                continue
            dlc_id = str(data.get("gameId", ""))
            if dlc_id and dlc_id != game_id and str(data.get("rootGameId")) == game_id:
                dlc[dlc_id] = GogDlc(dlc_id, data.get("name", f"DLC {dlc_id}"), True)
        listed = set(_ids(values.get("dlc", "")))
        listed |= {i for i, v in entries.items() if v.get("dependson", "").strip() == game_id}
        for dlc_id in sorted(listed - dlc.keys()):
            name = entries.get(dlc_id, {}).get("gamename", f"DLC {dlc_id}")
            dlc[dlc_id] = GogDlc(dlc_id, name, (install_dir / f"goggame-{dlc_id}.info").is_file())

        games.append(GogGame(
            game_id=game_id,
            name=info.get("name") or values.get("gamename", f"GOG {game_id}"),
            install_dir=install_dir.resolve(),
            tasks=play_tasks(info, install_dir.resolve()),
            dlc=tuple(sorted(dlc.values(), key=lambda d: d.name.lower())),
        ))
    return sorted(games, key=lambda g: g.name.lower())


def installed_games() -> list[GogGame]:
    return build_games(registry_entries())


def find_game(query: str) -> GogGame:
    """One installed GOG game by exact game or DLC ID, or unique part of its name."""
    games = installed_games()
    exact = [g for g in games if g.game_id == query.strip()
             or any(d.game_id == query.strip() for d in g.dlc)]
    hits = exact or [g for g in games if g.matches(query)]
    if not hits:
        raise GogError(f"No installed GOG game matches '{query}'. Try `launchpc gog`.")
    if len(hits) > 1:
        names = ", ".join(f"{g.name} ({g.game_id})" for g in hits[:8])
        raise GogError(f"'{query}' matches several GOG games: {names}. Use the game ID.")
    return hits[0]


GALAXY_DLLS = ("galaxy.dll", "galaxy64.dll")


def galaxy_dlls(install_dir: Path) -> list[Path]:
    """GOG Galaxy SDK DLLs in the game folder, relative to it.

    Their presence means the game can talk to Galaxy (achievements, online play). The game
    itself still runs without Galaxy; those features are just inactive.
    """
    return sorted(p.relative_to(install_dir) for p in install_dir.rglob("*.dll")
                  if p.name.lower() in GALAXY_DLLS)


def find_task(game: GogGame, name: str | None) -> PlayTask:
    """The primary task, or the one task whose name contains `name`."""
    if not name:
        if game.primary_task is None:
            raise GogError(f"{game.name} has no play task in its .info file.")
        return game.primary_task
    hits = [t for t in game.tasks if name.strip().lower() in t.name.lower()]
    if len(hits) != 1:
        names = ", ".join(t.name for t in game.tasks) or "none"
        raise GogError(f"'{name}' matches {len(hits)} tasks of {game.name}. Tasks: {names}.")
    return hits[0]
