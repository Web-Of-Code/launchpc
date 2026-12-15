"""Game info and artwork from Steam's and GOG's public store pages (no account, no API key).

What is fetched, per game:
  released     release date ("YYYY-MM-DD", or "YYYY")
  description  short plain-text summary
  developers, publishers, genres
  artwork      cover, hero, logo, header: only kinds the game does not have yet, unless
               replace_art is set (art the user picked stays)

Where it comes from:
  Steam games  their app ID: store.steampowered.com/api/appdetails, plus image paths from
               api.steampowered.com IStoreBrowseService/GetItems (newer games keep images under
               hashed paths)
  GOG games    their product ID: api.gog.com/products/<id> (description, background), and the
               catalog.gog.com search entry with the same ID (original release date,
               developers, genres, vertical cover, logo)
  Local games  the one recorded in info_source, else a name search on Steam, then GOG. A clear
               match (same name once punctuation, "™" and roman numerals are evened out) is
               used; anything less returns the candidates so the user picks.

Nothing is retried in the background and nothing is cached when offline or not found: the
result says so and the game keeps what it had. These are the app's only network calls.
"""

from __future__ import annotations

import difflib
import html
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

from . import art
from .library import Game, Library

TIMEOUT = 8  # seconds per request
USER_AGENT = "LaunchPC/1.0"
STEAM_CDN = "https://shared.akamai.steamstatic.com/store_item_assets/"
STEAM_ASSETS = {  # art kind -> GetItems asset keys, best first, then a fixed file name
    "cover": (("library_capsule_2x", "library_capsule"), "library_600x900_2x.jpg"),
    "hero": (("library_hero",), "library_hero.jpg"),
    "logo": ((), "logo.png"),
    "header": (("header",), "header.jpg"),
}
DESCRIPTION_MAX = 600
SEARCH_MAX = 8


class Offline(Exception):
    """No network, or the store did not answer in time."""


@dataclass
class Info:
    source: str                 # "steam:<appid>" / "gog:<id>"
    name: str
    released: str = ""
    description: str = ""
    developers: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    art: dict[str, list[str]] = field(default_factory=dict)  # kind -> URLs, best first
    requirements: dict = field(default_factory=dict)  # pccheck.parse_requirements() + "source"


@dataclass
class Result:
    status: str                 # "done", "choose", "not_found", "offline"
    message: str
    lines: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)  # for "choose": {source, name, year, image}


# ---------------------------------------------------------------- HTTP

def http_get(url: str, *, limit: int = 4 * 1024 * 1024) -> bytes | None:
    """Body of a GET, or None when the store says not found. Raises Offline otherwise."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        if error.code in (400, 403, 404, 410):
            return None
        raise Offline(f"The store answered {error.code}.") from error
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as error:
        raise Offline("No internet connection, or the store did not answer.") from error
    return None if len(data) > limit else data


def http_json(url: str):
    data = http_get(url)
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError:
        return None


# ---------------------------------------------------------------- text helpers

ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}
EDITION_WORDS = {"goty", "game", "of", "the", "year", "edition", "definitive", "complete", "deluxe",
                 "gold", "ultimate", "enhanced", "directors", "cut", "ee"}


def normalize(name: str) -> str:
    """Lowercase words without punctuation or ™/®, '&' as 'and', roman numerals as digits."""
    text = name.lower().replace("&", " and ").replace("'", "").replace("’", "")
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)  # 40,000 -> 40000
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    return " ".join(ROMAN.get(w, w) for w in words)


def core_name(name: str) -> str:
    """normalize() without trailing edition words ("GOTY Edition", "Definitive", "Gold")."""
    words = normalize(name).split()
    while len(words) > 1 and words[-1] in EDITION_WORDS:
        words.pop()
    return " ".join(words)


EXTRAS = re.compile(r"(?i)\b(soundtrack|ost|dlc|demo|season pass|upgrade|costume|pack|bundle|"
                    r"artbook|art book|expansion pass|unlock)\b")
PORTS = re.compile(r"(?i)\s*\((mac|macos|mac os|linux|ps\d|xbox|switch)\)\s*$")
STOP_WORDS = {"the", "a", "an", "of", "and", "edition", "remastered", "game", "2", "3", "4"}


def search_term(name: str) -> str:
    """A folder-style name as a store search term: "Game - Subtitle" -> "Game Subtitle"."""
    return re.sub(r"\s+", " ", re.sub(r"\s+-\s+|[:_|]", " ", name)).strip()


def people(names) -> list[str]:
    """Developer/publisher names without port credits ("Feral Interactive (Mac)")."""
    return [n for n in dict.fromkeys(n.strip() for n in names or []) if n and not PORTS.search(n)]


def plain_text(raw: str) -> str:
    """HTML from a store page as plain text: first paragraph, at most DESCRIPTION_MAX characters."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", raw or "")
    text = re.sub(r"(?i)</p>", "\n\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    paragraphs = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", text)]
    text = next((p for p in paragraphs if p), "")
    if len(text) > DESCRIPTION_MAX:
        cut = text[:DESCRIPTION_MAX]
        end = cut.rfind(". ")
        text = cut[:end + 1] if end > DESCRIPTION_MAX // 2 else cut.rsplit(" ", 1)[0] + "…"
    return text


