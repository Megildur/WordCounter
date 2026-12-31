r"""The analytics pages and the daily totals behind them: what is counted (messages per hour, commands, servers joined and left, the website's answers), how it is saved (a cancelled save and an outage keep the counts, a refused row is dropped alone), what resets, deletions and the 90-day pruning remove, what a server's page leaves out (metrics turned off, channels that aren't counted, members, roles and bots the server leaves out, banned accounts), who may open each page, and the headers and the 503 every answer carries. The app, its middleware and the real database methods run, on SQLite.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_analytics_check.py
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer
from discord import app_commands
from discord.ext import commands, tasks
from asyncmy import errors as mysql_errors

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from cogs import analytics as cog_module  # noqa: E402
from cogs import counter  # noqa: E402
from cogs.utils import analytics_store as A  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from web import analytics as page_module  # noqa: E402
from web import auth, core, dashboard  # noqa: E402
import web_site  # noqa: E402
from wc_sqlite_db import Block, SqliteSession, make_db  # noqa: E402

FAILS = []
GID, OTHER = 1, 2
NOW = discord.utils.utcnow()
TODAY = R.day_number(NOW)
OWNER = 99
DOWN = mysql_errors.OperationalError(2003, "Can't connect to MySQL server")
REFUSED = mysql_errors.ProgrammingError(1146, "Table doesn't exist")
# Each of the pages' reads, by words only its own statement has.
READS = {
    "members": "SELECT DISTINCT user_id FROM daily_counts",
    "activity": "SELECT day, channel_id, metric, SUM(count)",
    "keywords": "FROM daily_keywords WHERE guild_id = ? AND day BETWEEN ? AND ? AND keyword IN",
    "hours": "FROM hourly_counts AS hours",
    "commands": "FROM analytics_daily_guild",
    "counts": "FROM analytics_daily_global",
    "totals": "SELECT day, metric, SUM(count) FROM daily_counts",
    "adoption": "SELECT part, COUNT(*)",
    "tables": "SELECT 'daily_counts', 12345",
}
# SQLite has no information_schema.TABLES.
page_module.tables_read = lambda: A.Read(
    [("SELECT 'daily_counts', 12345 UNION ALL SELECT 'keyword', 2", ())], A.tables_read().parse
)
STRICT = "script-src 'none'"


def check(cond, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def failing(name: str, error: Exception):
    """The database answers everything but this one of READS."""
    real_execute = SqliteSession.execute

    async def execute(session, sql, args=()):
        if READS[name] in sql:
            raise error
        return await real_execute(session, sql, args)

    return mock.patch.object(SqliteSession, "execute", execute)


async def found_by(db, read: A.Read):
    """What one read finds."""
    return (await db.analytics_read(read))[0]


def day(back: int) -> int:
    return R.day_number(NOW - timedelta(days=back))


def rows(conn, table: str, where: str = "1 = 1", params=()) -> list[tuple]:
    return [tuple(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY 1, 2, 3, 4", params)]


def hours(conn, where: str = "1 = 1") -> dict[tuple, int]:
    return {tuple(row[:4]): row[4] for row in rows(conn, "hourly_counts", where)}


async def say(db, user, channel, *, back=0, hour=12, guild=GID, n=1, words=0, **more):
    """Counts `n` messages the way the live counter queues them."""
    when = NOW - timedelta(days=back)
    await db.queue_activity(
        guild, user, channel, when.year, when.month, words=words, messages=n, day=day(back), hour=hour, **more
    )


async def settle(db):
    """Writes what is waiting and ends the task that would do it later."""
    await db.flush_activity()
    if db._flusher is not None:
        db._flusher.cancel()
        await asyncio.gather(db._flusher, return_exceptions=True)


# ---- Counting and saving ----


async def counting_checks() -> None:
    moment = datetime(2026, 12, 13, 23, 40, tzinfo=UTC)
    check(
        [R.hour_number(moment, offset) for offset in (0, 60, -60, 330, -570)] == [23, 0, 22, 5, 14],
        "an hour is worked out in the server's time zone, half-hour zones and midnight included",
    )
    changes, _, _ = D.WordCounterDatabase._plan_activity(1, 7, 5, 2026, 12, 3, 2, 0, 0, None, 20261213, 0, 23)
    check(("hourly_counts", (1, 5, 20261213, 23), 2) in changes, "a message goes to its channel's hour")
    check(
        not any(7 in key for table, key, _ in changes if table == "hourly_counts"),
        "the hourly row doesn't hold the member's ID",
    )
    voice_only, _, _ = D.WordCounterDatabase._plan_activity(1, 7, 5, 2026, 12, 0, 0, 0, 0, None, 20261213, 60, 23)
    check(
        not [c for c in voice_only if c[0] == "hourly_counts"],
        "voice time and an edit of the words add no hourly count",
    )

    db, conn = make_db()
    await say(db, 7, 5, n=3, hour=9)
    await say(db, 8, 5, n=-1, hour=9)
    await settle(db)
    check(hours(conn) == {(1, 5, TODAY, 9): 2}, f"a deleted message comes off its hour ({hours(conn)})")
    await say(db, 8, 5, n=-5, hour=9)
    await settle(db)
    check(hours(conn) == {}, "an hour that reaches zero is removed and never goes below it")

    # The live counter passes the hour of the message, in the server's zone.
    bot = types.SimpleNamespace(db=types.SimpleNamespace(queue_activity=mock.AsyncMock()))
    message = types.SimpleNamespace(
        id=1, guild=types.SimpleNamespace(id=1), author=types.SimpleNamespace(id=7), created_at=moment
    )
    counting = counter.Counter.__new__(counter.Counter)
    counting.bot, counting.zones = bot, {}
    await counting._apply(
        message,
        R.ServerRules(R.GuildRules(utc_offset=60)),
        5,
        messages=1,
    )
    sent = bot.db.queue_activity.await_args.kwargs
    check(sent["hour"] == 0 and sent["day"] == 20261214, f"the live counter counts day and hour in one zone ({sent})")

    for table in A.ANALYTICS_TABLES:
        statement = next(s for s in D.SCHEMA if f"CREATE TABLE IF NOT EXISTS {table} (" in s)
        names = set(re.findall(r"(\w+) (?:BIGINT|INT|TINYINT|VARCHAR)", statement))
        check(
            not names & {"user_id", "author_id", "member_id", "ip", "address", "path", "content", "name"},
            f"{table} has no column for a person, an address or a text ({sorted(names)})",
        )
    check(
        "guild_id" not in next(s for s in D.SCHEMA if "analytics_daily_global (" in s),
        "the whole bot's totals name no server",
    )


class Connection:
    connected = True

    def __init__(self, conn):
        self.conn = conn

    async def rollback(self):
        self.conn.rollback()

    def close(self):
        self.connected = False


class TroubledSession(SqliteSession):
    """A session whose statements can fail as MySQL's would: `fail(sql, args)` returns the error to raise, or None."""

    def __init__(self, conn, fail):
        super().__init__(conn)
        self.connection = Connection(conn)
        self.fail = fail

    async def execute(self, sql, args=()):
        error = self.fail(sql, args)
        if error is not None:
            raise error
        return await super().execute(sql, args)

    async def run_many(self, statements):
        out = []
        for sql, args in statements:
            many = re.match(r"(?s)(.*VALUES )\(", sql)
            width = sql.count("?")
            # sql_batch folds an executemany into one statement with the values of every row.
            check_width = many is not None and width and len(args) > width
            for start in range(0, len(args), width) if check_width else (0,):
                out.append(await self.execute(sql, args[start : start + width] if check_width else args))
        return out


async def saving_checks() -> None:
    events = [(GID, TODAY, A.COMMAND, "/count", 2), (None, TODAY, A.COMMAND, "/count", 2)]

    async def waiting():
        db, conn = make_db()
        await db.count_events(events)
        await say(db, 7, 5, n=4, hour=3)
        if db._flusher is not None:
            db._flusher.cancel()
        return db, conn

    for what, error in (
        ("a save cancelled by a shutdown", asyncio.CancelledError()),
        ("an outage", mysql_errors.OperationalError(2013, "Lost connection")),
    ):
        db, conn = await waiting()
        before = db.waiting_counts()
        try:
            await db.flush_into(TroubledSession(conn, lambda sql, args, error=error: error))
        except BaseException as raised:
            check(raised is error, f"{what} is raised to the caller")
        check(
            db.waiting_counts() == before and not rows(conn, "analytics_daily_guild"),
            f"{what} keeps every count waiting",
        )
        await db.flush_into(TroubledSession(conn, lambda sql, args: None))
        check(
            rows(conn, "analytics_daily_guild") == [(GID, TODAY, A.COMMAND, "/count", 2)]
            and rows(conn, "analytics_daily_global") == [(TODAY, A.COMMAND, "/count", 2)]
            and hours(conn) == {(GID, 5, TODAY, 3): 4}
            and db.waiting_counts() == 0,
            f"after {what}, the next save writes each count once",
        )

    db, conn = await waiting()
    refuse = lambda sql, args: (
        mysql_errors.DataError(1406, "Data too long for column 'item'") if "analytics_daily_guild" in sql else None
    )
    with mock.patch.object(D.log, "warning") as warned:
        await db.flush_into(TroubledSession(conn, refuse))
    check(
        db.waiting_counts() == 0
        and hours(conn) == {(GID, 5, TODAY, 3): 4}
        and rows(conn, "analytics_daily_global") == [(TODAY, A.COMMAND, "/count", 2)],
        "a row the database refuses is dropped alone, so it can't hold up the next saves",
    )
    logged = [str(call.args) for call in warned.call_args_list]
    check(
        len(logged) == 1 and "analytics_daily_guild" in logged[0] and "/count" not in logged[0],
        f"the dropped row is logged once, without what was in it ({logged})",
    )

    # A deletion waits for a save under way, and nothing lands after it.
    db, conn = await waiting()
    gate, entered = asyncio.Event(), asyncio.Event()
    real = db.flush_into

    async def slow(session):
        entered.set()
        await gate.wait()
        await real(TroubledSession(conn, lambda sql, args: None))

    db.flush_into = slow
    saving = asyncio.create_task(db.flush_activity())
    await entered.wait()
    deleting = asyncio.create_task(db.delete_by_id(GID, "server"))
    for _ in range(5):
        await asyncio.sleep(0)
    check(not deleting.done(), "a server's deletion waits for the save that is under way")
    gate.set()
    await saving
    await deleting
    check(
        not rows(conn, "analytics_daily_guild") and not hours(conn) and db.waiting_counts() == 0,
        "after it, none of the server's rows are left and none come back",
    )
    check(rows(conn, "analytics_daily_global") != [], "the whole bot's totals, which name no server, stay")


# ---- Resets, deletions and pruning ----


async def seeded():
    """Member 7 wrote in channel 5 today and yesterday, member 8 in 5 today and in 6 two days ago."""
    db, conn = make_db()
    await say(db, 7, 5, n=2, hour=9, words=4)
    await say(db, 7, 5, n=1, hour=10, back=1)
    await say(db, 8, 5, n=3, hour=11)
    await say(db, 8, 6, n=4, hour=12, back=2)
    await say(db, 7, 5, n=5, hour=13, guild=OTHER)
    await db.count_events([(GID, TODAY, A.COMMAND, "/count", 1), (OTHER, TODAY, A.COMMAND, "/count", 1)])
    await settle(db)
    return db, conn


