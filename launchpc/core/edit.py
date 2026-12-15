"""Edits the user makes by hand on a game page: the program Play starts, and the game info.

Program: any .exe inside the game folder. It becomes the primary launch task and runs from its
own folder (like a double-click). The task that was primary stays as an extra launch option,
so nothing is lost; picking an exe that already has a task just makes that task primary.

Game info: release date ("YYYY" or "YYYY-MM-DD", checked), description, genres, developers,
publishers. The store page the info came from (info_source) is kept, so "Refresh info" still
works and would replace the hand edits.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from .library import Game, Library, LibraryError, Task, rel

DESCRIPTION_MAX = 2000
LIST_MAX = 8


def set_program(lib: Library, game_id: str, exe: str | Path) -> Game:
    """Make exe (absolute, or relative to the game folder) the program Play starts."""
    game = lib.get(game_id)
    folder = lib.folder(game).resolve()
    path = Path(exe)
    path = (path if path.is_absolute() else folder / path).resolve()
    try:
        inside = path.relative_to(folder)
    except ValueError:
        raise LibraryError(f"Pick a program inside the game folder ({folder}).") from None
    if path.suffix.lower() != ".exe" or not path.is_file():
        raise LibraryError(f"{path.name} is not a program (.exe) in the game folder.")
    exe_rel = rel(inside)
    workdir = rel(inside.parent) if inside.parent != Path(".") else ""

    def change(g: Game) -> None:
        same = next((t for t in g.tasks if t.exe.lower() == exe_rel.lower()), None)
        for t in g.tasks:
            t.primary = False
        if same is not None:
            same.primary = True
            g.tasks = [same] + [t for t in g.tasks if t is not same]
        else:
            names = {t.name for t in g.tasks}
            for t in g.tasks:  # the old program keeps its own name, never the game's
                if t.name == g.name:
                    stem = Path(t.exe).stem
                    t.name = stem if stem not in names else f"{stem} ({t.exe})"
            g.tasks = [Task(g.name, exe_rel, "", workdir, True)] + g.tasks
        g.launch_task = ""

    game = lib.update(game_id, change)
    from . import gpu

    gpu.apply_game(lib, game_id)  # the new program gets the game's GPU choice
    return game


def check_date(text: str) -> str:
    """Empty, a year, or a real YYYY-MM-DD date. Other forms (14/08/2017) are refused, not guessed."""
    text = (text or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"(19[5-9]\d|20\d\d)", text):
        return text
    try:
        d = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise LibraryError("Release date: use a year (2017) or a full date (2017-08-14).") from None
    if not date(1950, 1, 1) <= d <= date(date.today().year + 5, 12, 31):
        raise LibraryError("Release date: that year looks wrong.")
    return d.isoformat()


def as_list(value) -> list[str]:
    """A comma-separated string or a list -> trimmed, unique, at most LIST_MAX entries."""
    items = value.split(",") if isinstance(value, str) else list(value or [])
    out = list(dict.fromkeys(i.strip() for i in items if str(i).strip()))
    return [str(i)[:80] for i in out[:LIST_MAX]]


def set_info(lib: Library, game_id: str, fields: dict) -> Game:
    """Write the game info fields the user edited (keys missing from fields stay as they are)."""
    changes = {}
    if "released" in fields:
        changes["released"] = check_date(fields["released"])
    if "description" in fields:
        text = re.sub(r"[ \t]+", " ", str(fields["description"] or "")).strip()
        if len(text) > DESCRIPTION_MAX:
            raise LibraryError(f"Description: at most {DESCRIPTION_MAX} characters.")
        changes["description"] = text
    for key in ("genres", "developers", "publishers"):
        if key in fields:
            changes[key] = as_list(fields[key])

    def change(g: Game) -> None:
        for key, value in changes.items():
            setattr(g, key, value)
        g.info_fetched = datetime.now().isoformat(timespec="seconds")

    return lib.update(game_id, change)


def program_path(lib: Library, game: Game) -> str:
    task = game.primary_task
    return str(lib.folder(game) / Path(task.exe)) if task else ""
