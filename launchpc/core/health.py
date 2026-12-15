r"""Library health: file checks per game and one report for the whole library.

File check ("manifest"): <library>\manifests\<game id>.json holds every game file's size and
blake2b hash, written when a folder is copied in (copy_verified already hashes each file) or on
demand. Saves\ and log files are left out: they change by design. "Verify files" re-reads the game
folder and reports files that are missing or changed; changed settings files (.ini, .cfg, .json,
.xml, .txt) are listed apart, because games rewrite them. New files are only counted. The last
result is stored in the manifest so the health page can show it.

Report: game folders that are missing, save folders not linked, missing runtimes, library drive
space, the backup folder (set, reachable, how old the last backup is), games without a file check
or whose last check found problems, and files held aside by "Free up space".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

from .library import Game, Library, LibraryError, format_size

DIR = "manifests"
CHUNK = 8 * 1024 * 1024
SKIP_TOP = {"saves"}
SKIP_FILE = re.compile(r"\.(log|dmp|mdmp|tmp)$", re.IGNORECASE)
SETTINGS = re.compile(r"\.(ini|cfg|json|xml|txt|conf|config|reg|dat\.bak)$", re.IGNORECASE)
LOW_SPACE = 20 * 1024 ** 3
BACKUP_OLD_DAYS = 7


class Cancelled(Exception):
    pass


def manifest_path(lib: Library, game: Game) -> Path:
    return lib.root / DIR / f"{game.id}.json"


def load(lib: Library, game: Game) -> dict | None:
    try:
        return json.loads(manifest_path(lib, game).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save(lib: Library, game: Game, data: dict) -> None:
    path = manifest_path(lib, game)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def tracked(rel: str) -> bool:
    """Whether a file (relative POSIX path) belongs in the file check."""
    first = rel.split("/", 1)[0].lower()
    return first not in SKIP_TOP and not SKIP_FILE.search(rel)


def from_copy(lib: Library, game: Game, hashes: dict) -> None:
    """Write a game's file check from the hashes copy_verified made while importing it."""
    files = {rel: v for rel, v in hashes.items() if tracked(rel)}
    save(lib, game, {"version": 1, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "import",
                     "files": files, "last": None})


def _walk(folder: Path):
    for root, dirs, files in os.walk(folder):
        rel_root = Path(root).relative_to(folder)
        if rel_root == Path("."):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_TOP]
        for name in files:
            rel = (rel_root / name).as_posix()
            if tracked(rel):
                yield rel, Path(root) / name


def _hash(path: Path, progress) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
            progress(len(chunk))
    return h.hexdigest()


def build(lib: Library, game: Game, on_bytes=None) -> dict:
    """Hash every tracked file of a game now and save it as its file check."""
    folder = lib.folder(game)
    if not folder.is_dir():
        raise LibraryError(f"The game folder {folder} is missing.")
    entries = list(_walk(folder))
    total = sum(p.stat().st_size for _, p in entries)
    done = 0

    def step(n):
        nonlocal done
        done += n
        if on_bytes:
            on_bytes("hash", done, total)

    files = {rel: [p.stat().st_size, _hash(p, step)] for rel, p in entries}
    data = {"version": 1, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "check", "files": files, "last": None}
    save(lib, game, data)
    _refresh_size(lib, game, folder)
    return {"files": len(files), "size": total}


def _refresh_size(lib: Library, game: Game, folder: Path) -> None:
    """Keep the library's size and file count in step with the folder the check just read
    (a game reinstalled into its folder would otherwise show its old numbers)."""
    from ..engine.gog_move import folder_size

    size, count = folder_size(folder)
    if (size, count) != (game.size, game.files):
        lib.update(game.id, lambda g: (setattr(g, "size", size), setattr(g, "files", count)))


def verify(lib: Library, game: Game, on_bytes=None) -> dict:
    """Compare a game's files with its file check; store and return the result."""
    data = load(lib, game)
    if not data:
        raise LibraryError(f"{game.name} has no file check yet. Create one first.")
    folder = lib.folder(game)
    if not folder.is_dir():
        raise LibraryError(f"The game folder {folder} is missing.")
    expected = data["files"]
    total = sum(v[0] for v in expected.values())
    done = 0

    def step(n):
        nonlocal done
        done += n
        if on_bytes:
            on_bytes("verify", done, total)

    missing, changed, settings = [], [], []
    for rel, (size, digest) in expected.items():
        path = folder / Path(rel)
        if not path.is_file():
            missing.append(rel)
            step(size)
            continue
        if path.stat().st_size != size or _hash(path, step) != digest:
            (settings if SETTINGS.search(rel) else changed).append(rel)
            if path.stat().st_size != size:
                step(size)
    present = {rel for rel, _ in _walk(folder)}
    extra = len(present - set(expected))
    result = {"when": time.strftime("%Y-%m-%dT%H:%M:%S"), "checked": len(expected), "missing": missing,
              "changed": changed, "settings": settings, "extra": extra, "ok": not missing and not changed}
    data["last"] = result
    save(lib, game, data)
    return result


