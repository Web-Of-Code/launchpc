"""LaunchPC command line: `python -m launchpc [--library DIR] <command>`."""

from __future__ import annotations

import time
import argparse
import sys
from pathlib import Path

from .engine.gog_library import GogError
from .engine.gog_move import MoveError
from .engine.gog_saves import SaveError

from .core import art, gog_import, play, portable, redist, saves
from .core.library import Library, LibraryError, default_root, find_task, format_playtime, format_size


def cmd_init(args) -> int:
    lib = Library.open(args.library, create=True)
    print(f"Library ready at {lib.root} ({len(lib.games)} games)")
    return 0


def cmd_list(args) -> int:
    lib = Library.open(args.library)
    if not lib.games:
        print(f"The library at {lib.root} is empty. Add a game with `launchpc add <game>`.")
        return 0
    for g in lib.games:
        last = g.last_played.replace("T", " ")[:16] if g.last_played else "never"
        print(f"{g.id:<18} {g.name:<40} {g.store.upper():<5} {format_size(g.size):>9}  "
              f"{format_playtime(g.playtime):>12}  last played {last}")
    return 0


def cmd_gog(args) -> int:
    lib = Library.open(args.library, create=True)
    for game, entry in gog_import.candidates(lib):
        mark = "in library" if entry else "can add"
        print(f"{game.game_id:<12} {game.name:<40} {mark:<11} {game.install_dir}")
    return 0


def firewall_note(lib: Library, game_id: str) -> str:
    """Firewall rules for a game just added from the command line (one admin prompt)."""
    from .core.importer import firewall_note as note

    return note(lib, game_id)


def cmd_add(args) -> int:
    lib = Library.open(args.library, create=True)
    entry, lines = gog_import.import_game(lib, args.game, move=args.move)
    from .core import gpu

    gpu.apply_game(lib, entry.id)
    print(f"{entry.name} is in the library: {lib.folder(entry)}")
    for line in lines + [firewall_note(lib, entry.id)]:
        print(f"  {line}")
    if args.move:
        print(f'Undo with: launchpc remove "{entry.name}" --move-back')
    else:
        print("The original install was not changed or removed.")
    return 0


def cmd_add_in_place(args) -> int:
    from .core import folder_import, gpu

    lib = Library.open(args.library, create=True)
    if not args.folder:
        found = folder_import.in_place_candidates(lib)
        if not found:
            print(f"Every folder in {lib.games_dir} is already a library game.")
        for f in found:
            print(f"{f.name}: {', '.join(folder_import.exe_choices(f)[:4]) or 'no exe found'}")
        return 0
    entry, lines = folder_import.register_in_place(lib, args.folder, name=args.name or "", exe=args.exe or "")
    gpu.apply_game(lib, entry.id)
    print(f"{entry.name} is in the library: {lib.folder(entry)}")
    for line in lines + [firewall_note(lib, entry.id)]:
        print(f"  {line}")
    return 0


def cmd_display(args) -> int:
    from .core import display

    lib = Library.open(args.library)
    if not args.game:
        for m in display.monitors():
            print(f"{m['name']:<14} {m['label']}")
        return 0
    g = lib.find(args.game)
    if args.display is not None:
        g = display.set_choice(lib, g.id, "display", "" if args.display == "game" else args.display)
    s = display.summary(lib, g)
    if not s["supported"]:
        print(f"{g.name}: LaunchPC does not know this game's settings file (RE Engine games only for now).")
        return 0
    c, now = s["choice"], s["now"]
    print(f"{g.name} ({s['engine']}): {s['file']}" + ("" if s["exists"] else " (made by the game on its first start)"))
    print(f"  display   {c['display'] or 'game decides':<14} file: {now.get('display', '') or '-'}")
    if s["display_missing"]:
        print(f"  {c['display']} is not connected now: the game keeps its own display.")
    return 0


def cmd_fresh_saves(args) -> int:
    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else list(lib.games)
    total = 0
    for g in games:
        g = saves.adopt_table(lib, g)
        deletions, links = saves.fresh_plan(lib, g, again=args.again)
        if not deletions and not links:
            continue
        print(f"{g.name}:")
        for path, what, files, size in deletions:
            extra = "" if what == "link" else f"  ({files} files, {format_size(size)})"
            print(f"  DELETE {what}: {path}{extra}")
            total += 1
        for path, target in links:
            print(f"  link   {path}  ->  {target}")
        if args.yes:
            for line in saves.fresh_apply(lib, g, again=args.again):
                print(f"    {line}")
    if not args.yes:
        print(f"\n{total} deletion(s) listed; nothing was changed. Deleting cannot be undone. "
              "Run again with --yes to delete them and link every save folder into the library.")
    return 0


