"""Lookups: the time frames, which table each lookup reads, the sums on real rows, global numbers (sharing servers only, and anything but words and messages only once five servers have counted it, rounded until 20 have), the reply rules (private setting, command channels), and the r/discordbots case end to end: count one word in every channel and nothing else, keep the bot's answers in one channel, and get one channel's count with no global number unless asked.

Counts go in through the real measure (`rules.ServerRules.measure`) and `apply_activity`, and come out through `lookup.run`, on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_lookup_check.py
"""

import asyncio
import os
import sys
import time
import traceback
import types
from datetime import date, datetime, UTC
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from asyncmy import errors  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402
from cogs import count as C  # noqa: E402
from cogs.counter_cmds import LeaderboardPaginator  # noqa: E402
from cogs.utils import components as UI  # noqa: E402
from cogs.utils import database  # noqa: E402
from cogs.utils import lookup as L  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils import rules as R  # noqa: E402

FAILS = []
NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def windows():
    check(L.window("today", 0, NOW) == L.Window("days", 20261208, 20261208, "Today"), "today")
    check(
        L.window("today", -360, datetime(2026, 12, 8, 5, 0, tzinfo=UTC)).low == 20261207,
        "today in a time zone behind UTC",
    )
    check(
        L.window("7d", 0, NOW).low == 20261202 and L.window("30d", 0, NOW).low == 20261109, "7 and 30 days count today"
    )
    check((L.window("month", 0, NOW).kind, L.window("month", 0, NOW).low) == ("months", 202612), "this month")
    jan = datetime(2027, 1, 3, tzinfo=UTC)
    check(L.window("last_month", 0, jan).low == 202612, "last month across a new year")
    check((L.window("year", 0, NOW).low, L.window("year", 0, NOW).high) == (202601, 202612), "this year")
    check(L.window("all", 0, NOW).kind == "all", "all time")
    recent = L.window("all", 0, NOW, date(2026, 11, 1), date(2026, 11, 30))
    check(
        recent.kind == "days" and (recent.low, recent.high) == (20261101, 20261130) and not recent.note,
        "a recent custom window reads days",
    )
    old = L.window("all", 0, NOW, date(2026, 3, 15), date(2026, 5, 2))
    check(
        old.kind == "months" and (old.low, old.high) == (202603, 202605) and "whole months" in old.note,
        "an old custom window is widened to months and says so",
    )
    try:
        L.window("all", 0, NOW, date(2026, 5, 2), date(2026, 3, 1))
        check(False, "an end before the start is refused")
    except ValueError:
        check(True, "an end before the start is refused")
    # Months are kept by UTC, so the month a server is in already (or still) isn't the one its counts go to.
    ahead, behind = datetime(2026, 12, 31, 23, 30, tzinfo=UTC), datetime(2027, 1, 1, 3, 0, tzinfo=UTC)
    for moment, offset, month, last, year in (
        (ahead, 60, 202612, 202611, (202601, 202612)),
        (behind, -480, 202701, 202612, (202701, 202712)),
    ):
        now, before, whole = (L.window(name, offset, moment) for name in ("month", "last_month", "year"))
        check(
            (now.low, before.low, (whole.low, whole.high)) == (month, last, year)
            and all("UTC" in win.note and str(moment.year) in win.note for win in (now, before, whole)),
            f"at {moment:%H:%M} UTC, {offset} minutes off, months are the ones counts go to, and it says so ({now})",
        )
        check(
            not any(L.window(name, 0, moment).note for name in ("month", "last_month", "year"))
            and L.window("today", offset, moment).low == (20270101 if offset > 0 else 20261231),
            "days are still the server's own, and a server on UTC gets no note",
        )
    since = L.window("all", -480, behind, date(2026, 3, 1))
    check(since.high == 202701, f"a range up to now ends with the month counts go to ({since})")
    try:
        L.window("all", 0, NOW, None, date(2014, 12, 31))
        check(False, "an end from before Discord is refused")
    except ValueError as error:
        check(
            "2015" in str(error) and "start date" not in str(error), f"an end from before Discord is refused ({error})"
        )
    check(L.window("all", 0, NOW, None, date(2026, 12, 8)) == L.Window("all"), "everything up to today is all time")
    until = L.window("all", 0, NOW, None, date(2026, 5, 2))
    check(
        until.high == 202605 and until.label == "Up to May 2026" and "up to the end of May 2026." in until.note,
        f"with only an end, no start is made up ({until})",
    )
    check(L.parse_day("2026/12/08") == date(2026, 12, 8), "dates with slashes")
    try:
        L.parse_day("yesterday")
        check(False, "a word isn't a date")
    except ValueError as error:
        check("YYYY-MM-DD" in str(error), "a word isn't a date, and the error says the format")