async def deletion_checks() -> None:
    left = {(GID, 6, day(2), 12): 4}
    other = {(OTHER, 5, TODAY, 13): 5}

    db, conn = await seeded()
    await db.reset_counts(GID, user_id=7)
    check(
        hours(conn) == {**left, **other},
        f"a member's reset removes every hour of the days and channels they wrote in, and nothing else ({hours(conn)})",
    )
    db, conn = await seeded()
    await db.reset_counts(GID, channel_id=5)
    check(hours(conn) == {**left, **other}, "a channel's reset removes its hours")
    db, conn = await seeded()
    await db.reset_counts(GID, user_id=7, channel_id=6)
    check(len(hours(conn)) == 5, "a member's reset in a channel they never wrote in changes no hours")
    db, conn = await seeded()
    await db.reset_counts(GID, user_id=8, channel_id=6)
    check((GID, 6, day(2), 12) not in hours(conn) and len(hours(conn)) == 4, "one in a channel they did removes it")
    db, conn = await seeded()
    await db.reset_counts(GID)
    check(
        hours(conn) == other and len(rows(conn, "analytics_daily_guild")) == 2,
        "a server's counts reset removes its hours and keeps its command counts",
    )
    db, conn = await seeded()
    await db.allow_reanalysis(GID, 7)
    check(hours(conn) == {**left, **other}, "a re-analysis removes the hours of the counts it clears")
    db, conn = await seeded()
    await db.reset_entire_server(GID, counts=True, jar=False)
    check(
        hours(conn) == other and [row[0] for row in rows(conn, "analytics_daily_guild")] == [OTHER],
        "a reset of everything removes the command counts too, and no other server's",
    )

    db, conn = await seeded()
    deleted = await db.delete_by_id(7, "user")
    check(hours(conn) == left, f"deleting a person removes the hours they are part of, in every server ({hours(conn)})")
    check(deleted.removed.get("hourly_counts") == 4, f"and says how many rows that was ({deleted.removed})")
    db, conn = await seeded()
    deleted = await db.delete_by_id(GID, "server")
    check(
        hours(conn) == other and [row[0] for row in rows(conn, "analytics_daily_guild")] == [OTHER],
        "deleting a server removes its hours and command counts",
    )
    check(deleted.removed.get("hourly_counts") == 4, f"each row is counted once ({deleted.removed})")

    for scope in ({}, {"guild_id": GID}, {"guild_id": GID, "channel_id": 5}):
        statement, params = A.member_hours_delete(7, **scope)
        steps = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}", params)]
        check(
            [step.partition(" (")[2] for step in steps if "hourly_counts" in step]
            == ["guild_id=? AND channel_id=? AND day=?)"],
            f"a member's hours are found from the days they wrote on, not by reading everyone's ({scope}: {steps})",
        )
    for scope in ({"guild_id": 0}, {"channel_id": 0}, {"guild_id": GID, "channel_id": 0}):
        db, conn = await seeded()
        statement, params = A.member_hours_delete(7, **scope)
        gone = conn.execute(statement, params).rowcount
        check(gone == 0, f"an ID of 0 is no server or channel, never all of them ({scope}: {gone} rows deleted)")

    # Counts still in memory.
    db, conn = make_db()
    await say(db, 7, 5, n=2, hour=9)
    await say(db, 8, 5, n=2, hour=9)
    await say(db, 8, 6, n=2, hour=9)
    db._flusher.cancel()
    await db.delete_by_id(7, "user")
    await settle(db)
    check(hours(conn) == {(GID, 6, TODAY, 9): 2}, "a deleted person's waiting hours are dropped, not saved afterwards")

    db, conn = make_db()
    for back in (0, 89, 90, 91, 92, 119, 121, 122):
        await say(db, 7, 5, back=back, hour=9)
        await db.count_events([(None, day(back), A.WEB, "home page 2xx", 1), (GID, day(back), A.COMMAND, "/count", 1)])
    await settle(db)
    fake = types.SimpleNamespace(bot=types.SimpleNamespace(db=db))
    with mock.patch.object(db, "prune_daily", wraps=db.prune_daily) as pruned:
        await counter.Counter.prune_daily.coro(fake)
    covered = sorted(table for call in pruned.await_args_list for table in call.kwargs["tables"])
    check(
        covered == sorted(("daily_counts", "daily_keywords", *A.ANALYTICS_TABLES)),
        "the six-hourly prune covers the daily counts and the analytics tables",
    )
    for table in A.ANALYTICS_TABLES:
        kept = {row[0] for row in conn.execute(f"SELECT day FROM {table}")}
        check(kept == {day(back) for back in (0, 89, 90, 91)}, f"{table} keeps 90 days and a day for other time zones")
    kept = {row[0] for row in conn.execute("SELECT day FROM daily_counts")}
    check(kept == {day(back) for back in (0, 89, 90, 91, 92, 119, 121)}, "the daily counts still keep 120")


# ---- The cog ----


async def cog_checks() -> None:
    db, conn = make_db()
    bot = types.SimpleNamespace(db=db, blacklisted=set(), get_guild=lambda gid: object() if gid == GID else None)
    cog = cog_module.Analytics(bot)
    slash = types.SimpleNamespace(qualified_name="stats user")
    menu = mock.Mock(spec=app_commands.ContextMenu)
    menu.qualified_name = "User Stats"
    who = types.SimpleNamespace(id=7)
    for command, guild_id in ((slash, GID), (slash, GID), (menu, GID), (slash, 555), (slash, None)):
        await cog.on_app_command_completion(types.SimpleNamespace(guild_id=guild_id, user=who), command)
    await cog.on_app_command_completion(
        types.SimpleNamespace(guild_id=GID, user=who), types.SimpleNamespace(qualified_name="owner delete_data")
    )
    await cog.on_guild_join(object())
    await cog.on_guild_remove(types.SimpleNamespace(id=GID))
    cog.answered("home page", 200)
    cog.answered("home page", 204)
    cog.answered("dashboard", 503)
    await cog.hand_over()
    await settle(db)
    check(
        rows(conn, "analytics_daily_guild")
        == [(GID, TODAY, A.COMMAND, "/stats user", 2), (GID, TODAY, A.COMMAND, "User Stats", 1)],
        f"commands count once each for the server they were used in, and /owner never ({rows(conn, 'analytics_daily_guild')})",
    )
    totals = {(row[1], row[2]): row[3] for row in rows(conn, "analytics_daily_global")}
    check(
        totals
        == {
            (A.COMMAND, "/stats user"): 4,
            (A.COMMAND, "User Stats"): 1,
            (A.GUILD_JOIN, ""): 1,
            (A.GUILD_LEAVE, ""): 1,
            (A.WEB, "home page 2xx"): 2,
            (A.WEB, "dashboard 5xx"): 1,
        },
        f"the whole bot's totals hold commands, joins, leaves and answers ({totals})",
    )

    offset_day = R.day_number(NOW, 14 * 60)
    db.get_rules = mock.AsyncMock(return_value=R.ServerRules(R.GuildRules(utc_offset=14 * 60)))
    await cog.on_app_command_completion(types.SimpleNamespace(guild_id=GID), types.SimpleNamespace(qualified_name="x"))
    db.get_rules = mock.AsyncMock(side_effect=DOWN)
    await cog.on_app_command_completion(types.SimpleNamespace(guild_id=GID), types.SimpleNamespace(qualified_name="y"))
    await settle(db)
    found = {row[3]: row[1] for row in rows(conn, "analytics_daily_guild")}
    check(found["/x"] == offset_day, "a command counts on the day in the server's time zone")
    check(found["/y"] == TODAY, "a command still counts, on the UTC day, while the server's rules can't be read")

    # With ACTIVITY_FLUSH_SECONDS at 0 everything is written straight away.
    conn.execute("DELETE FROM analytics_daily_global")
    conn.commit()
    answered = lambda: [row[3] for row in rows(conn, "analytics_daily_global") if row[1] == A.WEB]
    write, trouble = db.flush_into, [DOWN]
    db.flush_into = lambda session: write(TroubledSession(conn, lambda sql, args: trouble[0]))
    change = db._apply_change

    async def apply_change(*args):
        if trouble[0] is not None:
            raise trouble[0]
        await change(*args)

    db._apply_change = apply_change
    with mock.patch.object(D.config, "ACTIVITY_FLUSH_SECONDS", 0):
        cog.answered("home page", 200)
        try:
            await cog.hand_over()
        except mysql_errors.OperationalError:
            pass
        trouble[0] = None
        cog.answered("home page", 200)
        await cog.hand_over()
        check(answered() == [2], f"answers an outage kept from being written are written once, later ({answered()})")
        commit = db._commit_batch

        async def lost(session):
            await commit(session)
            raise DOWN

        cog.answered("home page", 200)
        with mock.patch.object(db, "_commit_batch", lost):
            try:
                await cog.hand_over()
            except mysql_errors.OperationalError:
                pass
        await cog.hand_over()
        check(answered() == [3], f"and a commit whose answer is lost isn't written twice ({answered()})")
    db.flush_into, db._apply_change = write, change

    # The owner is looked up before anyone can ask for the owner's page, and once.
    bot.user, bot.owner_id, bot.owner_ids = who, None, set()

    async def is_owner(user):
        bot.owner_id = OWNER
        return False

    bot.is_owner = mock.AsyncMock(side_effect=is_owner)
    for _ in range(2):
        await type(cog).hand_over_regularly.coro(cog)
    check(bot.is_owner.await_count == 1, "the bot learns who owns it from the cog's loop, once")
    cog.answered("home page", 200)
    cog.hand_over_regularly = mock.Mock()
    db.db_session = None
    await cog.cog_load()
    check(cog.hand_over_regularly.start.called, "loading the cog starts its loop and asks the database nothing")
    await cog.cog_unload()
    check(not cog.answers and db.waiting_counts() == 1, "unloading hands the last answers over to be saved")


async def store_checks() -> None:
    """What the store counts as used, and what it asks the database when there is nothing to do."""
    db, conn = make_db()
    settings = [(guild_id, "track_voice", "1") for guild_id in (1, 2, 3)] + [(3, "track_keywords", "0")]
    # Server 1 counts everything, 2 has tracking off, and 3 has keywords off.
    conn.executemany("INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)", [(1, 1), (1, 5), (3, 3)])
    conn.executemany("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, ?)", settings)
    conn.executemany(
        "INSERT INTO keyword (guild_id, keyword, alert_mode) VALUES (?, ?, ?)",
        [(guild_id, word, mode) for guild_id in (1, 2, 3) for word, mode in (("a", "each"), ("b", "off"))],
    )
    conn.commit()
    for guild_id, want in ((1, (1, 1, 1, 1)), (2, (0, 0, 0, 0)), (3, (1, 0, 0, 1))):
        used = await found_by(db, A.adoption_read([guild_id]))
        found = tuple(used[key] for key in ("tracking", "keywords", "alerts", "voice"))
        check(found == want, f"server {guild_id} uses tracking, keywords, alerts and voice time {want}: {found}")

    async def nowhere():
        raise ConnectionError("the database is still starting")

    with mock.patch.object(db, "ensure_connected", nowhere):
        try:
            found = await found_by(db, A.keywords_read(GID, TODAY, TODAY, [], []))
        except ConnectionError as error:
            found = error
    check(found == [], f"a server without keywords needs no database for them ({found!r})")

    asked = []
    real_execute = SqliteSession.execute

    async def execute(session, sql, args=()):
        asked.append((sql, tuple(args)))
        return await real_execute(session, sql, args)

    everywhere = [1, 2, 3, *range(1000, 5000)]
    with mock.patch.object(SqliteSession, "execute", execute):
        used = await found_by(db, A.adoption_read(everywhere))
        check(
            used == {**dict.fromkeys(used, 0), "tracking": 2, "keywords": 1, "alerts": 1, "voice": 2},
            f"over all the servers each part is counted once for every server that uses it ({used})",
        )
        check(
            len(asked) == 1 and len(asked[0][1]) == len(everywhere),
            f"it is one statement, so all of it is from one moment, and names each server once ({len(asked)} statements, {sum(len(params) for _, params in asked)} IDs for {len(everywhere)} servers)",
        )
        asked.clear()
        await db.analytics_read(A.commands_read(GID, TODAY, TODAY), A.global_read(TODAY, TODAY))
    for sql, params in asked:
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
        check(
            len(plan) == 1 and plan[0].startswith("SEARCH"),
            f"reading the daily totals searches their primary key and sorts nothing ({plan})",
        )

    await db.count_events([(None, TODAY, A.WEB, "home page 2xx", 0), (GID, TODAY, A.COMMAND, "/count", 0)])
    check(db.waiting_counts() == 0, f"an event that happened no times is no change ({db.waiting_counts()} waiting)")
    long = [(guild_id, TODAY, "m" * 40, "i" * 400, 1) for guild_id in (None, GID)]
    sizes = [tuple(len(part) for part in A.event_change(event)[1] if isinstance(part, str)) for event in long]
    check(sizes == [(16, 100)] * 2, f"no name is longer than its column, which would refuse the whole save ({sizes})")


