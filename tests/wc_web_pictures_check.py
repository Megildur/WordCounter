"""Discord's pictures on the website: every one goes through pictures.cdn_picture, which offers AVIF and WebP before the PNG or GIF, asks Discord for about the size it is shown at, and keeps lists still. Offline. Run from the repo root:
.venv\\Scripts\\python.exe tests\\wc_web_pictures_check.py
"""

import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from web import core, pictures

FAILS = []
CDN = "https://cdn.discordapp.com"
STILL = f"{CDN}/avatars/5/0be017dff7a3d67aea3a1433b11a0225.png?size=1024"
MOVING = f"{CDN}/icons/7/a_0be017dff7a3d67aea3a1433b11a0225.gif?size=128"


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Tags(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.found = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


def read(html):
    """The sources of a picture by their type, and its <img>."""
    tags = Tags(str(html)).found
    images = [attrs for tag, attrs in tags if tag == "img"]
    assert len(images) == 1, tags
    return {attrs["type"]: attrs["srcset"] for tag, attrs in tags if tag == "source"}, images[0]


def ending(address):
    return urlsplit(address).path.rpartition(".")[2]


def moves(address):
    return ending(address) == "gif" or parse_qs(urlsplit(address).query).get("animated") == ["true"]


def helper_tests():
    sources, img = read(pictures.cdn_picture(STILL, 48))
    check(
        list(sources) == ["image/avif", "image/webp"]
        and [ending(a) for a in (*sources.values(), img["src"])] == ["avif", "webp", "png"],
        f"a still picture is offered as AVIF, then WebP, then PNG ({sources}, {img['src']})",
    )
    check(img["width"] == img["height"] == "48" and img["alt"] == "", "with its size on the page and an empty alt")
    check(
        img["referrerpolicy"] == "no-referrer" and img["decoding"] == "async" and "loading" not in img,
        "Discord isn't told the page, and only a picture asked for as lazy waits",
    )
    check(read(pictures.cdn_picture(STILL, 48, lazy=True))[1]["loading"] == "lazy", "which a list's are")

    wanted = {28: 64, 32: 64, 48: 128, 56: 128, 88: 256, 112: 256, 432: 1024, 4000: 4096}
    asked = {}
    for width in wanted:
        sources, img = read(pictures.cdn_picture(STILL, width))
        (asked[width],) = {parse_qs(urlsplit(a).query)["size"][0] for a in (*sources.values(), img["src"])}
    check(asked == {w: str(s) for w, s in wanted.items()}, f"the size asked for is sharp on a phone too ({asked})")

    sources, img = read(pictures.cdn_picture(MOVING, 48))
    check(
        not any(moves(a) for a in (*sources.values(), img["src"])) and ending(img["src"]) == "png",
        f"a moving icon stands still in a list ({sources}, {img['src']})",
    )
    for address in (
        MOVING,
        MOVING.replace(".gif", ".png"),
        MOVING.replace("a_", "").replace(".gif", ".webp") + "&animated=true",
    ):
        sources, img = read(pictures.cdn_picture(address, 112, animated=True))
        check(
            all(moves(a) for a in (*sources.values(), img["src"])) and ending(img["src"]) == "gif",
            f"and moves in every format where a page shows it as its own ({address}: {sources}, {img['src']})",
        )
    sources, img = read(pictures.cdn_picture(STILL, 112, animated=True))
    check(ending(img["src"]) == "png", "a still picture has no GIF to fall back on")

    for address in (
        f"{CDN}/embed/avatars/3.png",
        f"{CDN}/embed/avatars/3.png?size=64",
        f"{CDN}/stickers/9.png",
        "/static/img/developer.webp",
        "https://example.com/a.png?size=9",
    ):
        sources, img = read(pictures.cdn_picture(address, 48))
        check(not sources and img["src"] == address, f"{address} has no other format, so it goes out as it is")

    evil = f'{STILL}"><script>alert(1)</script>'
    html = str(pictures.cdn_picture(evil, 48, alt='"><script>', cls='x" onload="y', title="Ann & <b>", id="me"))
    tags = Tags(html).found
    check(
        [tag for tag, _ in tags if tag not in ("picture", "source", "img")] == [] and "<script" not in html,
        "nothing in an address or a name gets out of its attribute",
    )
    img = next(attrs for tag, attrs in tags if tag == "img")
    check(
        (img["alt"], img["class"], img["title"], img["id"]) == ('"><script>', 'x" onload="y', "Ann & <b>", "me")
        and "onload" not in img,
        "and each reads as it was given",
    )


def template_tests():
    direct, used = [], 0
    for path in sorted((Path(core.__file__).parent / "templates").glob("*.html")):
        text = path.read_text(encoding="utf-8")
        used += len(re.findall(r"\bcdn_picture\(", text))
        # The decoration has no other format, and a screenshot is a file of the site's own.
        direct += [
            f"{path.name}: {src}"
            for src in re.findall(r'<img[^>]*?\bsrc="\{\{\s*([^}]*?)\s*\}\}', text)
            if src != "developer.decoration_url" and not src.startswith("shot.")
        ]
    check(not direct, f"no page writes a Discord picture's address itself ({direct})")
    check(used >= 9, f"every place asks the helper ({used})")
    style = (Path(core.__file__).parent / "static" / "css" / "style.css").read_text(encoding="utf-8")
    check(
        "picture { display: contents; }" in style and "picture source { display: none; }" in style,
        "a picture takes the room its image alone would, because Chrome lays out its sources too",
    )

    macros = core.ENV.get_template("_macros.html").module
    guild = {"name": "Ann & co", "icon_url": MOVING}
    sources, img = read(macros.server_icon(guild))
    check(
        sources and not any(moves(a) for a in (*sources.values(), img["src"])) and img["loading"] == "lazy",
        f"a server in a list has a still icon ({sources}, {img['src']})",
    )
    sources, img = read(macros.server_icon(guild, 64, animated=True))
    check(
        sources and all(moves(a) for a in (*sources.values(), img["src"])) and "loading" not in img,
        f"and its own page's heading a moving one, loaded at once ({sources}, {img['src']})",
    )
    check(
        "<img" not in str(macros.server_icon({"name": "Ann", "icon_url": None})),
        "a server without an icon shows its first letter",
    )


helper_tests()
template_tests()
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