class Job:
    """One file-check job at a time (create or verify, one or several games), with cancel."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._state = {"running": False, "kind": "", "game": "", "index": 0, "count": 0, "done": 0, "total": 0,
                       "results": [], "error": ""}

    def status(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._state))

    def cancel(self) -> dict:
        self._cancel.set()
        return {"ok": True}

    def start(self, lib: Library, kind: str, game_ids: list[str]) -> dict:
        if kind not in ("create", "verify"):
            return {"ok": False, "error": f"Unknown job {kind!r}."}
        with self._lock:
            if self._state["running"]:
                return {"ok": False, "error": "A file check is already running."}
            self._cancel.clear()
            self._state = {"running": True, "kind": kind, "game": "", "index": 0, "count": len(game_ids), "done": 0,
                           "total": 0, "results": [], "error": ""}
        threading.Thread(target=self._run, args=(lib, kind, list(game_ids)), daemon=True).start()
        return {"ok": True, "error": ""}

    def _bytes(self, phase, done, total):
        if self._cancel.is_set():
            raise Cancelled()
        with self._lock:
            self._state.update(done=done, total=total)

    def _run(self, lib: Library, kind: str, ids: list[str]) -> None:
        from ..engine import launch

        for i, gid in enumerate(ids):
            try:
                game = lib.get(gid)
            except LibraryError:
                continue
            with self._lock:
                self._state.update(game=game.name, index=i + 1, done=0, total=0)
            try:
                if launch.game_pids(lib.folder(game)):
                    raise LibraryError(f"{game.name} is running; checked files would be in use.")
                r = build(lib, game, self._bytes) if kind == "create" else verify(lib, game, self._bytes)
                entry = {"id": gid, "name": game.name, "ok": r.get("ok", True), "result": r, "error": ""}
            except Cancelled:
                with self._lock:
                    self._state.update(running=False, error="Cancelled.")
                return
            except (LibraryError, OSError) as error:
                entry = {"id": gid, "name": game.name, "ok": False, "result": None, "error": str(error)}
            with self._lock:
                self._state["results"].append(entry)
        with self._lock:
            self._state["running"] = False


# ---------------------------------------------------------------- the report

def _row(level: str, area: str, text: str, action: str = "", game: str = "") -> dict:
    return {"level": level, "area": area, "text": text, "action": action, "game": game}


def _names(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def firewall_rows(lib: Library) -> list[dict]:
    """Game exes without a firewall rule can show Windows' "allow networks" prompt (core/firewall.py)."""
    from . import firewall

    try:
        s = firewall.summary(lib)
    except firewall.FirewallError as error:
        return [_row("info", "Firewall", str(error))]
    if not s["games"]:
        return [_row("ok", "Firewall", "Every game exe has a firewall rule, so Windows will not ask about networks.")]
    names = ", ".join(s["names"][:3]) + (f" and {len(s['names']) - 3} more" if len(s["names"]) > 3 else "")
    return [_row("warn", "Firewall", f"{s['games']} game{'s' if s['games'] > 1 else ''} can still show the Windows "
                 f"network prompt ({names}): {s['exes']} exe{'s have' if s['exes'] > 1 else ' has'} no firewall rule. "
                 "Fix blocks incoming connections for them (one admin prompt).", "firewall")]


def pc_rows(lib: Library) -> list[dict]:
    """This PC and how the games fit it (core/pccheck.py)."""
    from . import pccheck

    try:
        prof = pccheck.current(lib)
    except Exception as error:  # a missing driver DLL must not break the health page
        return [_row("warn", "PC", f"This PC could not be read: {error}")]
    rows = [_row("info", "PC", "This PC: " + pccheck.describe(prof) + ".")]
    s = pccheck.summary(lib, prof)
    if s["below"]:
        rows.append(_row("warn", "PC", f"{len(s['below'])} game{'s are' if len(s['below']) > 1 else ' is'} below "
                         f"{'their' if len(s['below']) > 1 else 'its'} minimum requirements on this PC "
                         f"({_names(s['below'])}).", "open" if len(s["below"]) == 1 else "",
                         next((g.id for g in lib.games if g.name == s["below"][0]), "")))
    if s["min"]:
        rows.append(_row("info", "PC", f"{len(s['min'])} game{'s meet' if len(s['min']) > 1 else ' meets'} only the "
                         f"minimum requirements ({_names(s['min'])})."))
    if s["rec"]:
        rows.append(_row("ok", "PC", f"{len(s['rec'])} game{'s meet' if len(s['rec']) > 1 else ' meets'} the "
                         "recommended requirements."))
    if s["unknown"]:
        rows.append(_row("info", "PC", f"{len(s['unknown'])} game{'s have' if len(s['unknown']) > 1 else ' has'} no "
                         f"system requirements yet ({_names(s['unknown'])}).", "reqs-all"))
    return rows


