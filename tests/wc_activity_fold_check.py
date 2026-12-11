"""Activity batches: a row whose changes are all subtractions is written as one summed decrement, and the tables end up exactly as when every change is applied one by one in order.

Random batches (additions, subtractions, mixed, zeros, rows that don't exist yet) for a counter table and the monthly table, through WordCounter's real _write_activity and _apply_change on SQLite (Botzilla's fake MySQL translation). Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_activity_fold_check.py
"""

import asyncio
import os
import random
import re
import sqlite3
import sys

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from fake_mysql import translate  # noqa: E402
from cogs.utils import database as D  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Session:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.create_function("GREATEST", -1, max)
        self.statements = 0
        for statement in D.SCHEMA:
            plain = re.sub(r",\s*(UNIQUE )?(INDEX|KEY) \w+ \([^)]*\)", "", statement.replace(D.TABLE_OPTIONS, ""))
            if "monthly_user_stats" in plain or "CREATE TABLE IF NOT EXISTS counters" in plain:
                self.conn.execute(translate(plain))

    async def execute(self, sql, args=()):
        self.statements += 1
        return self.conn.execute(translate(sql), tuple(args))

    async def executemany(self, sql, rows):
        for row in rows:
            await self.execute(sql, row)

    async def run_many(self, statements):
        # One round trip on the server; here each statement runs in order, as MySQL runs them.
        self.trips = getattr(self, "trips", 0) + 1
        for sql, args in statements:
            await self.execute(sql, args)

    def dump(self):
        return (
            sorted(self.conn.execute("SELECT guild_id, user_id, channel_id, count FROM counters").fetchall()),
            sorted(
                self.conn.execute(
                    "SELECT guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis FROM monthly_user_stats"
                ).fetchall()
            ),
        )


class Owner:
    _apply_change = staticmethod(D.WordCounterDatabase._apply_change)
    _plan_batch = D.WordCounterDatabase._plan_batch


def seed(session, rnd):
    for user in range(3):
        if rnd.random() < 0.7:
            session.conn.execute(
                "INSERT INTO counters (guild_id, user_id, channel_id, count) VALUES (1, ?, 5, ?)",
                (user, rnd.randint(1, 30)),
            )
        if rnd.random() < 0.7:
            session.conn.execute(
                "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis) VALUES (1, ?, 5, 2026, 11, ?, ?, ?, ?)",
                (user, *(rnd.randint(0, 20) for _ in range(4))),
            )


def batch(rnd):
    taken = {}
    for user in range(3):
        kind = rnd.choice(("add", "sub", "mixed", "zero"))

        def one():
            if kind == "add":
                return rnd.randint(1, 9)
            if kind == "sub":
                return -rnd.randint(1, 15)
            if kind == "zero":
                return rnd.choice((0, -rnd.randint(1, 5)))
            return rnd.randint(-15, 9)

        taken[("counters", (1, user, 5))] = [one() for _ in range(rnd.randint(1, 6))]

        def month():
            if kind == "add":
                return tuple(rnd.randint(0, 9) for _ in range(4))
            if kind in ("sub", "zero"):
                return tuple(-rnd.randint(0, 15) for _ in range(4))
            return tuple(rnd.randint(-15, 9) for _ in range(4))

        taken[(D.MONTHLY_TABLE, (1, user, 5, 2026, 11))] = [month() for _ in range(rnd.randint(1, 6))]
    return taken


async def main():
    rnd = random.Random(20261122)
    same, fewer, folded_rows, one_trip = 0, 0, 0, 0
    runs = 3000
    for _ in range(runs):
        state = rnd.getstate()
        one_by_one, batched = Session(), Session()
        seed(one_by_one, rnd)
        rnd.setstate(state)
        seed(batched, rnd)
        taken = batch(rnd)
        for (table, key), changes in taken.items():
            for change in changes:
                await D.WordCounterDatabase._apply_change(one_by_one, table, key, change)
        trips_before = getattr(batched, "trips", 0)
        await D.WordCounterDatabase._write_activity(Owner(), batched, {k: list(v) for k, v in taken.items()})
        one_trip += getattr(batched, "trips", 0) - trips_before == 1
        if one_by_one.dump() == batched.dump():
            same += 1
        folded_rows += sum(
            1
            for (t, _), c in taken.items()
            if len(c) > 1 and all((max(x) if t == D.MONTHLY_TABLE else x) <= 0 for x in c)
        )
        fewer += batched.statements < one_by_one.statements
    check(
        same == runs,
        f"every random batch leaves the tables exactly as applying its changes one by one ({same} of {runs})",
    )
    check(one_trip == runs, f"each batch goes to the server in one round trip ({one_trip} of {runs})")
    check(folded_rows > 1000, f"the batches include many rows of several subtractions that are folded ({folded_rows})")

    # The case that stalled the lock: 100 deletions by one member in one channel.
    session = Session()
    session.conn.execute("INSERT INTO counters (guild_id, user_id, channel_id, count) VALUES (1, 7, 5, 500)")
    await D.WordCounterDatabase._write_activity(Owner(), session, {("counters", (1, 7, 5)): [-3] * 100})
    check(
        session.statements == 2 and session.dump()[0] == [(1, 7, 5, 200)],
        f"100 deletions on one row take 2 statements, not 200 ({session.statements})",
    )

    # The per-message planner that queue_activity and apply_activity call, as they call it (v4.1.3 had a second method of the same name that replaced it).
    changes, month_key, monthly = D.WordCounterDatabase._plan_activity(1, 7, 5, 2026, 11, 12, 1, 0, 0, {"hi": 2})
    check(
        month_key == (1, 7, 5, 2026, 11) and monthly == (12, 1, 0, 0) and len(changes) == 7,
        f"one message plans its counter, keyword and monthly changes ({len(changes)} changes)",
    )
    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
