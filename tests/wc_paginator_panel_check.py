"""Checks that ButtonPaginator turns pages under its lock and that the stats panel keeps its row while the bot isn't connected.

A page is drawn across awaits (names, the podium) and reads `current_page` as it goes, so two Next presses close together must each draw a page whose content and number agree: the second press waits and turns from where the first left off. The month select of /stats user goes through the same lock, a paginator that defers its presses still answers each one before it waits, and the old callbacks (the page moved before the lock) are run as a mutation that must fail. The stats panel forgets a server only when a connected bot can't find it.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_paginator_panel_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.getcwd())

import discord  # noqa: E402

from cogs import stats_panel as SP  # noqa: E402
from paginator import ButtonPaginator  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Response:
    def __init__(self):
        self.done = False
        self.deferred_at = []

    def is_done(self):
        return self.done

    async def defer(self):
        self.done = True

    async def edit_message(self, **kwargs):
        self.done = True


class Interaction:
    def __init__(self):
        self.user = SimpleNamespace(id=1)
        self.response = Response()
        self.message = None
        self.extras = {}

    async def edit_original_response(self, **kwargs):
        pass


class SlowPages(ButtonPaginator):
    """Pages whose drawing waits on `gate` before reading `current_page`, as the leaderboard's ranks and podium do."""

    def __init__(self, pages, gate, defers=False):
        super().__init__(pages, author_id=1)
        self.gate = gate
        self.defers = defers
        self.drawn = []
        self.answered_before_lock = []

    async def acknowledge_press(self, interaction):
        if self.defers:
            self.answered_before_lock.append(self._update_lock.locked())
            await interaction.response.defer()

    async def format_page(self, page):
        await self.gate.wait()
        self.drawn.append((page, self.current_page))
        return page


async def old_next(self, interaction):
    # The callbacks as they were: the page moved first, then update_page took the lock.
    self.current_page = min(self.max_pages - 1, self.current_page + 1)
    await self.update_page(interaction)


async def two_presses(mutate):
    gate = asyncio.Event()
    pager = SlowPages(["page 1", "page 2", "page 3"], gate)
    press = (lambda i: old_next(pager, i)) if mutate else pager._next_callback
    first = asyncio.create_task(press(Interaction()))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(press(Interaction()))
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    pages = ["page 1", "page 2", "page 3"]
    agree = all(pages.index(content) == number for content, number in pager.drawn)
    return agree and pager.current_page == 2, pager.drawn


async def select_and_defer():
    gate = asyncio.Event()
    gate.set()
    pager = SlowPages(["a", "b", "c", "d"], gate)
    await pager.go_to(Interaction(), 9)
    check(
        pager.current_page == 3 and pager.drawn[-1] == ("d", 3),
        f"go_to clamps a month past the end to the last page and draws it ({pager.drawn[-1]})",
    )

    gate = asyncio.Event()
    pager = SlowPages(["a", "b", "c"], gate, defers=True)
    first = asyncio.create_task(pager._next_callback(Interaction()))
    await asyncio.sleep(0.01)
    waiting = Interaction()
    second = asyncio.create_task(pager._next_callback(waiting))
    await asyncio.sleep(0.01)
    answered = waiting.response.done
    gate.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    check(
        answered and pager.answered_before_lock == [False, True],
        f"a press that waits behind a slow page is answered before it waits ({pager.answered_before_lock})",
    )

    looped = ButtonPaginator(["x", "y"], author_id=1, loop=True)
    await looped._previous_callback(Interaction())
    first_turn = looped.current_page
    await looped._next_callback(Interaction())
    check(
        first_turn == 1 and looped.current_page == 0,
        f"a looping paginator wraps both ways ({first_turn}, {looped.current_page})",
    )


class PanelDb:
    def __init__(self):
        self.deleted = []

    async def delete_stats_panel(self, guild_id):
        self.deleted.append(guild_id)


async def panel_guard():
    for ready in (False, True):
        db = PanelDb()
        bot = SimpleNamespace(db=db, get_guild=lambda guild_id: None, is_ready=lambda ready=ready: ready)
        cog = SP.StatsPanel.__new__(SP.StatsPanel)
        cog.bot = bot
        kept_going = await cog.refresh((10, 20, 30), None, b"")
        if ready:
            check(
                kept_going and db.deleted == [10],
                f"a connected bot that can't find the server forgets its panel ({db.deleted})",
            )
        else:
            check(
                kept_going and db.deleted == [],
                f"while the bot isn't connected a missing server's panel is kept ({db.deleted})",
            )


async def main():
    ok, drawn = await two_presses(mutate=False)
    check(
        ok,
        f"two Next presses close together each draw a page whose content and number agree, ending on the last page ({drawn})",
    )
    ok, drawn = await two_presses(mutate=True)
    check(
        not ok,
        f"mutation (the page moved before the lock): the first draw shows one page's content under another's number, so the check bites ({drawn})",
    )
    await select_and_defer()
    await panel_guard()
    check(
        not hasattr(ButtonPaginator, "create_standard_paginator"), "the unused create_standard_paginator helper is gone"
    )
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
