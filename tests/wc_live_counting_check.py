"""Checks the path a message's counts take from the live counter to the tables, where its steps can overlap or fail: the waiting counts, edits and deletes, resets and deletions, tracking periods, keyword alerts and the /stats user pages.

Each check calls the bot's own methods on WordCounter's tables in SQLite (helpers/wc_sqlite_db.py), and holds one step back where the order of two events matters.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_live_counting_check.py
"""

import asyncio
import contextlib
import datetime
import gc
import os
import random
import sys
import time
import traceback
from types import SimpleNamespace
from unittest import mock

import aiohttp
import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from cogs import counter as CT  # noqa: E402
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import activity_buffer as AB  # noqa: E402
from cogs.utils import alerts as AL  # noqa: E402
from cogs.utils import components  # noqa: E402
from cogs.utils import config  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils import sql_batch  # noqa: E402
from cogs.utils import stored_data  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402

GUILD = 1
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def floored(changes, start):
    """What a row holds after `changes`, applied one by one the way the database does: no number goes below zero."""
    value = start
    for change in changes:
        if isinstance(change, int):
            value = max(0, value + change)
        else:
            value = tuple(max(0, a + b) for a, b in zip(value, change))
    return value


async def full_buffer():
    """During an outage a message whose rows are waiting already is always counted, however full the memory is, and only one that needs new rows is dropped, whole."""
    key = ("counters", (1, 2, 3))
    db = D.WordCounterDatabase(bot=None)

    async def say(user, words=1):
        await db.queue_activity(1, user, 3, 2026, 11, words=words, messages=1)

    def kept(user):
        return sum(change[1] for change in db._activity.ops.get((D.MONTHLY_TABLE, (1, user, 3, 2026, 11)), []))

    with (
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0),
        mock.patch.object(db, "_flush_regularly", lambda: asyncio.sleep(0)),
        mock.patch.object(D, "ACTIVITY_LIMIT", 100),
    ):
        await say(1)
        rows = db._activity.count
        # Members enough for the rows alone to come within a tenth of the limit.
        members = 100 // rows
        for user in range(2, members + 1):
            await say(user)
        full = db._activity.count
        for _ in range(300):
            await say(1)
        check(
            full > 90 and kept(1) == 301,
            f"with {full} of 100 places taken by rows, 300 more messages of one member are all kept ({kept(1)} of 301)",
        )
        for user in range(1000, 1020):
            await say(user)
        dropped = {user for user in range(1000, 1020) if not kept(user)}
        torn = {
            values[1] for table, values in db._activity.ops if table == D.MONTHLY_TABLE and values[1] in dropped
        } | {values[1] for table, values in db._activity.ops if table == "server" and values[1] in dropped}
        check(
            dropped and not torn and db._activity.count < 100 + rows,
            f"members whose rows don't fit are dropped whole ({len(dropped)} dropped, {len(torn)} in part, {db._activity.count} waiting)",
        )
        db.forget_activity(members, "user")
        for _ in range(300):
            await say(1)
        check(
            kept(1) == 601, f"and dropping a member's rows for a deletion changes nothing about it ({kept(1)} of 601)"
        )
        taken = db._activity.take()
        for user in range(2000, 2000 + members):
            await say(user)
        came_since = {user for user in range(2000, 2000 + members) if kept(user)}
        db._activity.restore(taken)
        await say(1)
        await say(3000)
        check(
            db._activity.count > 100 and kept(1) == 602 and all(kept(user) for user in came_since) and not kept(3000),
            f"a failed write is put back whole even past the limit, and only new rows wait for room ({db._activity.count} waiting, {kept(1)} of 602)",
        )

    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    for _ in range(50):
        buffer.add(key, -2)
    check(
        buffer.ops[key] == [-100] and buffer.count == 1,
        f"subtractions in a row take one place as well ({buffer.ops[key]}, {buffer.count})",
    )
    taken = buffer.take()
    buffer.add(key, -1)
    buffer.add(("counters", (1, 2, 4)), 5)
    buffer.restore(taken)
    check(
        buffer.ops[key] == [-101] and buffer.count == 2 and taken == {key: [-100]},
        f"counts put back after a failed write join what arrived since ({buffer.ops}, {buffer.count})",
    )
    buffer.add(key, 7)
    buffer.add(key, 1)
    check(
        buffer.waiting("counters", {"guild_id": 1, "user_id": 2}) == -88,
        "what is waiting is summed over the rows asked for",
    )

    rng = random.Random(11)
    wrong = 0
    for _ in range(2000):
        changes = [rng.randint(-6, 6) for _ in range(rng.randint(1, 14))]
        months = [
            tuple(rng.randint(-3, 3) if rng.random() < 0.3 else sign * rng.randint(0, 4) for _ in range(4))
            for sign in rng.choices((1, -1), k=rng.randint(1, 10))
        ]
        month = (D.MONTHLY_TABLE, (1, 2, 3, 2026, 11))
        buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
        cut = rng.randint(0, len(changes))
        for change in changes[:cut]:
            buffer.add(key, change)
        held = buffer.take()
        for change in changes[cut:]:
            buffer.add(key, change)
        buffer.restore(held)
        for change in months:
            buffer.add(month, change)
        start = rng.randint(0, 8)
        wrong += floored(changes, start) != floored(buffer.ops[key], start)
        wrong += floored(months, (4, 4, 4, 4)) != floored(buffer.ops[month], (4, 4, 4, 4))
        wrong += buffer.count != sum(map(len, buffer.ops.values()))
    check(
        wrong == 0,
        f"over 4,000 random sequences the merged changes give the counts the originals give ({wrong} differ)",
    )


def message(content, author=7, sent=None, channel=5, message_id=None):
    """A message sent at `sent` (now when left out), with the ID Discord would give it then."""
    sent = sent or discord.utils.utcnow()
    return SimpleNamespace(
        id=message_id or discord.utils.time_snowflake(sent),
        created_at=sent,
        guild=SimpleNamespace(id=GUILD),
        channel=SimpleNamespace(id=channel),
        content=content,
        attachments=[],
        stickers=[],
        webhook_id=None,
        is_system=lambda: False,
        author=SimpleNamespace(id=author, bot=False, roles=[], mention=f"<@{author}>"),
    )


def edited(before, content):
    return SimpleNamespace(**{**vars(before), "content": content})


@contextlib.asynccontextmanager
async def counting(flush_seconds=5, **settings):
    """A Counter over a new database whose server counts every channel, as (counter, db, SQLite connection). The waiting counts are only written when the check asks."""
    db, conn = make_db()
    await db.enable_whole_server(GUILD)
    # The server has counted for an hour, and nothing about it changed since.
    conn.execute("UPDATE tracking_periods SET started = ?", (ago(3600),))
    if settings:
        await db.save_settings(GUILD, settings)
        conn.execute("UPDATE guild_settings SET value = ? WHERE name = 'rules_at'", (str(ago(3600)),))
        db.forget_kept()
    conn.commit()
    bot = SimpleNamespace(
        db=db,
        user=SimpleNamespace(id=999),
        blacklisted=set(),
        tree=SimpleNamespace(add_command=lambda _: None),
        cached_messages=[],
    )
    with (
        mock.patch.object(
            CT, "place_of", lambda _g, channel, *_: R.Place(channel.id, frozenset({channel.id}), "text", True, True)
        ),
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", flush_seconds),
        mock.patch.object(db, "_flush_regularly", lambda: asyncio.sleep(0)),
    ):
        yield CT.Counter(bot), db, conn


def ago(seconds):
    """The snowflake of `seconds` ago."""
    return discord.utils.time_snowflake(discord.utils.utcnow() - datetime.timedelta(seconds=seconds))


def words(conn, author=7):
    return conn.execute("SELECT COALESCE(SUM(count), 0) FROM server WHERE user_id = ?", (author,)).fetchone()[0]


def keywords_of(conn, author=7):
    return conn.execute("SELECT COALESCE(SUM(count), 0) FROM keyword_user WHERE user_id = ?", (author,)).fetchone()[0]


@contextlib.contextmanager
def held(owner, name, after=False):
    """Holds the next call of `owner.name` back, before it runs or with `after` once it has its answer. Yields (an event set when the call is held, an event that lets it go on); later calls aren't held."""
    real, reached, go_on = getattr(owner, name), asyncio.Event(), asyncio.Event()

    async def waits(*args, **kwargs):
        if reached.is_set():
            return await real(*args, **kwargs)
        if after:
            answer = await real(*args, **kwargs)
        reached.set()
        await go_on.wait()
        return answer if after else await real(*args, **kwargs)

    with mock.patch.object(owner, name, waits):
        yield reached, go_on


