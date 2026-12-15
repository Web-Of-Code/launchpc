"""Artwork for library games, kept in <library>\\art\\<game id>\\{cover,hero,logo,header}.<ext>.

Sources, all local (nothing is downloaded):
  GOG    GOG Galaxy's image cache: %ProgramData%\\GOG.com\\Galaxy\\webcache\\<user>\\gog\\<id>\\
           *_glx_vertical_cover.webp -> cover, *_glx_bg_top_padding_7.webp -> hero
         else webcache.zip in the game folder (written by GOG installers):
           resources.json images/box -> cover, images/background -> hero
  You    any JPEG/PNG/WebP/GIF/BMP file: `launchpc art set <game> <file> [--kind ...]` or the
         window's "Change cover" button.
library.json `art` holds the cover's path relative to the library root.
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

from .library import Game, Library, LibraryError, rel

ART_DIR = "art"
KINDS = ("cover", "hero", "logo", "header")
MAGIC = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"GIF8": ".gif", b"BM": ".bmp"}
MAX_IMAGE = 30 * 1024 * 1024
GALAXY_NAMES = {"cover": "_glx_vertical_cover", "hero": "_glx_bg_top_padding_7"}
ZIP_NAMES = {"cover": "images/box", "hero": "images/background"}


def image_ext(data: bytes) -> str | None:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return next((ext for magic, ext in MAGIC.items() if data.startswith(magic)), None)


def folder(lib: Library, game: Game) -> Path:
    return lib.root / ART_DIR / game.id


def files(lib: Library, game: Game) -> dict[str, Path]:
    """{kind: image} present for a game (its art folder, plus the recorded cover)."""
    found: dict[str, Path] = {}
    if game.art and (lib.root / Path(game.art)).is_file():
        found["cover"] = lib.root / Path(game.art)
    for base in {folder(lib, game), *(p.parent for p in found.values())}:
        if base.is_dir():
            for p in sorted(base.iterdir()):
                if p.stem in KINDS and p.stem not in found and p.is_file():
                    found[p.stem] = p
    return found


def save_image(lib: Library, game: Game, kind: str, data: bytes) -> Path:
    """Write one image as <art>\\<id>\\<kind>.<ext>, replacing that kind; records the cover."""
    if kind not in KINDS:
        raise LibraryError(f"Unknown art kind '{kind}'. Use one of: {', '.join(KINDS)}.")
    ext = image_ext(data)
    if ext is None:
        raise LibraryError("Not a JPEG, PNG, WebP, GIF or BMP image.")
    if len(data) > MAX_IMAGE:
        raise LibraryError("The image is larger than 30 MB.")
    out = folder(lib, game)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob(f"{kind}.*"):
        old.unlink()
    dest = out / f"{kind}{ext}"
    tmp = dest.with_suffix(ext + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    if kind == "cover":
        lib.update(game.id, lambda g: setattr(g, "art", rel(dest.relative_to(lib.root))))
    return dest


def set_from_file(lib: Library, game: Game, kind: str, source: Path) -> Path:
    source = Path(source)
    if not source.is_file():
        raise LibraryError(f"No such file: {source}")
    if source.stat().st_size > MAX_IMAGE:
        raise LibraryError("The image is larger than 30 MB.")
    return save_image(lib, game, kind, source.read_bytes())


# ---------------------------------------------------------------- GOG local sources

def galaxy_images(game_id: str) -> dict[str, Path]:
    root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "GOG.com" / "Galaxy" / "webcache"
    found: dict[str, Path] = {}
    if not root.is_dir():
        return found
    for kind, marker in GALAXY_NAMES.items():
        hits = [p for p in root.glob(f"*/gog/{game_id}/*{marker}.*") if p.is_file()]
        if hits:
            found[kind] = max(hits, key=lambda p: p.stat().st_mtime)
    return found


def webcache_zip_images(install_dir: Path) -> dict[str, bytes]:
    path = install_dir / "webcache.zip"
    out: dict[str, bytes] = {}
    if not path.is_file():
        return out
    try:
        with zipfile.ZipFile(path) as z:
            resources = json.loads(z.read("resources.json").decode("utf-8"))
            for kind, key in ZIP_NAMES.items():
                name = resources.get(key)
                if name and name in z.namelist():
                    info = z.getinfo(name)
                    if info.file_size <= MAX_IMAGE:
                        out[kind] = z.read(name)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return {}
    return out


def import_gog_art(lib: Library, game: Game, *, source_dir: Path | None = None,
                   overwrite: bool = False) -> list[str]:
    """Cover/hero from Galaxy's cache, else webcache.zip. Keeps existing images unless overwrite."""
    have = files(lib, game)
    lines = []
    galaxy = galaxy_images(game.store_id)
    packed: dict[str, bytes] = {}
    for d in [lib.folder(game)] + ([source_dir] if source_dir else []):
        packed = packed or webcache_zip_images(d)
    for kind in ("cover", "hero"):
        if kind in have and not overwrite:
            continue
        if kind in galaxy:
            save_image(lib, game, kind, galaxy[kind].read_bytes())
            lines.append(f"{kind}: GOG Galaxy cache")
        elif kind in packed:
            save_image(lib, game, kind, packed[kind])
            lines.append(f"{kind}: webcache.zip")
    return lines


def refresh(lib: Library, game: Game, *, overwrite: bool = False) -> list[str]:
    """Fill in missing artwork from local sources for one game."""
    if game.store == "gog":
        return import_gog_art(lib, game, overwrite=overwrite)
    return []


def remove(lib: Library, game: Game, kind: str) -> None:
    for old in folder(lib, game).glob(f"{kind}.*"):
        old.unlink()
    if kind == "cover":
        lib.update(game.id, lambda g: setattr(g, "art", ""))