def tables():
    def table(query, win):
        return L.plan(query, win)[0]

    all_time, days, months = L.Window("all"), L.Window("days", 1, 2), L.Window("months", 1, 2)
    q = L.Query(1)
    check(table(q, all_time) == "server", "words, server, all time: the member totals")
    check(table(L.Query(1, channel_ids=(5,)), all_time) == "counters", "words in a channel: the channel table")
    check(table(L.Query(1, view="channels"), all_time) == "counters", "a channel ranking needs the channel table")
    check(
        table(L.Query(1, "kw:bruh"), all_time) == "keyword_user"
        and table(L.Query(1, "kw:bruh", (5,)), all_time) == "keyword_channel",
        "keywords all time",
    )
    check(table(q, days) == "daily_counts" and table(L.Query(1, "kw:bruh"), days) == "daily_keywords", "days")
    check(
        table(q, months) == "monthly_user_stats" and L.plan(L.Query(1, "emojis"), months)[1] == "emojis",
        "months read the metric's column",
    )
    check(table(L.Query(1, "swears"), all_time) == "swears_users", "swears all time")
    try:
        L.plan(L.Query(1, "swears"), days)
        check(False, "swears refuse a time frame")
    except ValueError:
        check(True, "swears refuse a time frame")
    sql = L.statements(L.Query(1, "kw:bruh", (5, 6), 7, view="members"), all_time)
    check(
        len(sql) == 2 and "channel_id IN (?, ?)" in sql[0][0] and sql[0][1] == (1, "bruh", 5, 6, 7),
        f"filters become parameters ({sql[0]})",
    )
    check("bruh" not in sql[0][0], "a keyword is never written into the SQL")


async def months():
    """A window of months reads exactly those months, for a lookup and for the keyword leaderboard, with the year and month columns compared as they are, which is what lets their indexes be used."""
    db, conn = make_db()
    # A different power of two for each month from November 2023 to February 2027, so a sum says which months it holds.
    values = {}
    for index in range(40):
        year, month = divmod(2023 * 12 + 10 + index, 12)
        values[year * 100 + month + 1] = 1 << index
    for stamp, value in values.items():
        conn.execute(
            "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words) VALUES (1, 7, 5, ?, ?, ?)",
            (*divmod(stamp, 100), value),
        )
        conn.execute(
            "INSERT INTO monthly_user_keywords (guild_id, user_id, channel_id, keyword, year, month, count) VALUES (1, 7, 5, 'bruh', ?, ?, ?)",
            (*divmod(stamp, 100), value),
        )
    conn.execute("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'bruh')")
    conn.commit()
    wrong, computed, stamps = [], [], sorted(values)
    for low in stamps:
        for high in stamps[stamps.index(low) :]:
            win = L.Window("months", low, high)
            want = sum(value for stamp, value in values.items() if low <= stamp <= high)
            sql, params = L.statements(L.Query(1), win)[0]
            got = conn.execute(sql, params).fetchone()[0]
            if got != want:
                wrong.append((low, high))
            if "*" in sql.replace("COUNT(*)", "") or "+" in sql:
                computed.append(sql)
    check(not wrong, f"each window of months adds up those months and no others ({len(wrong)} wrong, {wrong[:3]})")
    check(not computed, f"no lookup does arithmetic on the year and month columns ({computed[:1]})")
    asked = []
    real = SqliteSession.run_many

    async def noted(session, statements):
        asked.extend(sql for sql, _ in statements)
        return await real(session, statements)

    with mock.patch.object(SqliteSession, "run_many", noted):
        for low, high in ((202612, 202612), (202601, 202612), (202603, 202605), (202511, 202602)):
            leaders = (await L.keyword_leaders(db, 1, (), L.Window("months", low, high))).rankings
            want = sum(value for stamp, value in values.items() if low <= stamp <= high)
            check(leaders == [("bruh", [(7, want)], 1)], f"the keyword leaderboard reads {low} to {high} ({leaders})")
    asked = [sql.replace("COUNT(*)", "") for sql in asked if "monthly_user_keywords" in sql]
    check(
        len(asked) == 4 and not any("*" in sql or "+" in sql for sql in asked),
        f"nor does the keyword leaderboard do arithmetic on them ({asked[:1]})",
    )


