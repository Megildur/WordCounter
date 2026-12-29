"""Checks how WordCounter starts while the host has no internet or the database is down (main.py).

The website loads before the first try to log in, so /health answers 503 during a wait for Discord or the database, and the database connects while the other extensions load; a failed load or a stop ends the connect too and waits for it. The database and the blacklist are tried again with a growing, capped wait for as long as the server can't be reached, as one warning and one line when it's over; a refused login, a missing database, a TLS setting the server doesn't meet and a bug end the start at once; the stop event (SIGTERM or SIGINT) ends the wait at once. From before the website loads until the tables are ready and the banned IDs are loaded, a website request fails at once instead of waiting, setting the database up a second time or being answered without the blacklist. setup_hook is safe to run again after a retried login: loaded extensions are skipped and the interaction parser is wrapped once. A gateway session that starts or resumes ends a Discord or network outage.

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
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402
from discord.ext import tasks  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

from cogs.utils import config, resilience  # noqa: E402
from cogs.utils import database as database_module  # noqa: E402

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
    # As login() leaves it before the website loads.
    db.waiting_at_start = True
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
                raised is error and db.connects == 1 and not waits and db.waiting_at_start is True,
                f"{what} ends the start at once, and the database still turns requests away",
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
        outcome == "cancelled" and time.monotonic() - began < 1.0 and db.waiting_at_start is True,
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
    check(
        resilience.is_transient_error(raised) and resilience.dependency_of(raised) == "database",
        f"and what it gets is the database's outage, not the network's ({raised!r}, {resilience.dependency_of(raised)})",
    )

    # A loop whose run asked too early: discord.py would log its own retry of a ConnectionError, and the network would be called down.
    class Cog:
        @tasks.loop(minutes=1)
        @resilience.keep_running
        async def tick(self):
            await db.ensure_connected()

    resilience._trackers.clear()
    result = (await asyncio.gather(Cog.tick.coro(Cog()), return_exceptions=True))[0]
    check(
        result is None and resilience.offline() == ["database"],
        f"a loop that asks too early is counted on the database and tries at its next turn ({result!r}, {resilience.offline()})",
    )
    resilience._trackers.clear()


async def closed_during_wait():
    """The bot is closed while the start still opens the database: the start ends, instead of trying a closed database again and again."""
    bot = main.MyBot()
    bot.db.waiting_at_start = True
    waits = []

    async def no_wait(delay, stop=None):
        waits.append(delay)
        return len(waits) >= 3

    await bot.db.close()
    with mock.patch.object(main.resilience, "sleep_or_stop", no_wait):
        try:
            await asyncio.wait_for(bot._connect_database(), 2)
            outcome = "returned"
        except asyncio.CancelledError:
            outcome = "cancelled"
    check(
        outcome == "cancelled" and not waits and bot.db.waiting_at_start is True and not resilience.offline(),
        f"a database closed during the start ends the start at once, with no outage counted ({outcome}, {len(waits)} waits, {resilience.offline()})",
    )
    resilience._trackers.clear()


async def request(db):
    """What a website request gets from the real ensure_connected, which every public method calls first."""
    try:
        await db.ensure_connected()
        return "let in"
    except ConnectionError:
        return "refused"


async def set_up_before_requests():
    """The pool opens before the tables are checked and the banned IDs read. No request may get in between, or it would set the database up a second time, read tables that aren't there yet, or be answered before anyone knows who is banned."""
    resilience._trackers.clear()
    bot = main.MyBot()
    db = bot.db
    loaded = bot._BotBase__extensions
    seen = {}
    pools, checks = [], []
    in_schema, go_on = asyncio.Event(), asyncio.Event()

    async def create_pool():
        pools.append(object())
        return pools[-1]

    async def create_tables():
        checks.append(1)
        if len(checks) == 1:
            # The server goes away between the pool opening and the tables being checked, so the pool stays open while the start waits to try again.
            raise mysql_errors.OperationalError(2013, "Lost connection")
        in_schema.set()
        await go_on.wait()
        return True, {42}

    async def load_extension(name):
        if name == "web":
            # The website takes requests from here on, before the pool is open.
            seen["website up"] = (await request(db), len(pools))
        loaded[name] = object()

    async def wait_to_retry(delay, stop=None):
        seen["between tries"] = (await request(db), db.pool is not None)
        return False

    async def keep_warm(pool, on_answer=None):
        return None

    async def discord_login(self, token):
        # discord.py runs setup_hook at the end of its login.
        await self.setup_hook()

    with (
        mock.patch.object(discord.Client, "login", discord_login),
        mock.patch.object(database_module, "create_pool", create_pool),
        mock.patch.object(database_module, "keep_warm", keep_warm),
        mock.patch.object(db, "create_tables", create_tables),
        mock.patch.object(main.resilience, "sleep_or_stop", wait_to_retry),
        mock.patch.object(bot, "load_extension", load_extension),
        mock.patch.object(main.expired, "install", lambda b: None),
        mock.patch.object(main.blacklist, "install", lambda b: None),
        mock.patch.object(main.startup, "install", lambda b: None),
    ):
        starting = asyncio.ensure_future(bot.login("token"))
        await asyncio.wait_for(in_schema.wait(), 5)
        answers = [await request(db) for _ in range(3)]
        seen["checking the tables"] = (set(answers), db.pool is not None, bot.blacklisted)
        go_on.set()
        await asyncio.wait_for(starting, 5)
        seen["started"] = (await request(db), bot.blacklisted)
    check(
        seen.get("website up") == ("refused", 0),
        f"a request that comes before the pool is open is refused and opens no pool ({seen.get('website up')})",
    )
    check(
        seen.get("between tries") == ("refused", True),
        f"so is one between two tries, with the pool already open ({seen.get('between tries')})",
    )
    check(
        seen["checking the tables"][:2] == ({"refused"}, True),
        f"and one while the tables are checked, before the blacklist is known ({seen['checking the tables'][:2]})",
    )
    check(
        seen["started"] == ("let in", {42}) and len(pools) == 1 and len(checks) == 2,
        f"requests are let in once the banned IDs are loaded, and only the start-up set the database up ({seen['started']}, {len(pools)} pool, {len(checks)} tries)",
    )


