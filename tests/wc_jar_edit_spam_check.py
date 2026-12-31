"""Swear jar: an edit that adds a swear is fined even during a spam penalty, and a re-delivered edit is never charged twice.

Runs WordCounter's real jar_record_fine and JAR_SCHEMA on SQLite through Botzilla's fake MySQL translation. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_jar_edit_spam_check.py
"""

import asyncio
import os
import sqlite3
import sys

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import discord  # noqa: E402
from fake_mysql import translate  # noqa: E402
from cogs.utils import swear_store as S  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import mysql as M  # noqa: E402
from cogs.utils.sql_batch import Outcome  # noqa: E402
from wc_sqlite_db import sqlite_table  # noqa: E402
from wc_standin import locks  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Cursor:
    def __init__(self, cur):
        self._cur = cur
        self.rowcount = cur.rowcount

    async def fetchone(self):
        return self._cur.fetchone()

    async def fetchall(self):
        return self._cur.fetchall()


class Session:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.create_function("GREATEST", -1, max)

    async def execute(self, sql, args=()):
        return Cursor(self.conn.execute(translate(sql), tuple(args)))

    async def run_many(self, statements):
        outcomes = []
        for sql, params in statements:
            cursor = self.conn.execute(translate(sql), tuple(params))
            outcomes.append(Outcome(cursor.rowcount, cursor.fetchall(), cursor.lastrowid or 0))
        return outcomes

    async def commit(self):
        self.conn.commit()

    async def rollback(self):
        self.conn.rollback()


class Store(S.SwearJarQueries):
    _guild_lock = D.WordCounterDatabase._guild_lock

    def __init__(self):
        self.db = Session()
        locks(self)
        self.db_session = asyncio.Lock()
        for statement in S.JAR_SCHEMA:
            self.db.conn.execute(sqlite_table(statement))
        self.db.conn.execute("INSERT INTO jar_settings (guild_id, enabled) VALUES (1, 1)")

    async def ensure_connected(self):
        pass


async def main():
    store = Store()
    spam = {"on": False}

    async def fine(message_id, swears, amount):
        _, _, added, was_spam = await store.jar_record_fine(
            1,
            2,
            3,
            message_id,
            swears=swears,
            amount=amount,
            day=100,
            spam_multiplier=2,
            on_fine=lambda now: (spam["on"], now + 60 if spam["on"] else 0.0),
        )
        return added, was_spam

    spam["on"] = True
    check(await fine(10, 2, 2) == (4, True), "a 2-unit fine during a spam penalty charges 4")
    check(
        await fine(10, 3, 3) == (2, True),
        "an edit to 3 units charges the 1 added unit, doubled: 2 (was 0 when the doubled 4 was compared)",
    )
    check(await fine(10, 3, 3) == (0, False), "the same edit delivered again charges nothing")
    spam["on"] = False
    check(await fine(10, 4, 4) == (1, False), "a later edit after the penalty charges its 1 added unit once")
    row = store.db.conn.execute("SELECT swears, amount, units FROM jar_fines WHERE message_id = 10").fetchone()
    check(row == (4, 7, 4), f"the fine keeps what was charged (7) and its size before doubling (4): {row}")
    # A row from before the units column was added: amount stands in for it, as before.
    store.db.conn.execute(
        "INSERT INTO jar_fines (message_id, guild_id, user_id, channel_id, swears, amount, fined_at) VALUES (11, 1, 2, 3, 1, 2, 0)"
    )
    check(await fine(11, 2, 3) == (1, False), "an old row without units is measured against its amount")
    balance = store.db.conn.execute("SELECT balance FROM jar_members WHERE guild_id = 1 AND user_id = 2").fetchone()[0]
    check(balance == -8, f"the member was charged 4 + 2 + 1 + 1 = 8 in all: {balance}")
    before = discord.utils.time_snowflake(discord.utils.utcnow())
    stamp = S.now_snowflake()
    after = discord.utils.time_snowflake(discord.utils.utcnow(), high=True)
    check(
        S.now_snowflake is D.now_snowflake is getattr(M, "now_snowflake", None) and before <= stamp <= after,
        f"the jar and the counters stamp their rows with one now_snowflake, which agrees with discord.py's ({before} <= {stamp} <= {after})",
    )
    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
