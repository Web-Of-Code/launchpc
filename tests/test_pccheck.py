"""PC check: requirement parsing, tier tables, comparisons, pcs.json and where results show.
The PC is the fixed profile from helpers; the web is canned answers (nothing goes online)."""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from launchpc import app
from launchpc.core import gameinfo, health, pccheck

from .helpers import PROFILE, TempLibrary, make_game
from .test_gameinfo import STEAM_ROUTES, fake_web

GB = 1024**3
MIN_HTML = ('<strong>Minimum:</strong><br><ul class="bb_ul"><li>Requires a 64-bit processor and operating system<br></li>'
            '<li><strong>OS:</strong> 64-bit Windows 10<br></li><li><strong>Processor:</strong> Core i7-6700 or Ryzen 5 1600<br></li>'
            '<li><strong>Memory:</strong> 12 GB RAM<br></li><li><strong>Graphics:</strong> GeForce GTX 1060 6GB or Radeon RX 580 8GB or Arc A380<br></li>'
            '<li><strong>DirectX:</strong> Version 12<br></li><li><strong>Storage:</strong> 70 GB available space<br></li>'
            '<li><strong>Additional Notes:</strong> SSD required. VRAM 6 GB</li></ul>')
REC_HTML = ('<strong>Recommended:</strong><br><ul class="bb_ul"><li><strong>Processor:</strong> Core i7-12700 or Ryzen 7 7800X3D<br></li>'
            '<li><strong>Memory:</strong> 16 GB RAM<br></li><li><strong>Graphics:</strong> GeForce RTX 2060 SUPER 8GB or Radeon RX 5700 XT 8GB<br></li>'
            '<li><strong>DirectX:</strong> Version 12<br></li></ul>')


class ParseTest(unittest.TestCase):
    def test_steam_blocks(self):
        req = pccheck.parse_requirements({"minimum": MIN_HTML, "recommended": REC_HTML})
        mn, rc = req["minimum"], req["recommended"]
        self.assertEqual((mn["ram"], mn["storage"], mn["directx"], mn["vram"]), (12 * GB, 70 * GB, 12, 6 * GB))
        self.assertEqual(mn["cpu"], "Core i7-6700 or Ryzen 5 1600")
        self.assertEqual(rc["ram"], 16 * GB)
        self.assertEqual(rc["vram"], 8 * GB)
        self.assertEqual(pccheck.parse_requirements([]), {})  # Steam sends [] when there are none

    def test_vram_rules(self):
        self.assertEqual(pccheck.vram_bytes("GTX 1070 / 1660TI (6GB VRAM)"), 6 * GB)
        self.assertEqual(pccheck.vram_bytes("GTX 970 4GB / RX 470 4GB"), 4 * GB)
        self.assertEqual(pccheck.vram_bytes("GTX 1660 / RX 5500 XT 8GB / Arc A580"), 0)  # 8GB is one card's
        self.assertEqual(pccheck.vram_bytes("GTX 1660", "VRAM 6 GB"), 6 * GB)

    def test_gpu_names(self):
        self.assertEqual([k for k, _ in pccheck.gpu_scores("We recommend a 2070/2060super/1080ti or greater")],
                         ["rtx 2070", "rtx 2060 super", "gtx 1080 ti"])
        self.assertEqual([k for k, _ in pccheck.gpu_scores("AMD Radeon R9 280X, NVIDIA GeForce GTX 770")],
                         ["gtx 770", "r9 280x"])
        laptop = dict(pccheck.gpu_scores("NVIDIA GeForce RTX 4060 Laptop GPU"))["rtx 4060"]
        self.assertLess(laptop, pccheck.NVIDIA["rtx 4060"])
        self.assertEqual(pccheck.gpu_scores("Intel(R) UHD Graphics"), [("uhd", 6)])
        self.assertEqual(pccheck.gpu_scores("Running at 1080p, 60 fps"), [])

    def test_cpu_names(self):
        hits = dict(pccheck.cpu_scores("Core i7-12700 or Ryzen 7 7800X3D"))
        self.assertGreater(hits["ryzen 7 7800x3d"], hits["i7-12700"])
        self.assertGreater(dict(pccheck.cpu_scores("13th Gen Intel(R) Core(TM) i7-13650HX"))["i7-13650hx"],
                           dict(pccheck.cpu_scores("Intel i7 9700k"))["i7-9700k"])
        self.assertEqual(len(pccheck.cpu_scores("AMD FX-8350 / Intel Core i5-2500K")), 2)