async def new_database():
    """On a new database the banned IDs are read after the tables are made, while requests are still refused."""
    resilience._trackers.clear()
    db, conn = make_db()
    conn.execute("INSERT INTO blacklist (target_id, kind, reason, added_by, added_at) VALUES (77, 'user', '', 1, 0)")
    bot = bot_with(db)
    waits = []

    async def connect_pool():
        return None

    async def create_tables():
        return None

    async def no_wait(delay, stop=None):
        waits.append(delay)
        return len(waits) > 3

    with (
        mock.patch.object(db, "connect_pool", connect_pool),
        mock.patch.object(db, "create_tables", create_tables),
        mock.patch.object(main.resilience, "sleep_or_stop", no_wait),
    ):
        try:
            await bot._connect_database()
        except asyncio.CancelledError:
            pass
    check(
        bot.blacklisted == {77} and not waits and db.waiting_at_start is False,
        f"a new database starts at the first try, with its banned IDs ({bot.blacklisted}, {len(waits)} waits)",
    )


async def website_before_discord():
    """While Discord can't be reached, login() never gets as far as setup_hook, so the website is up before the first try."""
    for broken in (False, True):
        bot = main.MyBot()
        order = []

        async def load_extension(name, bot=bot, order=order, broken=broken):
            order.append((name, bot.db.waiting_at_start))
            if broken:
                raise RuntimeError("a broken website")
            bot._BotBase__extensions[name] = object()

        async def discord_login(self, token, order=order):
            order.append("login")
            if order.count("login") < 3:
                raise ConnectionError("Discord can't be reached")

        async def connect(reconnect=True, order=order):
            order.append("connect")

        raised = None
        with (
            mock.patch.object(bot, "load_extension", load_extension),
            mock.patch.object(discord.Client, "login", discord_login),
            mock.patch.object(bot, "connect", connect),
        ):
            async with bot:
                try:
                    await resilience.start_with_retry(bot, "token", backoff=resilience.Backoff(base=0.01))
                except RuntimeError as error:
                    raised = error
                # The stand-in isn't a module, so close() couldn't unload it.
                bot._BotBase__extensions.clear()
        resilience._trackers.clear()
        if broken:
            check(
                order == [("web", True)] and str(raised) == "a broken website",
                f"a website that can't load ends the start ({order}, {raised})",
            )
        else:
            check(
                order == [("web", True), "login", "login", "login", "connect"] and raised is None,
                f"the website loads once, before the first try to log in and with the database marked as not ready, so /health answers while Discord is down ({order})",
            )


async def setup_order():
    order = []
    installs = []
    said_all_loaded = []
    bot = main.MyBot()
    loaded = bot._BotBase__extensions
    # As login() leaves it before Discord has answered.
    loaded["web"] = object()

    async def load_extension(name):
        order.append(name)
        said_all_loaded.append(bot.all_loaded)
        # A real extension that waits for something as it loads is when the database's connect goes on.
        await asyncio.sleep(0)
        order.append(f"{name} loaded")
        loaded[name] = object()

    async def connect():
        order.append("database-start")
        await asyncio.sleep(0.05)
        order.append("database")

    with (
        mock.patch.object(bot, "load_extension", load_extension),
        mock.patch.object(bot, "_connect_database", connect),
        mock.patch.object(
            main.discord_shims, "install_channel_obfuscation_shim", lambda: installs.append("hidden channels")
        ),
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
        first.index("database-start") < first.index(f"{first[0]} loaded") and cogs_loaded[-1] < first.index("database"),
        f"the database connects while the extensions load, and setup_hook waits for it ({first[:3]}, last cog at {cogs_loaded[-1]}, connected at {first.index('database')})",
    )
    check(
        "web" not in first
        and all(first.count(name) == 1 for name in main.CORE_EXTENSIONS if name != "web")
        and any(name.startswith("cogs.") for name in first),
        "every core extension and cog loads once, without the website, which login() has loaded",
    )
    check(
        said_all_loaded and not any(said_all_loaded) and bot.all_loaded,
        f"the website is told that every command is there only after the last extension ({said_all_loaded.count(True)} of {len(said_all_loaded)} too early)",
    )
    check(
        order == ["database-start", "database"] and installs == ["hidden channels", "blacklist", "startup", "expired"],
        f"setup_hook run again after a retried login loads nothing twice and wraps the parser once ({order}, {installs})",
    )
    root_filters = [type(f).__name__ for handler in logging.getLogger().handlers for f in handler.filters]
    check(
        root_filters.count("OutageLogFilter") == 1,
        f"the outage filter is on the root log handler once ({root_filters})",
    )


async def failed_load_stops_connect(broken):
    bot = main.MyBot()
    loaded = bot._BotBase__extensions
    state = {"cancelled": False, "ended": False}

    async def load_extension(name):
        if name == broken:
            # The connect is under way by the time this fails.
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
        f"{broken} failing to load ends the start, and the database connect is cancelled and waited for ({type(raised).__name__}, {state})",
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
    await closed_during_wait()
    await set_up_before_requests()
    await new_database()
    await website_before_discord()
    await setup_order()
    await failed_load_stops_connect("cogs.voice")
    await recovery_events()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    code = asyncio.run(run())
    main.log_listener.stop()
    sys.exit(code)