async def deleted_counts_stay_deleted():
    """A message that was being worked on while its counts were deleted never brings them back, whichever way they were deleted, and what is sent afterwards counts."""
    ways = {
        "a member's reset": lambda db: db.reset_counts(GUILD, 7),
        "a channel's reset": lambda db: db.reset_counts(GUILD, None, 5),
        "a server's reset": lambda db: db.reset_counts(GUILD),
        "a member's re-analysis": lambda db: db.allow_reanalysis(GUILD, 7),
        "a wipe of the server": lambda db: db.reset_entire_server(GUILD, jar=False),
        "a person's data deletion": lambda db: db.delete_by_id(7, "user"),
        "a server's data deletion": lambda db: db.delete_by_id(GUILD, "server"),
    }
    for flush_seconds in (5, 0):
        for what, delete in ways.items():
            async with counting(flush_seconds) as (counter, db, conn):
                await counter.on_message(message("one two"))
                with held(db, "get_rules", after=True) as (reached, go_on):
                    late = asyncio.create_task(counter.on_message(message("three four five")))
                    await reached.wait()
                    await asyncio.sleep(0.005)
                    await delete(db)
                    go_on.set()
                    await late
                await db.flush_activity()
                left = words(conn)
                rows = conn.execute(f"SELECT COUNT(*) FROM {D.MONTHLY_TABLE}").fetchone()[0]
                check(
                    left == rows == 0,
                    f"{what} isn't undone by a message sent before it ({left} words, {rows} monthly rows, flush {flush_seconds})",
                )
                await db.enable_whole_server(GUILD)
                await asyncio.sleep(0.005)
                await counter.on_message(message("six"))
                await db.flush_activity()
                check(
                    words(conn) == 1, f"and a message sent after {what} counts ({words(conn)}, flush {flush_seconds})"
                )

    async with counting() as (counter, db, conn):
        # The settings are read beforehand: SQLite has one connection here, and the reset holds it.
        await counter.on_message(message("counted before"))
        with held(db, "_clear_counts") as (reached, go_on):
            early = message("one two")
            await asyncio.sleep(0.005)
            reset = asyncio.create_task(db.reset_counts(GUILD))
            await reached.wait()
            await counter.on_message(early)
            await asyncio.sleep(0.005)
            await counter.on_message(message("sent during the reset"))
            go_on.set()
            await reset
        await db.flush_activity()
        marker = conn.execute("SELECT reset_at FROM count_resets").fetchone()[0]
        check(
            words(conn) == 4 and early.id < marker,
            f"while a reset runs, a message from before it is left out and one sent since is kept ({words(conn)} words)",
        )

    async with counting() as (counter, db, conn):
        first = message("one two three")
        await counter.on_message(first)
        with held(db, "get_kept_history", after=True) as (reached, go_on):
            delete = asyncio.create_task(counter.on_message_delete(first))
            await reached.wait()
            await asyncio.sleep(0.005)
            await db.reset_counts(GUILD)
            await asyncio.sleep(0.005)
            await counter.on_message(message("four five six seven"))
            go_on.set()
            await delete
        await db.flush_activity()
        check(
            words(conn) == 4,
            f"deleting a message while its counts are reset takes nothing off what is counted since ({words(conn)} of 4)",
        )

    async with counting() as (counter, db, conn):
        first = message("one two three")
        await counter.on_message(first)
        await asyncio.sleep(0.005)
        await db.reset_counts(GUILD)
        await asyncio.sleep(0.005)
        await db.save_retroactive_results(GUILD, {7: ({(5, 2026, 12): [3, 1, 0, 0]}, {})}, [7])
        await counter.on_message_delete(first)
        await db.flush_activity()
        check(
            words(conn) == 0,
            f"a message from before a reset that an analysis counted again can still be deleted ({words(conn)} words left)",
        )


async def following_changes():
    """Turning Follow edits or Follow deletes on or off changes what happens to a message later, not what it counted for, so messages from before the change are still followed."""
    for name, act in (
        ("follow_deletes", lambda counter, sent: counter.on_message_delete(sent)),
        ("follow_edits", lambda counter, sent: counter.on_message_edit(sent, edited(sent, ""))),
    ):
        async with counting() as (counter, db, conn):
            sent = message("one two three")
            await counter.on_message(sent)
            await asyncio.sleep(0.005)
            await db.save_settings(GUILD, {name: False})
            await db.save_settings(GUILD, {name: True})
            await act(counter, sent)
            await db.flush_activity()
            check(
                words(conn) == 0, f"{name} turned off and on again still follows an older message ({words(conn)} words)"
            )


async def time_zone_changes():
    """An edit or a delete changes the day and hour a message was counted in, whatever time zone the server set since, and one an analysis counted again since is in the days of the time zone it read."""
    now = datetime.datetime.now(datetime.UTC)
    minutes = now.hour * 60 + now.minute
    # A time zone a few minutes past the day's edge, so the same moment falls on another day.
    zone = -(minutes + 5) if minutes <= 715 else 1440 - minutes + 5
    home, moved = R.day_number(now), R.day_number(now, zone)

    def days(conn):
        hours = conn.execute("SELECT day, SUM(count) FROM hourly_counts GROUP BY day HAVING SUM(count) > 0")
        rows = conn.execute(
            "SELECT day, metric, SUM(count) FROM daily_counts WHERE metric IN ('words', 'messages') GROUP BY day, metric"
        )
        found = {(day, what): count for day, what, count in rows}
        return found | {(day, "by the hour"): count for day, count in hours}

    def day(number, words, messages):
        return {(number, "words"): words, (number, "messages"): messages, (number, "by the hour"): messages}

    check(home != moved, f"the time zone puts this moment on another day ({home} and {moved})")
    for what in ("delete", "edit", "delete after an analysis"):
        async with counting() as (counter, db, conn):
            first, second = message("one two three", sent=now), message("four five", author=8, sent=now)
            second.id = first.id + 1
            await counter.on_message(first)
            await db.save_settings(GUILD, {"utc_offset": zone})
            await counter.on_message(second)
            if what == "edit":
                await counter.on_message_edit(first, edited(first, "one"))
                wanted = day(home, 1, 1) | day(moved, 2, 1)
            elif what == "delete":
                await counter.on_message_delete(first)
                wanted = day(moved, 2, 1)
            else:
                with mock.patch.object(counter, "_counted_at", mock.AsyncMock(return_value=(first.id + 9, True))):
                    await counter.on_message_edit(first, edited(first, "one two three four"))
                wanted = day(home, 3, 1) | day(moved, 3, 1)
            await db.flush_activity()
            check(days(conn) == wanted, f"{what}: {days(conn)}")
            await counter.on_message_delete(edited(first, "one"))
            check(list(counter.zones) == [second.id], f"and nothing is kept of a deleted message ({counter.zones})")

    async with counting() as (counter, db, conn):
        with mock.patch.object(CT, "MAX_COUNTED_AS", 3):
            for number in range(6):
                await counter.on_message(message("hi", message_id=ago(10) + number))
        check(len(counter.zones) == 3, f"only the newest messages' time zones are kept ({len(counter.zones)})")


async def counted_by_an_analysis():
    """A message from a gap in the tracking was counted only by an analysis that ran after it, so an edit or a delete changes nothing otherwise."""
    now = datetime.datetime.now(datetime.UTC)
    for what, analyzed, left in (
        ("after the analysis", ago(2400), 10),
        ("before the analysis", ago(600), 4),
        ("before an analysis with no time kept", None, 4),
    ):
        async with counting() as (counter, db, conn):
            await counter.on_message(message("one two three four five six seven eight nine ten"))
            await db.flush_activity()
            # Tracking was off from 50 to 5 minutes ago.
            conn.execute("UPDATE tracking_periods SET ended = ?", (ago(3000),))
            conn.execute(
                "INSERT INTO tracking_periods (guild_id, started, ended) VALUES (?, ?, NULL)", (GUILD, ago(300))
            )
            conn.execute(
                "INSERT INTO analyzed_users (user_id, guild_id, analyzed_at) VALUES (7, ?, ?)", (GUILD, analyzed)
            )
            conn.commit()
            db.forget_kept()
            sent = message("a b c d e f", sent=now - datetime.timedelta(minutes=30))
            await counter.on_message_delete(sent)
            await db.flush_activity()
            check(
                words(conn) == left,
                f"deleting a message sent while tracking was off, {what}, leaves {words(conn)} words",
            )


async def sent_before_its_channel_was_added():
    """A message sent while the server was counted and its channel wasn't counted for its far-reaching keywords only, until an analysis from after the channel was added counted the rest."""
    now = datetime.datetime.now(datetime.UTC)
    for what, analyzed, left in (
        ("with no analysis", None, 10),
        ("with one from before its channel was added", ago(600), 10),
        ("with one from after", ago(100), 6),
    ):
        async with counting() as (counter, db, conn):
            await db.add_keywords(GUILD, ["bruh"], "everywhere")
            conn.execute("UPDATE keyword SET rules_at = 0")
            db.forget_kept()
            await counter.on_message(message("bruh bruh bruh four five six seven eight nine ten"))
            await db.flush_activity()
            conn.execute("DELETE FROM list_history")
            conn.executemany(
                "INSERT INTO list_history (guild_id, list_name, channel_id, started, ended) VALUES (?, ?, ?, ?, NULL)",
                [(GUILD, "known", 0, 0), (GUILD, "watched", 5, ago(300))],
            )
            if analyzed:
                conn.execute(
                    "INSERT INTO analyzed_users (user_id, guild_id, analyzed_at) VALUES (7, ?, ?)", (GUILD, analyzed)
                )
            conn.commit()
            db.forget_kept()
            sent = message("bruh b c d", sent=now - datetime.timedelta(minutes=30))
            await counter.on_message_delete(sent)
            await db.flush_activity()
            hits = conn.execute("SELECT SUM(count) FROM keyword_user").fetchone()[0]
            check(
                (words(conn), hits) == (left, 2),
                f"deleting a message from before its channel was added, {what}, leaves {words(conn)} words and {hits} hits",
            )


@contextlib.contextmanager
def refusing(db, conn, *members):
    """The database refuses every batch that holds the words of one of these members. Yields the round trips that writing the waiting counts takes, by name."""
    trips = []
    write, commit = db._write_activity, db._commit_batch

    async def refuse(session, taken):
        trips.append("write")
        if any(table == "server" and key[1] in members for table, key in taken):
            raise D.asyncmy_errors.DataError(1264, "Out of range value")
        await write(session, taken)

    async def committed(session):
        trips.append("commit")
        await commit(session)

    async def rolled_back(session):
        trips.append("rollback")
        conn.rollback()

    with (
        mock.patch.object(SqliteSession, "connection", None, create=True),
        mock.patch.object(D.sql_batch, "connection_closed", lambda _: False),
        mock.patch.object(db, "_write_activity", refuse),
        mock.patch.object(db, "_commit_batch", committed),
        mock.patch.object(db, "_rollback", rolled_back),
    ):
        yield trips