class CheckTest(TempLibrary):
    def game(self, req: dict, **extra):
        return self.add(make_game(requirements=req, **extra))

    def test_meets_recommended_with_an_approximate_gpu(self):
        req = {"source": "steam:1", **pccheck.parse_requirements({"minimum": MIN_HTML, "recommended": REC_HTML})}
        g = self.game(req)
        c = pccheck.check(self.lib, g, PROFILE)
        rows = {r["item"]: r for r in c["rows"]}
        self.assertEqual(rows["Memory"]["result"], "rec")
        self.assertEqual(rows["Video memory"]["have"], "8 GB")  # 7.77 GB usable counts as an 8 GB card
        self.assertTrue(rows["Graphics"]["approx"])
        self.assertEqual(rows["Storage"]["have"].split(" ")[0], "installed")
        self.assertEqual(c["level"], "rec")
        self.assertEqual(c["text"], "Meets recommended (approx.)")

    def test_below_minimum_names_the_items(self):
        g = self.game({"source": "steam:2", "minimum": {"ram": 64 * GB, "gpu": "RTX 4090"}})
        c = pccheck.check(self.lib, g, PROFILE)
        self.assertEqual(c["level"], "below")
        self.assertEqual(c["text"], "Below minimum: Memory, Graphics (approx.)")

    def test_power_saving_game_is_checked_on_the_integrated_gpu(self):
        g = self.game({"source": "steam:3", "minimum": {"gpu": "GTX 1060", "vram": 3 * GB}}, gpu="power")
        rows = {r["item"]: r for r in pccheck.check(self.lib, g, PROFILE)["rows"]}
        self.assertEqual(rows["Graphics"]["have"], "Intel(R) UHD Graphics")
        self.assertEqual(rows["Graphics"]["result"], "below")
        self.assertEqual(rows["Video memory"]["result"], "below")

    def test_only_a_minimum_and_lots_of_headroom(self):
        g = self.game({"source": "steam:4", "minimum": {"ram": 4 * GB, "directx": 10}})
        c = pccheck.check(self.lib, g, PROFILE)
        self.assertEqual([r["result"] for r in c["rows"]], ["rec", "rec"])

    def test_no_requirements_and_disk_for_games_not_installed(self):
        g = self.game({})
        self.assertEqual(pccheck.check(self.lib, g, PROFILE)["level"], "unknown")
        g2 = make_game("gog-9", "Not Here", requirements={"source": "steam:5", "minimum": {"storage": 10**15}})
        self.lib.games.append(g2)
        rows = pccheck.check(self.lib, g2, {**PROFILE, "free": 10 * GB})["rows"]
        self.assertEqual(rows[-1]["result"], "below")

    def test_pcs_json_knows_each_pc_once(self):
        self.assertTrue(pccheck.record(self.lib, dict(PROFILE)))
        self.assertFalse(pccheck.record(self.lib, dict(PROFILE)))
        pcs = json.loads((self.lib.root / pccheck.PCS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(list(pcs), ["testpc0000000000"])
        self.assertNotIn("free", pcs["testpc0000000000"])

    def test_health_rows(self):
        self.game({"source": "steam:2", "minimum": {"ram": 64 * GB}})
        self.add(make_game("gog-2", "Other"))
        rows = [r for r in health.pc_rows(self.lib)]
        texts = [r["text"] for r in rows]
        self.assertTrue(texts[0].startswith("This PC: NVIDIA GeForce RTX 4060 Laptop GPU (8 GB), i7-13650HX, 16 GB RAM"))
        self.assertTrue(any("1 game is below its minimum" in t for t in texts))
        self.assertEqual([r["action"] for r in rows if "no system requirements" in r["text"]], ["reqs-all"])


class FetchTest(TempLibrary):
    def test_steam_info_brings_requirements(self):
        routes = json.loads(json.dumps(STEAM_ROUTES["appdetails"]))
        routes["214490"]["data"]["pc_requirements"] = {"minimum": MIN_HTML, "recommended": REC_HTML}
        get, _ = fake_web({**STEAM_ROUTES, "appdetails": routes})
        g = self.add(make_game("steam-214490", "Alien Isolation"))
        g.store, g.store_id = "steam", "214490"
        self.lib.save()
        with mock.patch.object(gameinfo, "http_get", get):
            r = gameinfo.fetch(self.lib, self.lib.get(g.id))
        self.assertEqual(r.status, "done")
        req = self.lib.get(g.id).requirements
        self.assertEqual((req["source"], req["minimum"]["ram"]), ("steam:214490", 12 * GB))

    def test_gog_and_local_games_match_steam_by_name(self):
        details = json.loads(json.dumps(STEAM_ROUTES["appdetails"]))
        details["214490"]["data"]["pc_requirements"] = {"minimum": MIN_HTML}
        get, calls = fake_web({**STEAM_ROUTES, "appdetails": details})
        g = self.add(make_game("gog-77", "Alien Isolation (2014)"))
        with mock.patch.object(gameinfo, "http_get", get):
            self.assertEqual(gameinfo.fetch_requirements(self.lib, g), "done")
        self.assertEqual(self.lib.get(g.id).requirements["source"], "steam:214490")
        offline = gameinfo.Offline("no network")
        get, _ = fake_web({"store.steampowered.com": offline})
        with mock.patch.object(gameinfo, "http_get", get):
            self.assertEqual(gameinfo.fetch_requirements(self.lib, self.add(make_game("gog-78", "Other"))), "offline")


class AppTest(TempLibrary):
    def start(self) -> app.Api:
        with mock.patch("launchpc.core.shortcut.ensure"), mock.patch.object(app.backup, "due", return_value=False):
            api = app.Api(self.lib.root)
            for _ in range(500):
                if api._startup["done"]:
                    break
                time.sleep(0.01)
        return api

    def test_first_start_on_a_new_pc_reports_and_cards_carry_the_result(self):
        self.add(make_game(requirements={"source": "steam:2", "minimum": {"ram": 64 * GB}}))
        api = self.start()
        pc = api.startup()["pc"]
        self.assertEqual((pc["new"], pc["below"]), (True, 1))
        card = api.library()["games"][0]
        self.assertEqual((card["pc_level"], card["pc_text"]), ("below", "Below minimum: Memory"))
        self.assertEqual(self.start().startup()["pc"], {})  # second start: a known PC
        r = api.pc_check(card["id"])
        self.assertEqual(r["rows"][0]["item"], "Memory")
        self.assertIn("RTX 4060", r["pc"])

    def test_fetch_all_job(self):
        self.add(make_game("gog-1", "A"))
        self.add(make_game("gog-2", "B", requirements={"source": "steam:1", "minimum": {"ram": GB}}))
        api = self.start()
        with mock.patch.object(gameinfo, "fetch_requirements", return_value="not_found") as fetch:
            self.assertEqual(api.fetch_requirements_all()["total"], 1)
            for _ in range(500):
                if not api.requirements_status()["running"]:
                    break
                time.sleep(0.01)
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("A", api.requirements_status()["message"])