async def global_reads_shared():
    """A global number reads a whole table, so people who ask at the same time share one read, and the last number is shown while the database can't be reached."""
    db, conn = make_db()
    conn.executemany("INSERT INTO server (guild_id, user_id, count) VALUES (?, 7, 100)", [(n,) for n in range(1, 7)])
    conn.commit()
    L.forget_global()
    sent, gate = [], asyncio.Event()
    real = SqliteSession.run_many

    async def held(session, statements):
        if any("COUNT(DISTINCT guild_id)" in sql for sql, _ in statements):
            sent.append(len(statements))
            await gate.wait()
        return await real(session, statements)

    query = L.Query(1, "words", scope="global")
    with mock.patch.object(SqliteSession, "run_many", held):
        asking = [asyncio.create_task(L.run(db, query)) for _ in range(5)]
        await asyncio.sleep(0.02)
        asking[0].cancel()
        gate.set()
        answers = await asyncio.gather(*asking, return_exceptions=True)
    check(len(sent) == 1, f"five people who ask for the same global number at once share one read ({len(sent)})")
    check(
        isinstance(answers[0], asyncio.CancelledError) and [found.total for found in answers[1:]] == [600] * 4,
        f"and one who stops waiting doesn't end it for the others ({answers})",
    )

    lost = errors.OperationalError(2013, "Lost connection to MySQL server during query")

    async def failing(session, statements):
        raise lost

    def expire():
        kept = L._global_kept["words"]
        L._global_kept["words"] = (kept[0] - L.GLOBAL_SECONDS - 1, *kept[1:])

    try:
        expire()
        with mock.patch.object(SqliteSession, "run_many", failing):
            (found,) = await asyncio.gather(L.run(db, query), return_exceptions=True)
            check(
                getattr(found, "total", None) == 600, f"while the database is away the last number is shown ({found!r})"
            )
            (found,) = await asyncio.gather(L.run(db, L.Query(1, "messages", scope="global")), return_exceptions=True)
            check(found is lost, f"one that was never read still fails ({found!r})")
        # The outage is over, so the next one asks the database again.
        resilience._trackers.clear()

        async def forgotten_then_failing(session, statements):
            L.forget_global()
            raise lost

        with mock.patch.object(SqliteSession, "run_many", forgotten_then_failing):
            (found,) = await asyncio.gather(L.run(db, query), return_exceptions=True)
            check(
                found is lost,
                f"a number that was forgotten while it was read again isn't shown after all, since a server may have left it ({found!r})",
            )
    finally:
        resilience._trackers.clear()
        L.forget_global()


def guild(channels):
    """A guild with channels and a category, enough for expand_channels and channel_family."""
    category = types.SimpleNamespace(
        id=50, name="Chat", channels=[types.SimpleNamespace(id=5), types.SimpleNamespace(id=6)]
    )
    by_id = {50: category, **{cid: types.SimpleNamespace(id=cid, category_id=50) for cid in channels}}
    return types.SimpleNamespace(
        id=1,
        name="Guild",
        threads=[],
        get_channel=lambda cid: by_id.get(cid),
        get_channel_or_thread=lambda cid: by_id.get(cid),
        get_member=lambda uid: None,
    )


async def counted(db, guild_id, rules, text, channel_id, user_id, tracked=True):
    # Counted now, since a lookup's time frames are measured from the real clock.
    when = datetime.now(UTC)
    place = R.Place(channel_id, frozenset({channel_id, 50}), "text", tracked, True)
    stats = rules.measure(text, 0, 0, place, R.Author(user_id))
    if stats is None:
        return
    await db.apply_activity(
        guild_id,
        user_id,
        channel_id,
        when.year,
        when.month,
        words=stats.words,
        messages=stats.messages,
        attachments=stats.attachments,
        emojis=stats.emojis,
        keywords=stats.keywords,
        day=R.day_number(when, rules.settings.utc_offset),
    )


