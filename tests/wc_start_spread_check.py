"""The background loops don't have their turns in the same moment (cogs/utils/background.py): the host allows the database user five connections, and the pool opens four. `MyBot.add_cog` gives each cog's loop its own moment to begin (`background.spread_loops`), after whatever the loop waits for itself. Runs on the real bot class and discord.py's own loops, with only the offset's wait replaced.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_start_spread_check.py
"""

import asyncio
import importlib
import inspect
import logging
import os
import pkgutil
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

from discord.ext import commands, tasks  # noqa: E402

from cogs.utils import background, config  # noqa: E402

# main.py sets up logging when it is imported; the daily log file is swapped for nothing so the check writes no file.
with mock.patch.object(config, "daily_log_handler", lambda name: logging.NullHandler()):
    import main as main_module  # noqa: E402

LOOPS = 20
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def turns(count=20):
    for _ in range(count):
        await asyncio.sleep(0)


class Clock:
    """Stands in for the wait before a loop's first turn: notes how long each one is, and ends them all when told to."""

    def __init__(self):
        self.waits = []
        self.over = asyncio.Event()

    async def pause(self, seconds):
        self.waits.append(seconds)
        await self.over.wait()


def a_module(ran, **period):
    """A cog with one loop of that period, started as it loads, which notes its turns in `ran`. Each call makes a new class, as each cog has its own."""

    class Module(commands.Cog):
        def __init__(self, ready=None):
            self.ready = ready

        async def cog_load(self):
            self.tick.start()

        @tasks.loop(**period)
        async def tick(self):
            ran.append(self)

        @tick.before_loop
        async def before_tick(self):
            if self.ready is not None:
                await self.ready.wait()

    return Module


async def loops_apart():
    bot = main_module.MyBot()
    clock, ready, ran = Clock(), asyncio.Event(), []
    with mock.patch.object(background, "pause", clock.pause, create=True):
        cogs = []
        for number in range(LOOPS):
            kind = type(f"Module{number}", (a_module(ran, minutes=1),), {})
            cogs.append(kind(ready))
            await bot.add_cog(cogs[-1])
        await turns()
        check(not ran and not clock.waits, "a loop's own wait (until the bot is ready) comes before its offset")
        ready.set()
        await turns()
        waits = sorted(clock.waits)
        check(not ran and len(set(waits)) == LOOPS, f"{LOOPS} loops begin at {len(set(waits))} different moments")
        check(bool(waits) and waits[0] >= 0 and waits[-1] <= 25, f"none begins more than 25 s late ({waits[-1:]})")
        crowded = max((sum(at <= other < at + 1 for other in waits) for at in waits), default=LOOPS)
        check(crowded <= 2, f"no more than 2 of them begin within any one second ({crowded})")
        check(all(cog.tick.next_iteration is None for cog in cogs), "a loop's clock doesn't run during its offset")
        await background.cancel_loop(cogs[0].tick)
        check(cogs[0] not in ran and not cogs[0].tick.is_running(), "one stopped during its offset ends without a turn")
        clock.over.set()
        await turns()
        check(len(ran) == LOOPS - 1, f"and each other has its first turn once its offset is over ({len(ran)})")
        for cog in cogs:
            await background.cancel_loop(cog.tick)


async def short_and_urgent():
    bot = main_module.MyBot()
    clock, ran = Clock(), []
    with mock.patch.object(background, "pause", clock.pause, create=True):
        cogs = [type(f"Short{number}", (a_module(ran, seconds=15),), {})() for number in range(20)]
        urgent = type("Urgent", (a_module(ran, hours=6),), {"loops_at_once": ("tick",)})()
        for cog in (*cogs, urgent):
            await bot.add_cog(cog)
        await turns()
        check(
            len(clock.waits) == 20 and max(clock.waits) <= 15,
            f"a loop never waits longer than its own period ({max(clock.waits, default=0):.1f} s of 15)",
        )
        check(ran == [urgent], "one its cog names in loops_at_once runs straight away")
        for cog in (*cogs, urgent):
            await background.cancel_loop(cog.tick)


def every_loop_is_a_cogs():
    """`MyBot.add_cog` sees only what belongs to a cog."""
    found, strays, unknown, urgent = 0, [], [], set()
    names = [name for _, name, _ in pkgutil.walk_packages(["cogs"], "cogs.")]
    for module in map(importlib.import_module, ["Status", *names]):
        strays += [f"{module.__name__}.{name}" for name, value in vars(module).items() if isinstance(value, tasks.Loop)]
        for name, kind in inspect.getmembers(module, inspect.isclass):
            if kind.__module__ != module.__name__:
                continue
            loops = [key for key, value in vars(kind).items() if isinstance(value, tasks.Loop)]
            found += len(loops)
            if loops and not issubclass(kind, commands.Cog):
                strays.append(f"{module.__name__}.{name}")
            named = getattr(kind, "loops_at_once", ())
            urgent.update(f"{name}.{key}" for key in named)
            unknown += [f"{name}.{key}" for key in named if key not in loops]
    check(found >= 7 and not strays, f"all {found} of the bot's loops belong to a cog ({strays})")
    check(not unknown, f"every loop named in a loops_at_once exists ({unknown})")
    check(
        urgent == {"Status.cycle", "Analytics.hand_over_regularly"},
        f"the status and the owner lookup don't wait ({sorted(urgent)})",
    )


async def main():
    await loops_apart()
    await short_and_urgent()
    every_loop_is_a_cogs()


asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
