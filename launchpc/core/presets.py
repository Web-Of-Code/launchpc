r"""Graphics presets: a recommended quality level per game, written for Unreal Engine games.

Level: Low, Medium, High or Ultra, from the PC check (core/pccheck.py). Steam's "recommended"
spec usually means High at 1080p, so a GPU about as fast as the recommended one gets High, a
much faster one Ultra, one only at the minimum Medium, and one below it Low. Video memory or
RAM under the requirement caps the level. Games without requirements are placed by the GPU's
tier score alone.

Unreal Engine games (a <Project>\Binaries\Win64 folder next to Engine\) read their quality from
GameUserSettings.ini, [ScalabilityGroups] sg.* = 0 (Low) .. 3 (Epic, shown as Ultra). The file
is usually %LOCALAPPDATA%\<Project or game name>\Saved\Config\Windows (UE5) or
\WindowsNoEditor (UE4); some games use Documents\My Games or their own folder. Only the sg.*
lines are changed; every other line, the encoding and the line endings are kept.

When: before the first play on each PC, that is while the game has no settings file there yet
(a game already played keeps the user's settings; the user can change the level in the game
afterwards and it is left alone), and when the user picks or reapplies a level on the game page. A game
never played has no file yet: one is created where Unreal puts it by default. If the game then
turns out to use another folder, the level is written there after the session and the created
file is removed.

Safety: the file is copied to <library>\presets\<game id>\ before each change; the first copy
on a PC is kept as that PC's original ("Restore the game's own settings"). What was applied on
this PC (absolute paths) is kept in the machine settings, never in library.json.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

from . import pccheck
from .library import Game, Library, LibraryError
from .settings import load_settings, save_settings

LEVELS = ("low", "medium", "high", "ultra")
LABELS = {"low": "Low", "medium": "Medium", "high": "High", "ultra": "Ultra"}
CHOICES = ("", "off") + LEVELS  # "" = the recommended level, "off" = leave the game's own settings
GROUPS = ("sg.ViewDistanceQuality", "sg.AntiAliasingQuality", "sg.ShadowQuality", "sg.PostProcessQuality",
          "sg.TextureQuality", "sg.EffectsQuality", "sg.FoliageQuality", "sg.ShadingQuality")
UE5_GROUPS = ("sg.GlobalIlluminationQuality", "sg.ReflectionQuality")
FILE = "GameUserSettings.ini"
SECTION = "[ScalabilityGroups]"
DIR = "presets"
KEEP = 5  # timestamped copies per game and PC


# ------------------------------------------------------------ recommendation

def _level_from_ratio(ratio: float, *, of_rec: bool) -> int:
    if of_rec:
        return 3 if ratio >= 1.6 else 2 if ratio >= 0.85 else 1
    return 3 if ratio >= 2.6 else 2 if ratio >= 1.6 else 1 if ratio >= 0.85 else 0


def recommend(lib: Library, game: Game, prof: dict) -> dict:
    """{"level": "high", "why": "..."} ("" level when the GPU is unknown)."""
    check = pccheck.check(lib, game, prof)
    rows = {r["item"]: r for r in check["rows"]}
    req = game.requirements or {}
    mn, rc = req.get("minimum") or {}, req.get("recommended") or {}
    gname = rows["Graphics"]["have"] if "Graphics" in rows else prof.get("gpu", "")
    hits = pccheck.gpu_scores(gname)
    have = hits[0][1] if hits else 0
    if not have:
        return {"level": "", "why": "The GPU is not in LaunchPC's tier table."}
    grec = pccheck._min_score(pccheck.gpu_scores(rc.get("gpu", "")))
    gmin = pccheck._min_score(pccheck.gpu_scores(mn.get("gpu", "")))
    if grec:
        level, why = _level_from_ratio(have / grec, of_rec=True), "graphics compared with the recommended GPU"
        if gmin and have < gmin * pccheck.CLOSE:
            level = 0
    elif gmin:
        level, why = _level_from_ratio(have / gmin, of_rec=False), "graphics compared with the minimum GPU"
    elif (mn.get("gpu") or rc.get("gpu")) and (int(game.year) < 2014 if game.year.isdigit()
                                                else 0 < mn.get("ram", 0) <= 4 * pccheck.GB):
        # the GPUs named are older than the tier table (GeForce 450, Radeon HD 3870): an old game
        level, why = (3, "an older game: its GPUs predate LaunchPC's tier table") if have >= 45 else \
            (2, "an older game: its GPUs predate LaunchPC's tier table")
    else:
        level = 3 if have >= 150 else 2 if have >= 85 else 1 if have >= 45 else 0
        why = "graphics tier alone (no GPU in the requirements)"
    caps = []
    for item in ("Video memory", "Memory"):
        r = rows.get(item)
        if r and r["result"] == "below":
            level, cap = 0, f"{item.lower()} below the minimum"
            caps.append(cap)
        elif r and r["result"] == "min" and r["recommended"]:
            if level > 1:
                caps.append(f"{item.lower()} below the recommended")
            level = min(level, 1)
    if caps:
        why += "; " + ", ".join(caps)
    return {"level": LEVELS[level], "why": why}


# ------------------------------------------------------------ Unreal Engine games

def unreal(lib: Library, game: Game) -> dict | None:
    """{"project", "ue5", "folder"} for an Unreal Engine game, else None."""
    folder = lib.folder(game)
    if not (folder / "Engine").is_dir():
        return None
    try:
        projects = sorted(p.parent.parent.name for p in folder.glob("*/Binaries/Win64")
                          if p.parent.parent.name.lower() != "engine")
    except OSError:
        projects = []
    if not projects:
        return None
    ue5 = (folder / "Engine" / "Binaries" / "ThirdParty" / "MsQuic").is_dir()  # MsQuic came with UE5
    return {"project": projects[0], "ue5": ue5, "folder": folder}


def _folders() -> dict[str, Path]:
    from ..engine.gog_saves import known_folder

    local = os.environ.get("LOCALAPPDATA")
    out = {"LocalAppData": Path(local) if local else known_folder("LocalAppData")}
    docs = known_folder("Documents")
    if docs:
        out["Documents"] = docs
    return {k: v for k, v in out.items() if v}


def _related(dirname: str, game: Game, project: str) -> bool:
    from .gameinfo import normalize, related

    have = normalize(dirname)
    return dirname.lower() == project.lower() or related(normalize(game.name), have)


def find_ini(lib: Library, game: Game) -> list[Path]:
    """Existing GameUserSettings.ini files of the game on this PC, newest first."""
    ue = unreal(lib, game)
    if ue is None:
        return []
    folders = _folders()
    roots: list[Path] = [ue["folder"] / ue["project"]]
    for key in ("LocalAppData",):
        base = folders.get(key)
        if base and base.is_dir():
            try:
                roots += [d for d in base.iterdir() if d.is_dir() and _related(d.name, game, ue["project"])]
            except OSError:
                pass
    docs = folders.get("Documents")
    if docs and (docs / "My Games").is_dir():
        try:
            for d in (docs / "My Games").iterdir():
                if d.is_dir() and _related(d.name, game, ue["project"]):
                    roots += [d, d / ue["project"]]
        except OSError:
            pass
    found = {}
    for root in roots:
        for p in root.glob(f"Saved/Config/*/{FILE}"):
            if p.parent.name.lower() != "crashreportclient" and p.is_file():
                found[str(p).lower()] = p
    return sorted(found.values(), key=lambda p: p.stat().st_mtime, reverse=True)


def default_ini(lib: Library, game: Game) -> Path | None:
    ue = unreal(lib, game)
    base = _folders().get("LocalAppData")
    if ue is None or base is None:
        return None
    return base / ue["project"] / "Saved" / "Config" / ("Windows" if ue["ue5"] else "WindowsNoEditor") / FILE


# ------------------------------------------------------------ the ini file

def _read(path: Path) -> tuple[str, str, str]:
    """(text, encoding, newline) of an ini, keeping a UTF-16 or UTF-8 BOM as it was."""
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        enc = "utf-16"
    elif raw.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    else:
        enc = "utf-8"
    text = raw.decode(enc, errors="replace")
    return text, enc, "\r\n" if "\r\n" in text else "\n"


def set_groups(text: str, values: dict[str, str], newline: str = "\r\n") -> str:
    """text with [ScalabilityGroups] holding values; other sections and lines untouched."""
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip().lower() == SECTION.lower()), None)
    if start is None:
        block = [SECTION] + [f"{k}={v}" for k, v in values.items()] + [""]
        out = block + lines
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
        body = lines[start + 1:end]
        left = dict(values)
        new_body = []
        for line in body:
            key = line.split("=", 1)[0].strip()
            match = next((k for k in left if k.lower() == key.lower()), None)
            if match:
                new_body.append(f"{match}={left.pop(match)}")
            else:
                new_body.append(line)
        insert = len(new_body)
        while insert > 0 and not new_body[insert - 1].strip():
            insert -= 1
        new_body[insert:insert] = [f"{k}={v}" for k, v in left.items()]
        out = lines[:start + 1] + new_body + lines[end:]
    return newline.join(out) + newline


def read_level(path: Path) -> str:
    """The level the ini holds when all its quality groups agree ("" otherwise)."""
    try:
        text = _read(path)[0]
    except OSError:
        return ""
    values = set()
    for key in GROUPS:
        m = re.search(rf"(?im)^\s*{re.escape(key)}\s*=\s*(\d+)", text)
        if m:
            values.add(int(m.group(1)))
    if len(values) != 1:
        return "custom" if values else ""
    v = values.pop()
    return LEVELS[min(v, 3)]


def _values(level: str, ue5: bool) -> dict[str, str]:
    n = str(LEVELS.index(level))
    keys = GROUPS + (UE5_GROUPS if ue5 else ())
    return {k: n for k in keys}


# ------------------------------------------------------------ apply, restore

def _machine() -> str:
    return pccheck.current()["id"]


def _state() -> dict:
    return load_settings().get("presets") or {}


def _save_state(state: dict) -> None:
    save_settings(presets=state)


def applied(game_id: str) -> dict:
    """What LaunchPC applied for a game on this PC: {"level", "path", "created", "when"} or {}."""
    return _state().get(game_id) or {}


def _backup(lib: Library, game: Game, path: Path) -> Path:
    folder = lib.root / DIR / game.id
    folder.mkdir(parents=True, exist_ok=True)
    machine = _machine()
    original = folder / f"{machine}-original.ini"
    if not original.exists():
        shutil.copy2(path, original)
    stamp = folder / f"{machine}-{time.strftime('%Y%m%d-%H%M%S')}.ini"
    shutil.copy2(path, stamp)
    old = sorted(p for p in folder.glob(f"{machine}-2*.ini"))
    for p in old[:-KEEP]:
        p.unlink(missing_ok=True)
    return stamp


def level_for(lib: Library, game: Game) -> str:
    """The level the game's choice stands for on this PC ("" when "off" or unknown)."""
    if game.preset == "off":
        return ""
    if game.preset in LEVELS:
        return game.preset
    return recommend(lib, game, pccheck.current(lib))["level"]


