"""Checks how WordCounter starts while the host has no internet or the database is down (main.py).

The website loads before the database, so /health answers 503 during the wait, and the database then connects while the other extensions load; a failed load or a stop ends the connect too and waits for it. The database and the blacklist are tried again with a growing, capped wait for as long as the server can't be reached, as one warning and one line when it's over; a refused login, a missing database, a TLS setting the server doesn't meet and a bug end the start at once; the stop event (SIGTERM or SIGINT) ends the wait at once. A website request during the wait fails at once instead of waiting with it. setup_hook is safe to run again after a retried login: loaded extensions are skipped and the interaction parser is wrapped once. A gateway session that starts or resumes ends a Discord or network outage.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_startup_outage_check.py
"""

import asyncio
import logging
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.getcwd())

from asyncmy import errors as mysql_errors  # noqa: E402

from cogs.utils import config, resilience  # noqa: E402

# main.py sets up logging when it is imported; the daily log file is swapped for nothing so the check writes no file.
with mock.patch.object(config, "daily_log_handler", lambda name: logging.NullHandler()):
    import main  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class FakeDb:
    def __init__(self, failures):
        self.failures = list(failures)
        self.connects = 0
        self.waiting_at_start = False
        self.seen_waiting = []
        self.pool = None

    async def connect(self):
        self.connects += 1
        self.seen_waiting.append(self.waiting_at_start)
        if self.failures:
            raise self.failures.pop(0)
        self.pool = object()
        # The real connect returns the banned IDs it read with the schema check.
        return {42}

    async def close(self):
        pass


def bot_with(db):
    bot = main.MyBot()
    bot.db = db
    return bot


async def database_wait():
    resilience._trackers.clear()
    tracked = Collect()
    resilience.log.addHandler(tracked)
    resilience.log.setLevel(logging.INFO)
    waits = []

    async def no_wait(delay, stop=None):
        waits.append(delay)
        return False

    try:
        with (
            mock.patch.object(main.resilience, "sleep_or_stop", no_wait),
            mock.patch.object(
                main.resilience.Backoff,
                "next_delay",
                lambda self: [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0][min(len(waits), 6)],
            ),
        ):
            db = FakeDb(
                [mysql_errors.OperationalError(2003, "Can't connect to MySQL server")] * 6
                + [mysql_errors.OperationalError(2013, "Lost connection")]
            )
            bot = bot_with(db)
            await bot._connect_database()
        check(
            db.connects == 8 and 42 in bot.blacklisted,
            f"a database that stays down for 7 tries is waited for, with no limit, and the start goes on once it answers ({db.connects} tries)",
        )
        check(waits == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0], f"the waits grow to the 60 s cap ({waits})")
        check(
            all(db.seen_waiting) and db.waiting_at_start is False,
            "website requests fail fast while it waits, and only then",
        )
        warnings = [r for r in tracked.records if r.levelno == logging.WARNING]
        check(
            len(warnings) == 1
            and "the database can't be reached" in warnings[0].getMessage()
            and any("is back" in r.getMessage() for r in tracked.records),
            f"the whole wait is one warning and one line when it's over ({len(tracked.records)} lines)",
        )

        for error, what in (
            (mysql_errors.OperationalError(1045, "Access denied"), "a refused login"),
            (mysql_errors.OperationalError(1049, "Unknown database"), "a missing database"),
            (
                RuntimeError("MYSQL_SSL_MODE asks for TLS, but the MySQL connection isn't encrypted"),
                "a TLS setting the server doesn't meet",
            ),
            (ValueError("MYSQL_SSL_MODE must be one of ..."), "a wrong setting"),
            (KeyError("bug"), "a bug"),
        ):
            waits.clear()
            db = FakeDb([error])
            bot = bot_with(db)
            with mock.patch.object(main.resilience, "sleep_or_stop", no_wait):
                try:
                    await bot._connect_database()
                    raised = None
                except Exception as caught:
                    raised = caught
            check(
                raised is error and db.connects == 1 and not waits and db.waiting_at_start is False,
                f"{what} ends the start at once",
            )
    finally:
        resilience.log.removeHandler(tracked)

    db = FakeDb([mysql_errors.OperationalError(2003, "down")] * 1000)
    bot = bot_with(db)
    bot.stopping = asyncio.Event()
    task = asyncio.ensure_future(bot._connect_database())
    await asyncio.sleep(0.05)
    began = time.monotonic()
    bot.stopping.set()
    try:
        await asyncio.wait_for(task, 2.0)
        outcome = "returned"
    except asyncio.CancelledError:
        outcome = "cancelled"
    except TimeoutError:
        outcome = "still waiting"
    check(
        outcome == "cancelled" and time.monotonic() - began < 1.0 and db.waiting_at_start is False,
        f"the stop event ends the wait at once and the start doesn't go on ({outcome}, {time.monotonic() - began:.2f} s)",
    )


