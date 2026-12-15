"""Firewall rules: which exes get one, what the elevated batch says. No test touches the real firewall."""

import io
import subprocess
import unittest
from unittest import mock

from launchpc.core import firewall, health, importer
from launchpc.core.settings import load_settings, save_settings

from .helpers import TempLibrary, make_game


def fake_run(programs: list[str], code: int = 0):
    calls = []

    def run(script):
        calls.append(script)
        return subprocess.CompletedProcess([], code, stdout="\n".join(programs) + "\n", stderr="")
    return run, calls


class FirewallTest(TempLibrary):
    def setUp(self):
        super().setUp()
        self.game = self.add(make_game("gog-1", "Shooter"), {
            "game.exe": b"MZ", "bin/server.exe": b"MZ", "readme.txt": b"hi",
            "Saves/LocalAppData/Shooter/tool.exe": b"MZ"})
        self.folder = self.lib.folder(self.game)

    def test_game_exes_skip_saves_and_other_files(self):
        names = [p.relative_to(self.folder).as_posix() for p in firewall.game_exes(self.lib, self.game)]
        self.assertEqual(names, ["bin/server.exe", "game.exe"])

    def test_missing_leaves_out_exes_with_any_rule(self):
        run, _ = fake_run(["Any", str(self.folder / "game.exe").upper()])
        todo = firewall.missing(self.lib, run=run)
        self.assertEqual(todo, {"gog-1": [self.folder / "bin" / "server.exe"]})

    def test_missing_empty_when_all_ruled(self):
        run, _ = fake_run([str(self.folder / "game.exe"), str(self.folder / "bin" / "server.exe")])
        self.assertEqual(firewall.missing(self.lib, run=run), {})

    def test_apply_writes_one_block_batch_in_the_group(self):
        run, _ = fake_run([])
        scripts = []
        added = firewall.apply(self.lib, run=run, elevate=scripts.append)
        self.assertEqual(added, ["LaunchPC: Shooter (bin\\server.exe)", "LaunchPC: Shooter (game.exe)"])
        self.assertEqual(len(scripts), 1)
        script = scripts[0]
        self.assertEqual(script.count("New-NetFirewallRule"), 2)
        self.assertIn("-Group 'LaunchPC games'", script)
        self.assertIn("-Direction Inbound -Action Block", script)
        self.assertNotIn("tool.exe", script)

    def test_apply_does_nothing_when_all_ruled(self):
        run, _ = fake_run([str(self.folder / "game.exe"), str(self.folder / "bin" / "server.exe")])
        scripts = []
        self.assertEqual(firewall.apply(self.lib, run=run, elevate=scripts.append), [])
        self.assertEqual(scripts, [])

    def test_quotes_in_names_are_escaped(self):
        self.add(make_game("gog-2", "Tina's Game"))
        run, _ = fake_run([str(self.folder / "game.exe"), str(self.folder / "bin" / "server.exe")])
        scripts = []
        firewall.apply(self.lib, run=run, elevate=scripts.append)
        self.assertIn("'LaunchPC: Tina''s Game (game.exe)'", scripts[0])
        self.assertIn("Tina''s Game\\game.exe'", scripts[0])

    def test_remove_touches_only_the_group(self):
        scripts = []
        firewall.remove(elevate=scripts.append)
        self.assertIn("Get-NetFirewallRule -Group 'LaunchPC games'", scripts[0])
        self.assertIn("Remove-NetFirewallRule", scripts[0])

    def test_read_failure_raises(self):
        run, _ = fake_run([], code=1)
        with self.assertRaises(firewall.FirewallError):
            firewall.missing(self.lib, run=run)

    def test_declined_admin_prompt_raises(self):
        def run(script):
            return subprocess.CompletedProcess([], 1, stdout="", stderr="The operation was canceled by the user.")
        with self.assertRaises(firewall.FirewallError):
            firewall.remove(run=run)

    def test_apply_checks_windows_after_the_batch(self):
        game = str(self.folder / "game.exe")
        reads = iter([[], [game]])  # before: no rules; after the batch: only one of the two

        def run(script):
            if "RunAs" in script:
                return subprocess.CompletedProcess([], 0, stdout="", stderr="")
            return subprocess.CompletedProcess([], 0, stdout="\n".join(next(reads)) + "\n", stderr="")
        save_settings(firewall_root="")
        with self.assertRaises(firewall.RulesMissing) as caught:
            firewall.apply(self.lib, run=run)
        self.assertIn("1 of 2 exe(s) (server.exe)", str(caught.exception))
        self.assertEqual(load_settings()["firewall_root"], "")  # not recorded as done

    def test_apply_returns_names_once_windows_lists_every_rule(self):
        added = firewall.apply(self.lib)  # the tests' fake firewall keeps what the batch adds
        self.assertEqual(len(added), 2)
        self.assertEqual(firewall.missing(self.lib), {})

    def test_summary_counts(self):
        run, _ = fake_run([])
        self.assertEqual(firewall.summary(self.lib, run=run), {"games": 1, "exes": 2, "names": ["Shooter"]})