async def refused_rows():
    """A row the database refuses costs only itself: every other count is saved, in few round trips, and stays waiting when the writing is cut off anywhere."""
    members = range(1, 101)
    for bad in ((1,), (50,), (3, 97), ()):
        async with counting() as (_, db, conn):
            for member in members:
                await db.queue_activity(GUILD, member, 5, 2026, 12, words=1, messages=1)
            rows = len(db._activity.ops)
            with refusing(db, conn, *bad) as trips:
                await db.flush_activity()
            saved = conn.execute("SELECT COUNT(*) FROM server").fetchone()[0]
            others = conn.execute("SELECT SUM(messages) FROM message_user").fetchone()[0]
            check(
                saved == 100 - len(bad) and others == 100 and not db._activity,
                f"{len(bad)} refused rows of {rows} leave every other one saved ({saved} words, {others} messages, {db._activity.count} waiting)",
            )
            check(
                # Two for the batch, two for each of its five tables, and two tries of two for each time a table is cut in half, seven times here.
                len(trips) <= 2 + 2 * 5 * bool(bad) + 4 * 7 * len(bad),
                f"and {len(bad)} refused of {rows} take few round trips ({len(trips)})",
            )

    # A table that refuses everything (a column a mistake in the code names, say) is given up on, and one where many rows in a row are bad isn't.
    for everyone, bad, most in ((range(1, 1001), range(1, 1001), 200), (range(1, 201), range(41, 56), 200)):
        async with counting() as (_, db, conn):
            for member in everyone:
                await db.queue_activity(GUILD, member, 5, 2026, 12, words=1, messages=1)
            with refusing(db, conn, *bad) as trips, mock.patch.object(D.log, "warning") as warned:
                await db.flush_activity()
            saved = conn.execute("SELECT COUNT(*) FROM server").fetchone()[0]
            others = conn.execute("SELECT SUM(messages) FROM message_user").fetchone()[0]
            check(
                saved == len(everyone) - len(bad) and others == len(everyone) and not db._activity,
                f"{len(bad)} of {len(everyone)} rows of a table refused: the others are saved ({saved} words, {others} messages)",
            )
            check(len(trips) <= most, f"in at most {most} round trips ({len(trips)})")
            dropped = sum(call.args[1] for call in warned.call_args_list if "row(s) of %s were refused" in call.args[0])
            check(dropped == len(bad), f"and the log says how many were dropped ({dropped})")

    for stop_at in (1, 2, 4):
        async with counting() as (_, db, conn):
            for member in members:
                await db.queue_activity(GUILD, member, 5, 2026, 12, words=1)
            with refusing(db, conn, 50):
                undo, seen = db._rollback, []
                stuck = asyncio.Event()

                async def rollback(session):
                    seen.append(1)
                    if len(seen) == stop_at:
                        stuck.set()
                        await asyncio.sleep(30)
                    await undo(session)

                with mock.patch.object(db, "_rollback", rollback):
                    task = asyncio.create_task(db.flush_activity())
                    await asyncio.wait_for(stuck.wait(), 2)
                    task.cancel()
                    ended = await asyncio.gather(task, return_exceptions=True)
            # The rollback that was cut off never ran here; the real one closes the connection.
            conn.rollback()
            await db.flush_activity()
            check(
                isinstance(ended[0], asyncio.CancelledError) and words(conn, 49) + words(conn, 51) == 2,
                f"the writing cut off in rollback {stop_at} ends as cancelled and loses nothing",
            )
            total = conn.execute("SELECT SUM(count) FROM server").fetchone()[0]
            check(total == 100, f"every count is saved once after rollback {stop_at} was cut off ({total} of 100)")

    # A cancelled write still waits for its commit, and goes by how that ended.
    errors = sql_batch.errors
    for name, answer, saved, said in (
        ("refused", errors.OperationalError(1213, "Deadlock found"), 1, 0),
        ("lost", errors.OperationalError(2013, "Lost connection"), 0, 1),
        ("saved", None, 1, 0),
    ):
        async with counting() as (_, db, conn):
            await db.queue_activity(GUILD, 7, 5, 2026, 12, words=1)
            real, reached, go_on = SqliteSession.commit, asyncio.Event(), asyncio.Event()

            async def commit(session, answer=answer, real=real, reached=reached, go_on=go_on):
                reached.set()
                await go_on.wait()
                if answer is not None:
                    raise answer
                await real(session)

            with mock.patch.object(D.log, "error") as logged:
                with mock.patch.object(SqliteSession, "commit", commit):
                    task = asyncio.create_task(db.flush_activity())
                    await asyncio.wait_for(reached.wait(), 2)
                    task.cancel()
                    await asyncio.sleep(0.01)
                    go_on.set()
                    await asyncio.wait({task})
                await db.flush_activity()
            check(
                task.cancelled() and words(conn) == saved and logged.call_count == said,
                f"a write cancelled during a commit that is then {name} leaves {words(conn)} words saved and logs {logged.call_count} errors",
            )


async def written_at_once():
    """With ACTIVITY_FLUSH_SECONDS at 0 a message's counts go to the database in one round trip and a commit, with the same result as counts that waited."""
    asked = []
    run, execute = SqliteSession.run_many, SqliteSession.execute

    async def counted_run(session, statements):
        asked.append("run_many")
        with mock.patch.object(SqliteSession, "execute", execute):
            return await run(session, statements)

    async def counted_execute(session, *args):
        asked.append("execute")
        return await execute(session, *args)

    for step in (1, -1):
        found = []
        for flush_seconds in (0, 5):
            async with counting(flush_seconds) as (_, db, conn):
                for sign in (1, step):
                    asked.clear()
                    with (
                        mock.patch.object(SqliteSession, "run_many", counted_run),
                        mock.patch.object(SqliteSession, "execute", counted_execute),
                    ):
                        await db.queue_activity(
                            GUILD,
                            7,
                            5,
                            2026,
                            12,
                            words=3 * sign,
                            messages=sign,
                            emojis=sign,
                            keywords={"k": sign},
                            day=20261229,
                            hour=4,
                        )
                    if not flush_seconds:
                        check(
                            asked == ["run_many"],
                            f"a message written at once takes one round trip ({len(asked)}: {asked[:4]})",
                        )
                await db.flush_activity()
                found.append(
                    {
                        table: sorted(map(tuple, conn.execute(f"SELECT * FROM `{table}`")))
                        for table in (*D.COUNT_TABLES, D.MONTHLY_TABLE)
                    }
                )
        check(found[0] == found[1], f"and gives the same tables as waiting counts (then {step})")


def refusal(kind, status):
    return kind(SimpleNamespace(status=status, reason="refused"), "refused")


class Alerted:
    """Messages that say keywords with an alert at every `step`, counted and heard as the counter does, and what was posted."""

    def __init__(self, db, step=100, **rule):
        # `said` counts the messages, so each has an ID of its own, as Discord's do.
        self.db, self.posted, self.said = db, [], 0
        self.alerts = AL.KeywordAlerts(SimpleNamespace(db=db))
        self.rule = {"alert_mode": "milestone", "alert_step": step, **rule}
        self.channel = mock.MagicMock(spec=discord.TextChannel, id=5)
        self.channel.permissions_for = lambda _me: permissions()
        self.channel.send = self._send
        self.react = mock.AsyncMock()
        self.guild = SimpleNamespace(
            id=GUILD, me=SimpleNamespace(id=999), get_channel_or_thread=lambda _id: self.channel
        )

    async def _send(self, view, **_):
        self.posted.append(" ".join(item.content for item in view.walk_children() if hasattr(item, "content")))

    async def say(self, times=1, keyword="k"):
        said = message(keyword)
        self.said += 1
        said.id += self.said
        said.guild, said.channel, said.add_reaction = self.guild, self.channel, self.react
        await self.db.queue_activity(GUILD, 7, 5, 2026, 12, messages=1, keywords={keyword: times})
        rules = SimpleNamespace(keywords=(R.KeywordRule(keyword, **self.rule),))
        self.alerts.heard(said, rules, {keyword: times})

    async def settled(self):
        while self.alerts.tasks:
            await asyncio.gather(*self.alerts.tasks, return_exceptions=True)
            await asyncio.sleep(0)


