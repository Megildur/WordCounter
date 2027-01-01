"""Checks the website leaderboard's SQL paging (`get_leaderboard_page`): every page is its own query, so the order has to be total, or members on equal counts can show on two pages or on none.

It records the statements the real method sends, then runs them against SQLite tables full of ties, page by page, and checks that every member shows exactly once and in the same order as the whole list sorted the same way. It also checks that the order names user_id, since SQLite happens to keep ties in insert order where MySQL promises nothing.
"""

import asyncio
import os
import sqlite3
import sys
import types

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D
from cogs.utils.sql_batch import Outcome

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


SQL = sqlite3.connect(":memory:")
SQL.execute("CREATE TABLE server (guild_id INTEGER, user_id INTEGER, count INTEGER, PRIMARY KEY (guild_id, user_id))")
SQL.execute(
    "CREATE TABLE counters (guild_id INTEGER, user_id INTEGER, channel_id INTEGER, count INTEGER, PRIMARY KEY (guild_id, user_id, channel_id))"
)
SQL.execute(
    "CREATE TABLE monthly_user_stats (guild_id INTEGER, user_id INTEGER, channel_id INTEGER, year INTEGER, month INTEGER, words INTEGER, messages INTEGER, attachments INTEGER, emojis INTEGER)"
)
SQL.execute(
    "CREATE TABLE voice_monthly (guild_id INTEGER, user_id INTEGER, channel_id INTEGER, year INTEGER, month INTEGER, seconds INTEGER)"
)
# 57 members: most on a handful of equal counts, inserted in a scrambled order.
MEMBERS = [(7, (u * 37) % 101 + 1000, [5, 5, 5, 3, 3, 1, 1, 1, 1, 9][u % 10]) for u in range(57)]
SQL.executemany("INSERT INTO server VALUES (?, ?, ?)", MEMBERS)
SQL.executemany("INSERT INTO counters VALUES (?, ?, 42, ?)", MEMBERS)


class Session:
    def __init__(self):
        self.sent = []
        self.numbers = []

    async def run_many(self, statements):
        out = []
        for sql, params in statements:
            self.sent.append(sql)
            if "LIMIT ? OFFSET ?" in sql:
                self.numbers.append(tuple(params[-2:]))
            rows = SQL.execute(sql, tuple(params)).fetchall()
            out.append(Outcome(len(rows), rows, 0))
        return out


class Lock:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        self.db.db = self.session
        return self.session

    async def __aexit__(self, *args):
        self.db.db = None
        return False


async def main() -> int:
    db = D.WordCounterDatabase(types.SimpleNamespace())
    lock = Lock(db)
    lock.session = Session()
    db.db_session = lock

    async def connected():
        return None

    db.ensure_connected = connected
    for label, channel in (("whole server", None), ("one channel", 42)):
        lock.session.sent.clear()
        seen, page, total = [], 0, None
        while True:
            rows, total, _ = await db.get_leaderboard_page("words", 7, channel, 10, page * 10)
            seen.extend(rows)
            page += 1
            if page * 10 >= total:
                break
        ids = [uid for uid, _ in seen]
        whole = sorted(((uid, n) for _, uid, n in MEMBERS), key=lambda r: (-r[1], -r[0]))
        check(
            total == len(MEMBERS) and len(ids) == len(set(ids)) == len(MEMBERS),
            f"{label}: every member shows exactly once over {page} pages ({len(ids)} shown, {len(set(ids))} distinct, total {total})",
        )
        check(seen == whole, f"{label}: pages follow one total order, biggest count first and then user ID")
        orders = [sql.split("ORDER BY", 1)[1] for sql in lock.session.sent if "OFFSET" in sql]
        check(
            orders and all("user_id" in order for order in orders),
            f"{label}: the page query breaks ties by user_id ({orders[:1]})",
        )
        # MariaDB refuses a negative LIMIT or OFFSET, and one that doesn't fit in 64 bits, as a syntax error. SQLite takes the negative ones, so the numbers sent are checked too.
        last = whole[-(len(whole) % 10) :]
        for limit, offset, expected, what in (
            (10, 60, last, "just past the end"),
            (10, (2**63 - 2) * 25, last, "far past what 64 bits hold"),
            (10, -5, whole[:10], "below zero"),
            (-1, 0, whole[:1], "with a negative limit"),
        ):
            lock.session.numbers.clear()
            lock.session.sent.clear()
            try:
                rows, total, _ = await db.get_leaderboard_page("words", 7, channel, limit, offset)
            except OverflowError:
                rows, total = None, None
            check(
                rows == expected
                and total == len(MEMBERS)
                and all(0 <= number < 2**63 for pair in lock.session.numbers for number in pair),
                f"{label}: a page {what} shows the nearest page there is, with numbers MariaDB takes ({lock.session.numbers})",
            )
            counts = [sql for sql in lock.session.sent if "COUNT(*)" in sql]
            check(len(counts) == 1, f"{label}: a page {what} counts the members once ({len(counts)})")
    rows, total, _ = await db.get_leaderboard_page("words", 8, None, 10, 990)
    check(rows == [] and total == 0, f"a server with no counts has no page to go back to ({rows}, {total})")
    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