def cmd_find_saves(args) -> int:
    """Save folders outside the library for each game: by name, Unreal project, and with
    --online PCGamingWiki. Changes nothing."""
    from .core import savefind, savesweep
    from .engine.gog_saves import _portable, is_inside, junction_target, known_folders

    lib = Library.open(args.library)
    folders = known_folders()
    if args.unclaimed:
        return _print_unclaimed(lib, folders)
    games = [lib.find(args.game)] if args.game else lib.games
    for g in games:
        r = savesweep.candidates(lib, g, online=args.online, folders=folders)
        found = [f for f in r["found"] if not f["inside"]]  # inside the game folder = already in the library
        known = set(g.save_paths) | set(savefind.table_paths(g.id))
        print(f"{g.name}:")
        for f in found:
            path = Path(f["path"])
            placeholder = _portable(path, folders)
            pointed = junction_target(path)
            if pointed is not None and is_inside(pointed, lib.root):
                mark = "linked"
            elif f["source"].endswith("not created yet"):
                mark = "not yet"
            else:
                mark = "known " if placeholder in known else "new   "
            print(f"  {mark} {placeholder}  ({f['files']} files, {format_size(f['size'])})  [{f['source']}]")
        if not found:
            print("  nothing found; play once, save, then `saves watch`/`find` style search"
                  + ("" if args.online else ", or add --online for PCGamingWiki"))
        if r["offline"]:
            print("  PCGamingWiki could not be reached")
    return 0


def _print_unclaimed(lib: Library, folders: dict) -> int:
    """find-saves --unclaimed: save-like folders no game in any launcher library claims."""
    import time

    from .core import unclaimed

    libs = unclaimed.find_libraries(lib)
    print("Libraries: " + ", ".join(str(l.root) for l in libs))
    rows = unclaimed.find(libs, folders)
    if not rows:
        print("Every save-like folder found is claimed by a game or linked into a library.")
        return 0
    print(f"{len(rows)} save-like folder(s) no game claims (link one with `saves <game> --add <folder>`):")
    for u in rows:
        when = time.strftime("%Y-%m-%d", time.localtime(u.newest)) if u.newest else "-"
        tag = "" if u.kind == "folder" else f"  [{u.kind}]"
        print(f"  {u.placeholder}  ({u.files} files, {format_size(u.size)}, newest {when}){tag}")
    return 0


def cmd_backup(args) -> int:
    from .core import backup

    lib = Library.open(args.library)
    if args.action == "restore":
        if not args.zip:
            raise LibraryError("Usage: launchpc backup restore <backup .zip> [--game <game>]")
        for line in backup.restore(lib, Path(args.zip), args.game):
            print(line)
        return 0
    if args.action == "list":
        s = backup.load_settings()
        print(f"backup folder: {s.get('backup_dir') or 'not set'} | keep {s.get('backup_keep', backup.DEFAULT_KEEP)} | "
              f"automatic daily: {'on' if s.get('auto_backup') else 'off'} | last: {s.get('last_backup') or 'never'}")
        for z in backup.backups():
            print(f"  {z.name}  {format_size(z.stat().st_size)}")
        return 0
    changes = {}
    if args.to:
        dest = Path(args.to).resolve()
        backup.check_dest(lib, dest)
        changes["backup_dir"] = str(dest)
    if args.keep:
        changes["backup_keep"] = args.keep
    if args.auto:
        changes["auto_backup"] = args.auto == "on"
    if changes:
        backup.save_settings(**changes)
    if args.auto and not args.to and not args.keep:
        print(f"Automatic daily backup at app start: {args.auto}")
        return 0
    r = backup.create(lib)
    print(f"Backed up {r.files} files from {r.games} games ({format_size(r.size)}) to {r.path}")
    if r.left_out:
        print(f"Left out {r.left_out} cache, log and crash files ({format_size(r.left_out_size)}): the games rebuild them.")
    for s in r.skipped:
        print(f"  skipped (in use): {s}")
    for old in r.removed:
        print(f"  removed old backup {old.name}")
    return 0


def cmd_shortcut(args) -> int:
    from .core import shortcut

    lib = Library.open(args.library)
    exe = lib.root / "LaunchPC.exe"
    if not exe.is_file():
        raise LibraryError(f"{exe} is missing. Run `launchpc build` first.")
    link = shortcut.create(exe, shortcut.start_menu_dir() / f"{shortcut.NAME}.lnk")
    print(f"Start Menu: {link}")
    if args.desktop:
        print(f"Desktop:    {shortcut.create(exe, shortcut.desktop_dir() / (shortcut.NAME + '.lnk'))}")
    print("To pin: open Start, find LaunchPC, right-click > Pin to Start, or > More > Pin to taskbar.")
    return 0