async def alert_races():
    """Keyword alerts post each milestone once whatever overlaps: a total dropped from memory while it is read, counts deleted while a message waits for its turn, the bot stopping, and a burst."""
    async with counting() as (_, db, conn):
        room = Alerted(db)
        await room.say(98)
        await room.say(1, "other")
        await room.settled()
        with mock.patch.object(AL, "MAX_KEPT", 1), mock.patch.object(AL, "TOTAL_SECONDS", -1.0):
            reading, go_on = asyncio.Event(), asyncio.Event()
            read = db.get_keyword_total

            async def slow(guild_id, keyword):
                if keyword == "k":
                    reading.set()
                    await go_on.wait()
                return await read(guild_id, keyword)

            room.alerts.totals[(GUILD, "k")] = (0.0, 98, db.counts_version(GUILD), 0)
            with mock.patch.object(db, "get_keyword_total", slow):
                await room.say()
                await reading.wait()
                await room.say(1, "other")
                await asyncio.sleep(0.01)
                await room.say()
                await asyncio.sleep(0.01)
                go_on.set()
                await room.settled()
        check(
            len(room.posted) == 1 and "**100**" in room.posted[0],
            f"a milestone passed while the total was dropped from memory is posted once ({len(room.posted)} posted)",
        )

    past = {8: ({(5, 2026, 11): [95, 95, 0, 0]}, {(5, "k", 2026, 11): 95})}
    async with counting() as (_, db, conn):
        room = Alerted(db)
        await room.say(3)
        await room.settled()
        await db.save_retroactive_results(GUILD, past, [8])
        await room.say()
        await room.settled()
        early = len(room.posted)
        await room.say()
        await room.settled()
        check(
            not early and len(room.posted) == 1 and "**100**" in room.posted[0],
            f"what /analyze_chat adds counts toward the milestone at once ({early}, {room.posted})",
        )
    async with counting() as (_, db, conn):
        room, read = Alerted(db), db.get_keyword_total

        async def analyzed_first(guild_id, keyword):
            await db.save_retroactive_results(GUILD, past, [8])
            return await read(guild_id, keyword)

        with mock.patch.object(db, "get_keyword_total", analyzed_first):
            await room.say(5)
            await room.settled()
        check(
            len(room.posted) == 1 and "**100**" in room.posted[0],
            f"a message heard just before keeps its alert ({room.posted})",
        )

    async with counting() as (_, db, conn):
        room = Alerted(db)
        # The class and not one error, whose traceback would hold on to everything the reads used.
        with mock.patch.object(db, "get_keyword_total", mock.AsyncMock(side_effect=OSError)):
            for number in range(20):
                await room.say(1, f"word{number}")
            await room.settled()
        kept = len(room.alerts.locks) + len(room.alerts.waiting) + len(room.alerts.totals)
        check(kept == 0, f"totals that couldn't be read leave nothing in memory ({kept})")

    async with counting() as (_, db, conn):
        room = Alerted(db, 5, alert_reaction="👍")
        reacting, go_on = asyncio.Event(), asyncio.Event()

        async def slow_reaction(_emoji):
            if not reacting.is_set():
                reacting.set()
                await go_on.wait()

        room.react = slow_reaction
        await room.say(5)
        await reacting.wait()
        await db.reset_counts(GUILD)
        await asyncio.sleep(0.005)
        await room.say(1)
        await asyncio.sleep(0.01)
        go_on.set()
        await room.settled()
        total = room.alerts.totals[(GUILD, "k")][1]
        check(
            total == 1 and not room.posted,
            f"counts deleted while a message waits for its turn aren't added to the new total ({total}, {len(room.posted)} posted)",
        )
        await room.say(4)
        await room.settled()
        check(
            len(room.posted) == 1 and "**5**" in room.posted[0], f"and the next milestone still comes ({room.posted})"
        )

    async with counting() as (_, db, conn):
        room = Alerted(db)
        await room.alerts.close()
        await room.say()
        check(
            not room.alerts.tasks and not room.alerts.waiting, "nothing heard after the alerts were stopped starts one"
        )

    async with counting() as (_, db, conn):
        room = Alerted(db, 10_000)
        go_on = asyncio.Event()
        read = db.get_keyword_total

        async def held_read(*args):
            await go_on.wait()
            return await read(*args)

        with mock.patch.object(db, "get_keyword_total", held_read):
            for _ in range(1000):
                await room.say()
            running = len(room.alerts.tasks)
            go_on.set()
            await room.settled()
        await room.say()
        await room.settled()
        total = room.alerts.totals[(GUILD, "k")][1]
        check(running <= 200, f"a burst in one server starts a limited number of alerts ({running} for 1,000 messages)")
        check(total == 1001, f"and the total stays right ({total} of 1001)")

    for number, reached in ((110, ["**100**", "**200**"]), (250, ["**100**", "**200**", "**300**"])):
        async with counting() as (_, db, conn):
            room = Alerted(db, alert_reaction="👍")
            await room.say(95)
            await room.settled()
            go_on = asyncio.Event()
            room.react = lambda _emoji, go_on=go_on: go_on.wait()
            for _ in range(number):
                await room.say()
            await asyncio.sleep(0)
            running = len(room.alerts.tasks)
            go_on.set()
            await room.settled()
            posted = [step for step in ("**100**", "**200**", "**300**", "**400**") if step in " ".join(room.posted)]
            check(
                posted == reached[: (95 + number) // 100] and len(room.posted) == len(posted) and running <= 100,
                f"{number} messages while Discord is slow post every milestone they pass, once ({posted}, {running} at once)",
            )
            left = len(room.alerts.queued) + len(room.alerts.waiting) + len(room.alerts.running)
            check(left == 0, f"and nothing of them stays in memory ({left})")

    async with counting() as (_, db, conn):
        room = Alerted(db, alert_reaction="👍")
        room.react = lambda _emoji: asyncio.Event().wait()
        for _ in range(150):
            await room.say()
        await room.alerts.close()
        await asyncio.sleep(0.01)
        left = len(room.alerts.tasks) + len(room.alerts.queued) + len(room.alerts.waiting)
        check(left == 0, f"and stopping the alerts drops the ones that wait ({left} left)")

    async with counting() as (_, db, conn):
        room = Alerted(db, 100_000, alert_reaction="👍")
        await room.say()
        await room.settled()
        go_on = asyncio.Event()
        room.react = lambda _emoji: go_on.wait()
        with mock.patch.object(AL, "MAX_QUEUED", 50):
            for _ in range(300):
                await room.say()
            queued = len(room.alerts.queued[GUILD])
            go_on.set()
            await room.settled()
        total = room.alerts.totals[(GUILD, "k")][1]
        check(queued == 50 and total == 301, f"past the most that may wait the total stays right ({queued}, {total})")


def permissions(**denied):
    return discord.Permissions(**{**dict.fromkeys(discord.Permissions.VALID_FLAGS, True), **denied})


async def alert_channels():
    """A keyword alert goes only where WordCounter can post, a failed reaction doesn't cost the post, and a channel that refuses it is left alone for a while."""

    def thread(**attributes):
        made = mock.MagicMock(spec=discord.Thread, id=5, **attributes)
        made.permissions_for = lambda _me: permissions(manage_threads=False)
        return made

    parentless = thread(locked=False)
    parentless.permissions_for = mock.Mock(side_effect=discord.ClientException("Parent channel not found"))
    unseen = mock.MagicMock(spec=discord.TextChannel, id=5)
    unseen.permissions_for = lambda _me: permissions(view_channel=False)
    for what, channel, posts in (
        ("a category", mock.MagicMock(spec=discord.CategoryChannel, id=5, permissions_for=lambda _: permissions()), 0),
        ("a forum", mock.MagicMock(spec=discord.ForumChannel, id=5, permissions_for=lambda _: permissions()), 0),
        ("a thread whose channel isn't in memory", parentless, 0),
        ("a locked thread", thread(locked=True), 0),
        ("an open thread", thread(locked=False), 1),
        ("a channel it can't see", unseen, 0),
        ("no channel, since it was deleted", None, 0),
    ):
        async with counting() as (_, db, conn):
            room = Alerted(db, 5, alert_channel_id=5, alert_reaction="👍")
            room.guild.get_channel_or_thread = lambda _id, channel=channel: channel
            if hasattr(channel, "send"):
                channel.send = room._send
            with mock.patch.object(AL.log, "warning") as warned:
                await room.say(5)
                await room.settled()
            check(
                len(room.posted) == posts and not warned.called,
                f"an alert set to {what} posts {len(room.posted)} times and fails {warned.call_count}",
            )

    async with counting() as (_, db, conn):
        room = Alerted(db, 5, alert_mode="bogus")
        await room.say(5)
        await room.settled()
        check(not room.posted, f"an alert of a kind nobody knows posts nothing ({len(room.posted)} posted)")

    async with counting() as (_, db, conn):
        room = Alerted(db, 5, alert_reaction="👍")
        room.guild.me = None
        with mock.patch.object(AL.log, "warning") as warned:
            await room.say(5)
            await room.settled()
        check(
            not room.posted and not warned.called and room.alerts.totals[(GUILD, "k")][1] == 5,
            f"without a member of its own in the server it posts nothing and keeps the total ({warned.call_count} failures)",
        )

    for error in (TimeoutError(), aiohttp.ClientConnectionError(), refusal(discord.Forbidden, 403)):
        async with counting() as (_, db, conn):
            room = Alerted(db, 5, alert_reaction="👍")
            room.react = mock.AsyncMock(side_effect=error)
            await room.say(5)
            await room.settled()
            check(len(room.posted) == 1, f"a reaction that ends with {type(error).__name__} doesn't cost the milestone")

    for error, tries in (
        (refusal(discord.Forbidden, 403), 1),
        (refusal(discord.NotFound, 404), 1),
        (refusal(discord.HTTPException, 400), 1),
        (TimeoutError(), 6),
    ):
        async with counting() as (_, db, conn):
            room = Alerted(db, 5)
            room.channel.send = mock.AsyncMock(side_effect=error)
            with mock.patch.object(AL.log, "warning") as warned:
                for _ in range(6):
                    await room.say(5)
                    await room.settled()
            check(
                room.channel.send.await_count == tries
                and warned.call_count == tries
                and all(call.kwargs.get("exc_info") is error for call in warned.call_args_list),
                f"6 milestones in a channel that answers {type(error).__name__} are tried {room.channel.send.await_count} times and logged {warned.call_count}, with the error",
            )
            again = mock.AsyncMock()
            room.channel.send = again
            with mock.patch.object(resilience, "clock", lambda: time.monotonic() + 7200):
                await room.say(5)
                await room.settled()
            check(again.await_count == 1, "and later it is tried again")


async def events_in_turn():
    """What happens to one message is counted in the order it happened, however long each step's reads take, and other messages don't wait for it."""
    longer = "one two three four five"
    for name, held_step in (("follow_edits", "get_kept_history"), (None, "get_guild_tracking_config")):
        async with counting(**({} if name else {"follow_edits": False})) as (counter, db, conn):
            # Following edits, the member has no other words: a change that comes too late then stays on top of zero.
            others = 0 if name else 10
            if others:
                await counter.on_message(message("a b c d e f g h i j"))
                await asyncio.sleep(0.003)
            sent = message("one")
            await counter.on_message(sent)
            with held(db, held_step) as (reached, go_on):
                edit = asyncio.create_task(counter.on_message_edit(sent, edited(sent, longer)))
                await reached.wait()
                delete = asyncio.create_task(counter.on_message_delete(edited(sent, longer)))
                await asyncio.sleep(0.01)
                async with asyncio.timeout(1):
                    await counter.on_message(message("k l", author=8))
                go_on.set()
                await asyncio.gather(edit, delete)
            await db.flush_activity()
            check(
                words(conn) == others and not counter.counted_as,
                f"a message edited and deleted at once leaves the member's other words (follow edits {bool(name)}: {words(conn)} of {others}, {len(counter.counted_as)} kept)",
            )

    async with counting() as (counter, db, conn):
        await db.get_rules(GUILD)
        with held(db, "get_guild_tracking_config") as (reached, go_on):
            sent = message("one two")
            new = asyncio.create_task(counter.on_message(sent))
            await reached.wait()
            delete = asyncio.create_task(counter.on_message_delete(sent))
            await asyncio.sleep(0.01)
            go_on.set()
            await asyncio.gather(new, delete)
        await db.flush_activity()
        check(words(conn) == 0, f"a message deleted while it is being counted leaves nothing ({words(conn)} words)")
        check(not counter.turns, "and nothing is kept for a message that is done")


async def keyword_months():
    """A message that counts only for a keyword is in its month and channel on the member's pages, the same whether it was counted live or by an analysis."""
    found = {}
    for way in ("live", "analyzed"):
        async with counting() as (_, db, conn):
            if way == "live":
                await db.queue_activity(GUILD, 7, 5, 2026, 11, keywords={"k": 3})
                await db.queue_activity(GUILD, 7, 5, 2026, 12, words=4, messages=1)
                await db.queue_activity(GUILD, 7, 6, 2026, 12, keywords={"k": 2})
                await db.flush_activity()
            else:
                await db.save_retroactive_results(
                    GUILD,
                    {
                        7: (
                            {(5, 2026, 11): [0, 0, 0, 0], (5, 2026, 12): [4, 1, 0, 0], (6, 2026, 12): [0, 0, 0, 0]},
                            {(5, "k", 2026, 11): 3, (6, "k", 2026, 12): 2},
                        )
                    },
                    [7],
                )
            months = await db.get_user_monthly_breakdown(GUILD, 7)
            found[way] = [
                (
                    entry["month"],
                    entry["words"],
                    entry["keywords"],
                    {channel: (data["words"], data["keywords"]) for channel, data in entry["channels"].items()},
                )
                for entry in months
            ]
            rows = conn.execute("SELECT COUNT(*) FROM monthly_user_stats").fetchone()[0]
            check(rows == 1, f"a month with only keywords writes no row of zeros ({way}, {rows} rows)")
    want = [(12, 4, {"k": 2}, {5: (4, {}), 6: (0, {"k": 2})}), (11, 0, {"k": 3}, {5: (0, {"k": 3})})]
    for way, months in found.items():
        check(months == want, f"a keyword counted where nothing else is has its month and channel ({way}: {months})")


async def tracking_periods():
    """A server has one open tracking period while it counts and none while it doesn't, also when its tracking changes while start-up opens the missing ones, or twice in a millisecond."""

    def periods(conn):
        return conn.execute("SELECT started, ended FROM tracking_periods ORDER BY started").fetchall()

    joined = ago(86400)
    for change, still_open in (("disable_server_tracking", 0), ("enable_whole_server", 1)):
        async with counting() as (_, db, conn):
            conn.execute("DELETE FROM tracking_periods")
            # A second connection of the same pool, so the change can run beside start-up's block.
            other = D.WordCounterDatabase(None)
            other.pool, other.db_session = db.pool, type(db.db_session)(other, conn)
            other._guild_locks, other._flush_lock = db._guild_locks, db._flush_lock
            with held(SqliteSession, "executemany") as (reached, go_on):
                opening = asyncio.create_task(db.ensure_tracking_periods({GUILD: joined, GUILD + 1: joined}))
                await reached.wait()
                changing = asyncio.create_task(getattr(other, change)(GUILD))
                await asyncio.sleep(0.05)
                go_on.set()
                await asyncio.gather(opening, changing)
            found = periods(conn)
            check(
                sum(ended is None for _, ended in found) == still_open,
                f"{change} while start-up opens the period leaves {still_open} open ({found})",
            )
            if still_open:
                check(found == [(joined, None)], "and the period starts when the bot joined")

    async with counting() as (_, db, conn):
        moment = ago(10)
        with mock.patch.object(D, "now_snowflake", lambda: moment):
            await db.disable_server_tracking(GUILD)
            await db.enable_whole_server(GUILD)
            await db.disable_server_tracking(GUILD)
            await db.enable_whole_server(GUILD)
        found = periods(conn)
        check(
            [started for started, ended in found if ended is None] == [moment],
            f"tracking switched off and on in one millisecond has an open period ({found})",
        )


async def channel_changes():
    """A message from a channel that wasn't counted when it was sent takes nothing out of the counts once the channel is, and one that was counted still does."""
    whole, picked = [(1,)], [(10,)]
    for name, watched, ignored, change in (
        ("a channel added to the tracked ones", picked, (), lambda db: db.add_watched_channels(GUILD, [20])),
        ("a channel no longer ignored", whole, (20,), lambda db: db.remove_ignored_channels(GUILD, [20])),
        ("an ignore list that was cleared", whole, (20,), lambda db: db.clear_ignored_channels(GUILD)),
        ("a switch to the whole server", picked, (), lambda db: db.enable_whole_server(GUILD)),
    ):
        async with counting() as (counter, db, conn):
            conn.execute("DELETE FROM channels")
            conn.executemany(f"INSERT INTO channels (guild_id, channel_id) VALUES ({GUILD}, ?)", watched)
            conn.executemany(
                f"INSERT INTO `ignore` (guild_id, channel_id) VALUES ({GUILD}, ?)", [(i,) for i in ignored]
            )
            db.forget_kept()
            guild = SimpleNamespace(id=GUILD, get_channel=lambda _: None)
            with mock.patch.object(CT, "place_of", components.place_of):
                before = message("one two three four five", channel=20)
                counted = message("one two three", channel=10)
                before.guild = counted.guild = guild
                await counter.on_message(before)
                await counter.on_message(counted)
                await asyncio.sleep(0.005)
                await change(db)
                await asyncio.sleep(0.005)
                await counter.on_message_delete(before)
                await db.flush_activity()
                check(words(conn) == 3, f"{name}: deleting an older message there takes nothing out ({words(conn)})")
                after = message("one two", channel=20)
                after.guild = guild
                await counter.on_message(after)
                await db.flush_activity()
                check(words(conn) == 5, f"{name}: a new message there counts ({words(conn)})")
                await counter.on_message_delete(after)
                await db.flush_activity()
                check(words(conn) == 3, f"{name}: and deleting that one takes its words out ({words(conn)})")

    guild = SimpleNamespace(id=GUILD, get_channel=lambda _: None)

    async def picked_again(db):
        await db.disable_server_tracking(GUILD)
        await asyncio.sleep(0.005)
        await db.add_watched_channels(GUILD, [10, 20])

    async def cleared_and_picked(db):
        await db.clear_watched_channels(GUILD)
        await asyncio.sleep(0.005)
        await db.add_watched_channels(GUILD, [10, 20])

    for name, change in (
        ("tracking turned off and on with more channels", picked_again),
        ("a list of channels that was cleared and picked again", cleared_and_picked),
        ("a channel that has nothing to do with it", lambda db: db.add_watched_channels(GUILD, [30])),
    ):
        async with counting() as (counter, db, conn):
            await db.add_keywords(GUILD, ["bruh"], "everywhere")
            conn.execute("UPDATE keyword SET rules_at = 0")
            conn.execute("DELETE FROM channels")
            conn.execute(f"INSERT INTO channels (guild_id, channel_id) VALUES ({GUILD}, 10)")
            db.forget_kept()
            with mock.patch.object(CT, "place_of", components.place_of):
                uncounted, followed = message("a b c bruh", channel=20), message("one two three bruh", channel=10)
                followed.id += 1
                other = message("d e f g h bruh", channel=10)
                other.id += 2
                for one in (uncounted, followed, other):
                    one.guild = guild
                    await counter.on_message(one)
                await asyncio.sleep(0.005)
                await change(db)
                await asyncio.sleep(0.005)
                found = []
                for step in (
                    lambda: counter.on_message_edit(uncounted, edited(uncounted, "bruh bruh")),
                    lambda: counter.on_message_delete(edited(uncounted, "bruh bruh")),
                    lambda: counter.on_message_delete(followed),
                ):
                    await step()
                    await db.flush_activity()
                    found.append((words(conn), keywords_of(conn)))
                check(
                    found == [(10, 4), (10, 2), (6, 1)],
                    f"{name}: an older message changes just what it was counted for ({found})",
                )


async def never_counted():
    """A message whose counts never reached the tables, or were deleted from them, changes nothing when it is edited or deleted later, unless an analysis has counted it since."""

    async def outage(counter, db, sent):
        with mock.patch.object(db, "get_guild_tracking_config", mock.AsyncMock(side_effect=OSError)):
            with contextlib.suppress(OSError):
                await counter.on_message(sent)

    async def dropped(counter, db, sent):
        with mock.patch.object(D, "ACTIVITY_LIMIT", 0), mock.patch.object(D.log, "error"):
            await counter.on_message(sent)

    async def no_thread(counter, db, sent):
        with mock.patch.object(CT, "find_channel", mock.AsyncMock(return_value=False)):
            await counter.on_message(sent)

    async def member_deleted(counter, db, sent):
        await counter.on_message(sent)
        counter.bot.cached_messages.append(sent)
        await stored_data.delete(counter.bot, 7, "user")

    async def analyzed(db):
        await db.reset_counts(GUILD)
        await asyncio.sleep(0.005)
        await db.save_retroactive_results(GUILD, {7: ({(5, 2026, 12): [13, 2, 0, 0]}, {})}, [7])

    for name, arrives in (
        ("sent in an outage", outage),
        ("dropped because too many counts waited", dropped),
        ("in a thread that couldn't be looked up", no_thread),
        ("of a member whose data was deleted", member_deleted),
    ):
        for later, want in ((False, 10), (True, 11)):
            async with counting() as (counter, db, conn):
                counter.bot.cogs = {"Counter": counter}
                # The rules are read beforehand: SQLite has one connection here.
                await db.get_rules(GUILD)
                sent = message("one two three")
                with mock.patch.object(counter.alerts, "heard") as heard:
                    sent.content = "one two three"
                    await arrives(counter, db, sent)
                await asyncio.sleep(0.005)
                await counter.on_message(message("a b c d e f g h i j"))
                await db.flush_activity()
                if later:
                    await analyzed(db)
                await counter.on_message_edit(sent, edited(sent, "one"))
                await db.flush_activity()
                after = words(conn)
                await counter.on_message_delete(edited(sent, "one"))
                await db.flush_activity()
                check(
                    (after, words(conn)) == (want, 10) and not heard.called,
                    f"a message {name}{', counted by an analysis since' if later else ''}, edited and deleted leaves the others' counts ({after} and {words(conn)} words)",
                )

    # A message dropped for want of room gets no alert, since its milestone would name a total nobody can find.
    async with counting() as (counter, db, conn):
        await db.add_keywords(GUILD, ["bruh"])
        await db.save_keyword_rule(GUILD, R.KeywordRule("bruh", alert_mode="milestone", alert_step=1))
        await asyncio.sleep(0.003)
        await db.get_rules(GUILD)
        with mock.patch.object(counter.alerts, "heard") as heard:
            await dropped(counter, db, message("bruh"))
            check(not heard.called, "a keyword in a message that couldn't be counted starts no alert")
            await counter.on_message(message("bruh"))
            check(heard.called, "and one that was counted does")

    async with counting() as (counter, db, conn):
        counter.bot.cogs = {"Counter": counter}
        for key in ((GUILD, "k"), (2, "k")):
            counter.alerts.totals[key], counter.alerts.last_reply[key] = (0.0, 1, (0, 0)), 0.0
        await stored_data.delete(counter.bot, GUILD, "server")
        kept = [*counter.alerts.totals, *counter.alerts.last_reply]
        check(kept == [(2, "k")] * 2, f"a deleted server's keyword totals leave the memory, and no other's do ({kept})")

    with mock.patch.object(CT, "MAX_LEFT_OUT", 3):
        async with counting() as (counter, db, conn):
            await db.disable_server_tracking(GUILD)
            for number in range(5):
                await counter.on_message(message("one", message_id=number + 1))
            check(list(counter.left_out) == [3, 4, 5], f"only the newest are kept ({list(counter.left_out)})")


async def edits_before_an_analysis():
    """While a server doesn't follow edits, a delete takes out the text that was counted: the first one live, and for a message an analysis counted since, the one it had then."""
    ten = "a b c d e f g h i j"
    for texts, after in (
        ((ten, "one"), 1),
        ((ten, "one"), 0),
        ((ten, "one two", "one"), 1),
        ((ten, "one two", "one"), 2),
    ):
        async with counting(follow_edits=False) as (counter, db, conn):
            sent = message(texts[0])
            await counter.on_message(sent)
            await asyncio.sleep(0.005)

            async def analyze(text, db=db):
                await db.reset_counts(GUILD)
                await asyncio.sleep(0.005)
                await db.save_retroactive_results(
                    GUILD, {7: ({(5, 2026, 12): [20 + len(text.split()), 2, 0, 0]}, {})}, [7]
                )
                await asyncio.sleep(0.005)

            for number, text in enumerate(texts):
                if number:
                    await counter.on_message_edit(edited(sent, texts[number - 1]), edited(sent, text))
                    await asyncio.sleep(0.005)
                if number == after:
                    await analyze(text)
            await counter.on_message_delete(edited(sent, texts[-1]))
            await db.flush_activity()
            check(
                words(conn) == 20 and not counter.counted_as,
                f"a message edited {len(texts) - 1} times and counted by an analysis after {after} of them takes out what that counted ({words(conn)} of 20)",
            )

    # Sent where only its keyword counted: that is all a delete takes out, also of the text it had before an edit.
    async with counting(follow_edits=False) as (counter, db, conn):
        await db.add_keywords(GUILD, ["bruh"], "everywhere")
        conn.execute("UPDATE keyword SET rules_at = 0")
        db.forget_kept()
        with mock.patch.object(CT, "place_of", components.place_of):
            await db.add_ignored_channels(GUILD, [20])
            sent, other = message("a b bruh", channel=20), message("a b c d bruh")
            other.id += 1
            sent.guild = other.guild = SimpleNamespace(id=GUILD, get_channel=lambda _: None)
            await counter.on_message(sent)
            await counter.on_message(other)
            await db.remove_ignored_channels(GUILD, [20])
            await counter.on_message_edit(sent, edited(sent, "x"))
            await counter.on_message_delete(edited(sent, "x"))
        await db.flush_activity()
        found = words(conn), keywords_of(conn)
        check(found == (5, 1), f"one that counted only for a keyword takes out only that after an edit ({found})")

    async with counting(follow_edits=False) as (counter, db, conn):
        sent = message(ten)
        await counter.on_message(sent)
        for number in range(100):
            await counter.on_message_edit(edited(sent, ten if not number else "x"), edited(sent, "x" * (number + 2)))
        kept = len(counter.counted_as[sent.id])
        await counter.on_message_delete(edited(sent, "x"))
        await db.flush_activity()
        check(kept <= 20 and words(conn) == 0, f"a message edited 100 times keeps {kept} of its texts' counts")


async def dated_under_the_lock():
    """A preset dates the keywords it changes once it holds the server's lock, so a message counted by the old rules while it waited is older than the change."""
    async with counting() as (counter, db, conn):
        await db.add_keywords(GUILD, ["bruh"])
        name = next(name for name, preset in R.PRESETS.items() if preset[3] not in (None, "follow"))
        async with db._guild_lock(GUILD):
            applied = asyncio.create_task(db.apply_preset(GUILD, name))
            await asyncio.sleep(0.005)
            sent = message("bruh")
            await asyncio.sleep(0.005)
            waited = not applied.done()
        await applied
        rules = await db.get_rules(GUILD)
        check(
            waited and rules.keyword("bruh").rules_at > sent.id and rules.settings.rules_at > sent.id,
            "a preset's changes are dated when they are written, not when it began to wait",
        )


async def unknown_threads():
    """A message in a thread discord.py doesn't hold is counted by its parent channel's rules, and left out while Discord doesn't say which channel that is."""
    parent, thread_id = 20, 55
    for name, answer, ignored, settings, want in (
        ("a thread of a counted channel", "thread", (), {}, {parent: 3}),
        ("a thread of an ignored channel", "thread", (parent,), {}, {}),
        ("a thread where threads aren't counted", "thread", (), {"count_threads": False}, {}),
        ("a thread Discord doesn't show", refusal(discord.Forbidden, 403), (), {}, {}),
        ("a thread asked about in an outage", aiohttp.ClientConnectionError(), (), {}, {}),
    ):
        components.looked_up.clear()
        async with counting(**settings) as (counter, db, conn):
            if ignored:
                await db.add_ignored_channels(GUILD, ignored)
            thread = mock.Mock(spec=discord.Thread, id=thread_id, parent_id=parent, parent=None)

            async def fetched(_):
                await asyncio.sleep(0)
                return thread

            guild = SimpleNamespace(
                id=GUILD,
                get_channel=lambda _: None,
                get_channel_or_thread=lambda _: None,
                fetch_channel=mock.AsyncMock(side_effect=fetched if answer == "thread" else answer),
            )
            sent = [message(text) for text in ("one", "two", "three")]
            for number, one in enumerate(sent):
                one.id += number
                one.guild, one.channel = guild, discord.PartialMessageable(state=None, id=thread_id, guild_id=GUILD)
            with mock.patch.object(CT, "place_of", components.place_of):
                await asyncio.gather(*(counter.on_message(one) for one in sent))
                await db.flush_activity()
                found = dict(conn.execute("SELECT channel_id, SUM(words) FROM monthly_user_stats GROUP BY channel_id"))
                check(found == want, f"{name}: the words are counted under {want or 'nothing'} ({found})")
                check(guild.fetch_channel.await_count == 1, f"{name}: a burst asks Discord once")
                await counter.on_message_delete(sent[0])
                await db.flush_activity()
                left = words(conn)
                check(left == max(0, sum(want.values()) - 1), f"{name}: a delete takes out what was counted ({left})")

    # The swear jar's own rules go by the parent channel too.
    for rule, listens in (({}, True), ({parent: "exclude"}, False)):
        components.looked_up.clear()
        guild = SimpleNamespace(
            id=GUILD,
            get_channel=lambda _: None,
            get_channel_or_thread=lambda _: None,
            fetch_channel=mock.AsyncMock(return_value=mock.Mock(spec=discord.Thread, id=thread_id, parent_id=parent)),
        )
        jar = SJ.SwearJar(SimpleNamespace(blacklisted=set(), tree=SimpleNamespace(add_command=lambda _: None)))
        state = SJ.JarState({"skip_age_restricted": False}, object(), rule, {1}, set())
        for act in (jar.on_message, lambda one: jar.on_message_edit(message("one"), one)):
            one = message("a swear")
            one.guild, one.channel = guild, discord.PartialMessageable(state=None, id=thread_id, guild_id=GUILD)
            with (
                mock.patch.object(jar, "state", mock.AsyncMock(return_value=state)),
                mock.patch.object(jar, "_fine", mock.AsyncMock()) as fine,
                mock.patch.object(SJ, "_find_swears", mock.AsyncMock(return_value=[1])),
            ):
                await act(one)
            under = [call.args[1] for call in fine.await_args_list]
            check(
                under == ([parent] if listens else []),
                f"the swear jar in such a thread goes by its channel's rule ({rule or 'none'}: fined under {under})",
            )


async def what_discord_posts_for_a_member():
    """A poll's results and the message a thread was started from are posted by Discord under a member's name, so they aren't counted as messages of theirs. A forwarded message is one they sent, without words of their own."""
    async with counting() as (counter, db, conn):
        for kind in ("poll_result", "thread_starter_message"):
            posted = message("")
            posted.type = discord.MessageType[kind]
            await counter.on_message(posted)
            await db.flush_activity()
            found = conn.execute("SELECT COUNT(*) FROM daily_counts").fetchone()[0]
            check(found == 0, f"a message of the type {kind} isn't counted ({found})")
        conn.execute("DELETE FROM daily_counts")
        forwarded = message("")
        forwarded.type = discord.MessageType.default
        forwarded.message_snapshots = [SimpleNamespace(content="someone else's words", attachments=[1], stickers=[])]
        await counter.on_message(forwarded)
        await db.flush_activity()
        found = [tuple(row) for row in conn.execute("SELECT metric, count FROM daily_counts WHERE count > 0")]
        check(
            found == [("messages", 1)],
            f"a forwarded message is one message, without the words and files in it ({found})",
        )


def said(call):
    """All the text of the view a call sent."""
    return "\n".join(item.content for item in call.kwargs["view"].walk_children() if hasattr(item, "content"))


def asked_in(guild, user=None):
    """An interaction in `guild` that Discord takes one first answer to."""
    done = []
    response = mock.Mock(is_done=lambda: bool(done))
    response.defer = mock.AsyncMock(side_effect=lambda **_: done.append(True))
    response.send_message = mock.AsyncMock(side_effect=lambda **_: done.append(True))
    return SimpleNamespace(
        guild_id=GUILD,
        guild=guild,
        user=user or SimpleNamespace(id=7),
        channel=None,
        app_permissions=discord.Permissions(attach_files=True),
        response=response,
        followup=SimpleNamespace(send=mock.AsyncMock()),
        delete_original_response=mock.AsyncMock(),
        extras={},
    )


async def stats_in_time():
    """/stats user answers before Discord's 3 seconds are over whatever the database does, also about a bot, while the bot is starting and in a server that isn't in memory."""
    guild = SimpleNamespace(id=GUILD, name="Lab")
    other_bot, itself = (SimpleNamespace(id=who, bot=True, mention=f"<@{who}>") for who in (555, 999))
    async with counting() as (counter, db, conn):
        asked = asked_in(guild)
        with held(db, "get_rules") as (_, go_on), mock.patch.object(components, "RULES_WAIT", 0.02):
            showing = asyncio.create_task(counter._send_user_stats(asked, other_bot))
            await asyncio.sleep(0.2)
            check(asked.response.defer.await_count == 1, "a slow database doesn't keep an answer about a bot waiting")
            go_on.set()
            await showing
        texts = [said(call) for call in asked.followup.send.await_args_list]
        check(any("Bots don't have stats." in text for text in texts), f"which then says bots have none ({texts})")

        for name, user, place, starting, want in (
            ("while the bot is starting", other_bot, guild, True, "Bots don't have stats."),
            ("about WordCounter itself", itself, guild, False, "Bots don't have stats."),
            (
                "in a server that isn't in memory",
                SimpleNamespace(id=7, bot=False),
                None,
                False,
                "only works in a server",
            ),
        ):
            asked = asked_in(place)
            with mock.patch.object(counter.bot, "user", None if starting else counter.bot.user):
                try:
                    await counter._send_user_stats(asked, user)
                    calls = asked.response.send_message.await_args_list + asked.followup.send.await_args_list
                    text = "".join(map(said, calls))
                except AttributeError as error:
                    text = repr(error)
            check(want in text, f"/stats user {name} gets an answer ({text[:80]})")


def month_of(channels, **more):
    totals = {name: sum(data[name] for data in channels.values()) for name in ("words", "messages")}
    return {"year": 2026, "month": 12, "attachments": 0, "emojis": 0, "channels": channels, **totals, **more}


def page_text(pages, month):
    return "\n".join(item.content for item in pages.format_page(month).walk_children() if hasattr(item, "content"))


async def private_channels():
    """/stats user names a channel, with its numbers and keywords, only to those who can see it: everyone in the server for a public answer, the person who asked for a private one. The rest is one line without keywords."""
    opened, staff, hers, deleted = 10, 20, 30, 40
    guild = SimpleNamespace(id=GUILD, name="Lab")
    guild.default_role = SimpleNamespace(id=GUILD, guild=guild)
    asking = SimpleNamespace(id=7, guild=guild)

    def channel(number, *seen_by):
        return SimpleNamespace(
            id=number,
            guild=guild,
            name=str(number),
            permissions_for=lambda who: discord.Permissions(view_channel=who in seen_by),
        )

    channels = {
        opened: channel(opened, guild.default_role, asking),
        staff: channel(staff),
        hers: channel(hers, asking),
    }
    guild.get_channel = guild.get_channel_or_thread = channels.get
    month = month_of(
        {
            number: {"words": number, "messages": 1, "attachments": 0, "emojis": 0, "keywords": {f"word{number}": 2}}
            for number in (opened, staff, hers, deleted)
        },
        # "early" is from before the months were kept, so no channel says where it was said.
        keywords={**{f"word{number}": 2 for number in (opened, staff, hers, deleted)}, "early": 1},
    )
    member = SimpleNamespace(id=8, mention="<@8>", display_name="Ann")
    said = list(month["keywords"].items())
    for private, shown, rest in ((False, {opened}, "90 words"), (True, {opened, hers}, "60 words")):
        pages = CT.UserStatsPaginator(
            guild, member, asking.id, (100, 4, 0, 0, said), [month], viewer=asking if private else None
        )
        named = " · ".join([*(f"`word{number}` 2" for number in sorted(shown)), "`early` 1"])
        lines = [line.split("Keywords: ")[-1] for line in page_text(pages, month).split("\n") if "`early`" in line]
        check(
            lines == [f"{named} · and {4 - len(shown)} more"] * 2,
            f"and names only the keywords said there, or nobody knows where, in the totals ({lines})",
        )
        text = page_text(pages, month)
        found = {
            number for number in (opened, staff, hers, deleted) if f"<#{number}>" in text or f"`word{number}`" in text
        }
        way = "private" if private else "public"
        check(found == shown, f"a {way} answer has only the channels its readers can see ({found})")
        check(f"Other channels: {rest}" in text, f"and adds the others up on one line of a {way} answer")
        check("**100** words" in text, "and the totals stay whole")

    # Said in a hidden channel one month and in an open one the other: named except in the first.
    counts = {"words": 1, "messages": 1, "attachments": 0, "emojis": 0, "keywords": {"k": 2}}
    behind, before = month_of({staff: counts}, keywords={"k": 2}), month_of({opened: counts}, keywords={"k": 2})
    pages = CT.UserStatsPaginator(guild, member, asking.id, (2, 2, 0, 0, [("k", 4)]), [behind, before])
    found = [
        [
            line.split("Keywords: ")[-1]
            for line in page_text(pages, month).split("\n")
            if "`k`" in line or "only" in line
        ]
        for month in (behind, before)
    ]
    check(
        found == [["`k` 4", "1 said only in other channels"], ["`k` 4", "`k` 2", "`k` 2"]],
        f"a month doesn't name a keyword that only its hidden channels had ({found})",
    )

    seen = []
    async with counting() as (counter, db, conn):
        for wanted in (True, False):
            asked = asked_in(guild, asking)
            with (
                mock.patch.object(
                    db, "get_user_stats_with_monthly", mock.AsyncMock(return_value=((1, 1, 0, 0, []), [], (0, {})))
                ),
                mock.patch.object(
                    CT, "UserStatsPaginator", side_effect=lambda *_, viewer: seen.append(viewer) or mock.AsyncMock()
                ),
                mock.patch.multiple(
                    CT.cards, avatar=mock.AsyncMock(), stats_card=mock.Mock(), picture_file=mock.Mock()
                ),
            ):
                await counter._send_user_stats(asked, SimpleNamespace(id=8, bot=False, display_name="Ann"), wanted)
    check(seen == [asking, None], "the answer's own privacy decides who its readers are")

    # A keyword taken off the list keeps its counts, and /stats user doesn't name it.
    shown = []
    async with counting() as (counter, db, conn):
        await db.add_keywords(GUILD, ["Kept", "gone"])
        await db.apply_activity(GUILD, 8, opened, 2026, 12, words=5, messages=1, keywords={"Kept": 2, "gone": 3})
        await db.flush_activity()
        for step in ("both listed", "one removed"):
            if step == "one removed":
                await db.remove_keywords(GUILD, ["gone"])
            with (
                mock.patch.object(
                    CT, "UserStatsPaginator", side_effect=lambda *args, **_: shown.append(args[3:5]) or mock.AsyncMock()
                ),
                mock.patch.multiple(
                    CT.cards, avatar=mock.AsyncMock(), stats_card=mock.Mock(), picture_file=mock.Mock()
                ),
            ):
                await counter._send_user_stats(
                    asked_in(guild, asking), SimpleNamespace(id=8, bot=False, display_name="Ann"), True
                )
    said = [
        (dict(overall[4]), months[0]["keywords"], months[0]["channels"][opened]["keywords"], overall[0])
        for overall, months in shown
    ]
    both, left = {"Kept": 2, "gone": 3}, {"Kept": 2}
    check(
        said == [(both, both, both, 5), (left, left, left, 5)],
        f"/stats user names only the keywords on the list, and the words stay whole ({said})",
    )


async def full_pages():
    """A /stats user page keeps the month and the channels however many keywords there are, and says what a member without words has instead."""
    guild = SimpleNamespace(id=GUILD, name="Lab")
    guild.default_role = SimpleNamespace(id=GUILD, guild=guild)
    guild.get_channel_or_thread = lambda number: SimpleNamespace(
        id=number, guild=guild, name=str(number), permissions_for=lambda _: discord.Permissions(view_channel=True)
    )
    member = SimpleNamespace(id=8, mention="<@8>", display_name="Ann")

    def data(**counts):
        return {"words": 0, "messages": 0, "attachments": 0, "emojis": 0, "keywords": {}, **counts}

    for length in (8, 60):
        keywords = {f"{number:03}".ljust(length, "k"): number for number in range(1, 251)}
        channels = {number: data(words=number, messages=1, keywords=keywords) for number in range(1, 41)}
        month = month_of(channels, keywords=keywords)
        pages = CT.UserStatsPaginator(guild, member, 7, (9000, 40, 0, 0, list(keywords.items())), [month])
        text = page_text(pages, month)
        check(
            all(part in text for part in ("December 2026", "Channels in", "<#40>", "Month 1 of 1"))
            and len(text) <= components.TEXT_BUDGET,
            f"250 keywords of {length} letters leave the month and its channels on the page ({len(text)} characters)",
        )
        check(text.count("`250k") >= 3 and "`001k" not in text, "with the most said keywords first")
        named = text.count("<#")
        check(
            named and f"…and {40 - named} more channel(s)" in text,
            f"and the number of channels left out is right ({named} of 40 shown)",
        )
        in_all = text.split("Keywords**\n")[1].split("\n")[0]
        left = 250 - in_all.count("`") // 2
        check(f"and {left} more" in in_all, f"and so is the number of keywords left out ({in_all[-30:]})")

    voice = (54000, {(2026, 12): 54000})
    for name, overall, month, spoken, headline, option in (
        ("words", (5, 0, 0, 0, []), month_of({1: data(words=5)}), None, "**5** words", "5 words"),
        ("only messages", (0, 2, 0, 0, []), month_of({1: data(messages=2)}), None, "**2** messages", "2 messages"),
        ("only voice time", (0, 0, 0, 0, []), month_of({}), voice, "**15h 00m** in voice", "15h 00m in voice"),
        ("only keywords", (0, 0, 0, 0, [("k", 3)]), month_of({}, keywords={"k": 3}), None, "stats", "3 keyword uses"),
        ("only attachments", (0, 0, 4, 0, []), month_of({}, attachments=4), None, "stats", "4 attachments"),
    ):
        pages = CT.UserStatsPaginator(guild, member, 7, overall, [month, month], spoken or (0, {}))
        first = page_text(pages, month).split("\n### ")[0].split("All time")[0]
        select = pages.extra_rows()[0].children[0]
        said_there = select.options[0].description
        check(headline in first and " **0**" not in first, f"a member with {name} is introduced by that ({first!r})")
        check(said_there == option, f"and so is their month in the menu ({said_there})")

    order = month_of({1: data(messages=1), 2: data(messages=9), 3: data(attachments=1), 4: data(keywords={"k": 1})})
    pages = CT.UserStatsPaginator(guild, member, 7, (0, 10, 1, 0, []), [order])
    found = [int(line[2 : line.index(">")]) for line in page_text(pages, order).split("\n") if line.startswith("<#")]
    check(found == [2, 1, 3, 4], f"without words the channels go by what was counted there ({found})")


@contextlib.contextmanager
def blocks(db):
    """Notes every block the database is asked for, each one a borrowed connection with its round trips."""
    asked, real = [], type(db.db_session).__aenter__

    async def noted(block):
        asked.append(1)
        return await real(block)

    with mock.patch.object(type(db.db_session), "__aenter__", noted):
        yield asked


async def cheap_events():
    """An edit, a delete or a message costs no more than it has to: what a server's changes decide is read once and kept until it changes, and nothing is worked out twice or for nothing."""
    async with counting() as (counter, db, conn):
        await counter.on_message(message("one", author=8))
        await counter.on_message(message("one", author=8))
        with blocks(db) as asked:
            for number in range(5):
                sent = message("one two", author=10 + number)
                await counter.on_message(sent)
                await counter.on_message_edit(sent, edited(sent, "one two three"))
                await counter.on_message_delete(edited(sent, "one two three"))
        check(
            len(asked) <= 1, f"five messages, edited and deleted, read the server's history once ({len(asked)} reads)"
        )

        # What is kept is dropped with each change that decides whether a message was counted.
        old = message("one two three")
        await counter.on_message(old)
        await asyncio.sleep(0.005)
        await db.reset_counts(GUILD, 7)
        await asyncio.sleep(0.005)
        await counter.on_message(message("one two three four"))
        await counter.on_message_delete(old)
        await db.flush_activity()
        check(words(conn) == 4, f"a reset is seen by the next delete ({words(conn)} of 4 words)")
        await db.disable_server_tracking(GUILD)
        await asyncio.sleep(0.005)
        while_off = message("one two")
        await counter.on_message(while_off)
        await asyncio.sleep(0.005)
        await db.enable_whole_server(GUILD)
        await counter.on_message_delete(while_off)
        await db.flush_activity()
        check(words(conn) == 4, f"and so is tracking that was off for a while ({words(conn)} of 4 words)")

        db.forget_kept()
        with blocks(db) as asked:
            await counter.on_message(message("one"))
        check(len(asked) == 1, f"the tracking settings and the rules are read together ({len(asked)} reads)")

    async with counting() as (_, db, conn):
        # A change made by hand shows once what is kept is too old.
        first = await db.get_kept_history(GUILD)
        conn.execute("INSERT INTO count_resets (guild_id, user_id, channel_id, reset_at) VALUES (1, 7, 0, 5)")
        conn.commit()
        early = await db.get_kept_history(GUILD)
        read_at, kept = db._history_kept[GUILD]
        db._history_kept[GUILD] = (read_at - D.KEPT_SECONDS, kept)
        late = await db.get_kept_history(GUILD)
        check(
            first is early and late[1] == {(7, 0): 5}, f"what is kept is read again after {D.KEPT_SECONDS} s ({late})"
        )

        db.forget_kept(GUILD)
        with held(db, "get_count_history", after=True) as (reached, go_on):
            read = asyncio.create_task(db.get_kept_history(GUILD))
            await reached.wait()
            await db.reset_counts(GUILD, 8)
            go_on.set()
            await read
        after = await db.get_kept_history(GUILD)
        check((8, 0) in after[1], f"a history read before a reset was committed isn't kept ({after[1]})")

    async with counting(follow_edits=False, follow_deletes=False) as (counter, db, _):
        sent = message("one")
        await counter.on_message(sent)
        await counter.on_message_edit(sent, edited(sent, "one two"))
        check(not counter.counted_as, "a server that follows neither edits nor deletes takes no room from the others")

    guild = SimpleNamespace(id=GUILD, get_channel=lambda _: None)
    with mock.patch.object(components, "channel_family", wraps=components.channel_family) as family:
        place = components.place_of(guild, SimpleNamespace(id=5, category_id=6), {6}, set())
    check(place.tracked and family.call_count == 1, f"a channel's family is looked up once ({family.call_count})")

    rules = R.ServerRules(keywords=(R.KeywordRule("word"),))
    place, author = R.Place(5, frozenset({5})), R.Author(7)
    with mock.patch.object(R.KeywordRule, "count", return_value=0) as looked:
        stats = rules.measure("", 1, 0, place, author)
        check(not looked.called and stats.attachments == 1, "a picture without text is searched for no keyword")
        rules.measure("word", 0, 0, place, author)
        check(looked.called, "and text still is")


async def pruning_and_commits():
    """Old rows go from every table that can be pruned, some minutes after a start, and a commit nobody waits for any more ends without a stray error."""
    db, conn = make_db()
    long_ago, today = 20250101, R.day_number(discord.utils.utcnow(), 0)
    for table in (*D.DAILY_TABLES, *CT.ANALYTICS_TABLES):
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        for day in (long_ago, today):
            values = [
                day if column == "day" else "a" if column in ("metric", "item", "keyword") else 1 for column in columns
            ]
            conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(columns))})", values)
    execute, statements = SqliteSession.execute, []

    async def locked(session, sql, *args, **kwargs):
        statements.append(sql)
        if "DELETE FROM" in sql and "daily_counts" in sql:
            raise resilience.DatabaseUnavailable("the wait for a lock took too long")
        return await execute(session, sql, *args, **kwargs)

    counter = CT.Counter.__new__(CT.Counter)
    counter.bot = SimpleNamespace(db=db, wait_until_ready=mock.AsyncMock())
    with mock.patch.object(SqliteSession, "execute", locked):
        try:
            await CT.Counter.prune_daily.coro.__wrapped__(counter)
            failed = None
        except resilience.DatabaseUnavailable as error:
            failed = error
    left = {
        table: [row[0] for row in conn.execute(f"SELECT day FROM {table} ORDER BY day")]
        for table in (*D.DAILY_TABLES, *CT.ANALYTICS_TABLES)
    }
    check(
        left.pop("daily_counts") == [long_ago, today] and all(days == [today] for days in left.values()),
        f"a table that can't be pruned now doesn't keep the others from it ({left})",
    )
    check(failed is not None, "and the error still reaches the loop, which tries again")
    deletes = [sql for sql in statements if sql.startswith("DELETE FROM")]
    check(deletes and all("DELETE FROM `" in sql for sql in deletes), "table names are quoted")

    with mock.patch.object(CT.asyncio, "sleep", mock.AsyncMock()) as slept:
        await CT.Counter._before_prune(counter)
    check(
        counter.bot.wait_until_ready.await_count == 1 and slept.await_args_list == [mock.call(300)],
        f"the first prune waits until the start is over ({slept.await_args_list})",
    )

    loop, stray = asyncio.get_running_loop(), []
    loop.set_exception_handler(lambda _, context: stray.append(context))

    async def stuck():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            raise RuntimeError("the socket is closed") from None

    session = SimpleNamespace(commit=stuck, connection=SimpleNamespace(close=lambda: None))
    try:
        with mock.patch.object(D, "COMMIT_WAIT_SECONDS", 0.02), mock.patch.object(D.log, "error"):
            write = asyncio.create_task(D.WordCounterDatabase._commit_batch(session))
            await asyncio.sleep(0.01)
            write.cancel()
            await asyncio.wait({write})
            await asyncio.sleep(0.01)
            cancelled = write.cancelled()
            # Python reports an error nobody fetched when the last reference to its task goes.
            del write
            gc.collect()
        check(cancelled and not stray, f"a commit cut off at a stop leaves no stray error ({stray})")
    finally:
        loop.set_exception_handler(None)

    async def refused():
        raise RuntimeError("no")

    try:
        await D.WordCounterDatabase._commit_batch(SimpleNamespace(commit=refused))
        raised = False
    except RuntimeError:
        raised = True
    check(raised, "a commit that fails still tells its caller")

    plan = D._Planned()
    await db._plan_batch(plan, {(D.MONTHLY_TABLE, (1, 2, 3, 2026, 11)): [(0, 0, 0, 0)], ("counters", (1, 2, 3)): [0]})
    check(not plan.statements, f"changes that add up to nothing write nothing ({plan.statements})")


