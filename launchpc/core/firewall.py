"""Windows Firewall rules that keep library games from showing the "allow networks" prompt.

Windows asks "Do you want to allow public and private networks to access this app?" the first
time an exe opens a listening port and no firewall rule names that exe. A game moved to a new
folder is a new path, so it asks again. Any rule for the exe, Allow or Block, stops the prompt.

This module gives every exe in a game's folder (not under Saves\\) an inbound Block rule:
games can still connect out, nothing on the network can connect in. Exes that already have
any rule (the user's own Allow or Block, an earlier batch) are left alone. Reading rules needs
no admin rights; adding or removing them runs one elevated PowerShell batch, so Windows shows
one admin (UAC) prompt per batch and the user decides.

All of the app's rules share one group (GROUP), so `remove` deletes only those.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from ..engine.gog_move import NO_WINDOW

from .library import Game, Library
from .settings import load_settings, save_settings

APP = "LaunchPC"
GROUP = f"{APP} games"
SAVES_DIR = "Saves"


class FirewallError(Exception):
    """Raised when rules could not be read or the elevated batch did not run."""


class RulesMissing(FirewallError):
    """The elevated batch reported success, but Windows does not list every rule it was given."""


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.expandvars(str(path))))


def game_exes(lib: Library, game: Game) -> list[Path]:
    """Every .exe in the game's folder, except under its Saves\\ folder."""
    folder = lib.folder(game)
    if not folder.is_dir():
        return []
    out = []
    for root, dirs, files in os.walk(folder):
        if Path(root) == folder:
            dirs[:] = [d for d in dirs if d.lower() != SAVES_DIR.lower()]
        out += [Path(root) / f for f in files if f.lower().endswith(".exe")]
    return sorted(out, key=lambda p: str(p).lower())


def _run_ps(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, creationflags=NO_WINDOW, check=False)


def _runner(run):
    return run or _run_ps  # looked up at call time, so tests can swap _run_ps for a fake


def ruled_programs(run=None) -> set[str]:
    """Normalized paths of every program named by any firewall rule on this PC."""
    r = _runner(run)("Get-NetFirewallApplicationFilter | ForEach-Object { $_.Program } | Sort-Object -Unique")
    if r.returncode != 0:
        raise FirewallError(f"Firewall rules could not be read: {r.stderr.strip() or r.returncode}")
    return {_norm(line.strip()) for line in r.stdout.splitlines()
            if line.strip() and line.strip().lower() != "any"}


def rule_name(lib: Library, game: Game, exe: Path) -> str:
    try:
        inner = exe.relative_to(lib.folder(game))
    except ValueError:
        inner = Path(exe.name)
    return f"{APP}: {game.name} ({inner})"


def missing(lib: Library, games: list[Game] | None = None, *, ruled: set[str] | None = None,
            run=None) -> dict[str, list[Path]]:
    """{game id: exes with no firewall rule}; games whose exes all have one are left out."""
    if ruled is None:
        ruled = ruled_programs(run)
    out = {}
    for g in games if games is not None else lib.games:
        exes = [p for p in game_exes(lib, g) if _norm(p) not in ruled]
        if exes:
            out[g.id] = exes
    return out


