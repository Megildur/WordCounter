"""Checks for WordCounter Commit 12: non-blocking Server_log, HTTP DNS TTL, card image caches,
LRU user/session/member caches + fetch_user concurrency caps, static manifest, help banners,
and swear regex offloading + star token bounds.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_perf_io_caches_check.py
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import io
import logging
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest import mock

import discord
from aiohttp import web
from PIL import Image

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import Server_log  # noqa: E402
from cogs import help as help_cog  # noqa: E402
from cogs import swear_jar  # noqa: E402
from cogs.utils import cards, components, http, member_lookup, swear_filter  # noqa: E402
from cogs.utils.database import WordCounterDatabase  # noqa: E402
from web import core, dashboard  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from wc_standin import StandIn  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def test_server_log_and_http() -> None:
    bot = types.SimpleNamespace(user=types.SimpleNamespace(id=1), guilds=[])
    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "bot_server_joins.log"
        with mock.patch.object(
            Server_log, "daily_log_handler", lambda _name: logging.FileHandler(log_path, encoding="utf-8")
        ):
            cog = Server_log.ServerJoinLogger(bot)
            await cog.cog_load()
            try:
                check(cog.logger.propagate is False, "ServerJoinLogger sets logger.propagate = False")
                check(cog.listener is not None, "ServerJoinLogger creates QueueListener")
                cog.logger.info("hello queued world")
            finally:
                await cog.cog_unload()
            deadline = time.monotonic() + 2.0
            content = ""
            while time.monotonic() < deadline:
                if log_path.exists():
                    content = log_path.read_text(encoding="utf-8")
                    if "hello queued world" in content:
                        break
                await asyncio.sleep(0.02)
            check("hello queued world" in content, "QueueListener flushes log records to file")

    session = http.get_session()
    try:
        check(session.connector is not None, "http.get_session configures a TCPConnector")
    finally:
        await http.close_session()


def test_cards_and_help_banners() -> None:
    cards._base_images.clear()
    cards._scaled_images.clear()
    with mock.patch("PIL.Image.open", wraps=Image.open) as open_spy:
        b1 = cards._base_image("stats.png")
        b2 = cards._base_image("stats.png")
        s1 = cards.scaled("jar_saved_0.png")
        s2 = cards.scaled("jar_saved_0.png")
    check(open_spy.call_count == 2, f"cards decode base/scaled PNGs once per asset (calls={open_spy.call_count})")
    b1.putpixel((0, 0), (1, 2, 3, 255))
    later = cards._base_image("stats.png")
    check(
        all(image.getpixel((0, 0)) != (1, 2, 3, 255) for image in (b2, later)),
        "drawing on what cards._base_image returned changes neither an earlier copy nor the kept picture",
    )
    s1.putpixel((0, 0), (9, 8, 7, 255))
    later = cards.scaled("jar_saved_0.png")
    check(
        all(image.getpixel((0, 0)) != (9, 8, 7, 255) for image in (s2, later)),
        "drawing on what cards.scaled returned changes neither an earlier copy nor the kept picture",
    )

    help_cog._BANNER_BYTES.clear()
    help_cog.preload_banners()
    check(len(help_cog._BANNER_BYTES) == 3, "preload_banners loads all 3 banners")
    with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("should not read disk")):
        f1 = help_cog.picture_file(help_cog.HELP_BANNER)
        f2 = help_cog.picture_file(help_cog.AD_POSTER)
    check(
        isinstance(f1.fp, io.BytesIO) and f1.filename == help_cog.HELP_BANNER[1],
        "picture_file serves BytesIO from cache",
    )
    check(
        isinstance(f2.fp, io.BytesIO) and f2.filename == help_cog.AD_POSTER[1],
        "picture_file reuses cached poster bytes",
    )
    name, filename, _ = help_cog.HELP_BANNER
    (shown,) = help_cog.gallery((name, filename, "x" * 2000)).items
    check(
        shown.media.url == f"attachment://{filename}" and len(shown.description) == 1024,
        f"a banner's description is cut to what Discord takes ({len(shown.description)})",
    )


async def test_components_and_lru_caches() -> None:
    components._fetched_names.clear()
    components._fetching.clear()
    orig_limit = components.NAME_CACHE_LIMIT
    components.NAME_CACHE_LIMIT = 2
    try:
        active = 0
        peak = 0
        calls = 0

        async def fake_fetch(uid: int):
            nonlocal active, peak, calls
            calls += 1
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return types.SimpleNamespace(display_name=f"User{uid}")

        client = types.SimpleNamespace(get_user=lambda _u: None, fetch_user=fake_fetch)
        guild = types.SimpleNamespace(get_member=lambda _u: None)

        r1, r2 = await asyncio.gather(
            components.display_names(client, guild, [101, 102]),
            components.display_names(client, guild, [101, 102]),
        )
        check(calls == 2, f"concurrent display_names deduplicates in-flight fetches (calls={calls})")
        check(r1 == {101: "User101", 102: "User102"} and r2 == r1, "concurrent callers both receive names")
        # Touch 101 so 102 is LRU, then add 103
        check(components.cached_name(101) == "User101", "touching 101 keeps it MRU")
        await components.display_names(client, guild, [103])
        check(
            list(components._fetched_names.keys()) == [101, 103],
            f"OrderedDict LRU evicts 102 ({list(components._fetched_names.keys())})",
        )
    finally:
        components.NAME_CACHE_LIMIT = orig_limit
        components._fetched_names.clear()
        components._fetching.clear()

    # Concurrency cap check across another batch
    active2 = 0
    peak2 = 0

    async def slow_fetch(uid: int):
        nonlocal active2, peak2
        active2 += 1
        peak2 = max(peak2, active2)
        await asyncio.sleep(0.02)
        active2 -= 1
        return types.SimpleNamespace(display_name=f"U{uid}")

    components.NAME_CACHE_LIMIT = 5000
    c2 = types.SimpleNamespace(get_user=lambda _u: None, fetch_user=slow_fetch)
    g2 = types.SimpleNamespace(get_member=lambda _u: None)
    await components.display_names(c2, g2, list(range(200, 210)))
    check(
        peak2 <= components.FETCH_CONCURRENCY,
        f"fetch_user bounded to <={components.FETCH_CONCURRENCY} concurrent (peak={peak2})",
    )
    components._fetched_names.clear()


async def test_web_sessions_dashboard_and_static() -> None:
    db = WordCounterDatabase(types.SimpleNamespace())
    check(isinstance(db._web_kept, OrderedDict), "db._web_kept is an OrderedDict")
    cursor = types.SimpleNamespace(fetchone=mock.AsyncMock(return_value=None))
    db.ensure_connected = mock.AsyncMock()
    db.db_session = StandIn(db, types.SimpleNamespace(execute=mock.AsyncMock(return_value=cursor)))
    from cogs.utils import web_sessions

    orig_kept = web_sessions.KEPT_LIMIT
    web_sessions.KEPT_LIMIT = 2
    try:
        await db.web_session_user("t1")
        await db.web_session_user("t2")
        await db.web_session_user("t1")  # promote t1
        await db.web_session_user("t3")  # should evict t2
        check(
            list(db._web_kept.keys()) == ["t1", "t3"],
            f"web_session_user uses LRU eviction ({list(db._web_kept.keys())})",
        )
    finally:
        web_sessions.KEPT_LIMIT = orig_kept

    member_lookup.forget()
    orig_kept_members = member_lookup.KEPT_LIMIT
    member_lookup.KEPT_LIMIT = 2

    class MissingGuild:
        id = 777
        chunked = False

        def get_member(self, _uid: int):
            return None

        async def fetch_member(self, _uid: int):
            raise discord.NotFound(mock.MagicMock(status=404), "gone")

    try:
        mg = MissingGuild()
        await dashboard.find_member(mg, 1)
        await dashboard.find_member(mg, 2)
        await dashboard.find_member(mg, 1)  # touch (777, 1)
        await dashboard.find_member(mg, 3)  # evict (777, 2)
        check(
            list(member_lookup._kept) == [(777, 1), (777, 3)],
            f"the kept member lookups drop the one used longest ago ({list(member_lookup._kept)})",
        )
    finally:
        member_lookup.KEPT_LIMIT = orig_kept_members
        member_lookup.forget()

    core.load_templates()
    check("css/style.css" in core._STATIC_FILES, "static manifest contains css/style.css")
    req_ok = mock.MagicMock()
    req_ok.match_info = {"filename": "css/style.css"}
    resp = await core.static_file(req_ok)
    check(isinstance(resp, web.FileResponse), "static_file returns FileResponse for valid manifest key")
    for bad in ("../core.py", ".env", "missing/file.css", "a\\b.css"):
        req_bad = mock.MagicMock()
        req_bad.match_info = {"filename": bad}
        raised = False
        try:
            await core.static_file(req_bad)
        except web.HTTPNotFound:
            raised = True
        check(raised, f"static_file rejects invalid/missing path {bad!r} with 404")


async def test_swear_filter_and_offload() -> None:
    matcher = swear_filter.SwearMatcher([swear_filter.Entry("fuck", "fuck", "anywhere", "fuck", 1)])
    tokens = [f"{chr(97 + (i % 26))}*ck{i}" for i in range(100)]
    unique_stars = " ".join(f"{'a' * (i % 5 + 1)}*{'b' * (i // 5 + 1)}" for i in range(80))
    t0 = time.monotonic()
    _ = matcher.find(unique_stars + " f*ck " + " ".join(tokens))
    check(time.monotonic() - t0 < 0.5, "SwearMatcher.find stays fast on high-star-token input")
    found = matcher.find(unique_stars + " f*ck")
    check(found == [1], f"and finds the censored swear behind 80 others ({found})")
    look_up = mock.MagicMock(return_value=None)
    many = " ".join(f"a*{'b' * (i % 40)}{chr(97 + i // 40)}" for i in range(swear_filter.MAX_STAR_TOKENS + 300))
    with mock.patch.object(swear_filter.SwearMatcher, "_star_tier", look_up):
        matcher.find(many)
    check(
        look_up.call_count == swear_filter.MAX_STAR_TOKENS,
        f"one message has at most {swear_filter.MAX_STAR_TOKENS} censored words looked up ({look_up.call_count})",
    )

    short_res = await swear_jar._find_swears(matcher, "hello world")
    check(short_res == [], "_find_swears returns [] inline for short clean message")
    long_text = "word " * 300 + "fuck"
    with mock.patch.object(asyncio, "to_thread", wraps=asyncio.to_thread) as to_thread_spy:
        long_res = await swear_jar._find_swears(matcher, long_text)
    check(
        to_thread_spy.call_count == 1 and long_res == [1],
        f"_find_swears offloads long messages via asyncio.to_thread ({long_res})",
    )


async def main() -> None:
    await test_server_log_and_http()
    test_cards_and_help_banners()
    await test_components_and_lru_caches()
    await test_web_sessions_dashboard_and_static()
    await test_swear_filter_and_offload()


if __name__ == "__main__":
    asyncio.run(main())

    # Run components display_names a second time in a fresh event loop to verify WeakKeyDictionary semaphore binding.
    async def second_loop() -> None:
        c = types.SimpleNamespace(
            get_user=lambda _u: None, fetch_user=mock.AsyncMock(return_value=types.SimpleNamespace(display_name="Bob"))
        )
        g = types.SimpleNamespace(get_member=lambda _u: None)
        res = await components.display_names(c, g, [999])
        check(res == {999: "Bob"}, "components._fetch_semaphore binds cleanly to a second event loop")
        components._fetched_names.clear()

    asyncio.run(second_loop())
    print(f"Summary: {len(FAILS)} failures")
    if FAILS:
        raise SystemExit(1)