class AutomaticTest(TempLibrary):
    """Start-up check, the add-game notes (window and command line) and the Library health row."""

    def setUp(self):
        super().setUp()
        save_settings(firewall_root="", firewall_declined=[])
        self.game = self.add(make_game("gog-1", "Shooter"))
        self.exe = str(self.lib.folder(self.game) / "game.exe")

    def ruled(self, *paths):
        return lambda s: subprocess.CompletedProcess([], 0, stdout="\n".join(paths) + "\n", stderr="")

    def test_start_up_adds_missing_rules(self):
        scripts = []
        note = firewall.ensure(self.lib, elevate=scripts.append)
        self.assertIn("blocked for 1 game exe", note)
        self.assertEqual(len(scripts), 1)

    def test_start_up_silent_when_every_exe_has_a_rule(self):
        scripts = []
        self.assertEqual(firewall.ensure(self.lib, run=self.ruled(self.exe), elevate=scripts.append), "")
        self.assertEqual(scripts, [])
        self.assertEqual(load_settings()["firewall_root"], str(self.lib.root))

    def test_declined_prompt_waits_for_a_new_exe(self):
        def declined(script):
            raise firewall.FirewallError("The firewall batch did not run (canceled).")
        note = firewall.ensure(self.lib, elevate=declined)
        self.assertTrue(note.startswith("Firewall rules not added"))
        scripts = []
        self.assertEqual(firewall.ensure(self.lib, elevate=scripts.append), "")
        self.assertEqual(scripts, [])
        self.add(make_game("gog-2", "Racer"))  # a new game: its exe was never declined
        firewall.ensure(self.lib, elevate=scripts.append)
        self.assertEqual(len(scripts), 1)
        self.assertEqual(load_settings()["firewall_declined"], [])

    def test_start_up_retries_when_rules_did_not_appear(self):
        def run(script):  # the batch "succeeds", but Windows never lists the rule
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")
        note = firewall.ensure(self.lib, run=run)
        self.assertTrue(note.startswith("Firewall rules not added"))
        self.assertEqual(load_settings()["firewall_declined"], [])  # not declined: asks again next start

    def test_command_line_add_in_place_adds_rules(self):
        from launchpc.__main__ import main
        folder = self.lib.games_dir / "Dropped In"
        folder.mkdir()
        (folder / "dropped.exe").write_bytes(b"MZ")
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("launchpc.core.gpu.apply_game"):
            main(["--library", str(self.lib.root), "add-in-place", str(folder), "--exe", "dropped.exe"])
        self.assertIn("Firewall: incoming connections blocked for 1 exe.", out.getvalue())

    def test_add_game_note(self):
        note = importer.firewall_note(self.lib, "gog-1")
        self.assertEqual(note, "Firewall: incoming connections blocked for 1 exe.")

    def test_add_game_note_when_prompt_declined(self):
        def run(script):
            if "RunAs" in script:
                return subprocess.CompletedProcess([], 1, stdout="", stderr="The operation was canceled by the user.")
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(firewall, "_run_ps", run):
            note = importer.firewall_note(self.lib, "gog-1")
        self.assertTrue(note.startswith("Firewall rules not added"))

    def test_health_row_offers_fix(self):
        rows = health.firewall_rows(self.lib)
        self.assertEqual([(r["level"], r["action"]) for r in rows], [("warn", "firewall")])
        self.assertIn("1 game can still show", rows[0]["text"])

    def test_health_row_ok_when_all_ruled(self):
        exe = str(self.lib.folder(self.game) / "game.exe")
        with mock.patch.object(firewall, "_run_ps",
                               lambda s: subprocess.CompletedProcess([], 0, stdout=exe + "\n", stderr="")):
            rows = health.firewall_rows(self.lib)
        self.assertEqual(rows[0]["level"], "ok")


if __name__ == "__main__":
    unittest.main()