def _elevated(script: str, run=None) -> None:
    """Run script in an elevated PowerShell (one UAC prompt) and wait for it."""
    fd, path = tempfile.mkstemp(prefix=f"{APP.lower()}-firewall-", suffix=".ps1")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
            f.write(script)
        outer = ("$p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden "
                 f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','\"{path}\"'; "
                 "exit $p.ExitCode")
        r = _runner(run)(outer)
        if r.returncode != 0:
            detail = r.stderr.strip().splitlines()[0] if r.stderr.strip() else f"exit code {r.returncode}"
            raise FirewallError(f"The firewall batch did not run ({detail}). "
                                "It needs Yes on the Windows admin prompt.")
    finally:
        os.unlink(path)


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def apply(lib: Library, games: list[Game] | None = None, *, run=None, elevate=None) -> list[str]:
    """Add an inbound Block rule for every exe that has no rule. Returns the rule names added.

    With every game (games None) a success is recorded for this library location, so start-up
    does not ask again until the library moves.
    """
    todo = missing(lib, games, run=run)
    rules = [(rule_name(lib, lib.get(gid), exe), str(exe)) for gid, exes in todo.items() for exe in exes]
    if not rules:
        if games is None:
            save_settings(firewall_root=str(lib.root))
        return []
    lines = ["$ErrorActionPreference = 'Stop'"]
    lines += [f"New-NetFirewallRule -DisplayName {_ps_quote(name)} -Group {_ps_quote(GROUP)} "
              f"-Direction Inbound -Action Block -Profile Any -Program {_ps_quote(exe)} | Out-Null"
              for name, exe in rules]
    (elevate or (lambda s: _elevated(s, run)))("\n".join(lines) + "\n")
    if elevate is None:
        check_added([exe for _, exe in rules], run)
    if games is None:
        save_settings(firewall_root=str(lib.root))
    return [name for name, _ in rules]


def check_added(exes: list[str], run=None) -> None:
    """After the elevated batch: Windows must list a rule for every exe it was given.

    The batch's exit code alone is not proof (seen 2026-12-06: "Added 3", no rules in Windows)."""
    ruled = ruled_programs(run)
    absent = [exe for exe in exes if _norm(exe) not in ruled]
    if absent:
        shown = ", ".join(Path(e).name for e in absent[:3]) + (f" and {len(absent) - 3} more" if len(absent) > 3 else "")
        raise RulesMissing(f"The admin batch finished, but Windows Firewall has no rule for "
                           f"{len(absent)} of {len(exes)} exe(s) ({shown}). Run it again.")


def ensure(lib: Library, *, run=None, elevate=None) -> str:
    """At every start-up: if any game exe has no rule (a game added from the command line, a new
    exe from an update, a moved library or new drive letter), add them in one batch (one admin
    prompt). Reading needs no admin, so nothing is shown when every exe has a rule.
    Returns a note, or "".

    A declined prompt remembers the exes it was for (`firewall_declined`), so start-up does not
    ask again until a new exe turns up; the Library health row still offers the fix.
    """
    todo = missing(lib, run=run)
    exes = sorted(_norm(p) for v in todo.values() for p in v)
    if not exes:
        save_settings(firewall_root=str(lib.root))
        return ""
    if set(exes) <= set(load_settings().get("firewall_declined", [])):
        return ""
    try:
        added = apply(lib, run=run, elevate=elevate)
    except RulesMissing as error:  # not declined: the next start-up tries again
        return f"Firewall rules not added: {error} Library health can add them."
    except FirewallError as error:
        save_settings(firewall_declined=exes)
        return f"Firewall rules not added: {error} Library health can add them."
    save_settings(firewall_declined=[])
    if not added:
        return ""
    return (f"Firewall: incoming connections blocked for {len(added)} game exe{'s' if len(added) > 1 else ''}, "
            "so Windows will not ask about networks.")


def remove(*, run=None, elevate=None) -> None:
    """Delete every rule in the app's own group; no other rule is touched."""
    script = ("$ErrorActionPreference = 'Stop'\n"
              f"Get-NetFirewallRule -Group {_ps_quote(GROUP)} -ErrorAction SilentlyContinue | Remove-NetFirewallRule\n")
    (elevate or (lambda s: _elevated(s, run)))(script)


def summary(lib: Library, *, run=None) -> dict:
    """{'games': n games that can still prompt, 'exes': n exes without a rule, 'names': [...]}."""
    todo = missing(lib, run=run)
    return {"games": len(todo), "exes": sum(len(v) for v in todo.values()),
            "names": [lib.get(gid).name for gid in todo]}