async def website_during_wait():
    db = main.WordCounterDatabase(main.MyBot())
    db.waiting_at_start = True
    began = time.monotonic()
    try:
        await db.ensure_connected()
        raised = None
    except ConnectionError as error:
        raised = error
    check(
        raised is not None and time.monotonic() - began < 0.5,
        "a website request while the start waits for the database fails at once",
    )


async def setup_order():
    order = []
    installs = []
    bot = main.MyBot()
    loaded = bot._BotBase__extensions

    async def load_extension(name):
        order.append(name)
        loaded[name] = object()

    async def connect():
        order.append("database-start")
        await asyncio.sleep(0.05)
        order.append("database")

    with (
        mock.patch.object(bot, "load_extension", load_extension),
        mock.patch.object(bot, "_connect_database", connect),
        mock.patch.object(main.expired, "install", lambda b: installs.append("expired")),
        mock.patch.object(main.blacklist, "install", lambda b: installs.append("blacklist")),
        mock.patch.object(main.startup, "install", lambda b: installs.append("startup")),
    ):
        await bot.setup_hook()
        first = list(order)
        order.clear()
        await bot.setup_hook()
    cogs_loaded = [i for i, name in enumerate(first) if name.startswith("cogs.") and name != "cogs.utils.timing"]
    check(
        first[0] == "web"
        and "database-start" in first
        and first.index("database-start") < cogs_loaded[-1] < first.index("database"),
        f"the website loads first, then the database connects while the cogs load, and setup_hook waits for it ({first[:2]}, connect at {first.index('database-start')}, last cog at {cogs_loaded[-1]}, connected at {first.index('database')})",
    )
    check(
        first.count("web") == 1
        and set(main.CORE_EXTENSIONS) <= set(first)
        and any(name.startswith("cogs.") for name in first),
        "then every core extension and cog loads once",
    )
    check(
        order == ["database-start", "database"] and installs == ["expired", "blacklist", "startup"],
        f"setup_hook run again after a retried login loads nothing twice and wraps the parser once ({order}, {installs})",
    )
    root_filters = [type(f).__name__ for handler in logging.getLogger().handlers for f in handler.filters]
    check(
        root_filters.count("OutageLogFilter") == 1,
        f"the outage filter is on the root log handler once ({root_filters})",
    )


async def failed_load_stops_connect():
    bot = main.MyBot()
    loaded = bot._BotBase__extensions
    state = {"cancelled": False, "ended": False}

    async def load_extension(name):
        # A cog, which loads after the folder is listed in a thread, so the connect is under way by then.
        if name == "cogs.voice":
            await asyncio.sleep(0)
            raise RuntimeError("a broken extension")
        loaded[name] = object()

    async def connect():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        finally:
            state["ended"] = True

    with (
        mock.patch.object(bot, "load_extension", load_extension),
        mock.patch.object(bot, "_connect_database", connect),
        mock.patch.object(main.expired, "install", lambda b: None),
        mock.patch.object(main.blacklist, "install", lambda b: None),
        mock.patch.object(main.startup, "install", lambda b: None),
    ):
        began = time.monotonic()
        try:
            await asyncio.wait_for(bot.setup_hook(), 5)
            raised = None
        except Exception as error:
            raised = error
    check(
        isinstance(raised, RuntimeError)
        and state == {"cancelled": True, "ended": True}
        and time.monotonic() - began < 1,
        f"an extension that fails to load ends the start, and the database connect is cancelled and waited for ({type(raised).__name__}, {state})",
    )


async def recovery_events():
    bot = main.MyBot()
    resilience._trackers.clear()
    resilience.tracker("discord").record_failure(TimeoutError(), "gateway")
    resilience.tracker("network").record_failure(TimeoutError(), "a loop")
    await bot.on_resumed()
    check(
        not resilience.tracker("discord").offline and not resilience.tracker("network").offline,
        "a resumed gateway session ends a Discord and a network outage",
    )
    resilience.tracker("discord").record_failure(TimeoutError(), "gateway")
    bot._told_ready = True
    await bot.on_ready()
    check(not resilience.tracker("discord").offline, "so does a new session (on_ready), also after the first")


async def run():
    await database_wait()
    await website_during_wait()
    await setup_order()
    await failed_load_stops_connect()
    await recovery_events()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    code = asyncio.run(run())
    main.log_listener.stop()
    sys.exit(code)