async def jar_answers():
    """When Discord can't be reached for the swear jar's reaction, what comes after it still happens: the goal the fine reached is announced once, and no error is left over."""
    goal = {"channel_id": 5, "ping": False, "target": 100, "label": "pizza"}
    settings = {"delete_mode": False, "unit": "coins"}
    me = SimpleNamespace(id=99)
    for error in (TimeoutError(), aiohttp.ClientConnectionError(), refusal(discord.Forbidden, 403)):
        told = f"{type(error).__name__}"
        jar = SJ.SwearJar.__new__(SJ.SwearJar)
        channel = mock.Mock(spec=discord.TextChannel)
        channel.permissions_for.return_value = discord.Permissions.all()
        channel.send = mock.AsyncMock(side_effect=error)
        guild = SimpleNamespace(me=me, get_channel=lambda _, channel=channel: channel)
        sent = SimpleNamespace(guild=guild, channel=channel, add_reaction=mock.AsyncMock(side_effect=error))
        for what, step in (
            ("reaction", lambda: jar._answer(sent, settings, 5, 5, False)),
            ("goal message", lambda: jar._announce_goal(guild, settings, goal)),
        ):
            with mock.patch.object(SJ, "safe_money", lambda *_: "5"):
                try:
                    await step()
                    left = None
                except Exception as raised:
                    left = raised
            check(left is None, f"a jar {what} that Discord doesn't take ends quietly ({told}, {left!r})")
        check(sent.add_reaction.await_count == 1 and channel.send.await_count == 1, f"and each was tried ({told})")


async def main():
    for part in (
        jar_answers,
        pruning_and_commits,
        cheap_events,
        full_pages,
        private_channels,
        stats_in_time,
        unknown_threads,
        what_discord_posts_for_a_member,
        channel_changes,
        never_counted,
        edits_before_an_analysis,
        dated_under_the_lock,
        tracking_periods,
        keyword_months,
        events_in_turn,
        alert_channels,
        alert_races,
        full_buffer,
        deleted_counts_stay_deleted,
        following_changes,
        time_zone_changes,
        counted_by_an_analysis,
        sent_before_its_channel_was_added,
        refused_rows,
        written_at_once,
    ):
        try:
            # Two steps that wait for each other fail the check instead of holding it up.
            async with asyncio.timeout(20):
                await part()
        except Exception as error:
            check(False, f"{part.__name__} ended with {type(error).__name__}: {error}")
            traceback.print_exc()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