def cmd_remove(args) -> int:
    from .core import moves

    lib = Library.open(args.library)
    g = lib.find(args.game)
    if not args.move_back:
        raise LibraryError("Only --move-back is supported: it puts a moved game back where it "
                           "came from. LaunchPC never deletes game files.")
    origin = moves.move_back(lib, g)
    print(f"{g.name} moved back to {origin} and taken out of the library.")
    return 0


def cmd_section(args) -> int:
    from .core import organize

    lib = Library.open(args.library)
    act, names = args.action, args.names
    need = {"list": 0, "add": 1, "remove": 1, "rename": 2, "set": 2}[act]
    if len(names) != need:
        usage = {"add": "section add <name>", "remove": "section remove <name>",
                 "rename": "section rename <old> <new>", "set": "section set <game> <section>",
                 "list": "section list"}[act]
        raise LibraryError(f"Usage: {usage} (put names with spaces in quotes).")
    if act == "add":
        print(f"Added the section \"{organize.add_section(lib, names[0])}\".")
    elif act == "rename":
        print(f"Renamed the section to \"{organize.rename_section(lib, names[0], names[1])}\".")
    elif act == "remove":
        name, n = organize.remove_section(lib, names[0])
        first = f"\"{lib.sections[0]}\"" if lib.sections else "no section (none are left)"
        print(f"Removed the section \"{name}\"; {n} game(s) now show in {first}.")
    elif act == "set":
        g = lib.find(names[0])
        g = organize.set_section(lib, g.id, names[1])
        print(f"{g.name} is now in \"{lib.section_of(g)}\"." if g.section
              else f"{g.name} has no section of its own now.")
    if act != "list":
        lib = Library.open(args.library)
    if not lib.sections:
        print("No sections: every game shows together. Add one with `section add <name>`.")
        return 0
    for row in organize.sections(lib):
        print(f"{row['name']:<32} {row['games']} game(s)")
        if args.games:
            for g in sorted(lib.games, key=lambda g: g.name.lower()):
                if lib.section_of(g) == row["name"]:
                    print(f"    {g.name}")
    return 0


def cmd_test(args) -> int:
    from .engine import launch

    lib = Library.open(args.library)
    g = lib.find(args.game)
    task = find_task(g, args.task)
    client = launch.STEAM if g.store == "steam" else launch.GALAXY
    print(f"Starting {g.name} with {client.name} closed for {args.seconds}s...")
    result = launch.launch_test(lib.exe(g, task), lib.folder(g), args.seconds,
                                arguments=task.arguments, working_dir=lib.working_dir(g, task),
                                client=client)
    print(result.verdict)
    return 0 if result.outcome == "runs" else 2


def cmd_window_mode(args) -> int:
    from .core import fullscreen

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else sorted(lib.games, key=lambda g: g.name.lower())
    if args.mode is not None:
        g = fullscreen.set_mode(lib, games[0].id, args.mode)
        print(f"{g.name}: {'borderless fullscreen' if not g.window else 'the game decides'}")
        return 0
    for g in games:
        files = [p.name for p, _, _ in fullscreen.plan(lib, g)]
        print(f"{'borderless' if not g.window else 'game':<11} {g.name}" + (f"  (files: {', '.join(files)})" if files else ""))
    return 0


def cmd_no_virtual(args) -> int:
    from .core import vdisplay

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else sorted(lib.games, key=lambda g: g.name.lower())
    if args.value is not None:
        games = [vdisplay.set_flag(lib, games[0].id, args.value)]
    for g in games:
        print(f"{'on' if g.no_virtual else 'off':<4} {g.name}")
    return 0


def cmd_no_window_retry(args) -> int:
    from .core import play

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else sorted(lib.games, key=lambda g: g.name.lower())
    if args.value is not None:
        games = [play.set_no_window_retry(lib, games[0].id, args.value)]
    for g in games:
        print(f"{f'{g.no_window_retry} s' if g.no_window_retry else 'off':<6} {g.name}")
    return 0


def cmd_check_window(args) -> int:
    from .core import windowcheck

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else sorted(lib.games, key=lambda g: g.name.lower())
    bad = 0
    for g in games:
        print(f"{g.name}: watching for {args.seconds}s...", flush=True)
        try:
            r = windowcheck.check(lib, g, args.seconds)
        except Exception as e:  # one game failing must not stop the rest
            print(f"  could not check: {e}", flush=True)
            bad += 1
            continue
        print(f"  {windowcheck.verdict(r)}", flush=True)
        bad += not (r["final"] and r["final"]["state"] == "fullscreen" and not r["popups"])
        time.sleep(args.gap)
    return 1 if bad else 0