async def end_to_end():
    db, conn = make_db()
    # The r/discordbots server: tracking on for one channel only (#bot-commands, 9), the keyword tracker preset (only keywords, in every channel), and the bot's answers kept in #bot-commands.
    conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (1, 9)")
    await db.add_keywords(1, ["bruh"])
    await db.apply_preset(1, "keywords_only")
    await db.save_settings(1, {}, command_channels=[9])
    rules = await db.get_rules(1)
    check(
        rules.keyword("bruh").channel_mode == "everywhere" and not rules.settings.track_words,
        "preset: keyword everywhere, nothing else",
    )
    await counted(db, 1, rules, "bruh bruh hello", 5, 100, tracked=False)
    await counted(db, 1, rules, "BRUH", 6, 101, tracked=False)
    await counted(db, 1, rules, "no keyword here", 6, 101, tracked=False)
    await counted(db, 1, rules, "bruh", 9, 100, tracked=True)
    words = conn.execute("SELECT COALESCE(SUM(count), 0) FROM server").fetchone()[0]
    check(words == 0, "no words were counted anywhere")

    def query(**kw):
        return L.Query(1, "kw:bruh", **kw)

    result = await L.run(db, query(channel_ids=(5,)))
    check(
        result.total == 2 and result.servers == 0 and not result.refused,
        f"one keyword in one channel the server doesn't otherwise count: {result.total}",
    )
    check((await L.run(db, query())).total == 4, "the whole server")
    check(
        (await L.run(db, query(channel_ids=L.expand_channels(guild([5, 6]), 50)[0]))).total == 3,
        "a category is every channel in it",
    )
    check((await L.run(db, query(user_id=101))).total == 1, "one member")
    ranked = await L.run(db, query(view="members"))
    check(ranked.rows == [(100, 3), (101, 1)], f"top members ({ranked.rows})")
    by_channel = await L.run(db, query(view="channels"))
    check(by_channel.rows[0] == (5, 2), f"top channels ({by_channel.rows})")
    today = await L.run(db, query(timeframe="today", channel_ids=(5,)))
    check(today.total == 2 and today.window.kind == "days", f"today, from the daily table ({today.total})")
    check((await L.run(db, query(timeframe="month"))).total == 4, "this month, from the monthly table")
    days = await L.run(db, L.Query(1, "kw:bruh", timeframe="all", start=date(2026, 12, 1), end=date(2026, 12, 8)))
    check(days.window.kind == "days", "a custom window inside 120 days reads the daily table")

    # Global: a server alone is under the five-server floor, so the keyword's global count stays private.
    globally = await L.run(db, query(scope="global", channel_ids=(5,)))
    check(
        globally.refused and globally.total == 0 and "time frame, channel" in globally.note,
        "a keyword's global count needs five servers, and a global lookup says what it left out",
    )
    for other in (2, 3, 4, 5):
        conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, 'bruh', 10)", (other,))
    L._global_kept.clear()
    globally = await L.run(db, query(scope="global"))
    check(
        (globally.servers, globally.refused, globally.total, globally.figure()) == (5, "", 0, "under 100"),
        f"five sharing servers: the global count shows, but not so exactly that one server's could be worked out ({globally})",
    )
    conn.execute("UPDATE keyword_user SET count = 1200 WHERE guild_id = 3")
    L._global_kept.clear()
    globally = await L.run(db, query(scope="global"))
    check(
        globally.figure() == "about 1,000" and globally.total == 1000 and "Rounded" in globally.note,
        f"a bigger one is rounded to its first digit, and says so ({globally.figure()}, {globally.note})",
    )
    conn.execute("UPDATE keyword_user SET count = 0 WHERE guild_id IN (3, 4)")
    L._global_kept.clear()
    globally = await L.run(db, query(scope="global"))
    check(
        globally.refused and globally.servers == 3,
        f"a server whose count is zero isn't one of the five ({globally.servers})",
    )
    conn.execute("UPDATE keyword_user SET count = 10 WHERE guild_id IN (3, 4)")
    for other in range(6, 21):
        conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, 'bruh', 1)", (other,))
    L._global_kept.clear()
    globally = await L.run(db, query(scope="global"))
    check(
        globally.figure() == "59" and globally.servers == 20 and not globally.note,
        f"with twenty servers it is exact ({globally.figure()}, {globally.servers}, {globally.note})",
    )
    conn.execute("DELETE FROM keyword_user WHERE guild_id > 5")
    check(
        [L.rounded(n) for n in (0, 99, 100, 149, 1500, 9700)] == [0, 0, 100, 100, 2000, 10000],
        f"counts round to their first digit ({[L.rounded(n) for n in (0, 99, 100, 149, 1500, 9700)]})",
    )
    conn.execute("INSERT INTO attachments_users (guild_id, user_id, count) VALUES (1, 1, 3), (2, 1, 0)")
    globally = await L.run(db, L.Query(1, "attachments", scope="global"))
    check(globally.servers == 1, f"nor for any other number ({globally.servers})")
    # The other numbers wait for as many servers as a keyword does. Every server here has 8 of one, or 12 hours in voice, and server 99 has none.
    expected = {
        4: ("refused", "refused"),
        5: ("under 100", "under 100h"),
        19: ("about 200", "about 200h"),
        20: ("160", "240h 00m"),
    }
    for metric, table, column in (
        ("attachments", "attachments_users", "count"),
        ("emojis", "emojis_users", "count"),
        ("voice", "voice_users", "seconds"),
    ):
        for servers, figures in expected.items():
            conn.execute(f"DELETE FROM {table}")
            each = 43200 if metric == "voice" else 8
            conn.executemany(
                f"INSERT INTO {table} (guild_id, user_id, {column}) VALUES (?, 1, ?)",
                [(99, 0), *((n, each) for n in range(1, servers + 1))],
            )
            L._global_kept.clear()
            shown = await L.run(db, L.Query(1, metric, scope="global"))
            said = "refused" if shown.refused and not shown.total else shown.figure()
            check(
                said == figures[metric == "voice"] and ("Rounded" in shown.note) == (servers in (5, 19)),
                f"{metric} counted in {servers} servers: {said} ({shown.refused or shown.note!r})",
            )
        conn.execute(f"DELETE FROM {table}")
    L._global_kept.clear()
    for metric in ("words", "messages"):
        shown = await L.run(db, L.Query(1, metric, scope="global"))
        check(
            not shown.refused and not shown.about,
            f"{metric}: the same total the status line and the website show is given as it is ({shown.servers} servers)",
        )
    swears = await L.run(db, L.Query(1, "swears", scope="global"))
    check(
        swears.refused.startswith("Swears are only counted within each server"),
        f"swears have no number across servers, and that is said ({swears.refused})",
    )
    for scope in ("server", "global"):
        try:
            await L.run(db, L.Query(1, "kw:", scope=scope))
            check(False, f"a lookup of no keyword at all is refused ({scope})")
        except ValueError:
            check(True, f"a lookup of no keyword at all is refused ({scope})")
    # Global keyword lookups share one case-insensitive cache entry and the cache stays bounded.
    L._global_kept.clear()
    await L.run(db, query(scope="global"))
    check(
        (await L.run(db, L.Query(1, "kw:BRUH", scope="global"))).servers == 5 and len(L._global_kept) == 1,
        "case variants of a global keyword lookup share one cache entry",
    )
    # The database's LOWER() keeps ß as it is, so "straße" and "STRASSE" are two keywords there and must not share a cached count.
    await L.run(db, L.Query(1, "kw:STRASSE", scope="global"))
    await L.run(db, L.Query(1, "kw:straße", scope="global"))
    check(
        len(L._global_kept) == 3,
        f"a keyword with ß and one with ss keep their own global counts ({list(L._global_kept)})",
    )
    for idx in range(L.MAX_GLOBAL_KEPT + 20):
        L._global_kept[f"kw:w{idx}"] = (0.0, 0, 0)
    await L.run(db, L.Query(1, "kw:overflow_probe", scope="global"))
    check(
        len(L._global_kept) <= L.MAX_GLOBAL_KEPT,
        f"the global lookup cache is bounded ({len(L._global_kept)} <= {L.MAX_GLOBAL_KEPT})",
    )
    L._global_kept.clear()
    check(
        not (await L.run(db, query(scope="global"))).refused,
        "the shared count is kept in memory before a server stops sharing",
    )
    conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (5, 1, 1000), (2, 1, 7)")
    conn.commit()
    check((await db.get_global_totals())[1] == 1007, "the status line totals are kept in memory as well")
    await db.save_settings(5, {"contribute_global": False})
    hidden = await L.run(db, query(scope="global"))
    check(
        hidden.refused and hidden.servers == 4, "a server that doesn't share is left out (and the floor applies again)"
    )
    _, global_words = await db.get_global_totals()
    check(global_words == 7, f"the status line totals leave out servers that don't share ({global_words})")

    # The totals while the database can't be reached: one try for everyone who asks within TOTALS_RETRY_SECONDS.
    clock = [1000.0]
    down = mock.AsyncMock(side_effect=OSError("no route"))
    with (
        mock.patch.object(database, "time", types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time)),
        mock.patch.object(db, "ensure_connected", down),
    ):
        db._totals_kept = None
        answers = await asyncio.gather(*(db.get_global_totals() for _ in range(5)), return_exceptions=True)
        check(
            all(isinstance(answer, OSError) for answer in answers) and down.await_count == 1,
            f"five that ask for the totals during an outage make one try ({down.await_count}, {answers})",
        )
        frames = []
        for _ in range(50):
            try:
                await db.get_global_totals()
            except OSError as error:
                frames.append(sum(1 for _ in traceback.walk_tb(error.__traceback__)))
        check(
            len(frames) == 50 and max(frames) <= 3 and down.await_count == 1,
            f"the kept error doesn't grow with everyone it is raised for ({len(frames)} times, {frames[-1]} frames)",
        )
        clock[0] += database.TOTALS_RETRY_SECONDS + 1
        await asyncio.gather(db.get_global_totals(), return_exceptions=True)
        check(down.await_count == 2, f"and it is tried again a little later ({down.await_count})")
        db._totals_kept = (clock[0] - database.TOTALS_SECONDS - 1, (3, 4))
        clock[0] += database.TOTALS_RETRY_SECONDS + 1
        answers = [await db.get_global_totals() for _ in range(3)]
        check(
            answers == [(3, 4)] * 3 and down.await_count == 3,
            f"with older totals in memory those are shown meanwhile ({answers}, {down.await_count})",
        )
        db._totals_kept, db.waiting_at_start = None, True
        clock[0] += database.TOTALS_RETRY_SECONDS + 1
        await asyncio.gather(db.get_global_totals(), return_exceptions=True)
        down.side_effect, db.waiting_at_start = None, False
        check(
            await db.get_global_totals() == (0, 7),
            "a read while the bot was still starting doesn't delay the first one after it",
        )

    # Replies: command channels confine everyone but staff, and the private setting applies elsewhere.
    bot = types.SimpleNamespace(db=db)

    def interaction(channel_id, manager=False):
        channel = types.SimpleNamespace(id=channel_id, category_id=50)
        return types.SimpleNamespace(
            guild=guild([5, 6, 9]),
            channel=channel,
            user=types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_guild=manager)),
        )

    private, why = await UI.reply_privately(bot, interaction(5))
    check(private and "<#9>" in why, "outside the command channels the answer is private and points to them")
    check(await UI.reply_privately(bot, interaction(9)) == (False, ""), "in the command channel it is public")
    check(await UI.reply_privately(bot, interaction(5, manager=True)) == (False, ""), "staff are never confined")
    check((await UI.reply_privately(bot, interaction(9), True))[0], "asking for private still works")
    await db.save_settings(1, {"private_replies": True}, command_channels=[])
    check(
        (await UI.reply_privately(bot, interaction(5)))[0]
        and not (await UI.reply_privately(bot, interaction(5), False))[0],
        "the private setting is the default, and a person can still choose public",
    )

    # What was typed.
    rules = await db.get_rules(1)
    check(
        C.resolve_metric(rules, "BRUH") == "kw:bruh"
        and C.resolve_metric(rules, "Words") == "words"
        and C.resolve_metric(rules, "kw:bruh") == "kw:bruh",
        "metrics and keywords in any case",
    )
    check(
        C.resolve_metric(rules, "kw:nope") is None and C.resolve_metric(rules, "nope") is None,
        "untracked words are refused",
    )
    words = C.message_words("Bruh, bruh! check https://x.y (lol) " + " ".join(f"w{i}" for i in range(40)))
    check(
        words[:3] == ["Bruh", "check", "lol"] and len(words) == 25,
        f"Track a Word offers each word once, cleaned, without links, 25 at most ({words[:4]})",
    )


