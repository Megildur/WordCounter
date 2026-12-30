"""The resets of counts and the swear jar, run on the real database methods over SQLite: what each deletes, that a clock set back never moves a marker back, and that a channel's reset stays a handful of statements however many members it has.

Run: .venv\\Scripts\\python.exe tests\\wc_resets_check.py
"""

import asyncio
import os
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import wc_sqlite_db  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import mysql as M  # noqa: E402

FAILS = []
GUILD, OTHER_GUILD = 1, 2
GENERAL, STAFF = 50, 51


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def rows(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


async def markers_never_go_back():
    """The clock of the host is set back now and then. A marker that went back with it would leave the messages in between counted as if the reset, or the rule change, had come before them."""
    now = 1_800_000_000.0
    db, conn = make_db()
    conn.execute("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'bruh')")
    with mock.patch.object(M.time, "time", lambda: now):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": True})
        await db.save_keyword_rule(GUILD, D.KeywordRule("bruh", case_sensitive=True))
        await db.reset_counts(GUILD, 7)

    def stamps():
        return {
            "the server's reset": rows(conn, "SELECT reset_at FROM count_resets WHERE user_id = 0")[0][0],
            "a member's reset": rows(conn, "SELECT reset_at FROM count_resets WHERE user_id = 7")[0][0],
            "the settings": int(rows(conn, "SELECT value FROM guild_settings WHERE name = 'rules_at'")[0][0]),
            "a keyword's rule": rows(conn, "SELECT rules_at FROM keyword")[0][0],
        }

    first = stamps()
    check(all(first.values()), f"each marker is set ({first})")
    with mock.patch.object(M.time, "time", lambda: now - 5):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": False})
        await db.save_keyword_rule(GUILD, D.KeywordRule("bruh", case_sensitive=False))
        await db.reset_counts(GUILD, 7)
    for name, stamp in stamps().items():
        check(stamp >= first[name], f"with the clock set back 5 s, the marker of {name} doesn't go back")
    with mock.patch.object(M.time, "time", lambda: now - 5):
        await db.apply_preset(GUILD, "keywords_only")
    check(stamps()["a keyword's rule"] >= first["a keyword's rule"], "nor does a keyword's when a preset changes it")
    with mock.patch.object(M.time, "time", lambda: now + 60):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": True})
    later = stamps()
    check(
        later["the server's reset"] > first["the server's reset"] and later["the settings"] > first["the settings"],
        "and a later reset or change moves it on",
    )


def seed_channels(conn, members):
    """Counts of `members` people in two channels, two keywords each, with the totals per person that belong to them."""
    keywords = ("bruh", "Bruh")
    for channel_table, user_table in D.METRIC_TABLES.values():
        column, total = D.COUNT_TABLES[channel_table][1], D.COUNT_TABLES[user_table][1]
        for guild in (GUILD, OTHER_GUILD):
            for user in range(100, 100 + members):
                conn.executemany(
                    f"INSERT INTO {channel_table} (guild_id, user_id, channel_id, {column}) VALUES (?, ?, ?, ?)",
                    [(guild, user, GENERAL, 10), (guild, user, STAFF, 0 if user % 2 else 4)],
                )
                conn.execute(
                    f"INSERT INTO {user_table} (guild_id, user_id, {total}) VALUES (?, ?, ?)",
                    (guild, user, 10 if user % 2 else 14),
                )
    for guild in (GUILD, OTHER_GUILD):
        for user in range(100, 100 + members):
            for index, keyword in enumerate(keywords, 1):
                conn.executemany(
                    "INSERT INTO keyword_channel (guild_id, user_id, channel_id, keyword, count) VALUES (?, ?, ?, ?, ?)",
                    [(guild, user, GENERAL, keyword, 3 * index), (guild, user, STAFF, keyword, index)],
                )
                conn.execute(
                    "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, ?, ?)",
                    (guild, user, keyword, 4 * index),
                )
    conn.commit()


async def channel_reset():
    """A channel's reset takes what the channel held off each member's totals, in a number of statements that doesn't grow with the channel."""
    sent = []
    real = wc_sqlite_db.SqliteSession.run_many

    async def counted(self, statements):
        sent.append(len(statements))
        return await real(self, statements)

    sizes = {}
    for members in (2, 60):
        db, conn = make_db()
        seed_channels(conn, members)
        sent.clear()
        with mock.patch.object(wc_sqlite_db.SqliteSession, "run_many", counted):
            await db.reset_counts(GUILD, None, GENERAL)
        sizes[members] = sum(sent)
        for metric, (channel_table, user_table) in D.METRIC_TABLES.items():
            total = D.COUNT_TABLES[user_table][1]
            left = rows(conn, f"SELECT user_id, {total} FROM {user_table} WHERE guild_id = 1 ORDER BY user_id")
            check(
                left == [(user, 4) for user in range(100, 100 + members) if not user % 2],
                f"{members} members, {metric}: totals lose the channel's part, and members left with nothing go",
            )
            check(
                not rows(conn, f"SELECT 1 FROM {channel_table} WHERE guild_id = 1 AND channel_id = ?", GENERAL)
                and len(rows(conn, f"SELECT 1 FROM {channel_table} WHERE guild_id = 1")) == members,
                f"{members} members, {metric}: the channel's rows go and the other channel's stay",
            )
            check(
                len(rows(conn, f"SELECT 1 FROM {user_table} WHERE guild_id = 2 AND {total} >= 10")) == members,
                f"{members} members, {metric}: another server with the same channel ID isn't touched",
            )
        check(
            rows(conn, "SELECT keyword, count, COUNT(*) FROM keyword_user WHERE guild_id = 1 GROUP BY 1, 2 ORDER BY 1")
            == [("Bruh", 2, members), ("bruh", 1, members)],
            f"{members} members: each spelling of a keyword loses its own part",
        )
    check(
        sizes[2] == sizes[60] <= 30,
        f"the reset of a channel sends as many statements for 60 members as for 2 ({sizes})",
    )

    db, conn = make_db()
    seed_channels(conn, 4)
    await db.reset_counts(GUILD, 100, GENERAL)
    check(
        rows(conn, "SELECT user_id, count FROM server WHERE guild_id = 1 ORDER BY user_id")
        == [(100, 4), (101, 10), (102, 14), (103, 10)]
        and rows(conn, "SELECT count FROM keyword_user WHERE guild_id = 1 AND keyword = 'bruh' ORDER BY user_id")
        == [(1,), (4,), (4,), (4,)],
        "one member's reset in one channel changes that member's totals only",
    )
    conn.execute("UPDATE server SET count = 3 WHERE guild_id = 1 AND user_id = 102")
    conn.commit()
    await db.reset_counts(GUILD, None, GENERAL)
    check(
        rows(conn, "SELECT user_id, count FROM server WHERE guild_id = 1") == [(100, 4)],
        "a total smaller than the channel's count ends at zero and goes, never below it",
    )


async def main():
    await markers_never_go_back()
    await channel_reset()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


asyncio.run(main())
