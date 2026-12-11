"""Checks WordCounter's mysql.py and sql_batch.py safety: cursor closing, multi-statement cancellation/desync connection discard, rollback failure reset, UTF-8 byte sizing, and Decimal normalization."""

import asyncio
import decimal
import os
import sys

from asyncmy import errors

sys.path.insert(0, os.getcwd())
from cogs.utils import mysql as M
from cogs.utils import sql_batch

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeCursor:
    def __init__(self, conn, mode="ok", has_next=False):
        self.connection = conn
        self._connection = conn
        self.mode = mode
        self._result = type("Res", (), {"has_next": has_next})()
        self.description = (("v",),)
        self.rowcount = 1
        self.lastrowid = 0
        self.closed = False
        self.executed = []

    def mogrify(self, sql, args=None):
        return sql

    async def execute(self, sql, args=()):
        self.executed.append(sql)
        if self.mode == "cancel_execute":
            raise asyncio.CancelledError()
        if self.mode == "integrity":
            raise errors.IntegrityError(1062, "Duplicate entry")
        if self.mode == "out_of_sync":
            raise errors.ProgrammingError(2014, "Commands out of sync")
        if self.mode == "begin_error" and sql.startswith("START TRANSACTION"):
            self.connection.in_tx = True

    async def fetchall(self):
        if self.mode == "decimal":
            return [(decimal.Decimal("42"), decimal.Decimal("3.50"), "text")]
        return [(1,)]

    async def fetchone(self):
        return (decimal.Decimal("42"),)

    async def nextset(self):
        if self.mode == "cancel_nextset":
            raise asyncio.CancelledError()
        if self.mode == "boom_nextset":
            raise RuntimeError("mid-drain error")
        if self.mode == "mysql_has_next":
            raise errors.DataError(1406, "Data too long")
        if self.mode == "begin_error":
            raise errors.IntegrityError(1062, "Duplicate entry")
        return False

    async def close(self):
        self.closed = True
        if self.mode == "close_fails":
            raise RuntimeError("close failed")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()


class FakeConn:
    def __init__(self, mode="ok", rollback_fails=False):
        self.mode = mode
        self.rollback_fails = rollback_fails
        self.closed = False
        self.in_tx = False
        self.committed = 0
        self.rolled_back = 0
        self.cursors = []

    def cursor(self):
        cur = FakeCursor(self, mode=self.mode)
        self.cursors.append(cur)
        return cur

    @property
    def connected(self):
        return not self.closed

    def get_transaction_status(self):
        return self.in_tx

    async def ping(self, reconnect=False):
        pass

    async def commit(self):
        self.committed += 1
        self.in_tx = False

    async def rollback(self):
        self.rolled_back += 1
        if self.rollback_fails:
            raise RuntimeError("rollback failed")
        self.in_tx = False

    def close(self):
        self.closed = True


class FakePool:
    def __init__(self, conn):
        self.conn = conn
        self.released = 0

    async def acquire(self):
        return self.conn

    def release(self, conn):
        self.released += 1


class Owner:
    def __init__(self, pool):
        self.pool = pool
        self.db = None


async def main():
    # 1. sql_batch.run_many cancellation, mid-drain error, and Commands out of sync close the connection.
    for mode, has_next, expect_closed, label in (
        ("cancel_execute", False, True, "CancelledError during execute closes connection"),
        ("cancel_nextset", False, True, "CancelledError during nextset closes connection"),
        ("boom_nextset", False, True, "non-MySQL error mid-drain closes connection"),
        ("out_of_sync", False, True, "Commands out of sync closes connection"),
        ("mysql_has_next", True, True, "MySQL error with has_next=True closes connection"),
        ("integrity", False, False, "clean IntegrityError with has_next=False keeps connection open"),
    ):
        conn = FakeConn(mode=mode)
        cur = FakeCursor(conn, mode=mode, has_next=has_next)
        try:
            await sql_batch.run_many(cur, [("SELECT 1", ()), ("SELECT 2", ())])
            check(False, f"{label} should raise")
        except BaseException:
            check(conn.closed is expect_closed, label)

    # 2. sql_batch.run_many normalizes Decimal values identically to mysql._plain.
    conn = FakeConn(mode="decimal")
    cur = FakeCursor(conn, mode="decimal")
    outcomes = await sql_batch.run_many(cur, [("SELECT 1", ())])
    row = outcomes[0].rows[0]
    check(
        row == (42, 3.5, "text") and type(row[0]) is int and type(row[1]) is float,
        f"sql_batch.run_many normalizes Decimal ({row!r})",
    )

    # 3. UTF-8 byte sizing splits multi-byte emoji batches by encoded bytes.
    limit = sql_batch.MAX_BYTES
    sql_batch.MAX_BYTES = 100
    try:
        conn = FakeConn()
        cur = FakeCursor(conn)
        s = "SELECT '" + ("😀" * 20) + "'"
        out = await sql_batch.run_many(cur, [(s, ()), (s, ())])
        check(
            out.queries == 2 and len(cur.executed) == 2,
            f"sql_batch.run_many splits by UTF-8 bytes ({out.queries} queries)",
        )
    finally:
        sql_batch.MAX_BYTES = limit

    # 4. Session closes all cursors opened via execute, executemany, and run_many.
    conn = FakeConn(mode="decimal")
    pool = FakePool(conn)
    owner = Owner(pool)
    lock = M.SessionPool(owner)
    async with lock as db:
        c1 = await db.execute("SELECT 1")
        await c1.fetchone()
        await db.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)])
        out = await db.run_many([("SELECT 1", ())])
        check(out[0].rows == [(42, 3.5, "text")], "Session.run_many returns normalized Decimal rows")
    check(
        len(conn.cursors) == 3 and all(c.closed for c in conn.cursors),
        f"all 3 cursors closed on block exit ({[c.closed for c in conn.cursors]})",
    )

    # 5. CancelledError inside a SessionPool block closes the connection before it goes back to the pool.
    conn = FakeConn()
    pool = FakePool(conn)
    owner = Owner(pool)
    lock = M.SessionPool(owner)
    try:
        async with lock as db:
            await db.execute("SELECT 1")
            raise asyncio.CancelledError()
    except asyncio.CancelledError:
        pass
    check(
        conn.closed and lock.session is None and pool.released == 1,
        "CancelledError in a SessionPool block closes the connection and gives it back once",
    )

    # 6. Non-connection error after START TRANSACTION closes cursor, rolls back cleanly, and keeps connection healthy.
    conn = FakeConn(mode="begin_error")
    pool = FakePool(conn)
    owner = Owner(pool)
    lock = M.SessionPool(owner)
    try:
        async with lock as db:
            await db.execute("INSERT INTO t (a) VALUES (?)", (1,))
    except errors.IntegrityError:
        pass
    check(
        conn.cursors[0].closed and conn.rolled_back == 1 and not conn.closed,
        "IntegrityError after START TRANSACTION closes cursor and rolls back",
    )

    # 7. Rollback failure closes the connection, so the pool drops it and the next block gets a clean one, without masking the block's own IntegrityError.
    conn = FakeConn(mode="begin_error", rollback_fails=True)
    pool = FakePool(conn)
    owner = Owner(pool)
    lock = M.SessionPool(owner)
    try:
        async with lock as db:
            await db.execute("INSERT INTO t (a) VALUES (?)", (1,))
    except errors.IntegrityError:
        pass
    check(
        conn.closed and lock.session is None and pool.released == 1,
        "failed rollback closes the connection and gives it back once without masking the original error",
    )

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