async def rankings():
    """The rankings people compare: overall adds up what the messages and voice rankings show, every one of them puts members who are level in the same order, and none grows with the server."""
    db, conn = make_db()
    # 1,100 members: 1 is first in messages and last in voice, and 60 more have under a minute in voice each.
    conn.executemany(
        "INSERT INTO message_user (guild_id, user_id, messages) VALUES (1, ?, ?)",
        [(1, 100_000), *((uid, 1) for uid in range(2, 1101))],
    )
    conn.executemany(
        "INSERT INTO voice_users (guild_id, user_id, seconds) VALUES (1, ?, ?)",
        [(1, 600), *((uid, 6000) for uid in range(2, 1101)), *((uid, 59) for uid in range(2000, 2060))],
    )
    trips, flushes, real_many, real_flush = [], [], SqliteSession.run_many, db.flush_activity

    async def run_many(session, statements):
        trips.append(len(statements))
        return await real_many(session, statements)

    async def flush():
        flushes.append(1)
        await real_flush()

    with mock.patch.object(SqliteSession, "run_many", run_many), mock.patch.object(db, "flush_activity", flush):
        found = await L.overall(db, L.Query(1))
        check((trips, len(flushes)) == ([1], 1), f"overall is one flush and one read ({trips}, {len(flushes)})")
        trips.clear()
        flushes.clear()
        await L.overall(db, L.Query(1, timeframe="7d"))
        check((trips, len(flushes)) == ([2], 1), f"with days, the first day is read with it ({trips}, {len(flushes)})")
    check(
        found.rows[0] == (1, 100_010),
        f"a member far down one of the two rankings keeps the points from it ({found.rows[0]})",
    )
    check(found.total == 100_010 + 1099 * 101, f"the total is everyone's points, also past the ranking ({found.total})")
    check(len(found.rows) == L.RANK_LIMIT and found.rows[1] == (1100, 101), f"level members: {found.rows[1]} first")

    conn.executemany(
        "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (1, ?, 'gg', 5)",
        [(uid,) for uid in range(1, 301)],
    )
    conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (1, 1, 'none', 0)")
    # Taken off the list since, which keeps its counts.
    conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (1, 1, 'gone', 9)")
    conn.execute("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'gg'), (1, 'none')")
    conn.commit()
    (keyword, rows, members), *others = (await L.keyword_leaders(db, 1, (), L.Window("all"))).rankings
    check(
        (keyword, len(rows), members, others) == ("gg", L.KEYWORD_RANK_LIMIT, 300, [])
        and rows[:2] == [(300, 5), (299, 5)],
        f"a keyword's ranking is its first members and how many there are ({len(rows)} of {members}, {rows[:2]})",
    )
    (only,) = (await L.keyword_leaders(db, 1, (), L.Window("all"), 7)).rankings
    check(only == ("gg", [(7, 5)], 1), f"and one member's is their count ({only})")