async def cog_trouble_checks() -> None:
    """The cog when a read, a write or Discord fails under it, and when its server is deleted while it reads."""
    command = types.SimpleNamespace(qualified_name="count")
    used = types.SimpleNamespace(guild_id=GID)

    def fresh():
        db, conn = make_db()
        here = {GID: object()}
        return db, conn, here, types.SimpleNamespace(db=db, blacklisted=set(), get_guild=here.get)

    db, conn, here, bot = fresh()
    cog = cog_module.Analytics(bot)
    db.get_rules = mock.AsyncMock(side_effect=ValueError("a damaged setting"))
    raised = None
    with mock.patch.object(cog_module, "log", create=True) as logged:
        try:
            await cog.on_app_command_completion(used, command)
        except ValueError as error:
            raised = error
    await settle(db)
    counted = [len(rows(conn, table)) for table in ("analytics_daily_global", "analytics_daily_guild")]
    traced = ["exc_info" in line.kwargs for line in logged.warning.call_args_list]
    check(
        raised is None and counted == [1, 1] and traced == [True],
        f"a command counts for the bot and its server though the server's settings are damaged, which is logged ({raised!r}, {counted}, {traced})",
    )

    async def banned(db, here, bot):
        bot.blacklisted.add(GID)
        await db.delete_by_id(GID, "server")

    async def left(db, here, bot):
        del here[GID]

    async def deleted(db, here, bot):
        await db.delete_by_id(GID, "server")

    for what, event in (("banned and deleted", banned), ("left", left), ("deleted", deleted)):
        db, conn, here, bot = fresh()
        cog = cog_module.Analytics(bot)

        async def meanwhile(guild_id, event=event, db=db, here=here, bot=bot):
            await event(db, here, bot)
            return R.ServerRules(R.GuildRules())

        db.get_rules = meanwhile
        await cog.on_app_command_completion(used, command)
        await settle(db)
        counted = [len(rows(conn, table)) for table in ("analytics_daily_global", "analytics_daily_guild")]
        check(
            counted == [1, 0],
            f"a server {what} while a command's day is worked out gets no count again, and the bot's total does ({counted})",
        )

    db, conn, here, bot = fresh()
    cog = cog_module.Analytics(bot)
    with (
        mock.patch.object(D.config, "ACTIVITY_FLUSH_SECONDS", 0),
        mock.patch.object(cog_module, "log", create=True) as logged,
        mock.patch.object(db, "flush_activity", side_effect=DOWN) as flushed,
    ):
        with contextlib.suppress(mysql_errors.OperationalError):
            await cog.hand_over()
        check(flushed.call_count == 0, f"with no answers to hand over nothing is written ({flushed.call_count} writes)")
        guild = types.SimpleNamespace(id=GID)
        for what, event in (
            ("a command", lambda: cog.on_app_command_completion(used, command)),
            ("a server joined", lambda: cog.on_guild_join(guild)),
            ("a server left", lambda: cog.on_guild_remove(guild)),
        ):
            raised = None
            logged.reset_mock()
            try:
                await event()
            except mysql_errors.OperationalError as error:
                raised = error
            traced = ["exc_info" in line.kwargs for line in logged.warning.call_args_list]
            check(
                raised is None and traced == [True],
                f"{what} that can't be written at once is reported by the cog and isn't an unhandled error ({raised!r}, {traced})",
            )
    check(db.waiting_counts() == 4, f"and all of it still waits to be written ({db.waiting_counts()})")

    # A team without an admin or a developer leaves discord.py with no owner to remember.
    db, conn, here, bot = fresh()
    bot.user, bot.owner_id, bot.owner_ids = types.SimpleNamespace(id=1), None, set()
    cog = cog_module.Analytics(bot)
    turn = type(cog).hand_over_regularly.coro
    bot.is_owner = mock.AsyncMock(return_value=False)
    for _ in range(3):
        await turn(cog)
    check(bot.is_owner.await_count == 1, f"a bot without an owner is looked up once ({bot.is_owner.await_count} times)")

    async def never(user):
        await asyncio.sleep(30)

    for what, failing in (("fails", mock.AsyncMock(side_effect=discord.DiscordException("no"))), ("hangs", never)):
        cog = cog_module.Analytics(bot)
        bot.is_owner = failing
        cog.answered("home page", 200)
        ended = True
        with mock.patch.object(cog_module, "OWNER_WARM_SECONDS", 0.01, create=True):
            try:
                await asyncio.wait_for(turn.__wrapped__(cog), 0.5)
            except TimeoutError, discord.DiscordException:
                ended = False
        check(ended and not cog.answers, f"an owner look-up that {what} doesn't hold up or fail the loop")
        bot.is_owner = mock.AsyncMock(return_value=False)
        await turn(cog)
        check(bot.is_owner.await_count == 1, f"and one that {what} is tried again at the next turn")


# ---- The pages ----


def person(uid, manage=False, bot=False, roles=(), timed_out=False, admin=False):
    avatar = types.SimpleNamespace(
        with_size=lambda size: types.SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png")
    )
    perms = discord.Permissions(manage_guild=manage, administrator=admin)
    if admin:
        perms = discord.Permissions.all()
    return types.SimpleNamespace(
        id=uid,
        guild=types.SimpleNamespace(id=GID),
        name=f"Member{uid}",
        display_name=f"Member{uid}",
        bot=bot,
        roles=[types.SimpleNamespace(id=role, permissions=discord.Permissions.none()) for role in roles],
        display_avatar=avatar,
        guild_permissions=perms,
        is_timed_out=lambda: timed_out,
    )


class Channel:
    def __init__(self, cid, name, kind=discord.ChannelType.text):
        self.id, self.name, self.type, self.category, self.category_id = cid, name, kind, None, None
        self.guild = types.SimpleNamespace(id=GID)
        # Whether only administrators see it.
        self.private = False

    def permissions_for(self, who):
        return discord.Permissions(view_channel=not self.private or who.guild_permissions.administrator)


class Guild:
    def __init__(self, gid=GID, name="Secret Server <b>"):
        self.id, self.name, self.icon, self.chunked, self.member_count, self.unavailable = (
            gid,
            name,
            None,
            True,
            40,
            False,
        )
        self.channels = [
            Channel(101, "general"),
            Channel(102, "quiet"),
            Channel(103, "forum", discord.ChannelType.forum),
            Channel(104, "Lounge", discord.ChannelType.voice),
        ]
        people = [
            person(42, manage=True),
            person(43),
            person(44, roles=(301,)),
            person(45, bot=True),
            person(46, admin=True),
            person(47, manage=True, timed_out=True),
            person(48, manage=True),
            person(OWNER),
        ]
        self._members = {one.id: one for one in people}
        self.chunk = mock.AsyncMock()

    def get_member(self, uid):
        return self._members.get(uid)

    async def fetch_member(self, uid):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")

    def get_channel(self, cid):
        return next((c for c in self.channels if c.id == cid), None)

    get_channel_or_thread = get_channel
    roles: tuple = ()
    afk_channel = None

    @property
    def members(self):
        return list(self._members.values())

    def get_role(self, rid):
        return None

    def by_category(self):
        return [(None, self.channels)]