def parse_date(text: str) -> str:
    """Store dates ("Oct 6, 2014", "6 Oct, 2014", "2002.09.17", ISO, unix time) as YYYY-MM-DD/YYYY."""
    if isinstance(text, (int, float)):
        return datetime.fromtimestamp(text).strftime("%Y-%m-%d") if text > 0 else ""
    text = (text or "").strip()
    for fmt in ("%b %d, %Y", "%d %b, %Y", "%B %d, %Y", "%d %B, %Y", "%Y.%m.%d", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    if re.match(r"\d{4}-\d{2}-\d{2}T", text):
        return text[:10]
    year = re.search(r"\b(19[5-9]\d|20\d\d)\b", text)
    return year.group(1) if year else ""


def _https(url: str) -> str:
    return "https:" + url if url.startswith("//") else url


# ---------------------------------------------------------------- Steam

def steam_info(app_id: str) -> Info | None:
    data = http_json(f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=english")
    entry = (data or {}).get(str(app_id)) or {}
    if not entry.get("success") or not entry.get("data"):
        return None
    d = entry["data"]
    info = Info(
        source=f"steam:{app_id}", name=d.get("name", ""),
        released=parse_date((d.get("release_date") or {}).get("date", "")),
        description=plain_text(d.get("short_description", "")),
        developers=people(d.get("developers")), publishers=people(d.get("publishers")),
        genres=[g.get("description", "") for g in d.get("genres") or [] if g.get("description")],
    )
    info.art = steam_art(app_id, d.get("header_image", ""))
    info.requirements = _requirements(d, app_id)
    return info


def _requirements(data: dict, app_id: str) -> dict:
    from . import pccheck

    req = pccheck.parse_requirements(data.get("pc_requirements"))
    return {"source": f"steam:{app_id}", **req} if req else {}


def steam_requirements(app_id: str) -> dict:
    data = http_json(f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=english")
    entry = (data or {}).get(str(app_id)) or {}
    return _requirements(entry.get("data") or {}, app_id) if entry.get("success") else {}


def requirements_by_name(name: str) -> dict:
    """System requirements of the Steam game with the same name (GOG and Local games)."""
    best = None
    for wanted in dict.fromkeys((name, re.sub(r"\s*\([^)]*\)\s*$", "", name))):  # "DOOM (2016)" -> "DOOM"
        best = clear_match(wanted, steam_search(search_term(wanted)))
        if best:
            break
    if not best:
        return {}
    return steam_requirements(best["source"].split(":", 1)[1])


def fetch_requirements(lib: Library, game: Game) -> str:
    """Fill in only the system requirements. Returns "done", "not_found" or "offline"."""
    try:
        source = source_for(game)
        if source.startswith("steam:"):
            req = steam_requirements(source.split(":", 1)[1])
        else:
            req = requirements_by_name(game.name)
    except Offline:
        return "offline"
    if not req:
        return "not_found"

    def change(g: Game) -> None:
        g.requirements = req

    lib.update(game.id, change)
    return "done"


def steam_art(app_id: str, header_image: str = "") -> dict[str, list[str]]:
    query = {"ids": [{"appid": int(app_id)}], "context": {"language": "english", "country_code": "US"},
             "data_request": {"include_assets": True}}
    url = ("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json="
           + urllib.parse.quote(json.dumps(query)))
    items = ((http_json(url) or {}).get("response") or {}).get("store_items") or [{}]
    assets = items[0].get("assets") or {}
    fmt = assets.get("asset_url_format") or f"steam/apps/{app_id}/${{FILENAME}}"
    out: dict[str, list[str]] = {}
    for kind, (keys, fallback) in STEAM_ASSETS.items():
        names = [assets[k] for k in keys if assets.get(k)] + [fallback]
        urls = [STEAM_CDN + fmt.replace("${FILENAME}", n) for n in names]
        if kind == "header" and header_image:
            urls.insert(0, header_image)
        out[kind] = list(dict.fromkeys(urls))
    return out


def steam_search(name: str) -> list[dict]:
    q = urllib.parse.quote(name)
    data = http_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=english&cc=US") or {}
    out = []
    for item in data.get("items") or []:
        if item.get("type") != "app":
            continue
        title = item.get("name", "")
        out.append({"source": f"steam:{item.get('id')}", "name": title, "year": "",
                    "image": item.get("tiny_image", "")})
    return out[:SEARCH_MAX]


# ---------------------------------------------------------------- GOG

def gog_catalog(query: str) -> list[dict]:
    q = urllib.parse.quote(f"like:{query}")
    data = http_json(f"https://catalog.gog.com/v1/catalog?query={q}&limit=20&order=desc:score") or {}
    return [p for p in data.get("products") or [] if p.get("productType", "game") in ("game", "pack")]


def gog_info(product_id: str) -> Info | None:
    product = http_json(f"https://api.gog.com/products/{product_id}?expand=description")
    if not product or not product.get("title"):
        return None
    description = product.get("description") or {}
    images = product.get("images") or {}
    info = Info(
        source=f"gog:{product_id}", name=product["title"],
        released=parse_date(product.get("release_date", "")),
        description=plain_text(description.get("lead") or description.get("full") or ""),
    )
    hero = [_https(images["background"])] if images.get("background") else []
    # The catalog entry with the same ID; an installed product can differ from the one the store
    # sells (Quake III Gold 1441704920 vs Quake III Arena 1443696086), so then the same slug or title.
    catalog = gog_catalog(product["title"])
    entry = (next((p for p in catalog if str(p.get("id")) == str(product_id)), None)
             or next((p for p in catalog if product.get("slug") and p.get("slug") == product["slug"]), None)
             or next((p for p in catalog if normalize(p.get("title", "")) == normalize(product["title"])), None))
    if entry:
        info.released = parse_date(entry.get("releaseDate", "")) or info.released
        info.developers = people(entry.get("developers"))
        info.publishers = people(entry.get("publishers"))
        info.genres = [g.get("name", "") for g in entry.get("genres") or [] if g.get("name")]
        for kind, key in (("cover", "coverVertical"), ("hero", "galaxyBackgroundImage"),
                          ("logo", "logo"), ("header", "coverHorizontal")):
            if entry.get(key):
                info.art.setdefault(kind, []).append(_https(entry[key]))
    if hero:
        info.art.setdefault("hero", []).extend(hero)
    return info


def gog_search(name: str) -> list[dict]:
    return [{"source": f"gog:{p.get('id')}", "name": p.get("title", ""),
             "year": parse_date(p.get("releaseDate", ""))[:4], "image": _https(p.get("coverHorizontal", ""))}
            for p in gog_catalog(name)][:SEARCH_MAX]


# ---------------------------------------------------------------- matching

def lookup(source: str) -> Info | None:
    store, _, ident = source.partition(":")
    if not ident:
        return None
    if store == "steam" and ident.isdigit():
        return steam_info(ident)
    if store == "gog" and ident.isdigit():
        return gog_info(ident)
    return None


def related(want: str, have: str) -> bool:
    """Two normalize()d names could be the same game: every number in the wanted name is in the
    other one, and at least half of its real words are ("AC Black Flag" vs "Black Ace": no)."""
    want_words, have_words = want.split(), set(have.split())
    numbers = {w for w in want_words if w.isdigit()}
    words = {w for w in want_words if not w.isdigit()} - STOP_WORDS
    if not numbers <= have_words:
        return False
    return not words or 2 * len(words & have_words) >= len(words)


def search(name: str) -> list[dict]:
    """Steam and GOG candidates for a name, closest first, without DLC/soundtracks/demos and
    without results sharing no real word with the name. Raises Offline only when both stores fail."""
    term = search_term(name)
    found, errors = [], 0
    for finder in (steam_search, gog_search):
        try:
            hits = finder(term)
            words = core_name(term).split()
            while not hits and len(words) >= 2:  # "Alien Rogue Incursion EE" -> "Alien Rogue Incursion"
                if " ".join(words) != normalize(term):
                    hits = finder(" ".join(words))
                words = words[:-1]
            found += hits
        except Offline:
            errors += 1
    if errors == 2:
        raise Offline("No internet connection, or the store did not answer.")
    want = normalize(name)
    keep_extras = bool(EXTRAS.search(name))
    scored = []
    for c in found:
        have = normalize(c["name"])
        if (not keep_extras and EXTRAS.search(c["name"])) or not related(want, have):
            continue
        scored.append((difflib.SequenceMatcher(None, want, have).ratio(), c))
    scored.sort(key=lambda pair: -pair[0])  # stable: Steam stays ahead of GOG on ties
    return [c for _, c in scored][:SEARCH_MAX]


def clear_match(name: str, candidates: list[dict]) -> dict | None:
    """The candidate with the same name (Steam first), else the only one with the same core name."""
    exact = [c for c in candidates if normalize(c["name"]) == normalize(name)]
    if exact:
        return exact[0]
    core = {core_name(c["name"]): c for c in candidates if core_name(c["name"]) == core_name(name)}
    return next(iter(core.values())) if len(core) == 1 else None


def source_for(game: Game) -> str:
    if game.info_source:
        return game.info_source
    if game.store in ("steam", "gog") and game.store_id.isdigit():
        return f"{game.store}:{game.store_id}"
    return ""


# ---------------------------------------------------------------- fetch

def missing(lib: Library, game: Game) -> list[str]:
    """What the game page could still fill in: 'info' and/or missing art kinds (cover, hero)."""
    out = [] if (game.description and game.released) else ["info"]
    have = art.files(lib, game)
    return out + [k for k in ("cover", "hero") if k not in have]


def fetch(lib: Library, game: Game, *, pick: str = "", query: str = "", replace_art: bool = False) -> Result:
    """Fill in a game's info and missing art.

    pick is a candidate's source ("steam:<id>"). query searches by another name and always lets
    the user pick (also for games that already have a source: "wrong game?").
    """
    try:
        source = pick or ("" if query else source_for(game))
        if not source:
            wanted = query or game.name
            candidates = search(wanted)
            best = None if query else clear_match(wanted, candidates)
            if not best:
                if not candidates:
                    return Result("not_found", f"No store page found for {wanted}.")
                return Result("choose", f"Pick the store page for {game.name}.", candidates=candidates)
            source = best["source"]
        info = lookup(source)
        if info is None:
            return Result("not_found", f"No store page found for {game.name} ({source}).")
        if not info.requirements and not source.startswith("steam:"):
            try:  # GOG and Local games: the same game on Steam, by name
                info.requirements = requirements_by_name(info.name or game.name)
            except Offline:
                pass
        lines = apply(lib, game, info)
        lines += download_art(lib, lib.get(game.id), info, replace=replace_art)
    except Offline as error:
        return Result("offline", str(error))
    return Result("done", f"{game.name}: info from {info.name} ({source}).", lines=lines)


def apply(lib: Library, game: Game, info: Info) -> list[str]:
    def change(g: Game) -> None:
        g.released = info.released or g.released
        g.description = info.description or g.description
        g.developers = info.developers or g.developers
        g.publishers = info.publishers or g.publishers
        g.genres = info.genres or g.genres
        g.requirements = info.requirements or g.requirements
        g.info_source = info.source
        g.info_fetched = datetime.now().isoformat(timespec="seconds")

    lib.update(game.id, change)
    lines = []
    if info.released:
        lines.append(f"released: {info.released}")
    if info.genres:
        lines.append(f"genres: {', '.join(info.genres)}")
    if info.description:
        lines.append("description: yes")
    if info.requirements:
        lines.append(f"system requirements: from {info.requirements['source']}")
    return lines


def download_art(lib: Library, game: Game, info: Info, *, replace: bool = False) -> list[str]:
    have = art.files(lib, game)
    lines = []
    for kind in art.KINDS:
        if kind in have and not replace:
            continue
        for url in info.art.get(kind, []):
            try:
                data = http_get(url, limit=art.MAX_IMAGE)
            except Offline:
                lines.append(f"{kind}: download failed")
                break
            if data and art.image_ext(data):
                art.save_image(lib, lib.get(game.id), kind, data)
                lines.append(f"{kind}: downloaded")
                break
    return lines