async def rankings_agree():
    """/leaderboard, /count and the website's pages order members the same way, many members' totals are asked for in pieces, and a total is never below 0."""
    db, conn = make_db()
    conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (1, 3, 7), (1, 9, 7), (1, 4, 7), (1, 2, 8)")
    conn.executemany(
        "INSERT INTO message_user (guild_id, user_id, messages) VALUES (1, ?, 1)", [(uid,) for uid in range(1, 1101)]
    )
    conn.commit()
    level = [(2, 8), (9, 7), (4, 7), (3, 7)]
    looked = (await L.run(db, L.Query(1, "words", view="members"))).rows
    page, _ = await db.get_leaderboard_page("words", 1, None, 10, 0)
    whole = await db.get_leaderboard("words", 1)
    check(looked == level == page == whole, f"every ranking has members who are level in one order ({whole})")

    trips, asked, real = [], [], SqliteSession.run_many

    async def run_many(session, statements):
        trips.append(len(statements))
        asked.extend(len(params) - 1 for _, params in statements)
        return await real(session, statements)

    with mock.patch.object(SqliteSession, "run_many", run_many):
        words, messages = await db.get_member_totals_for_ids(1, [*range(1, 1202), 1])
    check(
        (trips, max(asked)) == ([6], 500) and words == {3: 7, 9: 7, 4: 7, 2: 8} and len(messages) == 1100,
        f"the totals of many members are asked for 500 at a time, together ({trips}, {asked}, {len(messages)})",
    )

    # A deletion that arrives while the total is read, for more than is saved.
    db._activity.add(("keyword_user", (1, 7, "gone")), -5)
    with mock.patch.object(db, "_flush_held", mock.AsyncMock()):
        total = await db.get_keyword_total(1, "gone")
    check(total == 0, f"a keyword's total is never below 0 ({total})")
    db._activity.take()

    # The board in Discord: the same rows, and it says where they end.
    where = guild([5])
    where.get_member = lambda uid: types.SimpleNamespace(id=uid, display_name=f"Member {uid}")
    board = LeaderboardPaginator(types.SimpleNamespace(db=db), where, 7)
    with mock.patch.multiple(board, _draw_podium=mock.AsyncMock(return_value=None), _fetch_face=mock.AsyncMock()):
        shown = {name: await board.read(name) for name in ("words", "messages")}
    check(
        shown["words"]["pages"][0] == level and not shown["words"]["note"] and "1,000" in shown["messages"]["note"],
        f"/leaderboard shows them, and says when it stops at 1,000 ({shown['messages']['note']})",
    )


