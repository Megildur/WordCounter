"""The SQLite database other checks run WordCounter's real methods on (helpers/wc_sqlite_db.py) behaves as the real session does where a check could be misled: it has every table the bot makes at start, unique keys refuse a second row, a block commits when it ends well and is rolled back when it fails or is cancelled, and a block inside a block of the same task raises.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_sqlite_db_check.py
"""

import asyncio
import os
import sqlite3
import sys
from types import SimpleNamespace

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import wc_sqlite_db as H  # noqa: E402
from cogs.utils import database as D  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Recorder:
    """Stands in for the session of create_tables on an empty database, and keeps each table it makes."""

    def __init__(self):
        self.made = []

    async def run_many(self, statements):
        return [SimpleNamespace(rows=[]) for _ in statements]

    async def execute(self, sql, params=()):
        named = D.CREATED_TABLE.match(sql)
        if named:
            self.made.append(named.group(1))


async def tables_made_at_start():
    db = D.WordCounterDatabase(None)
    recorder = Recorder()

    class Block:
        async def __aenter__(self):
            db.db = recorder

        async def __aexit__(self, *exc):
            db.db = None

    db.db_session = Block()
    await db.create_tables()
    return recorder.made


async def every_table():
    made = await tables_made_at_start()
    _, conn = H.make_db()
    have = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    missing = sorted(set(made) - have)
    check(
        len(made) > 40 and not missing, f"every table the bot makes at start is there ({len(made)}, missing {missing})"
    )


def unique_keys():
    conn = sqlite3.connect(":memory:")
    statement = "CREATE TABLE IF NOT EXISTS picks (id BIGINT NOT NULL, slot INT NOT NULL, name VARCHAR(20), PRIMARY KEY (id), {} one_slot (slot, name), INDEX by_name (name)) CHARACTER SET utf8mb4"
    for kind in ("UNIQUE KEY", "UNIQUE INDEX"):
        conn.execute("DROP TABLE IF EXISTS picks")
        conn.execute(H.sqlite_table(statement.format(kind)))
        conn.execute("INSERT INTO picks VALUES (1, 1, 'a'), (2, 1, 'b')")
        try:
            conn.execute("INSERT INTO picks VALUES (3, 1, 'a')")
            refused = False
        except sqlite3.IntegrityError:
            refused = True
        check(refused, f"a {kind} refuses a second row with the same values, and a plain index is left out")


def saved(conn):
    """What is in the table once anything uncommitted is gone, as another connection would read it."""
    conn.rollback()
    return [row[0] for row in conn.execute("SELECT channel_id FROM channels WHERE guild_id = 1 ORDER BY channel_id")]


ADD = "INSERT INTO channels (guild_id, channel_id) VALUES (1, ?)"


async def blocks():
    db, conn = H.make_db()
    async with db.db_session:
        await db.db.execute(ADD, (1,))
    check(saved(conn) == [1], f"a block that ends well is committed ({saved(conn)})")

    try:
        async with db.db_session:
            await db.db.execute(ADD, (2,))
            raise ValueError("half way")
    except ValueError:
        pass
    left = [row[0] for row in conn.execute("SELECT channel_id FROM channels WHERE guild_id = 1")]
    check(left == [1] and db.db is None, f"a block that fails leaves none of its writes ({left})")

    started = asyncio.Event()

    async def cut_off():
        async with db.db_session:
            await db.db.execute(ADD, (3,))
            started.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(cut_off())
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    left = [row[0] for row in conn.execute("SELECT channel_id FROM channels WHERE guild_id = 1")]
    check(left == [1], f"and neither does one that is cancelled ({left})")

    conn.execute(ADD, (4,))
    try:
        async with db.db_session:
            raise ValueError("nothing written")
    except ValueError:
        pass
    check(saved(conn) == [1, 4], "what a check wrote itself before the block stays")

    async def nested():
        async with db.db_session:
            async with db.db_session:
                pass

    try:
        await nested()
        error = None
    except RuntimeError as raised:
        error = raised
    check(error is not None and db.db is None, f"a block inside a block of the same task raises RuntimeError ({error})")
    async with db.db_session:
        await db.db.execute(ADD, (5,))
    check(saved(conn) == [1, 4, 5], "and the next block works")


async def two_tasks():
    db, conn = H.make_db()

    async def writes(channel, fail):
        async with db.db_session:
            mine = db.db
            await db.db.execute(ADD, (channel,))
            await asyncio.sleep(0.01)
            check(db.db is mine, f"task {channel} still has its own session after waiting")
            if fail:
                raise ValueError

    await asyncio.gather(writes(1, False), writes(2, True), writes(3, False), return_exceptions=True)
    check(saved(conn) == [1, 3], f"a task that fails takes only its own writes back ({saved(conn)})")


async def main():
    await every_table()
    unique_keys()
    await blocks()
    await two_tasks()


asyncio.run(main())
print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
