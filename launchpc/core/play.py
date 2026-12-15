"""Start a library game and track how long it runs.

The game counts as running while any process runs from its library folder
(`launch.game_pids`), so launchers that start the real exe and exit are tracked too.
last_played is written when the game starts; playtime is added every minute and at the end,
so an interrupted session loses at most a minute.
Saves are linked into the library before the game starts and after it closes (core.autosaves);
`on_saves` gets the notes (what was linked, what could not be).
"""

from __future__ import annotations

import time
from typing import Callable

from ..engine import launch

from . import history
from .library import Game, Library, LibraryError, find_task

STARTUP_GRACE = 30   # seconds to wait for a first game process
FLUSH_EVERY = 60
HANG_LIMIT = 120     # seconds a game may run on with no window after it had one, then it is ended
END_WAIT = 10        # seconds to wait for a game's processes to end before a retry


def has_window(pids) -> bool:
    """Any visible top-level window (minimised counts) of these processes."""
    from .windowcheck import top_windows

    pids = set(pids)
    return any(w["pid"] in pids for w in top_windows().values())


def start(lib: Library, game: Game, task_name: str | None = None,
          on_saves: Callable[[list[dict]], None] | None = None, *, record: bool = True) -> int:
    """Launch the game and record last_played (not with record=False: checks). Returns the PID."""
    task = find_task(game, task_name or game.launch_task or None)
    folder = lib.folder(game)
    if not folder.is_dir():
        raise LibraryError(f"The game folder {folder} is missing.")
    if launch.game_pids(folder):
        raise LibraryError(f"{game.name} is already running.")
    arguments = " ".join(x for x in (task.arguments, game.extra_args) if x)
    from . import autosaves, display, fullscreen, presets

    notes = autosaves.before_play(lib, game)  # saves land in the library from the first one
    if on_saves and notes:
        on_saves(notes)
    display.before_play(lib, game)  # the display the game opens on (RE Engine games)
    presets.before_play(lib, game)  # Unreal games: the recommended graphics level, once per PC
    fullscreen.before_play(lib, game)  # exclusive fullscreen -> a window the watcher makes borderless
    from . import vdisplay

    vdisplay.restore_leftover(lib)  # a setup an earlier crash left changed
    vdisplay.before_play(lib, game)  # old games that hang with a virtual display on the desktop
    try:
        pid = _launch(lib, game, task)
    except BaseException:
        vdisplay.after_play(lib)
        raise
    if record:
        lib.update(game.id, lambda g: setattr(g, "last_played", time.strftime("%Y-%m-%dT%H:%M:%S")))
    return pid


def _launch(lib: Library, game: Game, task) -> int:
    """Start the task's exe (the first start and a retry); play.log gets the line."""
    from . import fullscreen, playlog

    arguments = " ".join(x for x in (task.arguments, game.extra_args) if x)
    exe, layers = lib.exe(game, task), fullscreen.compat_layers(lib, game)
    try:
        pid = launch.play(exe, arguments, lib.working_dir(game, task), layers)
    except BaseException as error:
        playlog.write(lib, game, f"start {exe} failed: {error}")
        raise
    playlog.started(lib, game, exe, arguments, pid, layers)
    return pid


def end_all(folder, wait: float = END_WAIT) -> bool:
    """End every process from the game folder; True once none is left (within wait seconds)."""
    deadline = time.monotonic() + wait
    while True:
        pids = launch.game_pids(folder)
        if not pids:
            return True
        if time.monotonic() >= deadline:
            return False
        launch._kill(pids)
        time.sleep(0.5)


def set_no_window_retry(lib: Library, game_id: str, value: str) -> Game:
    v = (value or "").strip().lower()
    if v in ("off", "0", ""):
        seconds = 0
    elif v.isdigit() and int(v) >= 10:
        seconds = int(v)
    else:
        raise LibraryError("No-window retry: a number of seconds (10 or more), or off.")
    return lib.update(game_id, lambda g: setattr(g, "no_window_retry", seconds))