async def removed_keywords():
    """A keyword taken off the list keeps its counts, but neither the leaderboard's keywords tab nor the Keyword Counts menu names it until it is added again (wc_live_counting_check has /stats user)."""
    db, conn = make_db()
    await db.enable_whole_server(1)
    await db.add_keywords(1, ["Kept", "gone"])
    await counted(db, 1, await db.get_rules(1), "kept kept gone gone gone", 5, 100)
    await db.flush_activity()
    where = guild([5])
    where.default_role = types.SimpleNamespace(id=1, guild=where)
    where.get_member = lambda uid: types.SimpleNamespace(id=uid)
    bot = types.SimpleNamespace(db=db)
    member = types.SimpleNamespace(id=100, mention="<@100>")

    async def named():
        """What each place names, with its count."""
        found = {}
        for timeframe in ("all", "7d"):
            board = LeaderboardPaginator(bot, where, 7, timeframe=timeframe)
            pages = (await board.read("keywords"))["pages"]
            found[f"leaderboard, {timeframe}"] = {word: users[0][1] for page in pages for word, users in page}
            menu = C.KeywordCountsView(bot, where, 7, member, 5, 0, timeframe)
            await menu.load()
            found[f"menu, {timeframe}"] = {word: users[0][1] for word, users in menu.rows}
        return found

    both = await named()
    check(all(words == {"Kept": 2, "gone": 3} for words in both.values()), f"both are named while listed ({both})")
    await db.remove_keywords(1, ["gone"])
    left = await named()
    check(all(words == {"Kept": 2} for words in left.values()), f"one taken off the list isn't ({left})")
    conn.execute("UPDATE keyword SET keyword = 'KEPT' WHERE keyword = 'Kept'")
    conn.commit()
    db.forget_kept()
    left = await named()
    check(all(words == {"Kept": 2} for words in left.values()), f"in whatever case the list has it ({left})")
    await db.add_keywords(1, ["gone"])
    back = await named()
    check(all(words == {"Kept": 2, "gone": 3} for words in back.values()), f"added again, it is back ({back})")