def _save_hint(loc) -> str:
    """What to do about a save folder the startup relink (core/portable.py) could not fix."""
    from ..engine.gog_saves import junction_target

    pointed = junction_target(loc.path)
    if pointed is None:
        return "Restart the app or play the game to move it in."
    if not pointed.exists():
        return "Its old location is gone; restart the app to repoint it here."
    return (f"It points to {pointed}, outside this library, so it is left alone. "
            f"Remove that junction ({loc.path}) and restart the app to link it here.")


def report(lib: Library, *, runtimes: bool = True) -> dict:
    """Every check, worst first. level: bad, warn, ok, info."""
    from . import backup, redist, saves, slim

    rows: list[dict] = []
    unchecked: list[str] = []
    no_saves: list[str] = []
    for g in lib.games:
        folder = lib.folder(g)
        if not folder.is_dir():
            rows.append(_row("bad", "Games", f"{g.name}: the game folder is missing ({g.folder}).", "open", g.id))
            continue
        try:
            locs = saves.locations(lib, g)
        except OSError:
            locs = []
        if not locs and not g.saves_mode:
            no_saves.append(g.name)
        bad = [l for l in locs if l.status not in ("linked", "in game folder", "not created yet")]
        if bad:
            rows.append(_row("warn", "Saves", f"{g.name}: {len(bad)} save folder{'s' if len(bad) > 1 else ''} not linked "
                             f"into the library ({bad[0].status}). {_save_hint(bad[0])}", "open", g.id))
        if runtimes:
            try:
                needs, unknown = redist.check(lib, g)
            except (LibraryError, OSError):
                needs, unknown = [], []
            if needs or unknown:
                what = ", ".join([n.label for n in needs] + unknown[:2])
                rows.append(_row("warn", "Runtimes", f"{g.name}: missing on this PC: {what}.", "open", g.id))
        m = load(lib, g)
        if m is None:
            unchecked.append(g.name)
        elif m.get("last") and not m["last"]["ok"]:
            last = m["last"]
            rows.append(_row("bad", "Files", f"{g.name}: last check found {len(last['missing'])} missing and "
                             f"{len(last['changed'])} changed files.", "verify", g.id))
        held = slim.status(lib, g)
        if held["held"]:
            rows.append(_row("info", "Space", f"{g.name}: {format_size(held['size'])} held aside by Free up space.", "open", g.id))

    if no_saves:
        names = ", ".join(no_saves[:3]) + (f" and {len(no_saves) - 3} more" if len(no_saves) > 3 else "")
        rows.append(_row("info", "Saves", f"{len(no_saves)} game{'s have' if len(no_saves) > 1 else ' has'} no save "
                         f"folders recorded ({names}), so backups may miss their saves.", "saves-sweep"))
    if unchecked:
        names = ", ".join(unchecked[:3]) + (f" and {len(unchecked) - 3} more" if len(unchecked) > 3 else "")
        rows.append(_row("info", "Files", f"{len(unchecked)} game{'s' if len(unchecked) > 1 else ''} without a file check "
                         f"({names}). Creating one reads every file once.", "create-all"))
    try:
        du = shutil.disk_usage(lib.root)
        level = "bad" if du.free < LOW_SPACE / 4 else "warn" if du.free < LOW_SPACE else "ok"
        rows.append(_row(level, "Drive", f"Library drive {lib.root.drive or lib.root} has {format_size(du.free)} free of "
                         f"{format_size(du.total)}."))
    except OSError as error:
        rows.append(_row("bad", "Drive", f"Cannot read the library drive: {error}"))

    s = backup.load_settings()
    folder = s.get("backup_dir")
    if not folder:
        rows.append(_row("warn", "Backups", "No backup folder is set: saves exist only in the library.", "backups"))
    elif not Path(folder).is_dir():
        rows.append(_row("bad", "Backups", f"The backup folder {folder} is not reachable (is its drive connected?). "
                         "Backups fail until it is back.", "backups"))
    else:
        last = s.get("last_backup", "")
        try:
            age = (time.time() - time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))) / 86400 if last else None
        except ValueError:
            age = None
        if age is None:
            rows.append(_row("warn", "Backups", "No backup has been made yet.", "backups"))
        elif age > BACKUP_OLD_DAYS:
            rows.append(_row("warn", "Backups", f"The last backup is {int(age)} days old.", "backups"))
        else:
            rows.append(_row("ok", "Backups", f"Last backup {last.replace('T', ' ')[:16]} in {folder}.", "backups"))

    rows += pc_rows(lib)
    rows += firewall_rows(lib)

    order = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
    rows.sort(key=lambda r: (order[r["level"]], r["area"]))
    counts = {k: sum(1 for r in rows if r["level"] == k) for k in order}
    if not any(r["level"] in ("bad", "warn") and r["area"] in ("Games", "Saves", "Runtimes", "Files") for r in rows):
        rows.append(_row("ok", "Games", f"All {len(lib.games)} game folders, save links and runtimes look right."))
    return {"rows": rows, "counts": counts, "checked": time.strftime("%Y-%m-%dT%H:%M:%S")}
