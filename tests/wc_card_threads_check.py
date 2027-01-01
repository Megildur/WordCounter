"""Checks what WordCounter's cards.py keeps of a name and draws from odd input, and that it keeps FreeTypeFont instances thread-local and synchronizes glyph caching across concurrent worker threads."""

import concurrent.futures
import io
import os
import pathlib
import sys
import threading
import types
import unicodedata
from unittest import mock

from PIL import Image

sys.path.insert(0, os.getcwd())
from cogs.utils import cards

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def picture(data):
    return Image.open(io.BytesIO(data)).convert("RGB")


def text_checks():
    """What the cards keep of a name, and a card for numbers no one should have."""
    joined = {
        "a family": "👨‍👩‍👧‍👦",
        "a pride flag": "🏳️‍🌈",
        "a coder": "👩‍💻",
        "a soft hyphen": "\u00ad",
        "a non-joiner": "\u200c",
        "half an emoji": "\ud83d",
        "a private-use character": "\ue000",
    }
    left = {label: cards.drawable(text, bold) for label, text in joined.items() for bold in (True, False)}
    check(not any(left.values()), f"nothing is left of a name that is only joined emoji or unseen characters ({left})")
    check(
        cards.drawable("Ana 👩‍💻 B\u00adob") == "Ana Bob" and cards.drawable("नमस्ते") == "नमस्ते",
        "the rest of a name with them stays, and so does a script the font has",
    )
    check(cards.drawable("Jose\u0301") == "José", "an accent typed on its own joins the letter before it")

    # On the host Pillow lays text out with Raqm, which draws a mark on its own over a dotted circle.
    real_font, real_glyph = cards.font, cards._glyph

    def raqm_font(bold, size):
        return types.SimpleNamespace(real=real_font(bold, size), font_variant=real_font(bold, size).font_variant)

    def raqm_glyph(face, char):
        if not hasattr(face, "real"):
            return real_glyph(face, char)
        return ((9, 9), b"circle") if unicodedata.category(char).startswith("M") else real_glyph(face.real, char)

    cards._glyphs.clear()
    with mock.patch.object(cards, "font", raqm_font), mock.patch.object(cards, "_glyph", raqm_glyph):
        kept = [cards.drawable(name) for name in ("A\u0336n\u0336a", "1\ufe0f\u20e3 Ana", "नमस्ते")]
    cards._glyphs.clear()
    check(kept == ["Ana", "1 Ana", "नमस्ते"], f"a mark the font lacks is left out where Raqm would draw it too ({kept})")

    cards_for = {}
    for words in (-5, 0, 10**12):
        try:
            cards_for[words] = picture(cards.stats_card("Ana", "Server", None, words, -1, 0, 0)).tobytes()
        except ValueError as error:
            cards_for[words] = error
    check(
        cards_for[-5] == cards_for[0] and isinstance(cards_for[10**12], bytes),
        f"a count below zero draws as zero, and one too long for the counter still draws ({[type(v).__name__ for v in cards_for.values()]})",
    )
    check(
        picture(cards.podium([("👩‍💻", None, "5 words")])).tobytes()
        == picture(cards.podium([("Member", None, "5 words")])).tobytes(),
        "someone whose name is one joined emoji stands on the podium as Member",
    )


def render_checks():
    """The podium and the live stats card with too little, too much and nothing usable."""
    face = pathlib.Path("assets/profile/avatar.png").read_bytes()
    long = ("W" * 80, face, "9,999,999 messages " * 5)
    podiums = {}
    for label, entries in {
        "nobody": [],
        "one": [("Ana", face, "5 words")],
        "three": [long, ("🔥🔥", b"junk", ""), ("", None, "🔥")],
        "four": [long, ("🔥🔥", b"junk", ""), ("", None, "🔥"), ("Fourth", face, "1 word")],
    }.items():
        podiums[label] = picture(cards.podium(entries))
    art = Image.open("assets/cards/podium.png").convert("RGB")
    check(
        all(card.size == art.size for card in podiums.values()) and podiums["nobody"].tobytes() == art.tobytes(),
        "the podium is the art's size, and with nobody on it is the art itself",
    )
    check(
        podiums["one"].tobytes() != art.tobytes() and podiums["three"].tobytes() == podiums["four"].tobytes(),
        "a member shows on it, a name or a picture it can't use is no trouble, and a fourth is left off",
    )
    tiles = [("Servers", "1,204", "in all"), ("🔥", "9" * 40, "W" * 90), ("", "", "")]
    stats = {count: picture(cards.bot_stats_card((tiles * 3)[:count])) for count in (0, 3, 6, 8)}
    size = cards.scaled("bot_stats.png").size
    check(
        all(card.size == size for card in stats.values())
        and stats[0].tobytes() != stats[3].tobytes() != stats[6].tobytes() == stats[8].tobytes(),
        "the live stats card draws any number of plaques, six at most",
    )