class World:
    """One bot with one server, its database and a test client."""

    def __init__(self):
        self.db, self.conn = make_db()
        self.guild = Guild()
        self.sessions = {}
        self.db.web_session_user = mock.AsyncMock(side_effect=lambda th: self.sessions.get(th))
        self.db.web_servers = lambda uid: []
        self.bot = types.SimpleNamespace(
            db=self.db,
            guilds=[self.guild],
            blacklisted=set(),
            application_id=123456,
            user=types.SimpleNamespace(id=123456),
            get_guild=lambda gid: self.guild if gid == GID else None,
            get_user=lambda _: None,
            get_cog=lambda name: self.cog if name == "Analytics" else None,
            cogs={},
            extensions={},
            latency=0.042,
            started_at=None,
            is_ready=lambda: True,
            ws=types.SimpleNamespace(open=True),
            _connection=types.SimpleNamespace(_ready_task=None),
            is_owner=mock.AsyncMock(side_effect=AssertionError("a visitor made the bot ask Discord")),
            owner_id=OWNER,
            owner_ids=set(),
            tree=web_site.commands("stats"),
        )
        self.cog = cog_module.Analytics(self.bot)
        self.bot.cogs = {"Analytics": self.cog}
        self.conn.execute("INSERT INTO channels VALUES (?, 1)", (GID,))
        self.conn.commit()

    def cookie(self, uid):
        user = {
            "id": str(uid),
            "username": f"u{uid}",
            "name": f"U{uid}",
            "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        }
        sid = auth.new_session_id()
        self.sessions[auth.session_hash(sid)] = uid
        return {"Cookie": f"{auth.SESSION_COOKIE}={auth.sign_session(user, sid)}"}

    def setting(self, name, value):
        self.conn.execute("INSERT OR REPLACE INTO guild_settings VALUES (?, ?, ?)", (GID, name, value))
        self.conn.commit()
        self.db.forget_kept()

    def run(self, sql, *params):
        self.conn.execute(sql, params)
        self.conn.commit()
        self.db.forget_kept()


def calm():
    dashboard.REQUESTS.hits.clear()
    core.PAGE_LIMIT.hits.clear()
    core.USER_WRITE_LIMIT.hits.clear()
    page_module._member_lists.clear()


def section(html: str, name: str) -> str:
    """One section of a page, by the id of its heading."""
    start = html.find(f'id="{name}"')
    return html[start : html.find("</section>", start)] if start >= 0 else ""


def column_total(part: str) -> int:
    """The sum of the numbers in a chart's table."""
    return sum(int(text.replace(",", "")) for text in re.findall(r'<td class="num">([\d,]+)</td>', part))


def guarded(response, what: str, status: int, strict: bool = True) -> None:
    headers = response.headers
    check(
        response.status == status
        and headers.get("Cache-Control") == "no-store"
        and headers.get("X-Robots-Tag") == "noindex, nofollow"
        and (not strict or STRICT in headers.get("Content-Security-Policy", "")),
        f"{what}: {status}, never stored, never indexed, no script ({response.status} {headers.get('Cache-Control')} {headers.get('X-Robots-Tag')})",
    )


def scriptless(html: str, what: str) -> None:
    check(
        "<script" not in html.lower()
        and not re.search(r"<[^>]*\son[a-z]+\s*=", html, re.I)
        and "javascript:" not in html.lower()
        and not re.search(r"<[^>]*\sstyle\s*=", html, re.I),
        f"{what} has no script tag, event handler or inline style",
    )
    outside = [
        address
        for address in re.findall(r'<(?:link|img|script|iframe)[^>]*(?:src|href)="(https?://[^"]+)"', html)
        if not address.startswith(("https://cdn.discordapp.com/", core.SITE_URL))
    ]
    check(not outside, f"{what} loads nothing from another site ({outside})")


async def server_page_checks() -> None:
    world = World()
    db = world.db
    path = f"/dashboard/{GID}/analytics"
    boss = world.cookie(42)
    async with TestClient(TestServer(wc_web.create_app(world.bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def get(query="", headers=boss, **more):
            calm()
            response = await client.get(path + query, headers=headers, allow_redirects=False, **more)
            return response, await response.text()

        # Who may open it.
        response, html = await get()
        guarded(response, "a manager", 200)
        scriptless(html, "the server's page")
        check("Nothing was counted in these days." in html, "a server with no data gets the empty state")
        check('aria-current="page">Analytics' in html, "the server menu marks the page")
        response, _ = await get(headers=world.cookie(46))
        guarded(response, "an administrator", 200)
        for uid, status, who in ((43, 403, "a member without Manage Server"), (47, 403, "a timed-out manager")):
            response, html = await get(headers=world.cookie(uid))
            guarded(response, who, status)
            check("an-tiles" not in html, f"{who} sees no numbers")
        response, _ = await get(headers=world.cookie(1234))
        guarded(response, "someone who isn't in the server", 404)
        response = await client.get("/dashboard/777/analytics", headers=boss)
        guarded(response, "a server WordCounter isn't in", 404)
        for odd in ("²", "9" * 4301, "1x", "-1"):
            response = await client.get(f"/dashboard/{odd}/analytics", headers=boss)
            guarded(response, f"a server ID of {odd[:6]!r}", 404)
        response, _ = await get(headers={})
        check(response.status == 302 and "/login" in response.headers["Location"], "signed out, it asks to log in")
        world.bot.blacklisted = {42}
        response, _ = await get()
        guarded(response, "a banned person", 403)
        world.bot.blacklisted = {GID}
        response, _ = await get()
        guarded(response, "a banned server", 403)
        world.bot.blacklisted = set()
        response = await client.head(path, headers=boss)
        guarded(response, "HEAD", 200)
        response = await client.get("/dashboard/1/settings", headers=boss)
        check(
            "script-src 'self'" in response.headers["Content-Security-Policy"], "the settings pages keep their script"
        )
        response = await client.get("/dashboard/1", headers=world.cookie(43))
        check("/analytics" not in await response.text(), "a member without Manage Server isn't shown the link")

        # The time frame.
        for query, days in (
            ("", 30),
            ("?days=7", 7),
            ("?days=90", 90),
            ("?days=30", 30),
            ("?days=8", 30),
            ("?days=" + "9" * 4301, 30),
            ("?days=%C2%B2", 30),
            ("?days=%D9%A7", 30),
            ("?days=007", 7),
            ("?days=-7", 30),
            ("?days=", 30),
        ):
            response, html = await get(query)
            check(
                response.status == 200 and f"Analytics for the last {days} days" in html,
                f"{query[:16] or 'no days'} shows {days} days ({response.status})",
            )

        # What is on it.
        await say(db, 42, 101, n=10, hour=18, words=50, attachments=2, emojis=3, keywords={"hi": 4})
        await say(db, 42, 101, n=5, hour=18, back=20, words=7)
        await say(db, 43, 102, n=3, hour=9, words=9)
        await db.queue_activity(GID, 43, 104, NOW.year, NOW.month, day=TODAY, voice=7260)
        await db.count_events([(GID, TODAY, A.COMMAND, "/count", 6), (OTHER, TODAY, A.COMMAND, "/secret", 1)])
        world.run("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'hi')")
        response, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 13, "messages in the last 7 days")
        check(column_total(section(html, "an-words")) == 59, "words in the last 7 days")
        check(column_total(section(html, "an-hours")) == 13 and "18:00 and 19:00" in html, "the busiest hour")
        check(column_total(section(html, "an-attachments")) == 2, "attachments")
        channels = section(html, "an-channels")
        check("#general" in channels and channels.find("#general") < channels.find("#quiet"), "top channels in order")
        check("hi" in section(html, "an-keywords") and ">4<" in section(html, "an-keywords"), "top keywords")
        check("/count" in section(html, "an-commands") and "/secret" not in html, "this server's commands only")
        check("Voice time is off" in html and "2h 01m" not in html, "voice time is hidden while it's off")
        check("Member42" not in html and "Member43" not in html, "no member is named")
        check("Secret Server &lt;b&gt;" in html and "Secret Server <b>" not in html, "the server's name is escaped")
        response, html = await get("?days=30")
        check(column_total(section(html, "an-messages")) == 18, "30 days reaches further back than 7")
        world.setting("track_voice", "1")
        _, html = await get("?days=7")
        check(
            "2h 01m" in section(html, "an-voice") and "#Lounge" in section(html, "an-voice"), "voice time once it's on"
        )
        world.setting("count_voice_chats", "0")
        _, html = await get("?days=7")
        check("2h 01m" in section(html, "an-voice"), "leaving out voice channels' chats keeps their voice time")
        await say(db, 42, 104, n=100, hour=2)
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 13
            and column_total(section(html, "an-hours")) == 13
            and "#Lounge" not in section(html, "an-channels"),
            "the messages in a voice channel's chat are left out while those chats aren't counted",
        )
        world.setting("count_voice_chats", "1")
        _, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 113, "and are in the totals once they are")
        world.run("INSERT INTO `ignore` VALUES (1, 104)")
        _, html = await get("?days=7")
        check(
            "2h 01m" not in html and column_total(section(html, "an-messages")) == 13,
            "an ignored voice channel is out of the voice time and the messages",
        )
        world.run("DELETE FROM `ignore`")
        await db.reset_counts(GID, channel_id=104)

        # The reads themselves keep to one server, even for a channel ID both servers have rows for.
        await say(db, 42, 101, n=900, hour=3, guild=OTHER, keywords={"hi": 900})
        await settle(db)
        activity, hours, keywords = await db.analytics_read(
            A.activity_read(GID, TODAY, TODAY),
            A.hours_read(GID, TODAY, TODAY),
            A.keywords_read(GID, TODAY, TODAY, ["hi"], []),
        )
        check(
            sum(count for _, channel, metric, count in activity if (channel, metric) == (101, "messages")) == 10,
            "a server's daily counts are read for that server only",
        )
        check(3 not in {hour for _, hour, _ in hours}, "and so are its hours")
        check([count for _, _, _, count in keywords] == [4], "and its keywords")
        await db.reset_counts(OTHER)

        # Settings that are off.
        world.setting("track_messages", "0")
        response, html = await get("?days=7")
        check(
            response.status == 200
            and "This server doesn't count messages" in html
            and not section(html, "an-hours")
            and "<dt>Messages</dt>" not in html,
            "with messages off there are no message totals or hours, and the page says why",
        )
        check("By words." in html and column_total(section(html, "an-words")) == 59, "the rest of the page still shows")
        world.setting("track_messages", "1")
        for name, heading in (("track_words", "an-words"), ("track_keywords", None)):
            world.setting(name, "0")
            _, html = await get("?days=7")
            check(
                not section(html, heading) if heading else "doesn't count keywords" in html and ">4<" not in html,
                f"with {name} off its counts aren't shown",
            )
            world.setting(name, "1")
        for name in ("track_files", "track_stickers", "track_links"):
            world.setting(name, "0")
        _, html = await get("?days=7")
        check(not section(html, "an-attachments"), "with files, stickers and links off there are no attachments")
        for name in ("track_files", "track_stickers", "track_links"):
            world.setting(name, "1")

        # Channels that aren't counted.
        world.run("INSERT INTO `ignore` VALUES (1, 102)")
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 10
            and "#quiet" not in html
            and column_total(section(html, "an-hours")) == 10,
            "an ignored channel is out of the totals, the hours and the lists",
        )
        world.run("DELETE FROM `ignore`")
        world.run("UPDATE channels SET channel_id = 102")
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 3 and "#general" not in html and ">4<" not in html,
            "with picked channels only, the others are left out, and their keywords too",
        )
        world.run("DELETE FROM channels")
        response, html = await get("?days=7")
        check(
            response.status == 200 and "Counting is off in this server." in html and "an-tiles" not in html,
            "with counting off the page says so and shows no counts",
        )
        world.run("INSERT INTO channels VALUES (1, 1)")
        await say(db, 42, 103, n=100, hour=1)
        world.setting("count_forums", "0")
        _, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 13 and "#forum" not in html, "forums that aren't counted")
        world.setting("count_forums", "1")
        _, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 113, "and the same forum once they are")
        await db.reset_counts(GID, channel_id=103)

        # A deleted channel: nobody can tell its category or kind any more.
        await say(db, 42, 120, n=500, hour=2, keywords={"hi": 500})
        await db.queue_activity(GID, 43, 121, NOW.year, NOW.month, day=TODAY, voice=36000)
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 513
            and "Deleted channels" in section(html, "an-channels")
            and "10h 00m" in html,
            "a deleted channel is in the totals while the server leaves no channel out",
        )
        for leave_out, undo, what, voice in (
            ("INSERT INTO `ignore` VALUES (1, 900)", "DELETE FROM `ignore`", "a channel or category", False),
            ("INSERT OR REPLACE INTO guild_settings VALUES (1, 'count_forums', '0')", None, "forums", True),
            ("INSERT OR REPLACE INTO guild_settings VALUES (1, 'count_voice_chats', '0')", None, "voice chats", True),
        ):
            world.run(leave_out)
            _, html = await get("?days=7")
            check(
                column_total(section(html, "an-messages")) == 13
                and column_total(section(html, "an-hours")) == 13
                and "Deleted channels" not in section(html, "an-channels")
                and ">504<" not in html
                and ("10h 00m" in html) == voice,
                f"and isn't while it leaves out {what}",
            )
            world.run(
                undo or "UPDATE guild_settings SET value = '1' WHERE name IN ('count_forums', 'count_voice_chats')"
            )
        world.run("UPDATE keyword SET channel_mode = 'exclude'")
        world.run("INSERT INTO keyword_scope (guild_id, keyword, channel_id) VALUES (1, 'hi', 900)")
        _, html = await get("?days=7")
        check(
            ">4<" in section(html, "an-keywords") and ">504<" not in html,
            "nor in a keyword's total while that keyword leaves out a channel or category",
        )
        world.run("UPDATE keyword SET channel_mode = 'server'")
        world.run("DELETE FROM keyword_scope")
        await db.reset_counts(GID, channel_id=120)
        await db.reset_counts(GID, channel_id=121)

        # Channels that share a name keep rows of their own.
        world.guild.channels.append(Channel(122, "quiet"))
        await say(db, 42, 122, n=9, hour=2)
        _, html = await get("?days=7")
        part = section(html, "an-channels")
        check(
            part.count("#quiet") == 2 and part.find("#general") < part.find("#quiet") and ">12<" not in part,
            "two channels with the same name aren't added together",
        )
        world.guild.channels.pop()
        await db.reset_counts(GID, channel_id=122)
        check(
            "what was counted before you left one of those out can stay in" in html
            and "Commands are everyone's" in html,
            "the page says what the totals can't tell apart",
        )

        # Who has left the server.
        await say(db, 60, 102, n=70, hour=4)
        _, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 83, "a former member's messages stay in")
        with mock.patch.object(world.bot, "get_user", lambda uid: person(60, bot=True) if uid == 60 else None):
            _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 13, "a bot that has left doesn't, while bots aren't counted"
        )
        world.guild.chunked = False
        world.guild.chunk.reset_mock()
        for _ in range(5):
            response = await client.get(path, headers=boss)
            check(response.status == 200, "a member list that can't hold someone who has left doesn't stop the page")
        check(world.guild.chunk.await_count == 1, "and Discord is asked for it once, not on every view")
        started, finished = [], []

        async def slow():
            started.append(1)
            await asyncio.sleep(0.3)
            finished.append(1)

        calm()
        with mock.patch.object(page_module, "MEMBER_LIST_SECONDS", 0.05), mock.patch.object(world.guild, "chunk", slow):
            first = await client.get(path, headers=boss)
            second = await client.get(path, headers=boss)
            check((first.status, second.status) == (503, 503), "a list that doesn't come in time is a 503")
            await asyncio.sleep(0.4)
            third = await client.get(path, headers=boss)
        check(
            len(started) == len(finished) == 1 and third.status == 200,
            f"the request a view gave up on isn't cancelled and serves the next one ({len(started)}, {len(finished)}, {third.status})",
        )
        world.guild.chunked = True
        world.guild.chunk.reset_mock()
        await db.reset_counts(GID, user_id=60)

        # People who aren't counted.
        await say(db, 44, 102, n=1000, hour=9, words=1000, keywords={"hi": 1000})
        await say(db, 45, 102, n=2000, hour=9)
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 1013,
            "a bot's older counts aren't shown while bots aren't counted",
        )
        check(column_total(section(html, "an-hours")) == 10, "the hours leave out the channel's day the bot wrote in")
        for what, sql, undo in (
            (
                "a role the server leaves out",
                "INSERT INTO count_ignored_roles VALUES (1, 301)",
                "DELETE FROM count_ignored_roles",
            ),
            (
                "a member the server leaves out",
                "INSERT INTO count_ignored_users VALUES (1, 44)",
                "DELETE FROM count_ignored_users",
            ),
        ):
            world.run(sql)
            _, html = await get("?days=7")
            check(
                column_total(section(html, "an-messages")) == 13
                and column_total(section(html, "an-words")) == 59
                and "1,004" not in html
                and "1,000" not in html,
                f"{what} is out of every total",
            )
            world.run(undo)
        world.bot.blacklisted = {44}
        _, html = await get("?days=7")
        check(column_total(section(html, "an-messages")) == 13, "someone banned from WordCounter is left out")
        world.bot.blacklisted = set()

        # A keyword's own rule.
        world.run("UPDATE keyword SET people_mode = 'ignore'")
        world.run("INSERT INTO keyword_users VALUES (1, 'hi', 44)")
        _, html = await get("?days=7")
        part = section(html, "an-keywords")
        check(">4<" in part and "1,00" not in part, "a member a keyword leaves out isn't in its total")
        world.run("UPDATE keyword SET channel_mode = 'only'")
        world.run("INSERT INTO keyword_scope VALUES (1, 'hi', 102)")
        _, html = await get("?days=7")
        check("No tracked keyword was said" in html, "nor is a channel it doesn't count in")
        world.run("DELETE FROM keyword_scope")
        world.run("UPDATE keyword SET channel_mode = 'server'")
        world.run("DELETE FROM keyword")
        _, html = await get("?days=7")
        check("No keywords are tracked." in html and ">4<" not in html, "a keyword that was removed isn't shown")
        world.run("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'hi')")

        # An incomplete member list.
        world.guild.chunked = False
        world.guild._members.pop(44)
        world.guild.chunk = mock.AsyncMock(side_effect=discord.ClientException("no"))
        response, html = await get("?days=7")
        guarded(response, "a member list that can't be read", 503)
        check("member list" in html and response.headers.get("Retry-After") == "30", "and it says what is missing")
        world.guild.chunk = mock.AsyncMock(
            side_effect=lambda: world.guild._members.update({44: person(44, roles=(301,))})
        )
        world.run("INSERT INTO count_ignored_roles VALUES (1, 301)")
        _, html = await get("?days=7")
        check(
            world.guild.chunk.await_count == 1 and column_total(section(html, "an-messages")) == 13,
            "an incomplete member list is asked for before anyone's role is judged",
        )

        # A reconnect that starts a new session: discord.py makes the server again, with the same ID and an empty member list, moments after the list was asked for.
        def made_again():
            new = Guild()
            new.chunked = False
            new._members.pop(44)
            new.chunk = mock.AsyncMock(side_effect=lambda: new._members.update({44: person(44, roles=(301,))}))
            return new

        async def view():
            """A view right after the last one, with what was kept of the member list still there."""
            response = await client.get(path + "?days=7", headers=boss)
            html = await response.text()
            return response.status, column_total(section(html, "an-messages"))

        before, world.guild = world.guild, made_again()
        check(
            page_module._member_lists[GID][0] is before and await view() == (200, 13),
            "after a reconnect a member the server leaves out is still left out",
        )
        check(
            world.guild.chunk.await_count == 1 and before.chunk.await_count == 1,
            f"because the new server's list is asked for, not taken as already there ({world.guild.chunk.await_count})",
        )
        check(
            await view() == (200, 13) and world.guild.chunk.await_count == 1,
            "and only once, though the server's own count of members still doesn't match the list",
        )

        # The reconnect comes while the list is on its way: discord.py ends the request with the part that had come, which here is nothing.
        cut_off, after = made_again(), made_again()

        async def ended_by_reconnect():
            world.guild = after
            return []

        cut_off.chunk = ended_by_reconnect
        world.guild = cut_off
        response = await client.get(path + "?days=7", headers=boss)
        html = await response.text()
        check(
            response.status == 503 and "member list" in html and "1,0" not in html,
            f"a list cut off by a reconnect is a 503, never a page that shows who was left out ({response.status})",
        )
        check(
            await view() == (200, 13) and after.chunk.await_count == 1,
            "and the next view asks for the whole list again",
        )
        world.guild.chunked = True

        # Resets.
        await db.reset_counts(GID, user_id=44)
        await db.reset_counts(GID, user_id=45)
        world.run("DELETE FROM count_ignored_roles")
        _, html = await get("?days=7")
        check(
            column_total(section(html, "an-messages")) == 13 and column_total(section(html, "an-hours")) == 10,
            "counts that were reset are gone, and so are the hours they were part of",
        )

        # A database that doesn't answer.
        with mock.patch.object(page_module.resilience, "tracker") as tracker:
            for name, down in (
                ("get_rules", mock.patch.object(db, "get_rules", side_effect=DOWN)),
                ("get_guild_tracking_config", mock.patch.object(db, "get_guild_tracking_config", side_effect=DOWN)),
                ("members", failing("members", DOWN)),
                ("activity", failing("activity", DOWN)),
            ):
                with down:
                    response, html = await get("?days=7")
                guarded(response, f"{name} failing", 503)
                check(
                    "Try again in a moment" in html and "t connect to MySQL" not in html,
                    "with a plain sentence and no error text",
                )
            check(tracker.return_value.record_failure.call_count == 4, "each is counted on the outage tracker")
        with mock.patch.object(db, "flush_activity", side_effect=ConnectionError("down")):
            response, _ = await get("?days=7")
        guarded(response, "the waiting counts not saving", 503)
        page_module._failure_logged.clear()
        with failing("activity", REFUSED), mock.patch.object(page_module.log, "warning") as warned:
            response, _ = await get("?days=7")
        guarded(response, "daily counts the database refuses", 503)
        check(warned.call_count == 1, f"which is logged once ({warned.call_count})")
        for name, part in (("keywords", "an-keywords"), ("hours", "an-hours"), ("commands", "an-commands")):
            with failing(name, REFUSED), mock.patch.object(page_module.log, "warning") as warned:
                page_module._failure_logged.clear()
                for _ in range(5):
                    response, html = await get("?days=7")
            check(
                response.status == 200
                and "can't be read right now" in section(html, part)
                and column_total(section(html, "an-messages")) == 13,
                f"{name} failing leaves the rest of the page",
            )
            check(warned.call_count == 1, f"and five failures log one line ({warned.call_count})")
        resilience._trackers.clear()

        # The early answers.
        with mock.patch.object(core, "limit_by_address", side_effect=core.web.HTTPTooManyRequests()):
            response, _ = await get()
        guarded(response, "the request limit", 429)
        with mock.patch.object(core, "origin_allowed", return_value=False):
            response, _ = await get()
        guarded(response, "a request that skipped Cloudflare", 403)
        world.db.web_session_user = mock.AsyncMock(side_effect=DOWN)
        auth_checked = world.cookie(42)
        response, _ = await get(headers=auth_checked)
        guarded(response, "a sign-in that can't be checked", 503)
    await settle(db)


