"""Checks for WordCounter Commit 13: analyze_chat recheck bounds and StatsPanel lock/prune fixes.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_perf_search_panel_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")

from cogs import analyze_chat, stats_panel  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def test_analyze_chat_recheck_bounds() -> None:
    cog = analyze_chat.AnalyzeChat.__new__(analyze_chat.AnalyzeChat)
    seen_cursors: list[int] = []

    # Empty final tail page (hits == {}) must NOT be appended to short_windows even when total > seen.
    async def fake_window_empty_tail(_g, _a, cursor, seen, _t, _c, _s, _k, progress):
        seen_cursors.append(cursor)
        progress.total = 100
        if cursor == 1000:
            seen.update(range(1, 26))
            return {900 - i: {} for i in range(25)}, 25  # full page (size 25), goes to cursor=876
        return {}, 0  # empty tail page: should stop without recheck

    cog._search_window = fake_window_empty_tail
    coverage = types.SimpleNamespace(scan_before=1000)
    total_said = {"n": 30}

    async def said_total(*args):
        hits = await fake_window_empty_tail(*args)
        args[-1].total = total_said["n"]
        return hits

    cog._search_window = said_total
    progress = types.SimpleNamespace(total=0, found=0)
    await cog._search_member(mock.MagicMock(), 1, coverage, mock.MagicMock(), mock.MagicMock(), [], progress)
    check(
        seen_cursors == [1000, 876],
        f"an empty page with less than a page missing (total a little high) isn't searched again ({seen_cursors})",
    )
    seen_cursors.clear()
    total_said["n"] = 100
    progress = types.SimpleNamespace(total=0, found=0)
    await cog._search_member(mock.MagicMock(), 1, coverage, mock.MagicMock(), mock.MagicMock(), [], progress)
    check(
        seen_cursors == [1000, 876] + [876] * analyze_chat.SEARCH_RECHECKS,
        f"an empty page with a page or more missing (a spurious gap) is searched again in each recheck pass ({seen_cursors})",
    )

    # Even with many short non-empty windows, short_windows is capped at MAX_RECHECK_WINDOWS (15).

    async def fake_window_many_short(_g, _a, cursor, seen, _t, _c, _s, _k, progress):
        progress.total = 9999
        if cursor == 50000:
            # First cursor returns full 25 pages across 20 steps, each slightly short would require chained windows;
            # simulate 18 sequential short pages would only add up to 15 before empty or break;
            pass
        return {}, 0

    # Test short_windows cap directly with a multi-window initial chain: 20 sequential pages where each non-empty page is < 25,
    # Wait: a non-empty short page triggers short_windows AND continues until an empty page.
    calls = 0

    async def fake_window_chain(_g, _a, cursor, seen, _t, _c, _s, _k, progress):
        nonlocal calls
        calls += 1
        progress.total = 5000
        if 100000 - 19 < cursor <= 100000:
            msg_id = cursor - 1
            is_new = msg_id not in seen
            seen.add(msg_id)
            return {msg_id: {}}, (1 if is_new else 0)
        return {}, 0

    seen_chain: list[int] = []

    async def spy_window(_g, _a, cursor, seen, _t, _c, _s, _k, progress):
        seen_chain.append(cursor)
        return await fake_window_chain(_g, _a, cursor, seen, _t, _c, _s, _k, progress)

    cog._search_window = spy_window
    calls = 0
    progress2 = types.SimpleNamespace(total=0, found=0)
    await cog._search_member(
        mock.MagicMock(),
        1,
        types.SimpleNamespace(scan_before=100000),
        mock.MagicMock(),
        mock.MagicMock(),
        [],
        progress2,
    )
    # Sweep 0 visits 100000..99982 (19 non-empty) + 99981 (empty) = 20 calls, recording at most MAX_RECHECK_WINDOWS=15 windows.
    # Each recheck sweep (SEARCH_RECHECKS=2) visits those 15 cursors (new=0 breaks immediately per window) -> 15 calls each (total 50).
    expected_calls = 20 + analyze_chat.MAX_RECHECK_WINDOWS * analyze_chat.SEARCH_RECHECKS
    check(analyze_chat.MAX_RECHECK_WINDOWS == 15, "MAX_RECHECK_WINDOWS == 15")
    check(
        len(seen_chain) == expected_calls,
        f"short_windows capped at MAX_RECHECK_WINDOWS=15 across rechecks (calls={len(seen_chain)})",
    )


async def test_stats_panel_lock_and_prune() -> None:
    check(not hasattr(stats_panel, "COMPACT_FROM"), "Dead constant COMPACT_FROM removed")

    db = types.SimpleNamespace(
        stats_panels=mock.AsyncMock(return_value=[(1, 10, 100), (2, 20, 200)]),
        stats_panel=mock.AsyncMock(return_value=None),
        delete_stats_panel=mock.AsyncMock(),
        delete_stats_panel_channel=mock.AsyncMock(),
    )
    bot = types.SimpleNamespace(
        db=db,
        blacklisted=set(),
        is_ready=mock.MagicMock(return_value=True),
        get_guild=mock.MagicMock(
            side_effect=lambda gid: types.SimpleNamespace(id=gid, unavailable=False, get_channel=lambda _cid: None)
        ),
        get_channel=mock.MagicMock(return_value=None),
    )
    cog = stats_panel.StatsPanel(bot)
    # Stops the loop __init__ started, and waits for it, so only the passes below run.
    await cog.cog_unload()

    # 1. updates releases lock during _draw() and between panels so on_guild_remove runs mid-pass,
    #    and _mutated causes the removed guild (2) to be skipped cleanly.
    draw_unlocked = False
    refreshed: list[int] = []

    async def fake_draw():
        nonlocal draw_unlocked
        draw_unlocked = not cog.lock.locked()
        await cog.on_guild_remove(types.SimpleNamespace(id=2))
        return mock.MagicMock(), b"png"

    async def fake_refresh(panel, _now, _pic):
        refreshed.append(panel[0])
        check(cog.lock.locked(), f"lock held during refresh for guild {panel[0]}")
        return True

    cog._draw = fake_draw
    cog.refresh = fake_refresh
    await cog.updates.coro(cog)
    check(draw_unlocked, "StatsPanel.updates releases lock while drawing")
    check(refreshed == [1], f"mid-pass on_guild_remove skips removed panel ({refreshed})")
    db.delete_stats_panel.assert_awaited_once_with(2)
    db.stats_panel.assert_awaited_once_with(2)

    # 2. refresh prunes missing channel when bot.is_ready() is True, leaves alone when False.
    db.delete_stats_panel_channel.reset_mock()
    bot.is_ready.return_value = False
    res_unready = await stats_panel.StatsPanel.refresh(cog, (1, 99, 999), mock.MagicMock(), b"png")
    check(
        res_unready is True and db.delete_stats_panel_channel.await_count == 0,
        "unready bot does not prune missing channel",
    )

    bot.is_ready.return_value = True
    res_ready = await stats_panel.StatsPanel.refresh(cog, (1, 99, 999), mock.MagicMock(), b"png")
    check(res_ready is True and db.delete_stats_panel_channel.await_count == 1, "ready bot prunes missing channel")
    db.delete_stats_panel_channel.assert_awaited_once_with(99)

    # A server Discord has unavailable (an outage) may have no channels loaded at all: its panel is kept.
    db.delete_stats_panel_channel.reset_mock()
    bot.get_guild.side_effect = lambda gid: types.SimpleNamespace(
        id=gid, unavailable=True, get_channel=lambda _cid: None
    )
    res_out = await stats_panel.StatsPanel.refresh(cog, (1, 99, 999), mock.MagicMock(), b"png")
    check(
        res_out is True and db.delete_stats_panel_channel.await_count == 0,
        "an unavailable server's panel isn't forgotten",
    )

    # 3. on_guild_remove acquires self.lock.
    lock_held_on_remove = False

    async def check_remove_lock(_gid: int) -> None:
        nonlocal lock_held_on_remove
        lock_held_on_remove = cog.lock.locked()

    db.delete_stats_panel = mock.AsyncMock(side_effect=check_remove_lock)
    await cog.on_guild_remove(types.SimpleNamespace(id=5))
    check(lock_held_on_remove, "on_guild_remove acquires self.lock")


async def main() -> None:
    await test_analyze_chat_recheck_bounds()
    await test_stats_panel_lock_and_prune()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"Summary: {len(FAILS)} failures")
    if FAILS:
        raise SystemExit(1)