def cmd_info(args) -> int:
    lib = Library.open(args.library)
    g = lib.find(args.game)
    print(f"{g.name}  ({g.id})")
    print(f"  store       {g.store.upper()}")
    print(f"  folder      {lib.folder(g)}")
    print(f"  size        {format_size(g.size)} in {g.files} files")
    print(f"  playtime    {format_playtime(g.playtime)}")
    print(f"  last played {g.last_played.replace('T', ' ') if g.last_played else 'never'}")
    if g.dlc:
        print(f"  DLC         {', '.join(g.dlc)}")
    for t in g.tasks:
        star = "*" if t.primary else " "
        print(f"  task {star} {t.name}: {t.exe} {t.arguments}".rstrip())
    locs = saves.locations(lib, g)
    if not locs:
        print("  saves       unknown (add with `launchpc saves <game> --add <folder>`)")
    for loc in locs:
        print(f"  saves       {loc.path}  [{loc.status}]")
    if g.art:
        print(f"  art         {lib.root / g.art}")
    if g.released:
        print(f"  released    {g.released}")
    for label, values in (("developer", g.developers), ("publisher", g.publishers), ("genres", g.genres)):
        if values:
            print(f"  {label:<11} {', '.join(values)}")
    if g.description:
        print(f"  about       {g.description}")
    return 0


def cmd_fetch_info(args) -> int:
    from .core import gameinfo

    lib = Library.open(args.library)
    if args.all:
        games = [g for g in lib.games if gameinfo.missing(lib, g) or args.replace_art]
    elif args.game:
        games = [lib.find(args.game)]
    else:
        raise LibraryError("Usage: launchpc fetch-info <game> [--name <search>] [--pick steam:<id>|gog:<id>] | --all")
    code = 0
    for g in games:
        result = gameinfo.fetch(lib, lib.get(g.id), pick=args.pick or "", query=args.name or "",
                                replace_art=args.replace_art)
        print(result.message)
        for line in result.lines:
            print(f"  {line}")
        for c in result.candidates:
            year = f" ({c['year']})" if c["year"] else ""
            print(f"  {c['source']:<18} {c['name']}{year}")
        if result.status == "choose":
            print("  Run again with --pick <one of the above>.")
        if result.status == "offline":
            return 2
        code = code or (0 if result.status == "done" else 1)
    if not games:
        print("Every game already has its info and artwork.")
    return code


def cmd_play(args) -> int:
    lib = Library.open(args.library)
    g = lib.find(args.game)
    pid = play.start(lib, g, args.task)
    print(f"Started {g.name} (PID {pid}).")
    if args.no_track:
        return 0
    print("Tracking playtime until the game closes (Ctrl+C stops tracking, not the game)...")
    try:
        seconds = play.track(lib, g)
    except KeyboardInterrupt:
        print("Stopped tracking; the time so far was saved.")
        return 0
    total = lib.get(g.id).playtime
    print(f"Played {format_playtime(seconds)}; total {format_playtime(total)}.")
    return 0


def cmd_saves(args) -> int:
    from .engine import gog_saves

    lib = Library.open(args.library)
    g = lib.find(args.game)
    if args.watch:
        gog_saves.watch(saves.as_gog_game(lib, g))
        print(f"Watching from now. Play {g.name}, save, quit, then run: launchpc saves \"{g.name}\" --find")
        return 0
    if args.find:
        hits = gog_saves.find(saves.as_gog_game(lib, g))
        if not hits:
            print("No folder changed since --watch. Did the game save?")
        for folder, count in hits:
            print(f"  {count:>4} changed files  {folder}")
        print("Add the right one with: launchpc saves <game> --add <folder>, then fresh-saves <game>.")
        return 0
    if args.add:
        loc = gog_saves.add_custom(saves.as_gog_game(lib, g), Path(args.add))
        print(f"Recorded {loc.path} (stored in {lib.folder(g) / 'Saves' / gog_saves.CUSTOM_FILE})")
    if args.add or args.link:
        for line in saves.link_all(lib, g):
            print(f"  {line}")
    for loc in saves.locations(lib, g):
        print(f"{loc.path}  [{loc.status}]  ->  {loc.target}")
    if not saves.locations(lib, g):
        print("No save folder known. Use --add <folder>.")
    return 0