@contextlib.asynccontextmanager
async def server_page(world: World):
    """A server's analytics page as `get(user, query)`, which returns the response and its text."""
    async with TestClient(TestServer(wc_web.create_app(world.bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def get(uid: int = 42, query: str = "?days=7"):
            calm()
            response = await client.get(
                f"/dashboard/{GID}/analytics{query}", headers=world.cookie(uid), allow_redirects=False
            )
            return response, await response.text()

        yield get
    await settle(world.db)


async def hidden_channel_checks() -> None:
    """Manage Server doesn't show someone every channel, so nothing on the page may tell them what goes on in one they can't see."""
    world = World()
    db = world.db
    world.guild.channels += [
        Channel(105, "owner-only"),
        Channel(106, "exec-voice", discord.ChannelType.voice),
        Channel(107, "exec-forum", discord.ChannelType.forum),
    ]
    world.setting("track_voice", "1")
    world.run("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'hi'), (1, 'layoffs')")
    # Enough people for the busiest hours to be shown.
    for uid in range(70, 76):
        await say(db, uid, 101, n=10, hour=18, words=20, attachments=1, emojis=1, keywords={"hi": 1})
        await say(db, uid, 105, n=100, hour=3, words=200, attachments=10, emojis=10, keywords={"layoffs": 100})
        await say(db, uid, 107, n=100, hour=4, words=200)
        await db.queue_activity(GID, uid, 104, NOW.year, NOW.month, day=TODAY, voice=600)
        await db.queue_activity(GID, uid, 106, NOW.year, NOW.month, day=TODAY, voice=6000)
    async with server_page(world) as get:

        def shown(html: str) -> dict[str, int]:
            return {name: column_total(section(html, f"an-{name}")) for name in ("messages", "words", "attachments")}

        _, html = await get()
        check(
            shown(html) == {"messages": 1260, "words": 2520, "attachments": 66},
            f"a manager who sees every channel gets every channel's counts ({shown(html)})",
        )
        check("Nothing counted there is on this page" not in html, "and no note about hidden channels")
        for channel in world.guild.channels:
            channel.private = channel.id >= 105
        response, html = await get()
        names = re.findall(r"owner-only|exec-voice|exec-forum|[Cc]hannel 10[567]\b", html)
        check(response.status == 200 and not names, f"a private channel isn't named, by name or by ID ({names})")
        check(
            shown(html) == {"messages": 60, "words": 120, "attachments": 6},
            f"nor is it in the daily totals ({shown(html)})",
        )
        check("<dt>Emojis</dt><dd>6</dd>" in html, "nor in the tiles")
        check("Hidden channels" not in html, "nor in a row of its own, which would say how busy it is")
        voice = section(html, "an-voice")
        check("1h 00m" in voice and "11h 00m" not in voice, "nor in the voice time")
        hours = section(html, "an-hours")
        check(
            column_total(hours) == 60 and "18:00 and 19:00" in hours, "nor in the busiest hours, which would say when"
        )
        keywords = section(html, "an-keywords")
        check(">6<" in keywords and "layoffs" not in keywords, "nor in the keywords")
        check("Nothing counted there is on this page" in html, "and the page says that some channels aren't in it")
        _, html = await get(46)
        check(
            shown(html)["messages"] == 1260 and "#owner-only" in html and "layoffs" in html,
            "an administrator, who sees them, still has all of it",
        )
        # A channel WordCounter can't see hides from everyone, since it can't tell who may.
        with mock.patch.object(dashboard.components, "is_hidden", lambda channel: channel.id == 105):
            _, html = await get(46)
        check(
            shown(html)["messages"] == 660 and "layoffs" not in html, "a channel WordCounter can't see is out for all"
        )


def by_hour(html: str) -> dict[str, int]:
    """The busiest hours' table, without the empty hours."""
    found = re.findall(r'<th scope="row">(\d\d:00)</th><td class="num">([\d,]+)</td>', section(html, "an-hours"))
    return {hour: int(count.replace(",", "")) for hour, count in found if count != "0"}


async def small_group_checks() -> None:
    """The busiest hours never come down to a few people: no view, and no comparison of two views, says when one of them writes."""
    world = World()
    db = world.db
    world.guild.channels.append(Channel(105, "nook"))
    alice = 43
    async with server_page(world) as get:
        await say(db, alice, 101, n=4, hour=2)
        await say(db, alice, 101, n=6, hour=3)
        await say(db, 42, 101, n=5, hour=14, back=1)
        _, html = await get()
        check(
            by_hour(html) == {} and "03:00 and 04:00" not in html, f"one person's hours aren't shown ({by_hour(html)})"
        )
        check(column_total(section(html, "an-messages")) == 15, "their messages are still in the daily totals")
        part = section(html, "an-hours")
        check(
            "at least 5 people wrote" in part and "at least 5 people in one day" in part,
            "and the page says that small groups are left out, and why there is nothing to show",
        )

        # 4 people on one day, and others on another day or in another channel.
        for uid in (70, 71, 72):
            await say(db, uid, 101, n=1, hour=10)
        await say(db, 73, 101, n=1, hour=10, back=2)
        await say(db, 74, 102, n=1, hour=10)
        _, html = await get()
        check(by_hour(html) == {}, f"people of different days or channels don't make a group ({by_hour(html)})")
        # Voice time, a message that was deleted again and a bot don't make someone the fifth.
        await db.queue_activity(GID, 73, 101, NOW.year, NOW.month, day=TODAY, voice=60)
        await say(db, 74, 101, n=1, hour=10)
        await settle(db)
        await say(db, 74, 101, n=-1, hour=10)
        world.setting("count_bots", "1")
        await say(db, 45, 101, n=1, hour=10)
        _, html = await get()
        check(by_hour(html) == {}, f"nor do a bot or someone with no message there ({by_hour(html)})")
        check(column_total(section(html, "an-messages")) == 21, "the bot's message is in the totals")
        await say(db, 75, 101, n=1, hour=10)
        _, html = await get()
        check(
            by_hour(html) == {"02:00": 4, "03:00": 6, "10:00": 5},
            f"a fifth person's message brings up that channel's day ({by_hour(html)})",
        )

        # Leaving someone out and looking again, to subtract the two.
        await say(db, alice, 105, n=30, hour=23)
        _, before = await get()
        world.run("INSERT INTO count_ignored_users VALUES (1, ?)", alice)
        _, after = await get()
        world.run("DELETE FROM count_ignored_users")
        check(
            "23:00" not in by_hour(before) and by_hour(after) == {},
            f"leaving out a member takes a whole group's day away, never theirs alone ({by_hour(before)}, {by_hour(after)})",
        )
        world.setting("count_bots", "0")
        _, html = await get()
        check(by_hour(html) == {}, "a day a bot wrote in goes whole while bots aren't counted")

    root = os.path.dirname(os.path.dirname(os.path.abspath(A.__file__)))
    with open(os.path.join(os.path.dirname(root), "web", "templates", "privacy.html"), encoding="utf-8") as page:
        policy = page.read()
    check(
        policy.count(f"at least {A.HOURS_PEOPLE} people") == 2,
        "the Privacy Policy gives the same number, where the hours are listed and where the page is described",
    )


async def needless_read_checks() -> None:
    """What the page doesn't show isn't read, so it can't keep the page from opening either."""
    world = World()
    db, guild = world.db, world.guild
    # A member list Discord doesn't send, with someone in the counts who isn't in it.
    guild.chunked, guild.chunk = False, mock.AsyncMock(side_effect=discord.ClientException("no"))
    await say(db, 1234, 101, n=5)
    await db.count_events([(GID, TODAY, A.COMMAND, "/count", 6)])
    async with server_page(world) as get:
        world.run("DELETE FROM channels")
        with mock.patch.object(db, "analytics_members", side_effect=DOWN) as members:
            response, html = await get()
        check(
            response.status == 200 and "Counting is off in this server." in html and "/count" in html,
            f"with counting off the page opens without the member list, and has the commands ({response.status})",
        )
        check(not members.await_count and not guild.chunk.await_count, "neither the counts nor the list is asked for")
        with mock.patch.object(db, "flush_activity", side_effect=DOWN):
            response, html = await get()
        check(
            response.status == 200 and "can't be read right now" in section(html, "an-commands"),
            "and a database that doesn't answer costs it only the commands",
        )
        resilience._trackers.clear()

        world.run("INSERT INTO channels VALUES (1, 1)")
        world.setting("count_bots", "1")
        world.run("INSERT INTO keyword (guild_id, keyword, people_mode) VALUES (1, 'hi', 'ignore')")
        world.run("INSERT INTO keyword_users VALUES (1, 'hi', 44)")
        response, _ = await get()
        check(
            response.status == 503 and guild.chunk.await_count == 1,
            "a keyword that picks members needs the member list",
        )
        world.setting("track_keywords", "0")
        guild.chunk.reset_mock()
        response, html = await get()
        check(
            response.status == 200 and not guild.chunk.await_count and "<dt>Messages</dt><dd>5</dd>" in html,
            f"and not while keywords are off ({response.status})",
        )
        world.setting("track_keywords", "1")
        world.setting("track_messages", "0")
        world.run("DELETE FROM keyword")
        with Trips() as trips:
            response, html = await get()
        check(
            response.status == 200 and "activity" in trips.read() and "hours" not in trips.read(),
            f"without counted messages there are no hours to read ({trips.read()})",
        )
        world.setting("track_messages", "1")
        world.run("INSERT INTO keyword (guild_id, keyword, people_mode) VALUES (1, 'hi', 'ignore')")
        db.forget_kept()

        # Asked for while the connection to Discord is gone, discord.py would note the request without sending it, and everyone who asks for that list later would wait for it.
        guild.chunk = mock.AsyncMock(side_effect=AttributeError("'NoneType' object has no attribute 'request_chunks'"))
        for gone in (None, types.SimpleNamespace(open=False)):
            with mock.patch.object(world.bot, "ws", gone):
                response, html = await get()
            check(
                response.status == 503 and "member list" in html and not guild.chunk.await_count,
                f"without a connection to Discord the list isn't asked for, and the page says to try again ({response.status})",
            )

        # What Discord sent is in the server's own cache.
        guild.chunk = mock.AsyncMock(return_value=[person(uid) for uid in range(500)])
        with mock.patch.object(page_module, "MEMBER_LIST_AGAIN_SECONDS", 0.2):
            response, _ = await get()
            *_, kept_for, request = page_module._member_lists[GID]
            check(
                response.status == 200 and kept_for is guild and request.result() is None,
                "the members of an answered list aren't held a second time",
            )
            await asyncio.sleep(0.3)
        check(not page_module._member_lists, "and the note about it goes by itself, without another server's page")

        # The start: the website answers before the database may be used.
        resilience._trackers.clear()
        db.forget_kept()
        db.waiting_at_start = True
        response, html = await get()
        db.waiting_at_start = False
        check(
            response.status == 503 and "still starting up" in html and "didn&#39;t answer" not in html,
            f"while WordCounter starts the page says so ({response.status})",
        )
        check("database" not in resilience.offline(), "and it isn't taken for a database outage")


async def counted_now_checks() -> None:
    """The page goes by the rules as they are now, for every kind of count."""
    world = World()
    db, guild = world.db, world.guild
    async with server_page(world) as get:
        world.setting("track_voice", "1")
        await db.queue_activity(GID, 43, 104, NOW.year, NOW.month, day=TODAY, voice=3600)
        _, html = await get()
        check("1h 00m" in html, "voice time in a channel that is counted")
        with mock.patch.object(guild, "afk_channel", guild.get_channel(104)):
            _, html = await get()
        check("1h 00m" not in html and "#Lounge" not in html, "and none once it is the AFK channel")
        await db.reset_counts(GID)

        # Keywords in a channel that was deleted since.
        for keyword, mode in (("anykw", "everywhere"), ("onlykw", "only"), ("herekw", "server"), ("notkw", "exclude")):
            world.run("INSERT INTO keyword (guild_id, keyword, channel_mode) VALUES (1, ?, ?)", keyword, mode)
        world.run("INSERT INTO keyword_scope VALUES (1, 'onlykw', 777), (1, 'notkw', 900)")
        world.run("INSERT INTO `ignore` VALUES (1, 900)")
        await say(db, 42, 777, n=1, keywords={"anykw": 55, "onlykw": 33, "herekw": 22, "notkw": 11})

        def listed(html: str) -> dict[str, str]:
            part = section(html, "an-keywords")
            return dict(re.findall(r'<bdi>(.*?)</bdi></span>\s*<span class="an-rank__value">([\d,]+)<', part))

        _, html = await get()
        check(
            listed(html) == {"anykw": "55", "onlykw": "33"},
            f"a deleted channel may have been left out by the server or a keyword, but not for a keyword that counts everywhere or names it ({listed(html)})",
        )
        world.run("DELETE FROM channels")
        world.run("INSERT INTO channels VALUES (1, 777)")
        _, html = await get()
        check(
            listed(html).get("herekw") == "22" and column_total(section(html, "an-messages")) == 1,
            "with picked channels an old ignore list leaves nothing out",
        )
        world.run("DELETE FROM `ignore`")
        world.run("UPDATE channels SET channel_id = 1")
        world.setting("count_forums", "0")
        _, html = await get()
        check(listed(html) == {}, "one that may have been a forum is out for every keyword while forums aren't counted")
        world.setting("count_forums", "1")

        # The "Keyword tracker" setup: keywords and nothing else.
        for name, value in R.PRESETS["keywords_only"][2].items():
            world.setting(name, str(int(value)))
        _, html = await get()
        # 55, 33 and 22: the deleted channel may have been in the category that notkw leaves out.
        tile = re.search(r"<dt>Keywords</dt><dd>(.*?)</dd>", html)
        check(
            "Nothing was counted" not in html and tile and tile[1] == "110" and "notkw" not in listed(html),
            f"a server that counts only keywords has them in a tile, and isn't told that nothing was counted ({tile and tile[1]})",
        )
        with failing("keywords", REFUSED):
            _, html = await get()
        check(
            "Nothing was counted" not in html and "<dt>Keywords</dt><dd>–</dd>" in html,
            "nor when they can't be read",
        )
        await db.reset_counts(GID)
        _, html = await get()
        check("Nothing was counted" in html and "<dt>Keywords</dt><dd>0</dd>" in html, "but it is when there were none")
        # Emojis and nothing else.
        world.setting("track_keywords", "0")
        world.setting("track_custom_emojis", "1")
        await say(db, 42, 101, n=0, emojis=250)
        _, html = await get()
        part = section(html, "an-emojis")
        check(
            column_total(part) == 250 and "#general" in part and "an-chart" in part,
            "a server that counts only emojis has their chart and their channels",
        )
        check("<dt>Keywords</dt>" not in html, "and no tile for keywords, which are off")
        world.setting("track_custom_emojis", "0")
        _, html = await get()
        check(not section(html, "an-emojis"), "with emojis off they aren't on the page")


@contextlib.asynccontextmanager
async def owner_page(world: World):
    """The owner's page as `get(query)`, which returns the response and its text."""
    async with TestClient(TestServer(wc_web.create_app(world.bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def get(query: str = "?days=7"):
            calm()
            response = await client.get(dashboard.OWNER_PAGE + query, headers=world.cookie(OWNER))
            return response, await response.text()

        yield get
    await settle(world.db)


async def owner_days_checks() -> None:
    """The daily counts go by each server's own day, and for up to 14 hours a day that is already tomorrow in UTC."""
    world = World()
    db = world.db
    # Tokyo is in its next day already, Los Angeles may still be in the last one.
    await say(db, 42, 101, back=-1, n=100, words=1000, guild=OTHER)
    ahead = NOW + timedelta(days=1)
    await db.queue_activity(OTHER, 42, 104, ahead.year, ahead.month, day=day(-1), voice=3600)
    await say(db, 42, 101, back=0, n=5, words=50)
    await say(db, 42, 101, back=6, n=7, words=70)
    await say(db, 42, 101, back=7, n=900, words=900)
    async with owner_page(world) as get:
        _, html = await get()
        check(
            "<dt>Messages</dt><dd>112</dd>" in html
            and "<dt>Words</dt><dd>1,120</dd>" in html
            and "<dt>Voice time</dt><dd>1h 00m</dd>" in html,
            "what servers ahead of UTC count after their midnight is in the owner's totals at once",
        )
        table = section(html, "ow-counted").split("</table>")[0]
        cells = [int(count) for count in re.findall(r'<td class="num">([\d,]+)</td>', table)]
        check(cells == [7, 0, 0, 0, 0, 0, 105], f"in the last day's column, and no day is added ({cells})")
        check("each server's own day" in html, "and the page says whose days these are")


class Trips:
    """Counts the database blocks and round trips while it is open, and how many blocks were open at once."""

    def __init__(self):
        self.blocks = self.trips = self.open = self.most = 0
        self.asked: list[str] = []

    def __enter__(self):
        trips, real_enter, real_exit = self, Block.__aenter__, Block.__aexit__
        real_execute = SqliteSession.execute

        async def enter(block):
            trips.blocks += 1
            trips.open += 1
            trips.most = max(trips.most, trips.open)
            return await real_enter(block)

        async def leave(block, *what):
            trips.open -= 1
            return await real_exit(block, *what)

        async def execute(session, sql, args=()):
            trips.trips += 1
            trips.asked.append(sql)
            return await real_execute(session, sql, args)

        async def run_many(session, statements):
            trips.trips += 1
            trips.asked += [sql for sql, _ in statements]
            return [await real_execute(session, sql, args) for sql, args in statements]

        self.patches = [
            mock.patch.object(Block, "__aenter__", enter),
            mock.patch.object(Block, "__aexit__", leave),
            mock.patch.object(SqliteSession, "execute", execute),
            mock.patch.object(SqliteSession, "run_many", run_many),
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *what):
        for patch in self.patches:
            patch.stop()

    def read(self) -> list[str]:
        """Which of READS were asked for, in order."""
        return [name for sql in self.asked for name, words in READS.items() if words in sql]


async def round_trip_checks() -> None:
    """The database is about 90 ms away and has few connections, so a page takes one of them and as few round trips as it can."""
    world = World()
    db = world.db
    world.run("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'hi')")
    world.run("INSERT INTO keyword (guild_id, keyword, people_mode) VALUES (1, 'yo', 'ignore')")
    await say(db, 42, 101, n=5, keywords={"hi": 2, "yo": 3})
    await settle(db)
    async with server_page(world) as get:
        await get()
        db.forget_kept()
        with Trips() as trips:
            response, _ = await get()
        check(
            response.status == 200 and (trips.trips, trips.blocks, trips.most) == (3, 3, 1),
            f"a server's page takes three round trips, one at a time: its settings, who is in the counts, and all of the rest ({trips.trips} in {trips.blocks} blocks, {trips.most} at once)",
        )
        check(
            sorted(trips.read()) == ["activity", "commands", "hours", "keywords", "keywords", "members"],
            f"each part is read once ({trips.read()})",
        )
        with failing("keywords", DOWN), Trips() as trips:
            response, _ = await get()
        check(
            response.status == 503 and trips.trips == 2,
            f"a database that went away isn't asked for each part again ({response.status}, {trips.trips})",
        )
        resilience._trackers.clear()

        # A channel's place is worked out once, not for every day it has voice time in.
        world.setting("track_voice", "1")
        for back in range(6):
            await db.queue_activity(GID, 43, 104, NOW.year, NOW.month, day=day(back), voice=600)
        with mock.patch.object(page_module, "place_of", wraps=page_module.place_of) as placed:
            _, html = await get()
        asked = [call.args[1] for call in placed.call_args_list].count(104)
        check("1h 00m" in html and asked <= 2, f"for its chat and its voice time ({asked})")


async def owner_reads_checks() -> None:
    world = World()
    db = world.db
    await say(db, 42, 101, n=5)
    await settle(db)
    slow = ["adoption", "tables", "totals"]
    async with owner_page(world) as get:
        with Trips() as trips:
            response, html = await get()
        check(
            response.status == 200
            and trips.most == 1
            and sorted(trips.read()) == ["adoption", "counts", "tables", "totals"],
            f"the owner's page holds one connection at a time ({trips.most}) and reads each part once ({trips.read()})",
        )
        together = [sql for sql in trips.asked if any(words in sql for words in READS.values())]
        check(len(together) == 4 and trips.trips <= 4, f"together ({trips.trips} round trips with the sign-in's)")
        tiles = re.search(r"<dt>Messages</dt><dd>(.*?)</dd>", html)[1]
        check(tiles == "5", "with the totals")

        await say(db, 42, 101, n=2)
        await settle(db)
        with Trips() as trips:
            _, html = await get()
        check(trips.read() == ["counts"], f"a reload reads only the bot's own small table again ({trips.read()})")
        check("<dt>Messages</dt><dd>5</dd>" in html and "up to a minute old" in html, "and the page says so")
        check("Counting messages" in html and "12,347 rows" in html, "with the kept parts still on it")
        with Trips() as trips:
            await get("?days=30")
        check(sorted(trips.read()) == ["counts", "totals"], "another time frame has totals of its own")

        later = time.monotonic
        with mock.patch.object(page_module.time, "monotonic", lambda: later() + 61), Trips() as trips:
            _, html = await get()
        check(
            sorted(trips.read()) == ["counts", "totals"] and "<dt>Messages</dt><dd>7</dd>" in html,
            f"the totals are read again after a minute ({trips.read()})",
        )
        with mock.patch.object(page_module.time, "monotonic", lambda: later() + 400), Trips() as trips:
            await get()
        check(sorted(trips.read()) == ["adoption", "counts", "tables", "totals"], "and the rest after five")

        await db.reset_counts(GID)
        with Trips() as trips:
            _, html = await get()
        check(
            "totals" in trips.read() and "<dt>Messages</dt><dd>0</dd>" in html,
            "deleted counts are gone from it at once",
        )

        # Two at once share the read, and one that a deletion overtakes isn't kept.
        db.forget_global_totals()
        real_read = db.analytics_read

        async def slowly(*reads):
            await asyncio.sleep(0.05)
            return await real_read(*reads)

        with mock.patch.object(db, "analytics_read", slowly), Trips() as trips:
            await asyncio.gather(get(), get())
        check(
            sorted(name for name in trips.read() if name in slow) == slow,
            f"two who open it at once share the slow reads ({trips.read()})",
        )
        db.forget_global_totals()

        async def overtaken(*reads):
            found = await real_read(*reads)
            db.forget_global_totals()
            return found

        with mock.patch.object(db, "analytics_read", overtaken):
            await get()
        check(not db.owner_kept, "what was read while counts were being deleted isn't kept")
        with failing("adoption", REFUSED), mock.patch.object(page_module.log, "warning"):
            await get()
        check(sorted(key[0] for key in db.owner_kept) == ["tables", "totals"], "nor is a part that couldn't be read")
        with mock.patch.dict(world.bot.__dict__, guilds=[]):
            db.forget_global_totals()
            response, _ = await get()
        check(response.status == 200, "the page opens with no server at all")


async def owner_page_checks() -> None:
    world = World()
    db = world.db
    path = dashboard.OWNER_PAGE
    unknown = "/dashboard/owner/nothing-here"
    owner, boss = world.cookie(OWNER), world.cookie(42)
    async with TestClient(TestServer(wc_web.create_app(world.bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def ask(method, address, headers):
            calm()
            # `owner_reads_checks` covers what the page keeps.
            db.owner_kept.clear()
            response = await client.request(method, address, headers=headers, allow_redirects=False)
            text = (await response.text()).replace(address, "/X")
            kept = {
                key: value
                for key, value in response.headers.items()
                if key not in ("Date", "Content-Length", "Set-Cookie")
            }
            return response, text, kept

        strangers = [("signed out", {}), ("a server's manager", boss), ("an administrator", world.cookie(46))]
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "PROPFIND"):
            for who, headers in strangers:
                response, text, kept = await ask(method, path, headers)
                _, other_text, other_kept = await ask(method, unknown, headers)
                guarded(response, f"{who}, {method}", 404)
                csrf = lambda html: re.sub(r'name="csrf" value="[^"]*"', "", html)
                check(
                    csrf(text) == csrf(other_text) and kept == other_kept and "Allow" not in response.headers,
                    f"{who}, {method}: the same answer as an address that doesn't exist",
                )
            if method not in ("GET", "HEAD"):
                response, _, _ = await ask(method, path, owner)
                guarded(response, f"the owner, {method}", 404)
        for method in ("GET", "HEAD"):
            response, text, _ = await ask(method, path, owner)
            guarded(response, f"the owner, {method}", 200)

        world.bot.blacklisted = {42, OWNER}
        for who, headers in (("a banned person", boss), ("a banned owner", owner)):
            response, _, _ = await ask("GET", path, headers)
            guarded(response, who, 404)
        world.bot.blacklisted = set()

        # Until the Analytics cog's loop has learnt who owns the bot, nobody does. A visitor who had to wait for Discord's answer would see that the address isn't like one that doesn't exist.
        with mock.patch.object(world.bot, "owner_id", None):
            response, _, _ = await ask("GET", path, owner)
            guarded(response, "the owner's page before the bot knows its owner", 404)
            response, text, _ = await ask("GET", "/dashboard", owner)
            check(response.status == 200 and "owner/analytics" not in text, "and the link is hidden until then")
            with mock.patch.object(world.bot, "owner_ids", {7, OWNER}):
                response, _, _ = await ask("GET", path, owner)
                guarded(response, "someone on the team that owns the bot", 200)
                response, _, _ = await ask("GET", path, boss)
                guarded(response, "and someone who isn't", 404)
        check(not world.bot.is_owner.await_count, "no visit makes the bot ask Discord who owns it")
        for who, headers, shown in (("the owner", owner, True), ("a manager", boss, False)):
            response, text, _ = await ask("GET", "/dashboard", headers)
            check(
                ("owner/analytics" in text) == shown,
                f"the dashboard {'shows' if shown else 'never shows'} {who} the link",
            )
        for address in ("/", "/commands", "/privacy", "/robots.txt", "/sitemap.xml"):
            response, text, _ = await ask("GET", address, {})
            check(
                response.status == 200 and "owner/analytics" not in text,
                f"{address} doesn't mention the page ({response.status})",
            )
        for address in (path, unknown):
            response, _, _ = await ask("GET", address, {"Host": "old-address.example"})
            guarded(response, f"the redirect from the site's old address to {address}", 301)

        # What is on it.
        await say(db, 42, 101, n=12, words=40)
        await say(db, 42, 101, n=900, words=900, guild=OTHER)
        world.run("INSERT INTO guild_settings VALUES (?, 'contribute_global', '0')", OTHER)
        await db.queue_activity(GID, 43, 104, NOW.year, NOW.month, day=TODAY, voice=3600)
        await db.count_events(
            [
                (None, TODAY, A.GUILD_JOIN, "", 5),
                (None, TODAY, A.GUILD_LEAVE, "", 2),
                (None, TODAY, A.COMMAND, "/count", 8),
                (None, day(40), A.COMMAND, "/old", 3),
            ]
        )
        world.run("INSERT INTO guild_settings VALUES (1, 'track_voice', '1')")
        world.run("INSERT INTO server_banners (guild_id, enabled) VALUES (1, 1)")
        world.run("INSERT INTO keyword (guild_id, keyword, alert_mode) VALUES (1, 'privateword', 'each')")
        world.run("INSERT INTO keyword (guild_id, keyword, alert_mode) VALUES (3, 'gone', 'each')")
        response, text, _ = await ask("GET", path, owner)
        scriptless(text, "the owner's page")
        check(
            "Secret Server" not in text and "privateword" not in text and "#general" not in text, "it names no server"
        )
        check("<dt>Net growth</dt><dd>+3</dd>" in text, "joins, leaves and net growth")
        check(
            # 12 messages and 40 words; the other server's 900 of each would show here.
            "<dt>Messages</dt><dd>12</dd>" in text and column_total(section(text, "ow-counted")) == 52,
            "servers that don't share aren't added in",
        )
        check("<dt>Voice time</dt><dd>1h 00m</dd>" in text, "voice time")
        # Eight members are cached, one of them a bot, and Discord counts 40: the 32 not loaded are counted as people.
        check(
            '<dt>People in them<span class="an-tiles__note">39 across all servers, no bots</span></dt><dd>about 39</dd>'
            in text
            and "Members in them" not in text,
            "the reach counts people, not bots, as an estimate while members are missing",
        )
        world.guild.member_count = len(world.guild.members)
        # The count is kept on the bot for some seconds.
        world.bot.people_counted = None
        _, loaded, _ = await ask("GET", path, owner)
        check(
            '<dt>People in them<span class="an-tiles__note">7 across all servers, no bots</span></dt><dd>7</dd>'
            in loaded,
            "with every member loaded it is exact, the bot left out",
        )
        world.guild.member_count = 40
        check("/count" in section(text, "ow-commands") and "/old" not in text, "top commands in the time frame")
        _, text90, _ = await ask("GET", path + "?days=90", owner)
        check("/old" in text90, "90 days reaches further back")
        for bad in ("?days=" + "9" * 4301, "?days=%C2%B2"):
            response, text, _ = await ask("GET", path + bad, owner)
            guarded(response, f"the owner's page with {bad[:12]}", 200)
        adoption = await found_by(db, A.adoption_read([GID]))
        check(
            adoption
            == {
                "tracking": 1,
                "messages_off": 0,
                "keywords": 1,
                "alerts": 1,
                "voice": 1,
                "banner": 1,
                "history": 0,
                "jar": 0,
            },
            f"adoption counts each server once, and only servers WordCounter is in ({adoption})",
        )
        nobody = await found_by(db, A.adoption_read([]))
        check(nobody == dict.fromkeys(adoption, 0), "adoption with no servers")
        for reason in ("feature", "permission"):
            world.run(f"UPDATE server_banners SET paused = '{reason}' WHERE guild_id = 1")
            paused = await found_by(db, A.adoption_read([GID]))
            check(
                paused == adoption | {"banner": 0}, f"a banner paused for '{reason}' isn't counted as used ({paused})"
            )
        world.run("UPDATE server_banners SET paused = '' WHERE guild_id = 1")
        world.run("INSERT INTO guild_settings VALUES (1, 'track_messages', '0')")
        _, text, _ = await ask("GET", path, owner)
        part = section(text, "ow-adoption")
        check(
            re.search(r"Counting messages</bdi></span>\s*<span[^>]*>0<", part) is not None
            and re.search(r"messages turned off</bdi></span>\s*<span[^>]*>1<", part) is not None,
            "servers with messages on and off",
        )
        part = section(text, "ow-web")
        check("home page" in part and "dashboard" in part and "/dashboard/1" not in text, "answers by part of the site")
        check("12,347 rows" in text and "daily_counts" in text, "table sizes")
        stopped = "not running: <code>Analytics.hand_over_regularly</code>"
        check("42 ms" in text and stopped in text, "health and stopped loops")

        for error, what in ((DOWN, "while the database is down"), (REFUSED, "without the bot's totals")):
            with failing("counts", error):
                response, _, _ = await ask("GET", path, owner)
            guarded(response, f"the owner's page {what}", 503)
        for name, part in (("totals", "ow-counted"), ("adoption", "ow-adoption"), ("tables", "ow-tables")):
            page_module._failure_logged.clear()
            with failing(name, REFUSED), mock.patch.object(page_module.log, "warning") as warned:
                for _ in range(20):
                    response, text, _ = await ask("GET", path, owner)
            check(
                response.status == 200 and "can't be read right now" in section(text, part) and "/count" in text,
                f"{name} failing leaves the rest of the owner's page",
            )
            check(warned.call_count == 1, f"and twenty failures log one line ({warned.call_count})")
        resilience._trackers.clear()
        with failing("adoption", DOWN), mock.patch.object(resilience.log, "warning") as warned:
            for _ in range(20):
                await ask("GET", path, owner)
        check(warned.call_count == 1, f"an outage logs one line for all its failures ({warned.call_count})")
        resilience._trackers.clear()

        # The website's answers.
        world.cog.answers.clear()
        for address in ("/", "/nope-42-secret", "/dashboard/1/members/43?page=2", "/static/css/style.css", "/health"):
            await ask("GET", address, boss)
        items = {item for _, item in world.cog.answers}
        check(
            items == {"home page 2xx", "unknown address 4xx", "a server's dashboard 2xx", "health 2xx"}
            or items == {"home page 2xx", "unknown address 4xx", "a server's dashboard 2xx", "health 5xx"},
            f"answers are counted by part of the site, with no address, ID or file ({items})",
        )
        with (
            mock.patch.object(world.cog, "answered", side_effect=RuntimeError("bug")),
            mock.patch.object(page_module.log, "exception"),
        ):
            response, _, _ = await ask("GET", "/", {})
        check(response.status == 200, "a count that fails never costs the visitor the page")
    await settle(db)


def chart_checks() -> None:
    drawn = page_module.chart(["a", "b", "c"], [("In", [0, 1, 1000])])
    heights = [sum(bar["h"] for bar in column["bars"]) for column in drawn["columns"]]
    check(
        heights == [0, 1.0, 92.0] and drawn["top"] == "1,000",
        f"bars are drawn to scale, small ones still seen ({heights})",
    )
    check(drawn["width"] == 12 and [c["x"] for c in drawn["columns"]] == [0, 4, 8], "one column per day")
    sliver = drawn["columns"][1]["bars"][0]
    check(
        sliver["y"] + sliver["h"] <= drawn["line"] <= 99.5,
        f"every bar ends where the line starts, so the line hides none of a small one ({sliver}, line at {drawn['line']})",
    )
    drawn = page_module.chart(["a"], [("In", [5]), ("Out", [10])], mirrored=True)
    up, down = drawn["columns"][0]["bars"]
    line = drawn["line"]
    check(
        abs(down["h"] - 2 * up["h"]) < 0.05 and abs(up["y"] + up["h"] - line) < 0.01 and down["y"] == line + 0.5,
        f"leaves hang below joins on the same scale ({up}, {down}, line at {line})",
    )
    check(up["y"] >= 0 and down["y"] + down["h"] <= 100, "and both stay in the drawing")
    check((drawn["top"], drawn["bottom"]) == ("5", "10"), "with the most of each at its end")
    drawn = page_module.chart(["a", "b"], [("In", [0, 0]), ("Out", [0, 12])], mirrored=True)
    hanging = drawn["columns"][1]["bars"][0]
    check(
        hanging["h"] > 90 and (drawn["top"], drawn["bottom"]) == ("0", "12"),
        f"with only leaves they get the whole height ({hanging})",
    )
    drawn = page_module.chart(["a", "b"], [("In", [10**9, 1]), ("Out", [1, 0])], mirrored=True)
    bars = [bar for column in drawn["columns"] for bar in column["bars"]]
    check(
        all(bar["h"] >= 1 and bar["y"] >= 0 and bar["y"] + bar["h"] <= 100 for bar in bars),
        f"a small count is seen on either side ({bars})",
    )
    try:
        page_module.chart(["a"], [("In", [5]), ("Out", [10])])
    except ValueError:
        refused = True
    else:
        refused = False
    check(refused, "two kinds of count can't be drawn over each other")
    for labels, want in ((["a"], ["a"]), (["a", "b"], ["a", "b"]), (list("abcde"), ["a", "c", "e"])):
        ticks = page_module.chart(labels, [("In", [1] * len(labels))])["ticks"]
        check(ticks == want, f"no day is named twice under {len(labels)} columns ({ticks})")
    drawn = page_module.chart(["a", "b"], [("In", [float("nan"), float("inf")])])
    check(drawn["empty"] and "nan" not in repr(drawn), "what isn't a number is drawn as nothing")
    drawn = page_module.chart(["a", "b"], [("In", [float("nan"), 4])])
    check(drawn["top"] == "4" and drawn["columns"][1]["bars"][0]["h"] == 92.0, "and takes nothing from the rest")
    check(page_module.chart(["a"], [("In", [0])])["empty"], "a chart with nothing in it is empty")
    check(page_module.chart([], [("In", [])])["empty"], "a chart with no days is empty")
    for value, of, want in ((0, 10, 0), (-1, 10, 0), (5, 0, 0), (1, 2001, 1.0), (1, 4, 25.0), (12, 10, 100.0)):
        width = page_module.share(value, of)
        check(width == want, f"{value} of {of} is a bar {want} wide ({width})")
    ranked = page_module.ranking({f"n{n}": n for n in range(30)})
    check(len(ranked) == 10 and ranked[0] == {"name": "n29", "value": "29", "width": 100.0}, "a list shows the top 10")
    check(page_module.ranking({}) == [] and page_module.ranking({"a": 0}) == [], "a list with nothing in it is empty")


async def reading_checks() -> None:
    """What the pages say, on a phone and to a screen reader too, and that no name on them is anything but text."""
    world = World()
    db = world.db
    world.setting("utc_offset", "120")
    page_days = [page_module.day_label(one) for one in page_module.days_back(90, 120)]
    async with server_page(world) as get:
        _, html = await get(query="?days=90")
        check(
            "Nothing was counted" in html and "longer time frame" not in html,
            "a page of 90 days with nothing on it doesn't send anyone to a longer one",
        )
        _, html = await get(query="?days=30")
        check("Pick a longer time frame" in html, "and a shorter one does")
        world.setting("track_keywords", "0")
        _, html = await get()
        check(
            'href="/dashboard/1/rules/counted"' in section(html, "an-keywords"),
            "keywords that are off say where to turn them on",
        )
        world.setting("track_keywords", "1")

        # Names people choose: a channel's, a keyword and a command's, with HTML and a character that turns the text around.
        bad = '<img src=x onerror="alert(1)">\u202e&'
        safe = "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;\u202e&amp;"
        world.guild.get_channel(101).name = bad
        world.run("INSERT INTO keyword (guild_id, keyword) VALUES (1, ?)", bad)
        now = datetime.now(UTC) + timedelta(hours=2)
        today = R.day_number(now)
        for uid in (42, 43, 44, 46, 48):
            await db.queue_activity(
                GID, uid, 101, now.year, now.month, day=today, messages=1, keywords={bad: 2}, hour=18
            )
        await db.count_events([(GID, today, A.COMMAND, bad, 6), (None, today, A.COMMAND, bad, 6)])
        response, html = await get(query="?days=90")
        scriptless(html, "a page with HTML in its names")
        for part, what in (("an-channels", "channel"), ("an-keywords", "keyword"), ("an-commands", "command")):
            row = section(html, part)
            check(
                re.search(rf"<bdi>#?{re.escape(safe)}</bdi>", row) is not None and bad not in row,
                f"a {what}'s name is only text, and turns nothing around it",
            )
        check("<code><bdi>" in section(html, "an-commands"), "commands look like commands")

        messages = section(html, "an-messages")
        check(
            f'aria-label="Messages each day, {page_days[0]} to {page_days[-1]}. The numbers are in the table below."'
            in messages,
            f"a chart says which days it is about ({re.findall('aria-label=.*?>', messages)})",
        )
        check('<th scope="col">Day (UTC+2)</th>' in messages, "and its table whose days they are")
        check("Day (UTC+2)" in section(html, "an-commands"), "in every part")
        hours = section(html, "an-hours")
        check("between 18:00 and 19:00 (UTC+2)" in hours, "the busiest hour reads as a sentence")
        check("Hour (UTC+2)" in hours and "an-chart__scroll" not in hours, "24 hours fit on a phone")
        check(
            'class="an-chart__scroll" tabindex="0" role="group" aria-label="' in messages,
            "90 days scroll sideways, by keyboard too",
        )
        _, week = await get()
        check("an-chart__scroll" not in week, "a week doesn't")
        check("Changing the time zone" in html, "the page says that past days stay in the old time zone")
        check("<h2" in html and "Analytics for the last 90 days</h2>" in html, "the heading names the page")
        check(re.search(r"<title>\s*Analytics, .*, WordCounter</title>", html) is not None, "and so does the title")

    async with owner_page(world) as get:
        world.cog.answers.clear()
        for part, count in (("commands 2xx", 1), ("commands 4xx", 2), ("home page 2xx", 1200), ("a 5xx", 1)):
            world.cog.answers[TODAY, part] = count
        db.owner_kept.clear()
        _, html = await get("?days=90")
        scriptless(html, "the owner's page with HTML in its names")
        rows = re.findall(r'<th scope="row">([^<]*)</th>((?:<td class="num">[\d,]+</td>)+)', section(html, "ow-web"))
        found = [(name, re.findall(r">([\d,]+)<", cells)) for name, cells in rows]
        check(
            found
            == [
                ("home page", ["1,200", "0", "0", "0", "1,200"]),
                ("commands", ["1", "0", "2", "0", "3"]),
                ("a", ["0", "0", "0", "1", "1"]),
            ],
            f"the website's answers have a total and the busiest part first ({found})",
        )
        check('<th scope="col" class="num">Total</th>' in html, "under its own heading")
        check(f"<bdi>{safe}</bdi>" in section(html, "ow-commands"), "a command's name is only text there too")
        check("<code><bdi>daily_counts</bdi></code>" in section(html, "ow-tables"), "tables look like tables")
        check("Day (UTC)" in section(html, "ow-commands"), "the bot's own days are UTC")
        check("Day (each server's own)" in html.replace("&#39;", "'"), "and the counted ones each server's")
        title = re.search(r"<title>(.*?)</title>", html)[1]
        check(title == "Owner analytics, WordCounter", f"its title names the page and the bot ({title})")
        check(
            "analytics</h1>" in html and 'content="WordCounter dashboard"' in html,
            "as its heading does, and a link preview doesn't",
        )

    css = open(os.path.join("web", "static", "css", "style.css"), encoding="utf-8").read()
    forced = " ".join(re.findall(r"@media \(forced-colors: active\) \{((?:[^{}]*\{[^{}]*\})*)", css))
    for part in (".an-chart__line", ".an-chart__hit", ".an-rank__bar"):
        check(part in forced, f"{part} has a color of its own when the system picks them")


async def owner_health_checks() -> None:
    """What the owner's page says when the numbers under it are odd."""
    world = World()
    db = world.db

    class Base(commands.Cog):
        @tasks.loop(minutes=1)
        async def base_loop(self):
            pass

    class Child(Base):
        pass

    world.bot.cogs = {"Child": Child()}
    async with owner_page(world) as get:

        async def part(name: str) -> str:
            db.owner_kept.clear()
            response, html = await get()
            check(response.status == 200, f"the page opens ({response.status})")
            return section(html, name)

        def bar(html: str, name: str) -> tuple[str, str]:
            """The number and the bar's width beside one row of a list."""
            row = html.split(f"<bdi>{name}</bdi>")[1].split("</li>")[0]
            return re.search(r"__value\">(.*?)<", row)[1], re.search(r'<rect[^>]* width="(.*?)"', row)[1]

        # A server that turned tracking off between the two counts.
        odd = dict.fromkeys((key for key, _ in A.ADOPTION), 0) | {"messages_off": 1, "keywords": 1, "jar": 9}
        with mock.patch.object(page_module, "adoption_read", lambda ids: A.Read([], lambda rows: odd)):
            html = await part("ow-adoption")
        check(
            bar(html, "Counting messages") == ("0", "0"),
            f"no part is used by less than nobody ({bar(html, 'Counting messages')})",
        )
        check(float(bar(html, page_module.ADOPTION_NAMES["jar"])[1]) == 100, "and no bar is longer than its place")

        html = await part("ow-health")
        check("not running: <code>Child.base_loop</code>" in html, "a loop that a cog inherits is listed")
        for latency, shown in ((0.042, True), (-0.05, False), (float("nan"), False), (float("inf"), False)):
            world.bot.latency = latency
            html = await part("ow-health")
            check((" ms" in html) == shown, f"a latency of {latency} is shown: {shown}")
        world.bot.ws.open = False
        check("Discord: not connected" in await part("ow-health"), "a closed gateway isn't called connected")
        world.bot.ws.open = True

        world.cog.answers.clear()
        world.cog.answers[TODAY, "ws 1xx"] = 5
        world.cog.answers[TODAY, "commands 2xx"] = 3
        html = await part("ow-web")
        check("commands" in html and ">ws<" not in html, "a part with nothing in any column has no row")


async def answers_checks() -> None:
    """Which part of the site an answer is counted under, and that none is missed."""
    world = World()
    app = wc_web.create_app(world.bot)
    async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def counted(method: str, address: str, headers: dict | None = None) -> set[str]:
            calm()
            world.cog.answers.clear()
            await client.request(method, address, headers=headers or {}, allow_redirects=False)
            return {item for _, item in world.cog.answers}

        page = dashboard.OWNER_PAGE
        for who, headers in (("nobody signed in", {}), ("a manager", world.cookie(42))):
            found = await counted("GET", page, headers)
            check(found == {"unknown address 4xx"}, f"{who} at the owner's page counts as an unknown address ({found})")
        found = await counted("GET", page, world.cookie(OWNER))
        check(found == {"dashboard 2xx"} or found == set(), f"the owner's own visit doesn't ({found})")
        found = await counted("PUT", f"/dashboard/{GID}/analytics", world.cookie(42))
        check(found == {"a server's dashboard 4xx"}, f"a method a server's page doesn't take counts there ({found})")
        found = await counted("PUT", "/nope", world.cookie(42))
        check(found == {"unknown address 4xx"}, f"and one at no page at all doesn't ({found})")

    async def through(error: BaseException | None) -> set[str]:
        """What is counted for an answer that gets out of everything inside `count_answers` as an error."""

        async def handler(request):
            raise error

        request = types.SimpleNamespace(
            app={"bot": world.bot},
            path="/commands",
            method="GET",
            match_info=types.SimpleNamespace(
                route=types.SimpleNamespace(resource=types.SimpleNamespace(canonical="/commands"))
            ),
        )
        world.cog.answers.clear()
        try:
            await page_module.count_answers(request, handler)
        except BaseException as raised:
            check(raised is error, f"{type(error).__name__} is passed on")
        return {item for _, item in world.cog.answers}

    for error, want in (
        (ValueError("bad port"), {"commands 5xx"}),
        (aiohttp.web.HTTPServiceUnavailable(), {"commands 5xx"}),
        (aiohttp.web.HTTPNotFound(), {"commands 4xx"}),
        (asyncio.CancelledError(), set()),
    ):
        found = await through(error)
        check(found == want, f"{type(error).__name__} counts as {want or 'nothing'} ({found})")


async def main() -> None:
    if "--log" not in sys.argv:
        logging.disable(logging.CRITICAL)
    await counting_checks()
    await saving_checks()
    await deletion_checks()
    await cog_checks()
    await cog_trouble_checks()
    await store_checks()
    chart_checks()
    await hidden_channel_checks()
    await small_group_checks()
    await needless_read_checks()
    await counted_now_checks()
    await round_trip_checks()
    await owner_reads_checks()
    # Its servers have two or three people in them.
    with mock.patch.object(A, "HOURS_PEOPLE", 1):
        await server_page_checks()
    await owner_days_checks()
    await owner_page_checks()
    await owner_health_checks()
    await answers_checks()
    await reading_checks()


asyncio.run(main())
print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED'}")
sys.exit(1 if FAILS else 0)
