"""Game info from Steam/GOG with the network replaced by canned answers (nothing goes online)."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from launchpc.core import art, gameinfo
from launchpc.core.library import Game, Library, Task

from .helpers import PNG, TempLibrary, make_game

JPG = b"\xff\xd8\xff\xe0" + b"0" * 20

STEAM_DETAILS = {"214490": {"success": True, "data": {
    "name": "Alien: Isolation", "short_description": "Discover the true meaning of fear &amp; dread.",
    "release_date": {"coming_soon": False, "date": "Oct 6, 2014"},
    "developers": ["Creative Assembly"], "publishers": ["SEGA"],
    "genres": [{"id": "1", "description": "Action"}],
    "header_image": "https://cdn.example/steam/apps/214490/header.jpg"}}}
STEAM_ITEMS = {"response": {"store_items": [{"assets": {
    "asset_url_format": "steam/apps/214490/${FILENAME}?t=1",
    "library_capsule_2x": "library_600x900_2x.jpg", "library_hero": "library_hero.jpg", "header": "header.jpg"}}]}}
STEAM_SEARCH = {"items": [
    {"type": "app", "name": "Alien: Isolation 2", "id": 4665290, "tiny_image": ""},
    {"type": "app", "name": "Alien: Isolation", "id": 214490, "tiny_image": ""},
    {"type": "app", "name": "Alien: Isolation Soundtrack", "id": 999, "tiny_image": ""}]}
GOG_PRODUCT = {"title": "Divine Divinity", "release_date": "2009-10-29T06:00:00+0100",
               "description": {"lead": "An epic <b>role-playing</b> game.<br>\n<br>\nSecond paragraph."},
               "images": {"background": "//images.example/bg.jpg"}}
GOG_CATALOG = {"products": [
    {"id": "1207658805", "title": "Divine Divinity", "productType": "game", "releaseDate": "2002.09.17",
     "developers": ["Larian Studios"], "publishers": ["Larian Studios"],
     "genres": [{"name": "Role-playing"}], "coverVertical": "https://images.example/cover.jpg",
     "coverHorizontal": "https://images.example/wide.png"}]}


def fake_web(routes: dict):
    """http_get replacement: the first route key found in the URL answers (dict -> JSON, bytes as is)."""
    calls = []

    def get(url, *, limit=0):
        calls.append(url)
        for key, answer in routes.items():
            if key in url:
                if isinstance(answer, Exception):
                    raise answer
                return json.dumps(answer).encode() if isinstance(answer, dict) else answer
        return None

    return get, calls


STEAM_ROUTES = {"appdetails": STEAM_DETAILS, "GetItems": STEAM_ITEMS, "storesearch": STEAM_SEARCH,
                "catalog.gog.com": {"products": []}, "library_600x900_2x": JPG, "library_hero": JPG,
                "header.jpg": JPG, "logo.png": PNG}


class TextTest(unittest.TestCase):
    def test_names_are_evened_out(self):
        self.assertEqual(gameinfo.normalize("Quake III: Arena™"), gameinfo.normalize("quake 3 arena"))
        self.assertEqual(gameinfo.core_name("The Witcher 3 GOTY Edition"), gameinfo.core_name("The Witcher 3"))

    def test_folder_names_become_search_terms(self):
        self.assertEqual(gameinfo.search_term("Need for Speed - Most Wanted"), "Need for Speed Most Wanted")
        self.assertEqual(gameinfo.normalize("Warhammer 40,000: Boltgun"), gameinfo.normalize("Warhammer 40000 Boltgun"))

    def test_port_credits_are_dropped(self):
        self.assertEqual(gameinfo.people(["Creative Assembly", "Feral Interactive (Mac)", "Creative Assembly"]),
                         ["Creative Assembly"])

    def test_unrelated_search_results_are_dropped(self):
        steam = [{"source": "steam:1", "name": "Need for Speed™ Most Wanted", "year": "", "image": ""},
                 {"source": "steam:2", "name": "Need for Speed™ Most Wanted Terminal Velocity Pack",
                  "year": "", "image": ""}]
        gog = [{"source": "gog:9", "name": "Paperball", "year": "2020", "image": ""}]
        with mock.patch.object(gameinfo, "steam_search", return_value=steam), \
                mock.patch.object(gameinfo, "gog_search", return_value=gog):
            found = gameinfo.search("Need for Speed - Most Wanted")
        self.assertEqual([c["source"] for c in found], ["steam:1"])
        self.assertEqual(gameinfo.clear_match("Need for Speed - Most Wanted", found)["source"], "steam:1")

    def test_related_needs_half_the_words_and_every_number(self):
        n = gameinfo.normalize
        self.assertTrue(gameinfo.related(n("AC Black Flag Resynced"), n("Assassin's Creed Black Flag Resynced")))
        self.assertFalse(gameinfo.related(n("AC Black Flag Resynced"), n("Black Ace")))
        self.assertTrue(gameinfo.related(n("Warhammer 40000 - Boltgun 2"), n("Warhammer 40,000: Boltgun 2")))
        self.assertFalse(gameinfo.related(n("Warhammer 40000 - Boltgun 2"), n("Warhammer 40,000: Boltgun")))
        self.assertTrue(gameinfo.related(n("Quake III Gold"), n("Quake III Arena")))
        self.assertFalse(gameinfo.related(n("Quake III Gold"), n("Quake II RTX")))

    def test_dates(self):
        for raw, want in (("Oct 6, 2014", "2014-10-06"), ("6 Oct, 2014", "2014-10-06"),
                          ("2002.09.17", "2002-09-17"), ("2009-10-29T06:00:00+0100", "2009-10-29"),
                          ("Q3 1999", "1999"), ("Coming soon", "")):
            with self.subTest(raw=raw):
                self.assertEqual(gameinfo.parse_date(raw), want)

    def test_description_is_plain_first_paragraph(self):
        self.assertEqual(gameinfo.plain_text(GOG_PRODUCT["description"]["lead"]), "An epic role-playing game.")
        long = "Word " * 300
        self.assertLessEqual(len(gameinfo.plain_text(long)), gameinfo.DESCRIPTION_MAX + 1)


class FetchTest(TempLibrary):
    def run_fetch(self, game, routes, **kw):
        get, calls = fake_web(routes)
        with mock.patch.object(gameinfo, "http_get", get):
            return gameinfo.fetch(self.lib, self.lib.get(game.id), **kw), calls

    def test_steam_game_gets_info_and_every_art_kind(self):
        g = self.add(Game(id="steam-214490", store="steam", store_id="214490", name="Alien Isolation",
                          folder="games/Alien", tasks=[Task("Play", "game.exe", "", "", True)]))
        result, calls = self.run_fetch(g, STEAM_ROUTES)
        self.assertEqual(result.status, "done")
        again = Library.open(self.lib.root).get(g.id)
        self.assertEqual((again.released, again.year), ("2014-10-06", "2014"))
        self.assertEqual(again.description, "Discover the true meaning of fear & dread.")
        self.assertEqual((again.developers, again.genres, again.info_source),
                         (["Creative Assembly"], ["Action"], "steam:214490"))
        self.assertEqual(set(art.files(self.lib, again)), set(art.KINDS))
        self.assertTrue(again.art.startswith("art/steam-214490/cover"))
        self.assertFalse(any("storesearch" in c for c in calls))  # known app ID: no name search
        self.assertEqual(gameinfo.missing(self.lib, again), [])

    def test_existing_art_is_kept_unless_replace(self):
        g = self.add(Game(id="steam-214490", store="steam", store_id="214490", name="Alien",
                          folder="games/Alien", tasks=[]))
        art.save_image(self.lib, g, "cover", PNG)
        self.run_fetch(g, STEAM_ROUTES)
        self.assertEqual(art.files(self.lib, self.lib.get(g.id))["cover"].suffix, ".png")
        self.run_fetch(g, STEAM_ROUTES, replace_art=True)
        self.assertEqual(art.files(self.lib, self.lib.get(g.id))["cover"].suffix, ".jpg")

    def test_gog_game_uses_catalog_for_original_date_and_cover(self):
        g = self.add(make_game("gog-1207658805", "Divine Divinity"))
        routes = {"api.gog.com": GOG_PRODUCT, "catalog.gog.com": GOG_CATALOG,
                  "cover.jpg": JPG, "bg.jpg": JPG, "wide.png": PNG}
        result, _ = self.run_fetch(g, routes)
        self.assertEqual(result.status, "done")
        again = self.lib.get(g.id)
        self.assertEqual((again.released, again.developers, again.genres),
                         ("2002-09-17", ["Larian Studios"], ["Role-playing"]))
        self.assertEqual(again.description, "An epic role-playing game.")
        self.assertEqual(set(art.files(self.lib, again)), {"cover", "hero", "header"})

    def test_local_game_with_clear_name_match_is_filled(self):
        g = self.add(Game(id="local-alien", store="local", store_id="alien", name="Alien Isolation",
                          folder="games/Alien", tasks=[]))
        result, _ = self.run_fetch(g, STEAM_ROUTES)
        self.assertEqual(result.status, "done")
        self.assertEqual(self.lib.get(g.id).info_source, "steam:214490")

    def test_local_game_without_clear_match_asks_and_pick_works(self):
        g = self.add(Game(id="local-alien", store="local", store_id="alien", name="Alien",
                          folder="games/Alien", tasks=[]))
        result, _ = self.run_fetch(g, STEAM_ROUTES)
        self.assertEqual(result.status, "choose")
        # Closest name first; the soundtrack is left out.
        self.assertEqual([c["source"] for c in result.candidates], ["steam:214490", "steam:4665290"])
        self.assertEqual(self.lib.get(g.id).info_fetched, "")
        result, _ = self.run_fetch(g, STEAM_ROUTES, pick="steam:214490")
        self.assertEqual(result.status, "done")
        self.assertEqual(self.lib.get(g.id).released, "2014-10-06")

    def test_search_by_another_name_always_asks(self):
        g = self.add(Game(id="steam-214490", store="steam", store_id="214490", name="Alien Isolation",
                          folder="games/Alien", tasks=[]))
        result, calls = self.run_fetch(g, STEAM_ROUTES, query="Alien: Isolation")
        self.assertEqual(result.status, "choose")
        self.assertTrue(any("storesearch" in c for c in calls))
        self.assertEqual(self.lib.get(g.id).info_fetched, "")

    def test_offline_changes_nothing(self):
        g = self.add(make_game("gog-1207658805", "Divine Divinity"))
        result, _ = self.run_fetch(g, {"gog": gameinfo.Offline("no network")})
        self.assertEqual(result.status, "offline")
        again = self.lib.get(g.id)
        self.assertEqual((again.released, again.info_fetched, art.files(self.lib, again)), ("", "", {}))

    def test_not_found(self):
        g = self.add(Game(id="local-x", store="local", store_id="x", name="Zzqx", folder="games/x", tasks=[]))
        result, _ = self.run_fetch(g, {"storesearch": {"items": []}, "catalog.gog.com": {"products": []}})
        self.assertEqual(result.status, "not_found")

    def test_real_http_get_reports_offline(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            with self.assertRaises(gameinfo.Offline):
                gameinfo.http_get("https://store.steampowered.com/x")