def cmd_app(args) -> int:
    from . import app

    app.run(args.library, x=args.x, y=args.y, width=args.width, height=args.height, debug=args.debug,
            couch=args.couch, play=args.play)
    return 0


def cmd_relink(args) -> int:
    lib = Library.open(args.library)
    notes = portable.relink(lib)
    for n in notes:
        if n.level != "ok" or args.verbose:
            print(f"{n.level:<5} {n.game + ': ' if n.game else ''}{n.text}")
    fixed = sum(n.level == "fixed" for n in notes)
    warn = sum(n.level == "warn" for n in notes)
    print(f"Saves checked: {fixed} fixed, {warn} need attention, {len(notes) - fixed - warn} already fine.")
    return 1 if warn else 0


def cmd_move_library(args) -> int:
    lib = Library.open(args.library)
    new, notes = portable.move_library(lib, args.dest)
    for n in notes:
        if n.level != "ok":
            print(f"  {n.level:<5} {n.game}: {n.text}")
    print(f"The library now lives at {new.root}. The old folder {lib.root} was kept (see MOVED.txt);")
    print("delete it yourself once you have checked the new one.")
    return 0


def cmd_redist(args) -> int:
    lib = Library.open(args.library)
    if args.action == "collect":
        for line in redist.collect(lib):
            print(line)
    else:
        index = redist.load_index(lib)
        if not index:
            print("No installers in the library yet. Run `launchpc redist collect`.")
        for key, entry in sorted(index.items()):
            print(f"{key:<12} {entry['label']:<55} {entry['version']:<16} {entry['file']}")
    return 0


def cmd_runtimes(args) -> int:
    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else lib.games
    missing_any = False
    for g in games:
        needs, unknown = redist.check(lib, g)
        if not needs and not unknown:
            print(f"{g.name}: every runtime it needs is on this PC")
            continue
        missing_any = True
        for n in needs:
            where = f"installer in library ({n.kind})" if n.bundled else "no installer in the library"
            print(f"{g.name}: MISSING {n.label} [{', '.join(n.dlls)}] - {where}")
            if args.install and n.bundled:
                code = redist.install(lib, n.kind)
                print(f"  installer exit code {code}" + (" (restart needed)" if code == 3010 else ""))
        if unknown:
            print(f"{g.name}: MISSING {', '.join(unknown)} (no known redistributable)")
    return 1 if missing_any and not args.install else 0


def cmd_build(args) -> int:
    from . import build

    lib = Library.open(args.library)
    exe = build.build(lib)
    print(f"Built {exe} ({exe.stat().st_size / 1024**2:.0f} MB)")
    return 0


def cmd_gpu(args) -> int:
    from .core import gpu

    lib = Library.open(args.library)
    found = gpu.adapters()
    if not args.game:
        for a in found:
            print(f"{a.name:<40} {a.vendor:<8} {a.vram_text:>7}  {'integrated' if a.integrated else 'dedicated'}")
        if not found:
            print("No GPU found (DXGI not available).")
        changed = gpu.apply(lib)
        print(f"GPU preference written for {len(changed)} exe(s); the rest were already set.")
        return 0
    game = lib.find(args.game)
    if args.set:
        game = gpu.set_choice(lib, game.id, args.set)
    s = gpu.summary(lib, game, found)
    print(f"{game.name}: {s['label']} -> {s['chip'] or 'no GPU found'}")
    for e in s["exes"]:
        pref = {2: "High performance", 1: "Power saving", 0: "Windows decides"}.get(e["preference"], "not set")
        print(f"  {e['exe']}: {pref}")
    return 0


def cmd_firewall(args) -> int:
    from .core import firewall

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else None
    if args.action == "remove":
        firewall.remove()
        print(f"Removed the firewall rules in the group \"{firewall.GROUP}\".")
        return 0
    if args.action == "apply":
        try:
            added = firewall.apply(lib, games)
        except firewall.FirewallError as error:
            print(f"Firewall rules not added: {error}")
            return 1
        print(f"Added {len(added)} inbound Block rule(s)." if added else "Every exe already has a firewall rule.")
        return 0
    todo = firewall.missing(lib, games)
    for gid, exes in todo.items():
        print(f"{lib.get(gid).name}:")
        for exe in exes:
            print(f"  no rule  {exe}")
    n = sum(len(v) for v in todo.values())
    print(f"{n} exe(s) in {len(todo)} game(s) can still show the Windows network prompt." if n
          else "Every exe already has a firewall rule.")
    return 0


