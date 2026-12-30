"""Checks WordCounter's mysql.py and sql_batch.py safety: cursor closing, multi-statement cancellation/desync connection discard, rollback failure reset, UTF-8 byte sizing, and Decimal normalization. It also looks at every read of the counts for what MariaDB would refuse."""

import asyncio
import decimal
import os
import re
import sys
from unittest import mock

from asyncmy import errors

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from cogs.utils import database as D
from cogs.utils import lookup as L
from cogs.utils import mysql as M
from cogs.utils import sql_batch
from wc_sqlite_db import SqliteSession, make_db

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
            raise errors.OperationalError(2014, "Command Out of Sync")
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


# MariaDB's reserved words that could pass for a column, a table or an alias, which SQLite takes without backticks.
RESERVED = {
    *("add", "all", "between", "both", "by", "change", "character", "check", "condition", "cross", "cube", "current"),
    *("cursor", "database", "default", "delayed", "desc", "distinct", "div", "each", "except", "exists", "explain"),
    *("fetch", "from", "group", "having", "ignore", "in", "index", "interval", "into", "is", "join", "key", "keys"),
    *("kill", "leading", "leave", "left", "like", "limit", "lines", "load", "lock", "long", "loop", "match", "mod"),
    *("natural", "not", "null", "on", "option", "or", "order", "out", "over", "partition", "primary", "procedure"),
    *("purge", "range", "read", "recursive", "references", "release", "rename", "repeat", "replace", "require"),
    *("restrict", "return", "returning", "revoke", "right", "rows", "row_number", "schema", "select", "separator"),
    *("set", "show", "signal", "table", "terminated", "then", "to", "trigger", "true", "undo", "union", "unique"),
    *("unlock", "update", "usage", "use", "using", "values", "when", "where", "while", "window", "with", "write"),
}


def parts(sql):
    """Every SELECT in a statement by itself, with what is in its brackets left out."""
    found, sql = [], " ".join(sql.split())
    while True:
        inner = re.search(r"\(([^()]*)\)", sql)
        text = inner.group(1) if inner else sql
        found += [part.strip() for part in re.split(r"\bUNION(?: ALL)?\b", text) if part.strip().startswith("SELECT ")]
        if inner is None:
            return found
        sql = sql[: inner.start()] + "[]" + sql[inner.end() :]


def ungrouped(select):
    """The columns a SELECT with a GROUP BY reads although it neither groups by them nor adds them up."""
    grouped = re.search(r" GROUP BY (.+?)(?= HAVING | ORDER BY | LIMIT |$)", select)
    if grouped is None:
        return []
    keys = {key.strip() for key in grouped.group(1).split(",")}
    picked = select.removeprefix("SELECT ").split(" FROM ")[0].split(",")
    names = [re.sub(r" AS \w+$", "", item.strip()) for item in picked]
    return [name for name in names if name not in keys and not re.search(r"\b(SUM|COUNT|MIN|MAX)\[\]|^\d+$", name)]


async def reads_for_mariadb():
    """What SQLite, which the other checks run on, takes and MariaDB refuses: a column that isn't grouped (ONLY_FULL_GROUP_BY), a reserved word without backticks, and a LIMIT, an OFFSET or an ID it can't hold. Every read of the counts is looked at."""
    check(
        ungrouped(parts("SELECT a, b, SUM(c) FROM t GROUP BY a")[-1]) == ["b"]
        and not ungrouped(parts("SELECT a, SUM(c) AS d FROM t GROUP BY a ORDER BY a")[-1])
        and len(parts("SELECT a FROM (SELECT b FROM t UNION ALL SELECT c FROM u) AS v WHERE a IN (SELECT 1)")) == 4,
        "the check itself finds a column that isn't grouped",
    )
    db, conn = make_db()
    conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (1, 7, 5)")
    conn.commit()
    asked, run_many, execute = [], SqliteSession.run_many, SqliteSession.execute

    async def noted_many(session, statements):
        asked.extend(statements)
        return await run_many(session, statements)

    async def noted(session, sql, args=()):
        asked.append((sql, args))
        return await execute(session, sql, args)

    frames, channels, huge = ("all", "today", "7d", "month", "year"), ((), (5, 6)), 2**70
    with mock.patch.object(SqliteSession, "run_many", noted_many), mock.patch.object(SqliteSession, "execute", noted):
        for metric in (*L.METRICS, "swears", "kw:gg"):
            for frame in frames if metric != "swears" else ("all",):
                for ids in channels:
                    for view in L.VIEWS:
                        await L.run(db, L.Query(1, metric, ids, 7 if view == "total" else None, frame, view=view))
        for frame in frames:
            for ids in channels:
                await L.overall(db, L.Query(1, channel_ids=ids, timeframe=frame))
                await L.keyword_leaders(db, 1, ids, L.window(frame), 7)
        for metric in D.LEADERBOARD_TABLES:
            for channel in (None, 5):
                await db.get_leaderboard(metric, 1, channel)
                for limit, offset in ((10, huge), (huge, 0), (-1, -1)):
                    await db.get_leaderboard_page(metric, 1, channel, limit, offset)
        L._global_kept.clear()
        for metric in ("words", "kw:gg"):
            await L.run(db, L.Query(1, metric, scope="global"))
        await db.get_member_totals_for_ids(1, range(1, 1201))
        await db.get_member_totals(1)
        await db.get_global_totals()
        await db.get_keyword_total(1, "gg")
        await db.get_user_stats_with_monthly(1, 7)
        await db.get_user_monthly_breakdown(1, 7)
        await db.get_channel_monthly_breakdown(1, 5)
        await db.get_rules(1)
        await db.get_kept_history(1)
        await db.get_member_coverage(1, 7)
    L._global_kept.clear()
    reads = {sql: args for sql, args in asked if sql.lstrip().startswith("SELECT")}
    loose = [sql for sql in reads if any(ungrouped(part) for part in parts(sql))]
    check(len(reads) > 100 and not loose, f"every column is grouped by or added up ({len(reads)} reads, {loose[:2]})")
    columns = {row[0] for row in conn.execute("SELECT c.name FROM sqlite_master t, pragma_table_info(t.name) c")}
    words = {*(RESERVED & {name.lower() for name in columns}), "rows", "ignore"}
    named = re.compile(rf"(?<!`)\b(?:{'|'.join(sorted(words))})\b(?!`)|\bAS (?:{'|'.join(sorted(RESERVED))})\b", re.I)
    bare = [sql for sql in reads if named.search(sql)]
    check(not bare, f"no reserved word is a name without backticks ({bare[:2]})")
    numbers = [arg for _, args in asked for arg in args if isinstance(arg, int)]
    bounds = [int(n) for sql in reads for n in re.findall(r"\b(?:LIMIT|OFFSET) (-?\d+)", sql)]
    paged = [args[-2:] for sql, args in asked if re.search(r"LIMIT \? OFFSET \?", sql)]
    check(
        paged and all(0 <= n < 2**63 for n in (*numbers, *bounds)),
        f"every LIMIT, OFFSET and ID sent fits in 64 bits and isn't below 0 ({max(numbers)}, {min(numbers)}, {len(paged)} pages)",
    )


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

    await reads_for_mariadb()

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(1 if FAILS else 0)