def track(lib: Library, game: Game, *, poll: float = 5.0,
          on_tick: Callable[[float], None] | None = None,
          on_saves: Callable[[list[dict]], None] | None = None,
          on_forced: Callable[[str], None] | None = None) -> float:
    """Wait until the game's processes are gone, adding the time to its playtime.

    Returns this session's seconds. Time starts when the game was launched (call right after
    start) and ends at the last poll that still saw the game: a window once it has had one,
    else a process. A game that keeps running with no window for HANG_LIMIT seconds after it
    had one (it hung while quitting) is ended; on_forced gets a line saying so.
    With `no_window_retry` set, a start that has shown no window after that many seconds (GTA V
    sometimes hangs at start, then crashes, 2026-12-06) is ended and started again once; if the
    second start shows none either, it is ended too and on_forced says so.
    """
    folder = lib.folder(game)
    wall_start = time.time()
    began = time.monotonic()
    attempt_began = began
    retries = 1 if game.no_window_retry else 0
    last_alive = began
    credited = 0.0
    seen = had_window = False
    windowless_since: float | None = None
    next_flush = began + FLUSH_EVERY
    from . import fullscreen, playlog

    tracker = playlog.track(lib, game)  # play.log: processes, windows, crash dumps
    forced = False
    watcher = fullscreen.watch(lib, game, log=tracker.log if tracker else None)  # borderless fullscreen

    def credit() -> None:
        nonlocal credited
        delta = (last_alive - began) - credited
        if delta > 0:
            lib.update(game.id, lambda g: setattr(g, "playtime", g.playtime + delta))
            credited += delta

    try:
        while True:
            time.sleep(poll)
            now = time.monotonic()
            pids = launch.game_pids(folder)
            if pids:
                seen = True
                try:
                    shown = has_window(pids)
                except OSError:
                    shown = True  # cannot tell: never end a game on a failed look
                if shown:
                    had_window, windowless_since, last_alive = True, None, now
                elif not had_window:
                    last_alive = now  # still starting up
                    limit = game.no_window_retry
                    if limit and now - attempt_began >= limit:
                        log = tracker.log if tracker else (lambda m: playlog.write(lib, game, m))
                        log(f"no window {limit} s after the start: ending the game's processes")
                        gone = end_all(folder)
                        if retries and gone:
                            retries -= 1
                            log("starting it again")
                            try:
                                _launch(lib, game, find_task(game, game.launch_task or None))
                            except (LibraryError, RuntimeError, OSError) as error:
                                if on_forced:
                                    on_forced(f"{game.name} showed no window and could not be started again: {error}")
                                break
                            attempt_began, seen = time.monotonic(), False
                            continue
                        forced = True
                        if on_forced:
                            on_forced(f"{game.name} showed no window, also after a second start, so LaunchPC "
                                      "ended it. Try starting it again." if gone else
                                      f"{game.name} showed no window and some of its processes could not be ended.")
                        break
                else:
                    windowless_since = windowless_since or now
                    if now - windowless_since >= HANG_LIMIT:
                        forced = True
                        launch._kill(launch.game_pids(folder))
                        if on_forced:
                            wait = f"{HANG_LIMIT // 60:g} minutes" if HANG_LIMIT >= 120 else f"{HANG_LIMIT:g} seconds"
                            on_forced(f"{game.name} kept running for {wait} after its window closed, "
                                      "so LaunchPC ended it.")
                        break
            elif seen or now - attempt_began > STARTUP_GRACE:
                break
            if on_tick:
                on_tick(last_alive - began)
            if now >= next_flush:
                credit()
                next_flush = now + FLUSH_EVERY
    finally:
        if watcher:
            watcher.stop()
        if tracker:
            tracker.stop(last_alive - began, forced)
        credit()
        try:
            history.record(lib, game.id, wall_start, last_alive - began)
        except OSError:
            pass  # the session still counts in playtime; only the history line is lost
        try:
            from . import presets

            presets.after_play(lib, lib.get(game.id))
        except Exception:
            pass  # never lose a session over the graphics preset
        try:
            from . import vdisplay

            vdisplay.after_play(lib)  # virtual displays back on the desktop
        except Exception:
            pass  # put back at the next start of LaunchPC or of a game
        from . import autosaves

        notes = autosaves.after_play(lib, game, wall_start)  # never raises
        if on_saves and notes:
            on_saves(notes)
    return last_alive - began