def cmd_pc(args) -> int:
    from .core import gameinfo, pccheck

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else lib.games
    if args.fetch:
        for g in games:
            if g.requirements and not args.game:
                continue
            status = gameinfo.fetch_requirements(lib, g)
            print(f"{g.name:<44} {status}")
            if status == "offline":
                return 1
        lib = Library.open(args.library)
        games = [lib.get(g.id) for g in games]
    prof = pccheck.current(lib)
    if not args.game:
        print(f"This PC: {pccheck.describe(prof)}")
        for g in games:
            c = pccheck.check(lib, g, prof)
            print(f"  {g.name:<44} {c['text']}")
        return 0
    c = pccheck.check(lib, games[0], prof)
    print(f"{games[0].name}: {c['text']}" + (f" (from {c['source']})" if c["source"] else ""))
    for r in c["rows"]:
        mark = {"rec": "ok ", "min": "min", "below": "LOW", "unknown": " ? "}[r["result"]]
        print(f"  [{mark}] {r['item']:<13} min: {r['minimum'] or '-'} | rec: {r['recommended'] or '-'} | "
              f"this PC: {r['have']}{' (approx.)' if r['approx'] else ''}")
    return 0


def cmd_preset(args) -> int:
    from .core import presets

    lib = Library.open(args.library)
    games = [lib.find(args.game)] if args.game else lib.games
    if args.game and args.set:
        game, result = presets.set_choice(lib, games[0].id, args.set)
        print(f"{game.name}: {args.set}" + (f", written to {result['path']}" if result else ""))
        return 0
    if args.game and args.apply:
        r = presets.apply(lib, games[0])
        print(f"{games[0].name}: {presets.LABELS[r['level']]} written to {r['path']}")
        return 0
    if args.game and args.restore:
        print(presets.restore(lib, games[0]))
        return 0
    for g in games:
        s = presets.summary(lib, g)
        kind = ("UE5" if s["ue5"] else "UE4") if s["unreal"] else "-"
        done = s["applied"].get("level", "")
        print(f"{g.name:<44} {presets.LABELS.get(s['recommended'], '?'):<7} {kind:<4} choice: {s['choice']:<11} "
              f"applied here: {presets.LABELS.get(done, 'no')}")
        if args.game:
            print(f"  why: {s['why']}")
            print(f"  file: {s['ini'] or s['default_ini'] or '-'} ({s['ini_level'] or 'none'})")
    return 0


