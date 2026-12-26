"""The warning about a database block that held its connection too long says where the time went: waiting for a pool connection, the ping and the block's own round trips (the commit or rollback that ends it among them), names the block's first statement, and matches the line the Wispbyte log check counts.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_lock_timing_check.py
"""

import asyncio
import os
import re
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
from cogs.utils import mysql as M  # noqa: E402

FAILS = []
# The start of the line a log watcher counts slow blocks by, so its wording must not drift.
SLOW_LINE = re.compile(r"A database block held its connection for ([\d.]+) s")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Cursor:
    def __init__(self, connection):
        self.connection = connection

    def mogrify(self, sql, params=None):
        return sql

    async def execute(self, sql, params=()):
        # A write opens the transaction, as the server would after START TRANSACTION.
        if "START TRANSACTION" in sql:
            self.connection.in_transaction = True
        await asyncio.sleep(0.01)

    async def nextset(self):
        return None

    async def close(self):
        pass


class Connection:
    connected = True
    in_transaction = False
    end_took = 0.0

    def get_transaction_status(self):
        return self.in_transaction

    async def ping(self, reconnect=True):
        await asyncio.sleep(0.12)

    def cursor(self):
        return Cursor(self)

    async def commit(self):
        await asyncio.sleep(self.end_took)
        self.in_transaction = False

    async def rollback(self):
        await asyncio.sleep(self.end_took)
        self.in_transaction = False


class Pool:
    def __init__(self, slow_acquire=0.0):
        self.connection = Connection()
        self.slow_acquire = slow_acquire
        self.released = 0

    async def acquire(self):
        await asyncio.sleep(self.slow_acquire)
        return self.connection

    def release(self, connection):
        self.released += 1


class Owner:
    def __init__(self, slow_acquire=0.0):
        self.pool = Pool(slow_acquire)


async def main():
    lines = []
    with (
        mock.patch.object(M, "LOCK_SLOW_SECONDS", 0.0),
        mock.patch.object(M.log, "warning", lambda text, *a: lines.append(text % a)),
    ):
        owner = Owner(slow_acquire=0.15)
        sessions = M.SessionPool(owner)
        async with sessions as db:
            await db.execute("SELECT started, ended FROM tracking_periods WHERE guild_id = ?", (1,))
            await db.execute("SELECT 1")
        held = [line for line in lines if line.startswith("A database block held its connection for")]
        check(len(held) == 1, f"one warning for the block ({len(held)})")
        line = held[0] if held else ""
        print("   ", line)
        waited = re.search(r"waited ([\d.]+) s for a connection", line)
        check(waited is not None and 0.1 <= float(waited.group(1)) < 0.5, "the wait for a pool connection is in it")
        ping = re.search(r"ping ([\d.]+) s", line)
        check(ping is not None and 0.1 <= float(ping.group(1)) < 0.5, "the ping's time is in it, apart from the wait")
        check("; 2 round trips)" in line, "the block's own round trips are counted")
        check(
            "beginning with: SELECT started, ended FROM tracking_periods" in line,
            "it names the block's first statement",
        )
        check(SLOW_LINE.match(line) is not None, "it starts the way a log watcher counts it")

        # The next block on the same connection straight after: no wait, no ping, and its counts start again from nothing.
        lines.clear()
        owner.pool.slow_acquire = 0.0
        async with sessions:
            pass
        line = next((line for line in lines if line.startswith("A database block held its connection for")), "")
        check(
            "waited 0.00 s" in line and "ping 0.00 s" in line and "; 0 round trips)" in line and "no statement" in line,
            f"a block right after another isn't pinged and its counts start at nothing ({line[-90:]})",
        )
        check(owner.pool.released == 2 and sessions.session is None, "both blocks gave their connection back")

    # The commit or rollback that ends a block is part of the time it held its connection, and one of its round trips.
    for fails in (False, True):
        lines.clear()
        owner = Owner()
        owner.pool.connection.end_took = 0.2
        sessions = M.SessionPool(owner)
        sessions.mark_used(owner.pool.connection)
        released_at_warning = []

        def warning(text, *a):
            lines.append(text % a)
            released_at_warning.append(owner.pool.released)

        with mock.patch.object(M, "LOCK_SLOW_SECONDS", 0.1), mock.patch.object(M.log, "warning", warning):
            try:
                async with sessions as db:
                    await db.execute("UPDATE counters SET count = 1 WHERE guild_id = ?", (1,))
                    if fails:
                        raise ValueError("the block fails")
            except ValueError:
                pass
        what = "rollback" if fails else "commit"
        check(
            len(lines) == 1 and "; 2 round trips)" in lines[0],
            f"a block whose {what} was slow is logged, with the {what} among its round trips ({[line[-60:] for line in lines]})",
        )
        check(released_at_warning == [1], "and its connection is back in the pool before anything is logged")
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
