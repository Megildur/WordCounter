"""Checks what WordCounter's cards.py keeps of a name, and that it keeps FreeTypeFont instances thread-local and synchronizes glyph caching across concurrent worker threads."""

import concurrent.futures
import io
import os
import sys
import threading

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


def main():
    text_checks()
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
