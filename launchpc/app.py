"""The LaunchPC window: a cover grid, a detail view per game and a Play button.

A pywebview window (Edge WebView2 on Windows) shows `ui/index.html`, passed in as a string so
no local web server runs. Artwork goes to the page as data: URIs read from the library's
`art\\` folder. Nothing here touches the network.

The page calls the `Api` methods below through `window.pywebview.api`.
"""

from __future__ import annotations

import base64
import json
import os
import mimetypes
import threading
import time
from pathlib import Path

import shutil

from .core import art, backup, gameinfo, history, importer, play, portable, redist, saves
from .core.library import LIBRARY_FILE, Game, Library, LibraryError, default_root, format_playtime, format_size

UI_FILE = Path(__file__).with_name("ui") / "index.html"
ASSETS = Path(__file__).with_name("assets")
ICON = ASSETS / "LaunchPC.ico"
STORE_NAMES = {"gog": "GOG", "steam": "Steam", "local": "Local"}
ART_KINDS = ("cover", "hero", "logo", "header")


def data_uri(path: Path) -> str:
    if not path.is_file():
        return ""
    kind = {".webp": "image/webp", ".png": "image/png", ".gif": "image/gif", ".bmp": "image/bmp"}.get(
        path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return f"data:{kind};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def last_played_text(stamp: str) -> str:
    if not stamp:
        return "Never"
    try:
        then = time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return stamp
    days = int((time.time() - then) // 86400)
    if days == 0 and time.strftime("%Y-%m-%d") == stamp[:10]:
        return "Today " + stamp[11:16]
    if days <= 1:
        return "Yesterday " + stamp[11:16]
    if days < 7:
        return f"{days} days ago"
    return stamp[:10]


class Api:
    """Methods the page calls. Every method returns plain JSON-able data."""

    def __init__(self, root: Path | None = None, couch: bool = False):
        self._root = Path(root or default_root())
        self._couch = couch
        self._fullscreen = couch  # the window starts full screen in Couch mode (--couch)
        self._placement = None  # the window's size and state before full screen (winctl.placement)
        self._job = importer.ImportJob()
        from .core import health

        self._files = health.Job()
        self._tray = None  # tray.TrayIcon while a game runs
        self._poller = None  # xinput.Poller once the window is up
        self._frozen: set[str] = set()  # game ids frozen from the Quick menu
        self._hub_open = False
        self._cached: tuple[int, Library] | None = None  # (library.json mtime, parsed library)
        self._lock = threading.Lock()
        self._lib_lock = threading.Lock()  # guards _cached only
        self._sessions: dict[str, dict] = {}  # game id -> {"seconds", "running", "error"}
        self._art_cache: dict[str, dict[str, str]] = {}
        self._startup: dict = {"done": False, "notes": [], "moved": "", "pc": {}, "firewall": ""}
        self._reqs: dict = {"running": False}  # library-wide system requirements fetch
        self._backup: dict = {"running": False, "text": "", "error": ""}
        self._info: dict[str, dict] = {}  # game id -> last online info fetch (gameinfo.fetch)
        self._info_all: dict = {"running": False}
        self._info_done = 0  # bumped after each finished fetch, so the page reloads covers
        self._auto_info: set[str] = set()  # games already auto-fetched after being added
        self._sweep: dict = {"running": False}  # save-folder sweep over every game
        threading.Thread(target=self._relink, daemon=True).start()

    def _relink(self) -> None:
        """Point save folders at this library for this drive letter and Windows user."""
        try:
            from .core import shortcut
            shortcut.ensure()  # Start Menu entry for the packaged exe (to pin it)
        except OSError:
            pass
        try:
            lib = self._lib()
            moved = portable.moved_notice(lib)
            notes = [] if moved else portable.relink(lib, progress=lambda s: None)
            try:
                from .core import vdisplay

                vdisplay.restore_leftover(lib)  # displays a crash left off during a game
            except Exception:
                pass
            out = [{"level": n.level, "game": n.game, "text": n.text} for n in notes if n.level != "ok"]
        except Exception as error:
            moved, out = "", [{"level": "warn", "game": "", "text": f"Save check failed: {error}"}]
        try:  # exe paths change with the drive letter: write each game's GPU choice again
            from .core import gpu

            if not moved:  # an old copy left behind by "move library" is not set up again
                gpu.apply(self._lib())
        except Exception as error:
            out.append({"level": "warn", "game": "", "text": f"GPU preference not set: {error}"})
        try:  # any game exe without a firewall rule (new game, update, moved library): one batch
            from .core import firewall

            fw = "" if moved else firewall.ensure(self._lib())
        except Exception as error:
            fw = f"Firewall rules not checked: {error}"
        pc: dict = {}
        try:  # PC check: the first start on an unseen PC says how the games fit it
            from .core import pccheck

            lib = self._lib()
            prof = pccheck.current(lib)
            if not moved and pccheck.record(lib, prof):
                s = pccheck.summary(lib, prof)
                pc = {"new": True, "text": pccheck.describe(prof), "below": len(s["below"]), "min": len(s["min"]),
                      "rec": len(s["rec"]), "unknown": len(s["unknown"])}
        except Exception as error:
            out.append({"level": "warn", "game": "", "text": f"PC check failed: {error}"})
        with self._lock:
            self._startup = {"done": True, "notes": out, "moved": moved, "pc": pc, "firewall": fw}
        if not moved and backup.due():
            self._run_backup(auto=True)

    def _run_backup(self, auto: bool = False) -> dict:
        with self._lock:
            self._backup = {"running": True, "text": "Backing up saves…", "error": ""}
        try:
            r = backup.create(self._lib())
            text = (f"{'Automatic backup' if auto else 'Backed up'}: {r.files} files from "
                    f"{r.games} games ({format_size(r.size)}) to {r.path}")
            state = {"running": False, "text": text, "error": ""}
        except (LibraryError, OSError) as error:
            state = {"running": False, "text": "", "error": f"Backup failed: {error}"}
        with self._lock:
            self._backup = state
        return state

    def _lib(self) -> Library:
        """The library, parsed again only when library.json changed (the page polls every 2 s)."""
        try:
            stamp = (self._root / LIBRARY_FILE).stat().st_mtime_ns
        except OSError:
            stamp = -1
        with self._lib_lock:
            if self._cached is None or self._cached[0] != stamp or stamp == -1:
                lib = Library.open(self._root, create=True)
                try:
                    stamp = lib.file.stat().st_mtime_ns
                except OSError:
                    stamp = -1
                self._cached = (stamp, lib)
            return self._cached[1]

    def _card(self, lib: Library, g: Game) -> dict:
        return {
            "id": g.id, "name": g.name, "store": STORE_NAMES.get(g.store, g.store),
            "size": format_size(g.size), "playtime": format_playtime(g.playtime),
            "playtime_seconds": g.playtime, "last_played": last_played_text(g.last_played),
            "last_played_raw": g.last_played, "added": g.added, "dlc": g.dlc,
            "installed": lib.folder(g).is_dir(), "size_bytes": g.size,
            "favorite": g.favorite, "hidden": g.hidden, "collections": list(g.collections),
            "tasks": [t.name for t in g.tasks], "launch_task": g.launch_task or (g.primary_task.name if g.primary_task else ""),
            "extra_args": g.extra_args,
            "released": g.released, "year": g.year, "description": g.description,
            "developers": g.developers, "publishers": g.publishers, "genres": g.genres,
            "info_source": g.info_source, "saves_mode": g.saves_mode,
            "program": g.primary_task.exe if g.primary_task else "",
            "gpu": g.gpu or "high", "gpu_name": self._gpu_name(g.gpu),
            "display": g.display, "section": lib.section_of(g),
            **self._pc_fields(lib, g),
        }

    @staticmethod
    def _pc_fields(lib: Library, g: Game) -> dict:
        from .core import pccheck

        try:
            c = pccheck.check(lib, g, pccheck.current())
        except Exception:
            return {"pc_level": "unknown", "pc_text": ""}
        return {"pc_level": c["level"], "pc_text": c["text"]}

    @staticmethod
    def _gpu_name(choice: str) -> str:
        from .core import gpu

        found = gpu.adapters()
        target = gpu.gpu_for(choice, found)
        return target.name if target else ("Windows decides" if found else "")

    # ------------------------------------------------------------ page API

    def library(self) -> dict:
        lib = self._lib()
        return {"root": str(lib.root), "games": [self._card(lib, g) for g in lib.games],
                "sections": list(lib.sections), "open_section": self._open_section(lib)}

    # ------------------------------------------------------------ sections

    @staticmethod
    def _section_key(lib: Library) -> str:
        return os.path.normcase(os.path.abspath(lib.root))

    def _open_section(self, lib: Library) -> str:
        """The section the window shows: the last one opened for this library on this PC, else
        the first. "" when the library has no sections."""
        if not lib.sections:
            return ""
        last = (backup.load_settings().get("last_section") or {})
        wanted = str(last.get(self._section_key(lib), "") if isinstance(last, dict) else "").lower()
        return next((s for s in lib.sections if s.lower() == wanted), lib.sections[0])

    def set_open_section(self, name: str) -> dict:
        """The page switched sections: remember it (machine-local, per library folder)."""
        lib = self._lib()
        hit = next((s for s in lib.sections if s.lower() == str(name or "").lower()), None)
        if hit is None:
            return {"ok": False, "error": f"There is no section called {name!r}."}
        last = backup.load_settings().get("last_section")
        last = dict(last) if isinstance(last, dict) else {}
        last.pop(self._section_key(lib), None)
        last[self._section_key(lib)] = hit  # newest last; only the 20 most recent libraries are kept
        backup.save_settings(last_section=dict(list(last.items())[-20:]))
        return {"ok": True, "error": "", "section": hit}

    def covers(self) -> dict[str, str]:
        """{game id: cover data URI} for the grid in one call. Heroes and logos (most of the
        artwork's bytes) load only when a game's detail view opens (`art`)."""
        lib = self._lib()
        out = {}
        for g in lib.games:
            sig, found = self._art_sig(lib, g)
            cached = self._art_cache.get(g.id)
            if cached is not None and cached.get("") == sig:
                out[g.id] = cached.get("cover", "")
            else:
                out[g.id] = data_uri(found["cover"]) if "cover" in found else ""
        return out

    @staticmethod
    def _art_sig(lib: Library, game: Game) -> tuple[str, dict]:
        """A game's artwork files and a signature (paths, sizes, change times) that changes
        whenever an image is set, replaced or removed, also from outside this window."""
        found = art.files(lib, game)
        parts = []
        for kind, path in sorted(found.items()):
            try:
                st = path.stat()
                parts.append(f"{kind}={path.name}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                pass
        return "|".join(parts), found

    def art(self, game_id: str) -> dict[str, str]:
        """{kind: data URI} for a game's artwork, cached until its files change. The "" key holds
        the files' signature (the page ignores it)."""
        lib = self._lib()
        try:
            game = lib.get(game_id)
        except LibraryError:
            return {}
        sig, found = self._art_sig(lib, game)
        cached = self._art_cache.get(game_id)
        if cached is None or cached.get("") != sig:
            cached = {k: data_uri(p) for k, p in found.items()}
            cached[""] = sig
            self._art_cache[game_id] = cached
        return {k: v for k, v in cached.items() if k}

    def art_version(self) -> str:
        """Signature of every artwork file in the library: the page polls it and reloads covers
        and the open game's art when it changes (art set from the CLI or another window)."""
        root = self._lib().root / art.ART_DIR
        count, newest, total = 0, 0, 0
        try:
            for game_dir in os.scandir(root):
                if not game_dir.is_dir():
                    continue
                for f in os.scandir(game_dir.path):
                    if f.is_file():
                        st = f.stat()
                        count += 1
                        total += st.st_size
                        newest = max(newest, st.st_mtime_ns)
        except OSError:
            return ""
        return f"{count}:{total}:{newest}"

    def play(self, game_id: str) -> dict:
        with self._lock:
            if self._sessions.get(game_id, {}).get("running"):
                return {"ok": False, "error": "Already running."}
        lib = self._lib()
        notes: list[dict] = []
        try:
            game = lib.get(game_id)
            play.start(lib, game, on_saves=notes.extend)
        except (LibraryError, RuntimeError, OSError) as error:
            return {"ok": False, "error": str(error)}
        finally:
            self._log_saves(notes)
        with self._lock:
            self._sessions[game_id] = {"seconds": 0.0, "running": True, "error": "", "name": game.name,
                                       "before": game.playtime, "saves": notes}
        threading.Thread(target=self._track, args=(lib, game), daemon=True).start()
        self._while_playing(game.name)
        return {"ok": True}

    # ------------------------------------------------------------ requests from a second start

    def _on_request(self, request: dict) -> None:
        """A second start of this library: play a game (--play) or come to the front."""
        if request.get("action") == "play" and request.get("game"):
            self._play_requested(request["game"])
        else:
            self._restore_window()

    def _play_requested(self, game_id: str) -> dict:
        result = self.play(game_id)
        if not result.get("ok"):
            self._restore_window()
            self._js(f"toast({json.dumps(result.get('error') or 'The game did not start.')}, true)")
        return result

    # ------------------------------------------------------------ while a game runs

    def _window(self):
        import webview

        return webview.windows[0] if webview.windows else None

    def _while_playing(self, name: str) -> None:
        """Tray icon for the session; minimise the window if the user wants that (default on)."""
        try:
            from .tray import TrayIcon

            if self._tray is None:
                self._tray = TrayIcon(ICON, f"LaunchPC · playing {name}", on_click=self._restore_window)
            else:
                self._tray.update(f"LaunchPC · playing {name}")
        except (OSError, ImportError, AttributeError):
            self._tray = None
        if self.prefs()["minimize_on_play"]:
            window = self._window()
            if window:
                self._note_window_size()
                window.minimize()

    def _restore_window(self) -> None:
        """Bring the window back as the user left it: maximized (or full screen) unless they
        chose a normal-sized window. window.restore() alone would always shrink it."""
        window = self._window()
        if window:
            if self._fullscreen or window_state() == "maximized":
                window.maximize()
            else:
                window.restore()
            window.show()

    # ------------------------------------------------------------ the logo menu (no title bar)

    def window_info(self) -> dict:
        from . import winctl

        hwnd = winctl.own_window()
        return {"maximized": bool(hwnd and winctl.is_maximized(hwnd)), "fullscreen": self._fullscreen}

    def window_minimize(self) -> dict:
        window = self._window()
        if window:
            self._note_window_size()
            window.minimize()
        return {"ok": bool(window)}

    def window_toggle_maximize(self) -> dict:
        """Maximise, or back to normal size; the choice is remembered like any other."""
        window = self._window()
        if window and not self._fullscreen:
            if self.window_info()["maximized"]:
                window.restore()
            else:
                window.maximize()
            self._note_window_size()
        return self.window_info()

    def window_close(self) -> dict:
        window = self._window()
        if window:
            threading.Timer(0.15, window.destroy).start()  # let the page get its answer first
        return {"ok": bool(window)}

    def _session_ended(self, game: Game, seconds: float) -> None:
        self._frozen.discard(game.id)
        with self._lock:
            still = [s for s in self._sessions.values() if s.get("running")]
        if still:
            return
        if self._tray is not None:
            self._tray.close()
            self._tray = None
        if self.prefs()["minimize_on_play"]:
            self._restore_window()

    def prefs(self) -> dict:
        s = backup.load_settings()
        return {"minimize_on_play": bool(s.get("minimize_on_play", True)), "rumble": bool(s.get("rumble", True))}

    def set_pref(self, name: str, value) -> dict:
        if name not in ("minimize_on_play", "rumble"):
            return {"ok": False, "error": f"Unknown setting {name!r}."}
        backup.save_settings(**{name: bool(value)})
        return {"ok": True, **self.prefs()}

    # ------------------------------------------------------------ save safety (game page)

    def saves_link(self, game_id: str) -> dict:
        """Link every known save folder of a game into its library folder (after the page's confirm).

        Existing saves are zipped first, then copied with verification, then a junction takes the
        old path (engine.gog_saves.link). Junctions that point elsewhere are left alone.
        """
        from .engine.gog_saves import SaveError

        lib = self._lib()
        try:
            game = lib.get(game_id)
            lines = saves.link_all(lib, game, progress=lambda s: None)
        except (LibraryError, SaveError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "lines": lines}

    @staticmethod
    def _found_rows(found: list[dict], known: set[str] = frozenset()) -> list[dict]:
        return [{**f, "size": format_size(f["size"]),
                 "newest": time.strftime("%Y-%m-%d %H:%M", time.localtime(f["newest"])) if f["newest"] else ""}
                for f in found if f["path"].lower() not in known]

    def saves_find(self, game_id: str) -> dict:
        """Candidate save folders for one game (savesweep: PCGamingWiki, folders
        named after the game, save-like folders in the game folder), minus recorded ones."""
        from .core import savesweep

        lib = self._lib()
        try:
            game = lib.get(game_id)
            known = {str(l.path).lower() for l in saves.locations(lib, game)}
            r = savesweep.candidates(lib, game)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error), "candidates": []}
        return {"ok": True, "error": "", "candidates": self._found_rows(r["found"], known),
                "wiki": r["wiki"], "offline": r["offline"]}

    # ------------------------------------------------------------ save-folder sweep (every game)

    def saves_sweep_start(self) -> dict:
        from .core import savesweep

        lib = self._lib()
        todo = [(g.id, g.name) for g in lib.games if savesweep.needs_sweep(lib, g)]
        with self._lock:
            if self._sweep.get("running"):
                return {"ok": False, "error": "Already looking for save folders."}
            self._sweep = {"running": True, "done": 0, "total": len(todo), "current": "", "results": [],
                           "offline": False}
        threading.Thread(target=self._run_sweep, args=(todo,), daemon=True).start()
        return {"ok": True, "error": "", "total": len(todo)}

    def _run_sweep(self, todo: list[tuple[str, str]]) -> None:
        from .core import savesweep

        lib = self._lib()
        online = True
        for i, (gid, name) in enumerate(todo):
            with self._lock:
                self._sweep.update(current=name, done=i)
            try:
                r = savesweep.candidates(lib, lib.get(gid), online=online)
                online = online and not r["offline"]  # one failed lookup: the rest stay local
                row = {"id": gid, "name": name, "wiki": r["wiki"], "found": self._found_rows(r["found"]), "error": ""}
            except Exception as error:  # one game's problem never stops the sweep
                row = {"id": gid, "name": name, "wiki": "", "found": [], "error": str(error)}
            with self._lock:
                self._sweep["results"].append(row)
                self._sweep["offline"] = self._sweep["offline"] or not online
        with self._lock:
            self._sweep.update(running=False, done=len(todo), current="")

    def saves_sweep_status(self) -> dict:
        with self._lock:
            return {**self._sweep, "results": list(self._sweep.get("results", []))}

    def saves_sweep_apply(self, chosen: dict, modes: dict) -> dict:
        """chosen: {game id: [ticked folders]}; modes: {game id: "game_folder" | "none"}."""
        from .core import savesweep
        from .engine.gog_saves import SaveError

        lib = self._lib()
        done, errors = [], []
        for gid, mode in (modes or {}).items():
            try:
                g = savesweep.set_mode(lib, gid, mode)
                done.append(f"{g.name}: {'saves stay in the game folder' if mode == 'game_folder' else 'no saves'}")
            except (LibraryError, ValueError) as error:
                errors.append(str(error))
        for gid, paths in (chosen or {}).items():
            if not paths:
                continue
            try:
                g = lib.get(gid)
                savesweep.record(lib, g, list(paths))
                done.append(f"{g.name}: {len(paths)} save folder{'s' if len(paths) > 1 else ''} recorded")
            except (LibraryError, SaveError, OSError) as error:
                errors.append(f"{gid}: {error}")
        with self._lock:
            self._sweep = {"running": False}
        return {"ok": not errors, "done": done, "errors": errors}

    def set_saves_mode(self, game_id: str, mode: str) -> dict:
        from .core import savesweep

        try:
            savesweep.set_mode(self._lib(), game_id, mode)
        except (LibraryError, ValueError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": ""}

    def saves_add(self, game_id: str, paths: list) -> dict:
        """Record chosen save folders for a game, then link them into its library folder."""
        from .core import savesweep
        from .engine.gog_saves import SaveError

        lib = self._lib()
        try:
            game = lib.get(game_id)
            lines = savesweep.record(lib, game, list(paths or []))
        except (LibraryError, SaveError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "lines": lines}

    def backups_for(self, game_id: str) -> dict:
        """Backups (newest first) that hold saves of this game."""
        lib = self._lib()
        try:
            game = lib.get(game_id)
        except LibraryError as error:
            return {"ok": False, "error": str(error), "backups": []}
        out = []
        for z in sorted(backup.backups(), key=lambda p: p.name, reverse=True):
            try:
                m = backup.contents(z)
            except (OSError, ValueError, KeyError):
                continue
            entry = next((g for g in m.get("games", []) if g.get("folder") == game.folder and g.get("files")), None)
            if entry:
                out.append({"path": str(z), "name": z.name, "created": m.get("created", "").replace("T", " ")[:16],
                            "when": last_played_text(m.get("created", "")), "files": entry["files"]})
        return {"ok": True, "error": "", "backups": out, "folder": str(backup.backup_dir() or "")}

    def saves_restore(self, game_id: str, zip_path: str) -> dict:
        """Restore one game's saves from a backup in the backup folder (current saves backed up first)."""
        lib = self._lib()
        allowed = {str(z).lower() for z in backup.backups()}
        if str(Path(zip_path)).lower() not in allowed:
            return {"ok": False, "error": "That backup is not in the backup folder."}
        try:
            lines = backup.restore(lib, Path(zip_path), game_id, progress=lambda s: None)
        except (LibraryError, OSError, ValueError, KeyError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "lines": lines}

    def backup_settings(self) -> dict:
        s = backup.load_settings()
        return {"folder": s.get("backup_dir", ""), "keep": int(s.get("backup_keep", backup.DEFAULT_KEEP)),
                "auto": bool(s.get("auto_backup")), "last": last_played_text(s.get("last_backup", "")) if s.get("last_backup") else "Never",
                "count": len(backup.backups()) if s.get("backup_dir") else 0}

    def set_backup_settings(self, keep=None, auto=None) -> dict:
        changes = {}
        if keep is not None:
            changes["backup_keep"] = max(1, min(100, int(keep)))
        if auto is not None:
            changes["auto_backup"] = bool(auto)
        if changes:
            backup.save_settings(**changes)
        return self.backup_settings()

    def pick_backup_folder(self) -> dict:
        """Choose the backup folder (outside the library, ideally another drive)."""
        import webview

        window = self._window()
        picked = window.create_file_dialog(webview.FileDialog.FOLDER) if window else None
        if not picked:
            return {**self.backup_settings(), "error": ""}
        try:
            backup.check_dest(self._lib(), Path(picked[0]))
        except LibraryError as error:
            return {**self.backup_settings(), "error": str(error)}
        backup.save_settings(backup_dir=str(Path(picked[0])))
        return {**self.backup_settings(), "error": ""}

    # ------------------------------------------------------------ per-game options and removing

    def set_game_options(self, game_id: str, changes: dict) -> dict:
        from .core import organize

        lib = self._lib()
        try:
            game = organize.set_options(lib, game_id, dict(changes or {}))
        except LibraryError as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "game": self._card(lib, game), "collections": organize.collections(lib)}

    def collections(self) -> list:
        from .core import organize

        return organize.collections(self._lib())

    def removal_plan(self, game_id: str) -> dict:
        from .core import organize

        lib = self._lib()
        try:
            return {"ok": True, "error": "", **organize.removal_plan(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def remove_game(self, game_id: str, mode: str, dest: str = "") -> dict:
        """mode "back" (moved-in games), "out" (to dest, or a folder picked now) or "delete".
        Runs as a job with the Add game progress view; the page has confirmed first."""
        from .core import organize

        lib = self._lib()
        try:
            game = lib.get(game_id)
        except LibraryError as error:
            return {"ok": False, "error": str(error)}
        folder = lib.folder(game)
        if mode == "out" and not dest:
            import webview

            window = self._window()
            picked = window.create_file_dialog(webview.FileDialog.FOLDER) if window else None
            if not picked:
                return {"ok": False, "error": ""}
            dest = picked[0]
        work = {"back": (lambda progress, on_bytes: organize.move_back(lib, game, progress), "Moving back"),
                "out": (lambda progress, on_bytes: organize.move_out(lib, game, Path(dest), progress, on_bytes), "Moving out"),
                "delete": (lambda progress, on_bytes: organize.delete(lib, game, progress), "Deleting")}.get(mode)
        if work is None:
            return {"ok": False, "error": f"Unknown way to remove: {mode!r}."}
        self._art_cache.pop(game_id, None)
        return self._job.start_work(lib, f"remove:{game_id}", game.name, folder, mode != "out", work[0], work[1])

    # ------------------------------------------------------------ library health and file checks

    def health_report(self, runtimes: bool = True) -> dict:
        from .core import health

        try:
            return {"ok": True, "error": "", **health.report(self._lib(), runtimes=bool(runtimes))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error), "rows": [], "counts": {}}

    def firewall_fix(self) -> dict:
        """Library health "Fix": inbound Block rules for every game exe without a rule (one admin prompt)."""
        from .core import firewall

        try:
            added = firewall.apply(self._lib())
        except (firewall.FirewallError, LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        text = (f"Firewall: incoming connections blocked for {len(added)} game exe{'s' if len(added) != 1 else ''}."
                if added else "Every game exe already has a firewall rule.")
        return {"ok": True, "error": "", "text": text}

    def files_status(self, game_id: str) -> dict:
        """A game's file check: whether there is one, when, and the last verify result."""
        from .core import health

        lib = self._lib()
        try:
            m = health.load(lib, lib.get(game_id))
        except LibraryError as error:
            return {"ok": False, "error": str(error)}
        if not m:
            return {"ok": True, "error": "", "exists": False}
        last = m.get("last")
        if last:
            last = {**last, "when_text": last_played_text(last["when"]),
                    "missing": last["missing"][:20], "changed": last["changed"][:20], "settings": last["settings"][:20],
                    "missing_count": len(last["missing"]), "changed_count": len(last["changed"]),
                    "settings_count": len(last["settings"])}
        return {"ok": True, "error": "", "exists": True, "files": len(m["files"]),
                "created": last_played_text(m.get("created", "")), "source": m.get("source", ""), "last": last}

    def files_job(self, kind: str, game_ids=None) -> dict:
        """Start creating (kind "create") or verifying ("verify") file checks; game_ids None = every game
        that needs it (create: games without a check; verify: games with one)."""
        from .core import health

        lib = self._lib()
        if not game_ids:
            game_ids = [g.id for g in lib.games if (health.load(lib, g) is None) == (kind == "create")
                        and lib.folder(g).is_dir()]
        if not game_ids:
            return {"ok": False, "error": "Nothing to do: " + ("every game has a file check." if kind == "create"
                                                                else "no game has a file check yet.")}
        return self._files.start(lib, kind, list(game_ids))

    def files_job_status(self) -> dict:
        return self._files.status()

    def files_job_cancel(self) -> dict:
        return self._files.cancel()

    # ------------------------------------------------------------ Quick menu and controllers

    def start_controllers(self) -> None:
        """Read Xbox controllers natively (works while minimised or behind a game)."""
        from .xinput import Poller

        self._poller = Poller(self._xbox_event).start()

    def shutdown(self) -> None:
        """Window closed: never leave a game frozen."""
        for game_id in list(self._frozen):
            self.hub_freeze(False, game_id)
        if self._poller:
            self._poller.stop()

    def _js(self, code: str) -> None:
        window = self._window()
        if window:
            try:
                window.evaluate_js(code)
            except Exception:  # the window is closing
                pass

    def _xbox_event(self, kind: str, slot: int) -> None:
        """From the XInput thread: Xbox button, View + Menu held, controller (dis)connected."""
        if kind in ("connected", "disconnected"):
            self._js(f"window.onController && window.onController({kind!r}, {slot})")
            return
        from . import winctl

        hwnd = winctl.own_window()
        if self._running_game() is not None:
            if self._hub_open and winctl.is_foreground(hwnd):
                self.hub_resume()  # the Xbox button again: straight back to the game
                return
            winctl.bring_to_front(hwnd)
            self._js("window.openHub && window.openHub()")
            return
        if self._hub_open and winctl.is_foreground(hwnd):
            self._js("window.closeHub && window.closeHub()")
        else:
            winctl.bring_to_front(hwnd)
            self._js("window.openHub && window.openHub()")

    def _running_game(self):
        """(game, its process ids) for the running game, or None."""
        from .engine import launch

        with self._lock:
            ids = [k for k, v in self._sessions.items() if v.get("running")]
        if not ids:
            return None
        lib = self._lib()
        try:
            game = lib.get(ids[-1])
        except LibraryError:
            return None
        return game, launch.game_pids(lib.folder(game))

    def hub_opened(self) -> dict:
        self._hub_open = True
        return {"ok": True}

    def hub_closed(self) -> dict:
        self._hub_open = False
        return {"ok": True}

    def hub_state(self) -> dict:
        from .core import audio

        running = self._running_game()
        game = None
        if running:
            g, pids = running
            with self._lock:
                s = dict(self._sessions.get(g.id, {}))
            game = {"id": g.id, "name": g.name, "time": format_playtime(max(s.get("seconds", 0), 1)),
                    "frozen": g.id in self._frozen, "processes": len(pids)}
        volume = {"system": None, "game": None, "error": ""}
        try:
            volume["system"] = audio.get_system()
            if running and running[1]:
                volume["game"] = audio.get_game(running[1])
        except OSError as error:
            volume["error"] = f"Volume control is not available: {error}"
        return {"game": game, "volume": volume, "controllers": self.controller_status(), "prefs": self.prefs()}

    def controller_status(self) -> dict:
        return self._poller.status() if self._poller else {"available": False, "controllers": []}

    def hub_volume(self, target: str, level=None, mute=None) -> dict:
        from .core import audio

        try:
            if target == "system":
                return {"ok": True, "system": audio.set_system(level, mute)}
            running = self._running_game()
            if not running or not running[1]:
                return {"ok": False, "error": "No game is running."}
            return {"ok": True, "game": audio.set_game(running[1], level, mute)}
        except OSError as error:
            return {"ok": False, "error": str(error)}

    def hub_resume(self) -> dict:
        """Close the hub and go back to the game (unfrozen first)."""
        from . import winctl

        self._hub_open = False
        self._js("window.closeHub && window.closeHub(true)")
        running = self._running_game()
        if not running:
            return {"ok": False, "error": "No game is running."}
        game, pids = running
        if game.id in self._frozen:
            self.hub_freeze(False, game.id)
        wins = winctl.windows_of(pids)
        if self.prefs()["minimize_on_play"]:
            self._note_window_size()
            winctl.minimize(winctl.own_window())
        if wins:
            winctl.bring_to_front(wins[0])
        return {"ok": True}

    def hub_game_menu(self) -> dict:
        """Back to the game and press Esc once: the game's own pause menu."""
        from . import winctl

        running = self._running_game()
        if not running:
            return {"ok": False, "error": "No game is running."}
        game, pids = running
        if game.id in self._frozen:
            self.hub_freeze(False, game.id)
        wins = winctl.windows_of(pids)
        if not wins:
            return {"ok": False, "error": f"{game.name} has no window to send Esc to."}
        self._hub_open = False
        self._js("window.closeHub && window.closeHub(true)")
        if self.prefs()["minimize_on_play"]:
            self._note_window_size()
            winctl.minimize(winctl.own_window())
        return {"ok": winctl.send_escape(wins[0]), "error": ""}

    def hub_freeze(self, on: bool, game_id: str = "") -> dict:
        """Freeze (suspend) or unfreeze every process of the running game, or of game_id."""
        from . import winctl
        from .engine import launch

        if game_id:
            lib = self._lib()
            try:
                game = lib.get(game_id)
            except LibraryError as error:
                return {"ok": False, "error": str(error)}
            pids = launch.game_pids(lib.folder(game))
        else:
            running = self._running_game()
            if not running:
                return {"ok": False, "error": "No game is running."}
            game, pids = running
        n = winctl.freeze(pids) if on else winctl.unfreeze(pids)
        if on and n:
            self._frozen.add(game.id)
        elif not on:
            self._frozen.discard(game.id)
        return {"ok": bool(n) or not on, "frozen": game.id in self._frozen, "processes": n,
                "error": "" if n or not on else "Windows did not let LaunchPC freeze this game."}

    def hub_close_game(self) -> dict:
        """Close the running game (after the page's confirm). The tracker saves the playtime."""
        from .engine import launch

        running = self._running_game()
        if not running:
            return {"ok": False, "error": "No game is running."}
        game, pids = running
        if game.id in self._frozen:
            self.hub_freeze(False, game.id)
        launch._kill(pids)
        return {"ok": True, "name": game.name}

    def list_dir(self, path: str = "") -> dict:
        """Folders for the controller folder browser: drives first, then sub-folders."""
        import string

        if not path:
            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            return {"path": "", "parent": None, "dirs": [{"name": d, "path": d} for d in drives], "exes": 0, "error": ""}
        folder = Path(path)
        parent = "" if folder.parent == folder else str(folder.parent)
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name.lower())
        except OSError as error:
            return {"path": str(folder), "parent": parent, "dirs": [], "exes": 0, "error": str(error)}
        def shown(e) -> bool:  # skip hidden and system folders (System Volume Information, $Recycle.Bin...)
            try:
                attrs = e.stat(follow_symlinks=False).st_file_attributes
            except (OSError, AttributeError):
                attrs = 0
            return e.is_dir(follow_symlinks=False) and not e.name.startswith(("$", ".")) and not attrs & 0x6

        dirs = [{"name": e.name, "path": e.path} for e in entries if shown(e)]
        exes = sum(1 for e in entries if e.is_file() and e.name.lower().endswith(".exe"))
        return {"path": str(folder), "parent": parent, "dirs": dirs, "exes": exes, "error": ""}

    # ------------------------------------------------------------ adding games

    def import_status(self) -> dict:
        s = self._job.status()
        if s.get("result") and s["result"].get("ok"):
            gid = s["result"]["id"]
            self._art_cache.pop(gid, None)
            if gid not in self._auto_info:  # a game was just added: its info and art, when online
                self._auto_info.add(gid)
                self.fetch_info(gid, auto=True)
        return s

    def import_cancel(self) -> dict:
        return self._job.cancel()

    # ------------------------------------------------------------ free up space (slim)

    def slim_scan(self, game_id: str) -> dict:
        """Categories this library game can do without, plus what it already has held."""
        from .core import slim

        lib = self._lib()
        try:
            game = lib.get(game_id)
            cats = slim.scan(lib.folder(game), slim.protect_paths(game))
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "slim": [c.as_dict() for c in cats], "held": slim.status(lib, game)}

    def slim_status(self, game_id: str) -> dict:
        from .core import slim

        lib = self._lib()
        try:
            return {"ok": True, "error": "", "held": slim.status(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def slim_apply(self, game_id: str, chosen: list) -> dict:
        from .core import slim

        lib = self._lib()
        try:
            game = lib.get(game_id)
            r = slim.apply(lib, game, list(chosen or []))
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": f"Stopped: {error}. Files moved before this are held and can be restored."}
        self._refresh_size(lib, game)
        return {"ok": True, "error": "", **r, "size_text": format_size(r["size"])}

    def slim_restore(self, game_id: str) -> dict:
        from .core import slim

        lib = self._lib()
        try:
            game = lib.get(game_id)
            r = slim.restore(lib, game)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        self._refresh_size(lib, game)
        return {"ok": True, "error": "", **r}

    def slim_empty(self, game_id: str) -> dict:
        """Delete held files for good (the page asks the user to confirm first)."""
        from .core import slim

        lib = self._lib()
        try:
            r = slim.empty(lib, lib.get(game_id))
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", **r, "size_text": format_size(r["size"])}

    def _refresh_size(self, lib: Library, game: Game) -> None:
        from .engine.gog_move import folder_size

        try:
            size, files = folder_size(lib.folder(game))
            lib.update(game.id, lambda g: (setattr(g, "size", size), setattr(g, "files", files)))
        except (LibraryError, OSError):
            pass

    def test_start(self, game_id: str, seconds: int = 15) -> dict:
        """Start the game for a few seconds and report whether it keeps running, then close it."""
        from .engine import launch

        lib = self._lib()
        try:
            game = lib.get(game_id)
            task = game.primary_task
            if task is None:
                return {"ok": False, "error": f"{game.name} has no launch task."}
            client = {"steam": launch.STEAM, "gog": launch.GALAXY}.get(
                game.store, launch.Client("no store client", "launchpc-none.exe"))
            r = launch.launch_test(lib.exe(game, task), lib.folder(game), max(5, min(int(seconds), 60)),
                                   arguments=task.arguments, working_dir=lib.working_dir(game, task), client=client)
        except (LibraryError, RuntimeError, OSError) as error:
            return {"ok": False, "error": str(error)}
        text = {"runs": f"{game.name} started and kept running for {r.seconds:.0f} s.",
                "exited": f"{game.name} closed by itself after {r.seconds:.0f} s"
                          + (f" (exit code {r.exit_code})" if r.exit_code is not None else "")
                          + ". If this is new since slimming, restore the held files.",
                "started_steam": f"{game.name} tried to start Steam."}.get(r.outcome, r.outcome)
        return {"ok": True, "error": "", "outcome": r.outcome, "runs": r.outcome == "runs", "text": text}

    def folder_analyze(self, path: str) -> dict:
        from .core import folder_import

        try:
            return folder_import.analyze(self._lib(), path)
        except importer.ERRORS as error:
            return {"ok": False, "error": str(error)}

    def folder_import(self, path: str, name: str = "", exe: str = "", move: bool = False, skip=None) -> dict:
        lib = self._lib()  # a new game goes into the section open in the window
        return self._job.start_folder(lib, path, name=name, exe=exe, move=bool(move), skip=skip or [],
                                      section=self._open_section(lib))

    def pick_folder(self) -> dict:
        """'Choose a folder…': the same as dropping it."""
        import webview

        window = self._window()
        picked = window.create_file_dialog(webview.FileDialog.FOLDER) if window else None
        return {"path": picked[0] if picked else ""}

    def _log(self, text: str) -> None:
        """One line in LaunchPC.log in the library folder (drag-and-drop diagnostics)."""
        try:
            with open(self._root / "LaunchPC.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
        except OSError:
            pass

    def drop_note(self, text: str) -> None:
        """The page notes what it saw of a drop, so a lost drop can be traced in LaunchPC.log."""
        self._log(f"page: {str(text)[:500]}")

    def _on_drop(self, event: dict) -> None:
        """A drop on the window: hand the full paths to the page (pywebview adds them)."""
        import json

        try:
            files = (event.get("dataTransfer") or {}).get("files") or []
            paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
            self._log(f"drop reached Python: {[f.get('name') for f in files]} -> paths {paths}")
            window = self._window()
            if window:
                window.evaluate_js(f"window.onPathsDropped && window.onPathsDropped({json.dumps(paths)})")
        except Exception as error:  # never leave the page waiting without a word
            self._log(f"drop handler failed: {error!r}")

    def _track(self, lib: Library, game: Game) -> None:
        def tick(seconds: float) -> None:
            with self._lock:
                self._sessions[game.id]["seconds"] = seconds
            if self._tray is not None:
                self._tray.update(f"LaunchPC · {game.name} · {format_playtime(max(seconds, 1))}")
        seconds = 0.0
        try:
            def forced(text: str) -> None:
                self._log(text)
                with self._lock:
                    self._sessions[game.id]["forced"] = text
            seconds = play.track(lib, game, on_tick=tick, on_saves=self._saves_after(game.id), on_forced=forced)
            with self._lock:
                self._sessions[game.id].update(seconds=seconds, running=False, ended=time.time())
        except Exception as error:  # keep the window alive; show the problem on the page
            with self._lock:
                self._sessions[game.id].update(running=False, error=str(error), ended=time.time())
        self._session_ended(game, seconds)

    def _saves_after(self, game_id: str):
        def add(notes: list[dict]) -> None:
            self._log_saves(notes)
            with self._lock:
                self._sessions[game_id].setdefault("saves", []).extend(notes)
        return add

    def _log_saves(self, notes: list[dict]) -> None:
        for n in notes:
            self._log(f"saves ({n['level']}) {n['game']}: {n['text']}")

    def backup_status(self) -> dict:
        s = backup.load_settings()
        with self._lock:
            return {**self._backup, "folder": s.get("backup_dir", ""), "auto": bool(s.get("auto_backup")),
                    "last": s.get("last_backup", "")}

    def backup_now(self) -> dict:
        """Back up all saves; asks for a folder first if none is set yet."""
        if backup.backup_dir() is None:
            import webview
            window = webview.windows[0] if webview.windows else None
            picked = window.create_file_dialog(webview.FileDialog.FOLDER) if window else None
            if not picked:
                return {"running": False, "text": "", "error": ""}
            try:
                backup.check_dest(self._lib(), Path(picked[0]))
            except LibraryError as error:
                return {"running": False, "text": "", "error": str(error)}
            backup.save_settings(backup_dir=str(Path(picked[0])), auto_backup=True)
        return self._run_backup()

    def config(self) -> dict:
        return {"couch": self._couch}

    # ------------------------------------------------------------ Couch mode: power, autostart

    def power(self, action: str) -> dict:
        """exit / sleep / restart / shutdown, after the page's confirm step."""
        from .core import system

        if action == "exit":
            window = self._window()
            if window:
                threading.Timer(0.2, window.destroy).start()
            return {"ok": True, "error": ""}
        return system.power(action)

    def autostart(self) -> dict:
        from .core import system

        try:
            return {**system.autostart_status(), "error": ""}
        except OSError as error:
            return {"available": False, "on": False, "current": False, "error": str(error)}

    def set_autostart(self, on: bool) -> dict:
        from .core import system

        try:
            return system.set_autostart(bool(on))
        except OSError as error:
            return {"available": False, "on": False, "current": False, "error": str(error)}

    def toggle_fullscreen(self) -> dict:
        import webview

        if webview.windows:
            from . import frame, winctl

            window = webview.windows[0]
            hwnd = winctl.own_window()
            if not self._fullscreen:
                self._note_window_size()
                self._placement = winctl.placement(hwnd)
            frame.set_full_screen_bounds(window, not self._fullscreen)  # full screen covers the taskbar
            window.toggle_fullscreen()
            self._fullscreen = not self._fullscreen
            if not self._fullscreen:
                # pywebview leaves full screen as a screen-sized normal window: put back what was there.
                if self._placement is not None:
                    winctl.set_placement(hwnd, self._placement)
                elif window_state() == "maximized":
                    window.maximize()
        return {"ok": bool(webview.windows)}

    def _note_window_size(self) -> None:
        """Remember whether the user has the window maximized or normal-sized. Read just before
        the app changes it (minimise for a game, full screen) and when the window closes."""
        from . import winctl

        hwnd = winctl.own_window()
        if hwnd and not self._fullscreen and not winctl.is_minimized(hwnd):
            remember_window_state("maximized" if winctl.is_maximized(hwnd) else "normal")

    def set_fullscreen(self, on: bool) -> dict:
        """Full screen on or off (Couch mode turns it on, leaving Couch mode turns it off)."""
        if bool(on) != self._fullscreen:
            return self.toggle_fullscreen()
        return {"ok": True}

    def overview(self) -> dict:
        """Library bar: drive space, this week's playtime, last backup."""
        lib = self._lib()
        try:
            du = shutil.disk_usage(lib.root)
            free, total = du.free, du.total
        except OSError:
            free = total = 0
        week = history.summary(lib, weeks=1, recent=0)["week_seconds"]
        last = backup.load_settings().get("last_backup", "")
        return {"drive": lib.root.drive or str(lib.root), "free": format_size(free), "total": format_size(total),
                "free_ratio": free / total if total else 0, "week": format_playtime(week) if week else "0 min",
                "last_backup": last_played_text(last) if last else "Never"}

    def game_status(self, game_id: str) -> dict:
        """Save folders (linked into the library or not) and play history for one game."""
        lib = self._lib()
        try:
            game = lib.get(game_id)
            locs = saves.locations(lib, game)
        except (LibraryError, OSError) as error:
            return {"error": str(error), "saves": [], "history": {}}
        h = history.summary(lib, game_id)
        for s in h["recent"]:
            s["when"] = last_played_text(s["start"])
            s["text"] = format_playtime(s["seconds"])
        return {"error": "", "saves": [{"path": str(l.path), "status": l.status,
                                         "ok": l.status in ("linked", "in game folder")} for l in locs],
                "history": h}

    # ------------------------------------------------------------ game info (online)

    @staticmethod
    def _info_idle() -> dict:
        return {"running": False, "status": "", "message": "", "lines": [], "candidates": [], "auto": False}

    def info_status(self, game_id: str) -> dict:
        """Last online info fetch for a game, plus what it still misses ("info", "cover", "hero")."""
        with self._lock:
            s = dict(self._info.get(game_id) or self._info_idle())
        lib = self._lib()
        try:
            s["missing"] = gameinfo.missing(lib, lib.get(game_id))
        except (LibraryError, OSError):
            s["missing"] = []
        return s

    def info_activity(self) -> dict:
        """Polled by the page: a counter of finished fetches and the library-wide fill."""
        with self._lock:
            return {"done": self._info_done, "all": dict(self._info_all)}

    def fetch_info(self, game_id: str, pick: str = "", query: str = "", replace_art: bool = False,
                   auto: bool = False) -> dict:
        """Start fetching a game's info and missing art in the background."""
        with self._lock:
            if (self._info.get(game_id) or {}).get("running"):
                return {"ok": False, "error": "Already getting this game's info."}
            self._info[game_id] = {**self._info_idle(), "running": True, "auto": auto,
                                   "message": "Looking up the store page…"}
        threading.Thread(target=self._fetch_info, args=(game_id, pick, query, replace_art, auto),
                         daemon=True).start()
        return {"ok": True, "error": ""}

    def _fetch_one(self, game_id: str, pick: str = "", query: str = "", replace_art: bool = False,
                   auto: bool = False) -> dict:
        try:
            lib = self._lib()
            r = gameinfo.fetch(lib, lib.get(game_id), pick=pick, query=query, replace_art=replace_art)
            state = {"running": False, "status": r.status, "message": r.message, "lines": r.lines,
                     "candidates": r.candidates, "auto": auto}
        except Exception as error:  # keep the window alive and show what happened
            state = {**self._info_idle(), "status": "error", "message": f"Could not get game info: {error}"}
        self._art_cache.pop(game_id, None)
        with self._lock:
            self._info[game_id] = state
            self._info_done += 1
        return state

    def _fetch_info(self, *args) -> None:
        self._fetch_one(*args)

    def fetch_info_all(self) -> dict:
        """Fill in info and missing art for every game that lacks it, one after another."""
        lib = self._lib()
        todo = [g for g in lib.games if gameinfo.missing(lib, g)
                and (self._info.get(g.id) or {}).get("status") not in ("choose", "not_found")]
        with self._lock:
            if self._info_all.get("running"):
                return {"ok": False, "error": "Already filling in game info."}
            self._info_all = {"running": True, "done": 0, "total": len(todo), "current": "", "filled": 0,
                              "ask": [], "none": [], "offline": False, "message": ""}
        threading.Thread(target=self._fill_all, args=([(g.id, g.name) for g in todo],), daemon=True).start()
        return {"ok": True, "error": "", "total": len(todo)}

    def _fill_all(self, todo: list[tuple[str, str]]) -> None:
        for i, (gid, name) in enumerate(todo):
            with self._lock:
                self._info_all.update(current=name, done=i)
                self._info[gid] = {**self._info_idle(), "running": True, "message": "Looking up the store page…"}
            r = self._fetch_one(gid)
            with self._lock:
                if r["status"] == "done":
                    self._info_all["filled"] += 1
                elif r["status"] == "choose":
                    self._info_all["ask"].append(name)
                elif r["status"] == "offline":
                    self._info_all["offline"] = True
                    break
                else:
                    self._info_all["none"].append(name)
        with self._lock:
            a = self._info_all
            parts = [f"Game info filled in for {a['filled']} of {a['total']} games."]
            if a["ask"]:
                parts.append(f"Pick the store page on the game page for: {', '.join(a['ask'])}.")
            if a["none"]:
                parts.append(f"No store page found for: {', '.join(a['none'])}.")
            if a["offline"]:
                parts = ["No internet connection. Game info was not filled in."]
            a.update(running=False, done=a["total"], current="", message=" ".join(parts))

    def logo(self) -> str:
        return data_uri(ASSETS / "logo-96.png")

    def startup(self) -> dict:
        with self._lock:
            return dict(self._startup)

    def runtimes(self, game_id: str) -> dict:
        """Missing VC++/DirectX runtimes for a game on this PC, with bundled installers."""
        lib = self._lib()
        try:
            needs, unknown = redist.check(lib, lib.get(game_id))
        except (LibraryError, OSError) as error:
            return {"needs": [], "unknown": [], "error": str(error)}
        return {"needs": [{"label": n.label, "dlls": n.dlls, "kind": n.kind, "bundled": n.bundled}
                          for n in needs], "unknown": unknown, "error": ""}

    def install_runtime(self, kind: str) -> dict:
        """Run one bundled installer (the user pressed Install; Windows asks for admin rights)."""
        try:
            code = redist.install(self._lib(), kind)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": code in (0, 3010, 1638), "code": code, "restart": code == 3010,
                "error": "" if code in (0, 3010, 1638) else f"Installer exit code {code}"}

    # ------------------------------------------------------------ edits by hand (program, game info)

    def pick_program(self, game_id: str) -> dict:
        """Ask for an .exe inside the game folder and make it the program Play starts."""
        import webview

        window = webview.windows[0] if webview.windows else None
        if window is None:
            return {"ok": False, "error": "No window."}
        lib = self._lib()
        try:
            game = lib.get(game_id)
        except LibraryError as error:
            return {"ok": False, "error": str(error)}
        picked = window.create_file_dialog(webview.FileDialog.OPEN, directory=str(lib.folder(game)),
                                           allow_multiple=False, file_types=("Programs (*.exe)",))
        if not picked:
            return {"ok": False, "error": ""}
        return self.set_program(game_id, picked[0])

    def set_program(self, game_id: str, path: str) -> dict:
        from .core import edit

        try:
            g = edit.set_program(self._lib(), game_id, path)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "exe": g.primary_task.exe}

    def gpus(self) -> dict:
        """This PC's GPUs (for the game page's GPU row)."""
        from .core import gpu

        found = gpu.adapters()
        return {"adapters": [a.to_dict() for a in found], "hybrid": gpu.hybrid(found)}

    def set_gpu(self, game_id: str, choice: str) -> dict:
        """High performance ("high"), Power saving ("power") or Let Windows decide ("windows")."""
        from .core import gpu

        lib = self._lib()
        try:
            g = gpu.set_choice(lib, game_id, choice)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "game": self._card(self._lib(), g)}

    def display_info(self, game_id: str) -> dict:
        """The game page's Display rows: engine support, this PC's displays, the choice, the file's value."""
        from .core import display

        lib = self._lib()
        try:
            return {"ok": True, "error": "", **display.summary(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def set_display(self, game_id: str, field: str, value: str) -> dict:
        """The display the game opens on ("display"); written into the game's settings file now."""
        from .core import display

        lib = self._lib()
        try:
            g = display.set_choice(lib, game_id, field, value)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "game": self._card(self._lib(), g), **display.summary(self._lib(), g)}

    def pc_check(self, game_id: str) -> dict:
        """The game's system requirements next to this PC, row by row."""
        from .core import pccheck

        lib = self._lib()
        try:
            game = lib.get(game_id)
            prof = pccheck.current(lib)
        except (LibraryError, OSError) as error:
            return {"level": "unknown", "text": str(error), "rows": [], "pc": ""}
        return {**pccheck.check(lib, game, prof), "pc": pccheck.describe(prof)}

    def preset_info(self, game_id: str) -> dict:
        """Recommended graphics level, the game's choice and what was applied on this PC."""
        from .core import presets

        lib = self._lib()
        try:
            return {"ok": True, "error": "", **presets.summary(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def set_preset(self, game_id: str, choice: str) -> dict:
        """"recommended", "low".."ultra" or "off"; Unreal games get it written now."""
        from .core import presets

        lib = self._lib()
        try:
            game, result = presets.set_choice(lib, game_id, choice)
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "error": "", "result": result}

    def apply_preset(self, game_id: str) -> dict:
        from .core import presets

        lib = self._lib()
        try:
            return {"ok": True, "error": "", "result": presets.apply(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def restore_preset(self, game_id: str) -> dict:
        from .core import presets

        lib = self._lib()
        try:
            return {"ok": True, "error": "", "text": presets.restore(lib, lib.get(game_id))}
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}

    def fetch_requirements(self, game_id: str) -> dict:
        """Get one game's system requirements from Steam now (online, a few seconds)."""
        lib = self._lib()
        try:
            status = gameinfo.fetch_requirements(lib, lib.get(game_id))
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        text = {"done": "", "offline": "No internet connection, or Steam did not answer.",
                "not_found": "No clear match on Steam for this game."}[status]
        return {"ok": status == "done", "error": text}

    def fetch_requirements_all(self) -> dict:
        """Get Steam's system requirements for every game without them (online), one by one."""
        lib = self._lib()
        todo = [(g.id, g.name) for g in lib.games if not g.requirements]
        with self._lock:
            if self._reqs.get("running"):
                return {"ok": False, "error": "Already getting system requirements."}
            self._reqs = {"running": True, "done": 0, "total": len(todo), "found": 0, "none": [],
                          "offline": False, "message": ""}
        threading.Thread(target=self._reqs_all, args=(todo,), daemon=True).start()
        return {"ok": True, "error": "", "total": len(todo)}

    def _reqs_all(self, todo: list[tuple[str, str]]) -> None:
        for i, (gid, name) in enumerate(todo):
            with self._lock:
                self._reqs.update(done=i, current=name)
            try:
                lib = self._lib()
                status = gameinfo.fetch_requirements(lib, lib.get(gid))
            except (LibraryError, OSError):
                status = "not_found"
            with self._lock:
                if status == "done":
                    self._reqs["found"] += 1
                elif status == "offline":
                    self._reqs["offline"] = True
                    break
                else:
                    self._reqs["none"].append(name)
        with self._lock:
            r = self._reqs
            msg = f"System requirements found for {r['found']} of {r['total']} games."
            if r["none"]:
                msg += f" Not on Steam (or no clear match): {', '.join(r['none'][:6])}" + ("…" if len(r["none"]) > 6 else ".")
            if r["offline"]:
                msg = "No internet connection. System requirements were not fetched."
            r.update(running=False, done=r["total"], current="", message=msg)

    def requirements_status(self) -> dict:
        with self._lock:
            return dict(self._reqs)

    def set_game_info(self, game_id: str, fields: dict) -> dict:
        from .core import edit

        try:
            edit.set_info(self._lib(), game_id, dict(fields or {}))
        except LibraryError as error:
            return {"ok": False, "error": str(error)}
        with self._lock:
            self._info.pop(game_id, None)
        return {"ok": True, "error": ""}

    def pick_art(self, game_id: str, kind: str = "cover") -> dict:
        """Ask for an image file and use it as the game's cover (or hero/logo)."""
        import webview

        window = webview.windows[0] if webview.windows else None
        if window is None:
            return {"ok": False, "error": "No window."}
        picked = window.create_file_dialog(
            webview.FileDialog.OPEN, allow_multiple=False,
            file_types=("Images (*.jpg;*.jpeg;*.png;*.webp;*.gif;*.bmp)", "All files (*.*)"))
        if not picked:
            return {"ok": False, "error": ""}
        return self.set_art(game_id, kind, picked[0])

    def set_art(self, game_id: str, kind: str, path: str) -> dict:
        lib = self._lib()
        try:
            art.set_from_file(lib, lib.get(game_id), kind, Path(path))
        except (LibraryError, OSError) as error:
            return {"ok": False, "error": str(error)}
        self._art_cache.pop(game_id, None)
        return {"ok": True}

    def sessions(self) -> dict:
        with self._lock:
            return {k: {**v, "text": format_playtime(max(v["seconds"], 1))} for k, v in self._sessions.items()}


def window_state() -> str:
    """The window size the user last chose: "maximized" (the default) or "normal"."""
    return "normal" if backup.load_settings().get("window_state") == "normal" else "maximized"


def remember_window_state(state: str) -> None:
    if state in ("maximized", "normal") and state != window_state():
        backup.save_settings(window_state=state)


def run(root: Path | None = None, *, x: int | None = None, y: int | None = None,
        width: int = 1280, height: int = 800, debug: bool = False, on_start=None,
        couch: bool = False, play: str = "") -> None:
    """Open the window and block until it closes. on_start(window) runs in a thread (tests).

    play: a game id to start once the window is up (`LaunchPC.exe --play <id>`).
    When a window for this library is already open, the request goes to it and this returns.
    """
    from .core import instance

    root = Path(root or default_root())
    if not instance.claim(root):
        instance.send(root, "play" if play else "show", play)
        return
    import webview

    api = Api(root, couch=couch)
    window = webview.create_window(
        "LaunchPC", html=UI_FILE.read_text(encoding="utf-8"), js_api=api,
        x=x, y=y, width=width, height=height, min_size=(760, 520), background_color="#07080d",
        fullscreen=couch, maximized=window_state() == "maximized",
        frameless=True, easy_drag=False,  # no title bar: the logo menu and the top bar replace it
    )
    from . import frame

    window.events.before_show += frame.prepare
    window.events.closing += api._note_window_size

    def bind_drop() -> None:
        """Folders dropped anywhere on the window: pywebview fills in their full paths."""
        from webview.dom import DOMEventHandler

        try:
            # No pywebview dragover handler: it sends every dragover (dozens a second) to Python,
            # which stalls the page until the drop is lost. The page cancels dragover itself.
            window.dom.document.events.drop += DOMEventHandler(api._on_drop, True, True)
            api._log("drop handler bound")
        except Exception as error:  # an older WebView2 without file paths: "Choose a folder…" still works
            api._log(f"drop handler not bound: {error!r}")

    window.events.loaded += bind_drop
    window.events.loaded += lambda: api._poller is None and api.start_controllers()
    requests = instance.RequestWatcher(root, api._on_request)
    started = []

    def after_load() -> None:
        if started:
            return
        started.append(True)
        requests.start()
        if play:
            threading.Thread(target=api._play_requested, args=(play,), daemon=True).start()

    window.events.loaded += after_load
    icon = str(ICON) if ICON.is_file() else None
    try:
        if on_start is None:
            webview.start(debug=debug, private_mode=True, icon=icon)
        else:
            webview.start(on_start, (window,), debug=debug, private_mode=True, icon=icon)
    finally:
        requests.stop()
        api.shutdown()