async def global_numbers_forgotten():
    """The numbers added up over every server are kept for minutes, so a server or a member that resets, deletes its data or stops sharing has to leave them at once, also when the answer to the save was lost."""
    db, conn = make_db()

    def fill():
        for table in ("server", "message_user", "keyword_user", "guild_settings", "count_resets", "blacklist"):
            conn.execute(f"DELETE FROM {table}")
        for gid in range(1, 6):
            conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, 7, 100)", (gid,))
            conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (?, 7, 10)", (gid,))
            conn.execute(
                "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 7, 'bruh', 100)", (gid,)
            )
        conn.commit()
        db.forget_kept()
        L.forget_global()
        db._totals_kept = None

    async def everywhere():
        """(messages, words) of the status line, and the servers and count of a global keyword."""
        found = await L.run(db, L.Query(1, "kw:bruh", scope="global"))
        return (*await db.get_global_totals(), found.servers, found.total)

    before, less = (50, 500, 5, 500), (40, 400, 4, 0)
    real_exit = type(db.db_session).__aexit__

    async def answer_lost(block, *exc):
        wrote = conn.in_transaction
        await real_exit(block, *exc)
        if wrote:
            raise database.asyncmy_errors.OperationalError(2013, "Lost connection to MySQL server during query")

    changes = {
        "stops sharing": lambda: db.save_settings(5, {"contribute_global": False}),
        "resets its counts": lambda: db.reset_counts(5),
        "is analyzed again": lambda: db.allow_reanalysis(5),
        "resets everything": lambda: db.reset_entire_server(5),
        "deletes its data": lambda: db.delete_by_id(5, "server"),
    }
    for lost in (False, True):
        for what, change in changes.items():
            if lost and what == "deletes its data":
                # It saves batch by batch, so the first lost answer stops it.
                continue
            fill()
            check(await everywhere() == before, f"the global numbers are kept before a server {what}")
            if lost:
                with (
                    mock.patch.object(type(db.db_session), "__aexit__", answer_lost),
                    mock.patch("wc_sqlite_db.SqliteSession.commit", mock.AsyncMock()),
                ):
                    try:
                        await change()
                    except database.DatabaseError:
                        pass
                    else:
                        check(False, f"the save's lost answer is raised when a server {what}")
            else:
                await change()
            after = await everywhere()
            check(
                after == less,
                f"a server that {what} is out of the global numbers at once{', also when the answer was lost' if lost else ''} ({after})",
            )
    fill()
    conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (1, 8, 3)")
    conn.commit()
    await everywhere()
    await db.delete_by_id(7, "user")
    after = await everywhere()
    check(after == (0, 3, 0, 0), f"a member who deletes their data is out of them too ({after})")

    # A read that began before the change and ends after it.
    for name, read in (
        ("global lookup", lambda: L.run(db, L.Query(1, "words", scope="global"))),
        ("totals", db.get_global_totals),
    ):
        fill()
        reading, go_on = asyncio.Event(), asyncio.Event()

        async def slow_exit(block, *exc, reading=reading, go_on=go_on):
            await real_exit(block, *exc)
            reading.set()
            await go_on.wait()

        with mock.patch.object(type(db.db_session), "__aexit__", slow_exit):
            task = asyncio.create_task(read())
            await reading.wait()
        await db.reset_counts(5)
        go_on.set()
        await task
        found = await L.run(db, L.Query(1, "words", scope="global"))
        totals = await db.get_global_totals()
        check(
            (found.servers, found.total, totals) == (4, 400, (40, 400)),
            f"a {name} read under way during a reset isn't kept ({found.servers}, {found.total}, {totals})",
        )

    fill()
    await everywhere()
    db._remember_notice_seen((5, 9))
    with (
        mock.patch.object(type(db.db_session), "__aexit__", answer_lost),
        mock.patch("wc_sqlite_db.SqliteSession.commit", mock.AsyncMock()),
    ):
        await asyncio.gather(db.dismiss_update_notice(5), return_exceptions=True)
    check(
        (5, 9) not in db._notice_seen, "hiding the update note forgets who has seen it, also when the answer was lost"
    )

    # A server that hangs up mid-answer ends the read with EOFError, which is neither a database error nor an OSError.
    db._totals_kept = (time.monotonic() - database.TOTALS_SECONDS - 1, (42, 999))
    with mock.patch.object(db, "ensure_connected", mock.AsyncMock(side_effect=EOFError)):
        answer = (await asyncio.gather(db.get_global_totals(), return_exceptions=True))[0]
    check(answer == (42, 999), f"the last totals are shown when the connection ends mid-answer ({answer!r})")


async def main():
    windows()
    tables()
    await months()
    await global_reads_shared()
    await end_to_end()
    await rankings()
    await rankings_agree()
    await removed_keywords()
    await global_numbers_forgotten()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


asyncio.run(main())