def apply(lib: Library, game: Game, level: str | None = None) -> dict:
    """Write the level into the game's GameUserSettings.ini (backed up first)."""
    ue = unreal(lib, game)
    if ue is None:
        raise LibraryError(f"{game.name} is not an Unreal Engine game; LaunchPC can only recommend a level.")
    level = level or level_for(lib, game)
    if level not in LEVELS:
        raise LibraryError("No level to apply (pick one, or the GPU is unknown).")
    found = find_ini(lib, game)
    created = False
    made_dir = None
    if found:
        path = found[0]
        if not os.access(path, os.W_OK):
            raise LibraryError(f"{path} is read-only; LaunchPC left it as it is.")
        _backup(lib, game, path)
        text, enc, newline = _read(path)
    else:
        path = default_ini(lib, game)
        if path is None:
            raise LibraryError("This PC's AppData folder could not be found.")
        made_dir = next((d for d in reversed([path.parent, *list(path.parent.parents)[:3]]) if not d.exists()), None)
        path.parent.mkdir(parents=True, exist_ok=True)
        text, enc, newline, created = "", "utf-8", "\r\n", True
    new = set_groups(text, _values(level, ue["ue5"]), newline)
    tmp = path.with_name(path.name + ".launchpc.tmp")
    tmp.write_text(new, encoding=enc, newline="")
    os.replace(tmp, path)
    state = _state()
    before = state.get(game.id) or {}
    state[game.id] = {"level": level, "path": str(path), "created": created or (before.get("created") and
                                                                                  before.get("path") == str(path)),
                      "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if created:
        state[game.id]["made_dir"] = str(made_dir) if made_dir else ""
    elif before.get("path") == str(path) and before.get("made_dir"):
        state[game.id]["made_dir"] = before["made_dir"]
    _save_state(state)
    return {"level": level, "path": str(path), "created": created}


def before_play(lib: Library, game: Game) -> dict | None:
    """Apply the game's level before its first play on this PC. A game that already has a
    settings file here has been played (and set up by the user): it is left alone; the game page
    can still apply a level. Quiet on any problem."""
    if game.preset == "off" or unreal(lib, game) is None or applied(game.id) or find_ini(lib, game):
        return None
    try:
        return apply(lib, game)
    except (LibraryError, OSError):
        return None


def after_play(lib: Library, game: Game) -> dict | None:
    """After a session: if the game wrote its settings somewhere other than the file LaunchPC
    created before its first play, apply the level there and remove the created file."""
    done = applied(game.id)
    if not done.get("created"):
        return None
    made = Path(done["path"])
    others = [p for p in find_ini(lib, game) if str(p).lower() != str(made).lower()]
    if not others:
        return None
    try:
        result = apply(lib, game, done["level"])
    except (LibraryError, OSError):
        return None
    _remove_created(made, done.get("made_dir", ""))
    return result


def _remove_created(path: Path, made_dir: str) -> None:
    """Delete a settings file LaunchPC created, and the folders LaunchPC made for it (up to
    made_dir) while they are empty. Folders that were there before are kept."""
    try:
        path.unlink(missing_ok=True)
        if not made_dir:
            return
        top = Path(made_dir)
        for d in path.parents:
            d.rmdir()  # only empty folders; stops at the first one with something in it
            if d == top:
                break
    except OSError:
        pass


def restore(lib: Library, game: Game) -> str:
    """Put back the settings file the game had before LaunchPC first changed it on this PC."""
    done = applied(game.id)
    if not done:
        raise LibraryError(f"LaunchPC has not changed {game.name}'s settings on this PC.")
    path = Path(done["path"])
    original = lib.root / DIR / game.id / f"{_machine()}-original.ini"
    if original.is_file():
        if path.is_file():
            _backup(lib, game, path)
        shutil.copy2(original, path)
        text = "The game's own settings are back."
    elif done.get("created"):
        _remove_created(path, done.get("made_dir", ""))
        text = "The settings file LaunchPC made was removed; the game starts with its defaults."
    else:
        raise LibraryError("No copy of the game's own settings was found.")
    state = _state()
    state.pop(game.id, None)
    _save_state(state)
    return text


def set_choice(lib: Library, game_id: str, choice: str, *, now: bool = True) -> tuple[Game, dict | None]:
    """Store "" (recommended), a level or "off"; apply it now for Unreal games."""
    choice = (choice or "").strip().lower()
    choice = "" if choice == "recommended" else choice
    if choice not in CHOICES:
        raise LibraryError("Graphics preset: recommended, low, medium, high, ultra or off.")

    def change(g: Game) -> None:
        g.preset = choice

    game = lib.update(game_id, change)
    result = None
    if now and choice != "off" and unreal(lib, game) is not None:
        result = apply(lib, game)
    return game, result


def summary(lib: Library, game: Game) -> dict:
    """What the game page shows."""
    prof = pccheck.current(lib)
    rec = recommend(lib, game, prof)
    ue = unreal(lib, game)
    found = find_ini(lib, game) if ue else []
    done = applied(game.id)
    return {"recommended": rec["level"], "why": rec["why"], "choice": game.preset or "recommended",
            "level": level_for(lib, game), "unreal": bool(ue), "ue5": bool(ue and ue["ue5"]),
            "ini": str(found[0]) if found else "", "ini_level": read_level(found[0]) if found else "",
            "default_ini": str(default_ini(lib, game) or "") if ue else "",
            "applied": done, "can_restore": bool(done)}