class Counted:
    """A font that keeps count of how often a text is measured."""

    def __init__(self, face):
        self.face, self.measured = face, 0

    def getlength(self, text):
        self.measured += 1
        return self.face.getlength(text)


def speed_checks():
    """A long name is cut without measuring it once per letter, the glyph cache goes on learning when it is full, and pictures are packed at zlib's usual level."""
    face = Counted(cards.font(True, 14))
    wrong = []
    for text in ("W" * 500, "Ana Maria da Silva e Souza", "i" * 60, "WW", "Á b c d e f g h", "नमस्ते नमस्ते नमस्ते"):
        for width in (4, 40, 90, 200):
            with mock.patch.object(cards, "font", lambda bold, size: face):
                _, shown = cards.fit_font(text, True, 14, 14, width)
            cut = next((n for n in range(len(text)) if face.face.getlength(text[: n + 1] + "...") > width), len(text))
            expected = text if face.face.getlength(text) <= width else text[:cut].rstrip() + "..."
            if shown != expected:
                wrong.append((text[:20], width, shown, expected))
    check(not wrong, f"a name too wide is cut to the longest start that fits, with three dots after it ({wrong})")
    face.measured = 0
    with mock.patch.object(cards, "font", lambda bold, size: face):
        cards.fit_font("W" * 500, True, 14, 14, 200)
    check(face.measured <= 20, f"500 letters take a few measurements to cut ({face.measured})")

    cards._glyphs.clear()
    cards._glyphs.update({(True, f"filler {n}"): False for n in range(5000)})
    cards.drawable("é")
    check(
        (True, "é") in cards._glyphs and len(cards._glyphs) <= 5000,
        f"a full glyph cache still remembers a new character, and doesn't grow ({len(cards._glyphs)})",
    )
    cards._glyphs.clear()
    cards.drawable("ab")
    cards._glyphs.update({(True, f"filler {n}"): False for n in range(4998)})
    cards.drawable("a")
    cards.drawable("é")
    check(
        (True, "a") in cards._glyphs and (True, "b") not in cards._glyphs,
        "and it drops the one that wasn't needed for longest",
    )

    card = cards.scaled("server_banner_3.png")
    usual = io.BytesIO()
    card.convert("RGB").save(usual, "PNG", compress_level=6)
    check(
        cards.png_bytes(card) == usual.getvalue(),
        "a card is packed at the usual level, not the slowest, which gains 3%",
    )


def main():
    text_checks()
    render_checks()
    speed_checks()
    cards._glyphs.clear()
    barrier = threading.Barrier(6)

    def worker(idx: int):
        barrier.wait()
        f1 = cards.font(True, 24)
        f2 = cards.font(True, 24)
        clean = cards.drawable(f"User_{idx} 😀 café Ω")
        png_stats = cards.stats_card(f"User_{idx} 😀", "Test Server", None, 1234, 56, 7, 8)
        png_jar = cards.jar_card(f"User_{idx}", None, "$1.50", ["Line 1", "Line 2"], True, 6)
        return threading.get_ident(), id(f1), id(f2), clean, png_stats[:8], png_jar[:8]

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(6)))

    tids = {r[0] for r in results}
    font_ids = {r[1] for r in results}
    check(len(tids) == 6, f"ran across 6 distinct threads ({len(tids)})")
    check(len(font_ids) == 6, f"each thread gets its own FreeTypeFont instance ({len(font_ids)})")
    check(all(r[1] == r[2] for r in results), "same thread reuses its cached FreeTypeFont instance")
    check(
        all(r[3].startswith("User_") and "😀" not in r[3] for r in results),
        "drawable filters missing glyphs consistently under concurrency",
    )
    check(
        all(r[4] == b"\x89PNG\r\n\x1a\n" and r[5] == b"\x89PNG\r\n\x1a\n" for r in results),
        "concurrent stats_card and jar_card renders produce valid PNGs",
    )

    for size in range(10, 60):
        cards.font(False, size)
    check(
        len(cards._thread_fonts.fonts) <= cards._FONT_CACHE_SIZE,
        f"per-thread font cache stays bounded ({len(cards._thread_fonts.fonts)} <= {cards._FONT_CACHE_SIZE})",
    )

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


sys.exit(main())
