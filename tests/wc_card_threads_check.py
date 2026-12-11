"""Checks that WordCounter's cards.py keeps FreeTypeFont instances thread-local and synchronizes glyph caching across concurrent worker threads."""

import concurrent.futures
import os
import sys
import threading

sys.path.insert(0, os.getcwd())
from cogs.utils import cards

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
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