def cmd_art(args) -> int:
    lib = Library.open(args.library)
    if args.action == "set":
        if not args.game or not args.file:
            raise LibraryError("Usage: launchpc art set <game> <image file> [--kind cover|hero|logo|header]")
        g = lib.find(args.game)
        dest = art.set_from_file(lib, g, args.kind, Path(args.file))
        print(f"{g.name}: {args.kind} -> {dest}")
        return 0
    games = [lib.find(args.game)] if args.game else lib.games
    for g in games:
        if args.action == "refresh":
            lines = art.refresh(lib, lib.get(g.id), overwrite=args.overwrite)
            print(f"{g.name}: " + ("; ".join(lines) if lines else "nothing new"))
        else:
            have = art.files(lib, lib.get(g.id))
            print(f"{g.name:<40} " + (", ".join(sorted(have)) if have else "no artwork"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="launchpc", description="Portable offline game library.")
    parser.add_argument("--library", type=Path, default=None,
                        help=f"library folder (default: {default_root()})")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("app", help="Open the LaunchPC window")
    p.add_argument("--x", type=int)
    p.add_argument("--y", type=int)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=800)
    p.add_argument("--debug", action="store_true", help="open the web inspector")
    p.add_argument("--couch", action="store_true", help="full screen, controller-first")
    p.add_argument("--play", default="", help="start this game (its id) once the window is up")
    p.set_defaults(func=cmd_app)
    p = sub.add_parser("relink", help="Point every game's save folders into this library (runs at app start)")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_relink)
    p = sub.add_parser("move-library", help="Verified copy of the whole library to a new folder; the old one stays")
    p.add_argument("dest", type=Path)
    p.set_defaults(func=cmd_move_library)
    p = sub.add_parser("redist", help="Offline VC++/DirectX installers kept in the library")
    p.add_argument("action", choices=("list", "collect"), nargs="?", default="list")
    p.set_defaults(func=cmd_redist)
    p = sub.add_parser("runtimes", help="Check games for missing VC++/DirectX runtimes on this PC")
    p.add_argument("game", nargs="?")
    p.add_argument("--install", action="store_true", help="run the bundled installer for what is missing")
    p.set_defaults(func=cmd_runtimes)
    p = sub.add_parser("art", help="Show, refresh (local caches) or set a game's artwork")
    p.add_argument("action", choices=("list", "refresh", "set"), nargs="?", default="list")
    p.add_argument("game", nargs="?")
    p.add_argument("file", nargs="?", help="image file for `set`")
    p.add_argument("--kind", choices=art.KINDS, default="cover")
    p.add_argument("--overwrite", action="store_true", help="refresh: replace existing images")
    p.set_defaults(func=cmd_art)
    p = sub.add_parser("gpu", help="This PC's GPUs; set each game's GPU (High performance by default)")
    p.add_argument("game", nargs="?", help="one library game (default: list GPUs and write every game's choice)")
    p.add_argument("--set", choices=("high", "power", "windows"), help="High performance, Power saving or Let Windows decide")
    p.set_defaults(func=cmd_gpu)
    p = sub.add_parser("firewall", help="Firewall rules so games never show the Windows network prompt")
    p.add_argument("action", choices=("list", "apply", "remove"), nargs="?", default="list",
                   help="list exes without a rule, add inbound Block rules (one admin prompt), or remove the app's rules")
    p.add_argument("game", nargs="?", help="one library game (default: every game)")
    p.set_defaults(func=cmd_firewall)
    p = sub.add_parser("pc", help="This PC against each game's system requirements (from Steam)")
    p.add_argument("game", nargs="?", help="one library game (default: every game)")
    p.add_argument("--fetch", action="store_true", help="get missing system requirements from Steam first (online)")
    p.set_defaults(func=cmd_pc)
    p = sub.add_parser("preset", help="Recommended graphics level per game; Unreal games get it written")
    p.add_argument("game", nargs="?")
    p.add_argument("--set", choices=("recommended", "low", "medium", "high", "ultra", "off"),
                   help="the level to use (off: leave the game's own settings)")
    p.add_argument("--apply", action="store_true", help="write the level now")
    p.add_argument("--restore", action="store_true", help="put back the game's own settings file")
    p.set_defaults(func=cmd_preset)
    p = sub.add_parser("fetch-info", help="Release date, description and missing artwork from Steam/GOG (online)")
    p.add_argument("game", nargs="?")
    p.add_argument("--all", action="store_true", help="every game missing info or cover/hero art")
    p.add_argument("--pick", help="store page to use, e.g. steam:214490 or gog:1207658805")
    p.add_argument("--name", help="search the stores by this name and list the matches")
    p.add_argument("--replace-art", action="store_true", help="replace artwork the game already has")
    p.set_defaults(func=cmd_fetch_info)
    sub.add_parser("build", help="Package LaunchPC.exe into the library (PyInstaller)").set_defaults(func=cmd_build)
    sub.add_parser("init", help="Create an empty library").set_defaults(func=cmd_init)
    sub.add_parser("list", help="Games in the library").set_defaults(func=cmd_list)
    sub.add_parser("gog", help="Installed GOG games that can be added").set_defaults(func=cmd_gog)
    p = sub.add_parser("add", help="Copy one installed GOG game into the library (verified; the original stays)")
    p.add_argument("game", help="GOG game ID or part of the name")
    p.add_argument("--move", action="store_true",
                   help="rename the folder into the library (same drive) instead of copying; "
                        "the game then has nothing to do with GOG")
    p.set_defaults(func=cmd_add)
    p = sub.add_parser("add-in-place", help="Add a game folder already in <library>\games, without copying it "
                                             "(no folder: list the folders not in the library yet)")
    p.add_argument("folder", nargs="?", help="folder name in <library>\games, or its full path")
    p.add_argument("--name", help="name in the library (default: the folder name)")
    p.add_argument("--exe", help="launch exe, relative to the folder (default: the first choice listed)")
    p.set_defaults(func=cmd_add_in_place)
    p = sub.add_parser("display", help="The display a game opens on (RE Engine games); "
                                        "no game: list this PC's displays")
    p.add_argument("game", nargs="?")
    p.add_argument("--display", help="main, a display name such as \\.\DISPLAY1, or game (the game decides)")
    p.set_defaults(func=cmd_display)
    p = sub.add_parser("info", help="Show a library game")
    p.add_argument("game")
    p.set_defaults(func=cmd_info)
    p = sub.add_parser("play", help="Play a library game and track playtime")
    p.add_argument("game")
    p.add_argument("--task", help="launch task name (default: the primary one)")
    p.add_argument("--no-track", action="store_true", help="start the game and return at once")
    p.set_defaults(func=cmd_play)
    p = sub.add_parser("fresh-saves", help="Fresh start: delete old saves, link save folders into the library")
    p.add_argument("game", nargs="?", help="one library game (default: all)")
    p.add_argument("--yes", action="store_true", help="really delete and link (default: only list)")
    p.add_argument("--again", action="store_true",
                   help="also save folders already started fresh (deletes the saves made since)")
    p.set_defaults(func=cmd_fresh_saves)
    p = sub.add_parser("find-saves", help="List folders on this PC that look like a game's save folder")
    p.add_argument("game", nargs="?", help="one library game (default: all)")
    p.add_argument("--online", action="store_true", help="also ask PCGamingWiki where the game saves")
    p.add_argument("--unclaimed", action="store_true",
                   help="list save-like folders that no game in any launcher library claims")
    p.set_defaults(func=cmd_find_saves)
    p = sub.add_parser("backup", help="Back up every game's saves into one zip (or list / restore)")
    p.add_argument("action", nargs="?", choices=("create", "list", "restore"), default="create")
    p.add_argument("zip", nargs="?", help="restore: the backup .zip")
    p.add_argument("--game", help="restore: only this game")
    p.add_argument("--to", help="backup folder (remembered on this PC); pick another drive")
    p.add_argument("--keep", type=int, help="how many backups to keep (default 10)")
    p.add_argument("--auto", choices=("on", "off"), help="automatic daily backup when the app starts")
    p.set_defaults(func=cmd_backup)
    p = sub.add_parser("shortcut", help="Start Menu shortcut to LaunchPC.exe (to pin it)")
    p.add_argument("--desktop", action="store_true", help="also a desktop shortcut")
    p.set_defaults(func=cmd_shortcut)
    p = sub.add_parser("remove", help="Take a game out of the library (--move-back undoes a move)")
    p.add_argument("game")
    p.add_argument("--move-back", action="store_true")
    p.set_defaults(func=cmd_remove)
    p = sub.add_parser("section", help="Sections: split the library into groups shown one at a time")
    p.add_argument("action", choices=("list", "add", "rename", "remove", "set"), nargs="?", default="list")
    p.add_argument("names", nargs="*", help="add <name> | rename <old> <new> | remove <name> | "
                                            "set <game> <section> (\"\" takes the game out of its section)")
    p.add_argument("--games", action="store_true", help="list the games in each section")
    p.set_defaults(func=cmd_section)
    p = sub.add_parser("window-mode", help="Borderless fullscreen (default) or the game's own window choice")
    p.add_argument("game", nargs="?", help="a library game (default: list every game)")
    p.add_argument("mode", nargs="?", choices=("borderless", "game"))
    p.set_defaults(func=cmd_window_mode)
    p = sub.add_parser("no-virtual", help="Virtual displays off the desktop while the game runs (old games that hang with them)")
    p.add_argument("game", nargs="?", help="a library game (default: list every game)")
    p.add_argument("value", nargs="?", choices=("on", "off"))
    p.set_defaults(func=cmd_no_virtual)
    p = sub.add_parser("no-window-retry",
                       help="A start with no window after this many seconds is ended and started again once")
    p.add_argument("game", nargs="?", help="a library game (default: list every game)")
    p.add_argument("value", nargs="?", help="seconds (at least 10), or off")
    p.set_defaults(func=cmd_no_window_retry)
    p = sub.add_parser("check-window", help="Start a game as Play does, check it opens fullscreen with no popups, close it")
    p.add_argument("game", nargs="?", help="one library game (default: every game, one after another)")
    p.add_argument("--seconds", type=int, default=45)
    p.add_argument("--gap", type=int, default=8, help="seconds between games")
    p.set_defaults(func=cmd_check_window)
    p = sub.add_parser("test", help="Start a library game with its store client closed, then close it")
    p.add_argument("game")
    p.add_argument("--task")
    p.add_argument("--seconds", type=int, default=20)
    p.set_defaults(func=cmd_test)
    p = sub.add_parser("saves", help="Show or link a library game's save folders")
    p.add_argument("game")
    p.add_argument("--add", metavar="FOLDER", help="record a save folder and link it")
    p.add_argument("--link", action="store_true", help="link every known save folder")
    p.add_argument("--watch", action="store_true", help="note the time before you play (to find the save folder)")
    p.add_argument("--find", action="store_true", help="after playing: folders with files changed since --watch")
    p.set_defaults(func=cmd_saves)
    return parser


def main(argv: list[str] | None = None) -> int:
    # A console or pipe in cp1252 cannot show every folder name ("Resident Evil - biohazard@HD"):
    # write a stand-in for such a character instead of stopping with UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (LibraryError, GogError, MoveError, SaveError, RuntimeError,
            OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
