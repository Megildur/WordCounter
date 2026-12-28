r"""Checks Status.py: the lines it rotates through, a turn while the gateway connection is gone or refuses the status, the outage it counts and ends, a new gateway session getting the status back, and the loop's start and stop.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_status_check.py
"""

import asyncio
import logging
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import aiohttp  # noqa: E402
import discord  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402

import Status  # noqa: E402
from cogs.utils import resilience  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Lines(logging.Handler):
    """Every log line of the status and the outage counter while it is open."""

    def __enter__(self):
        self.records = []
        self.loggers = [Status.log, resilience.log]
        self.levels = [logger.level for logger in self.loggers]
        for logger in self.loggers:
            logger.addHandler(self)
            logger.setLevel(logging.INFO)
        return self

    def __exit__(self, *exc):
        for logger, level in zip(self.loggers, self.levels, strict=True):
            logger.removeHandler(self)
            logger.setLevel(level)

    def emit(self, record):
        self.records.append(record)

    def having(self, text, level=logging.NOTSET):
        return [r for r in self.records if text in r.getMessage() and r.levelno >= level]


def cog_with(totals=(0, 0), presence=None, ws="open", servers=3):
    """A Status cog without its loop running, for a bot whose gateway connection is "open", "closed" or None."""
    bot = types.SimpleNamespace(
        db=types.SimpleNamespace(
            get_global_totals=mock.AsyncMock(
                **({"side_effect": totals} if isinstance(totals, Exception) else {"return_value": totals})
            )
        ),
        guilds=[object()] * servers,
        change_presence=mock.AsyncMock(side_effect=presence),
        ws=None if ws is None else types.SimpleNamespace(open=ws == "open"),
        user=types.SimpleNamespace(id=42),
        wait_until_ready=mock.AsyncMock(),
    )
    with mock.patch.object(Status.Status.cycle, "start"):
        return Status.Status(bot)


async def turn(cog):
    """One turn of the loop as the loop runs it. Returns the lines it logged and what escaped."""
    with Lines() as lines:
        try:
            await Status.Status.cycle.coro(cog)
        except Exception as error:
            return lines, error
    return lines, None


def shown(cog):
    return [call.kwargs["activity"].name for call in cog.bot.change_presence.await_args_list]


def the_lines():
    many, one = cog_with(servers=1234).statuses(0, 0), cog_with(servers=1).statuses(0, 0)
    check("📊 Counting words in 1,234 servers" in many, "the server count has its thousands separator")
    check("📊 Counting words in 1 server" in one, f'one server is not "1 servers" ({one[0]})')
    with_totals = cog_with().statuses(5000, 70000)
    check(
        [line for line in with_totals if line not in cog_with().statuses(0, 0)]
        == ["🔢 70,000 words counted so far", "💬 5,000 messages counted so far"],
        "the totals are two more lines, and none while there are none",
    )
    long = [line for line in with_totals + many if len(line) > 128]
    check(not long, f"every line fits Discord's 128 characters for a status ({long})")


async def turns():
    cog = cog_with((10, 20))
    for _ in range(40):
        await turn(cog)
    names = shown(cog)
    check(
        len(names) == 40 and all(a != b for a, b in zip(names, names[1:], strict=False)), "no line shows twice in a row"
    )
    check(cog.last == names[-1], "the line that is showing is remembered")

    for ws in (None, "closed"):
        cog = cog_with(ws=ws)
        cog.last = "the one before"
        lines, escaped = await turn(cog)
        check(
            escaped is None and not cog.bot.change_presence.called and not lines.having("", logging.WARNING),
            f"a turn with the gateway connection {ws or 'missing'} is skipped quietly ({escaped!r})",
        )
        check(
            cog.last == "the one before" and not resilience.offline(),
            "and it neither counts as shown nor as an outage of its own",
        )


async def failures():
    for error in (
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientConnectionResetError("Cannot write to closing transport"),
        ConnectionResetError("gone"),
        TimeoutError("slow"),
    ):
        with mock.patch.dict(resilience._trackers, clear=True):
            cog = cog_with(presence=error)
            cog.last = "the one before"
            lines, escaped = await turn(cog)
            name = type(error).__name__
            check(
                escaped is None and not any(r.exc_info for r in lines.records),
                f"{name} while the status is sent is no bug report ({escaped!r})",
            )
            check(
                resilience.offline() == ["discord"] and len(lines.having("Outage", logging.WARNING)) == 1,
                f"{name} is counted as Discord being out of reach ({resilience.offline()})",
            )
            check(cog.last == "the one before", "a line that never showed isn't remembered as the last one")
            cog.bot.change_presence.side_effect = None
            lines, escaped = await turn(cog)
            check(
                escaped is None and not resilience.offline() and lines.having("Outage over"),
                "and the next status that goes out ends the outage",
            )

    with mock.patch.dict(resilience._trackers, clear=True):
        lines, escaped = await turn(cog_with(presence=discord.ClientException("refused")))
        check(
            escaped is None and lines.having("Could not update presence", logging.WARNING) and not resilience.offline(),
            "a refusal that is no outage is one warning",
        )

        cog = cog_with(mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query"))
        lines, escaped = await turn(cog)
        check(
            escaped is None and resilience.offline() == ["database"] and len(shown(cog)) == 1,
            "with the database out of reach the status still turns, without the totals",
        )


async def sessions():
    cog = cog_with()
    with Lines() as lines:
        await cog.on_ready()
    check(not cog.bot.change_presence.called, "the first session has no status to give back: the loop sends one")
    check(len(lines.having("Logged in as")) == 1, "the login is logged")
    await turn(cog)
    showing = cog.last
    with Lines() as lines:
        await cog.on_ready()
    check(shown(cog) == [showing, showing], f"a new gateway session gets the same status back at once ({shown(cog)})")
    check(not lines.having("Logged in as"), "and a reconnect isn't logged as another login")

    cog.bot.change_presence.side_effect = ConnectionResetError("gone again")
    with mock.patch.dict(resilience._trackers, clear=True), Lines():
        try:
            await cog.on_ready()
            escaped = None
        except Exception as error:
            escaped = error
    check(escaped is None and cog.last == showing, f"a session that is gone again is no error ({escaped!r})")


async def loop():
    cog = cog_with()
    await cog.before_cycle()
    check(cog.bot.wait_until_ready.await_count == 1, "the first turn waits until the bot is ready")

    turned = asyncio.Event()
    bot = cog.bot
    bot.change_presence.side_effect = lambda **kw: turned.set()
    cog = Status.Status(bot)
    await asyncio.wait_for(turned.wait(), 10)
    task = cog.cycle.get_task()
    await cog.cog_unload()
    check(task.done() and not cog.cycle.is_running(), "unloading the cog ends its loop")


async def main():
    the_lines()
    await turns()
    await failures()
    await sessions()
    await loop()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
