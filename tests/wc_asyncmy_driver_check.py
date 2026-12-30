"""WordCounter's database layer on asyncmy's own Connection, Pool and cursors, with only the wire faked (tests/helpers/asyncmy_wire.py): lazy transactions, the sync cursor(), connection_closed, run_many's multi-statement query with mogrify and nextset, Decimal values, the pool's flags, a pool that fails or is cancelled partway through opening or can't be closed in time (no connection stays open), a cancelled read, keep_warm.fresh against the pool's recycle check, and the driver's escaping. Also that nothing imports aiomysql or PyMySQL any more.

Run from the WordCounter root:
    .venv\\Scripts\\python.exe tests\\wc_asyncmy_driver_check.py
"""

import ast
import asyncio
import datetime
import decimal
import logging
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import asyncmy  # noqa: E402
from asyncmy import errors  # noqa: E402
from asyncmy.constants import CLIENT  # noqa: E402
from asyncmy.cursors import Cursor as DriverCursor  # noqa: E402

import asyncmy_wire as W  # noqa: E402
from cogs import analyze_chat as A  # noqa: E402
from cogs.utils import database as D, keep_warm, mysql as M, resilience, sql_batch  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def lock_for(conn):
    pool = W.make_pool([conn])
    owner = SimpleNamespace(pool=pool, db=None)
    lock = M.SessionPool(owner)
    # Used a moment ago, so the first block doesn't ping it.
    lock.mark_used(conn)
    return lock, pool, owner


async def lazy_transactions():
    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        cur = await db.execute("SELECT 1")
        check(await cur.fetchone() == (1,), "a read on asyncmy's own cursor returns its row")
    check(
        conn.wire.trips == ["SELECT 1"],
        f"a block that only reads sends its read and nothing else, no BEGIN or COMMIT ({conn.wire.trips})",
    )

    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        await db.execute("UPDATE t SET a = ? WHERE b = ?", (1, 2))
        await db.execute("UPDATE t SET a = ? WHERE b = ?", (3, 4))
    trips = conn.wire.trips
    check(
        trips[0] == "START TRANSACTION;\nUPDATE t SET a = 1 WHERE b = 2"
        and trips[1] == "UPDATE t SET a = 3 WHERE b = 4"
        and trips[2] == "COMMIT"
        and len(trips) == 3,
        f"the first write opens the transaction in its own round trip, the second goes alone, and the block commits once ({trips})",
    )
    check(
        not conn.get_transaction_status() and pool.freesize == 1,
        "after the commit the connection is out of its transaction and back in the pool",
    )

    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    try:
        async with lock as db:
            await db.execute("UPDATE t SET a = ?", (1,))
            raise ValueError("boom")
    except ValueError:
        pass
    check(
        conn.wire.trips[-1] == "ROLLBACK" and pool.freesize == 1 and not W_closed(conn),
        "a block that raised after writing rolls back and keeps the connection",
    )

    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        await db.executemany("INSERT INTO t (a, b) VALUES (?, ?)", [(1, 2), (3, 4)])
    check(
        conn.wire.trips[0] == "START TRANSACTION;\nINSERT INTO t (a, b) VALUES (1, 2), (3, 4)"
        and conn.wire.trips[-1] == "COMMIT",
        f"executemany folds its rows into one INSERT and opens the transaction in the same round trip ({conn.wire.trips[:1]})",
    )


def W_closed(conn):
    return sql_batch.connection_closed(conn)


async def sync_cursor_and_closed():
    conn = W.make_connection()
    cur = conn.cursor()
    check(
        isinstance(cur, asyncmy.cursors.Cursor) and not asyncio.iscoroutine(cur),
        "asyncmy's Connection.cursor() hands back the cursor itself, not a coroutine",
    )
    check(not sql_batch.connection_closed(conn), "an open connection isn't closed")
    conn._proto.eof = True
    check(
        conn.connected and sql_batch.connection_closed(conn),
        "a connection whose server hung up (asyncmy still says connected) counts as closed",
    )
    conn = W.make_connection()
    conn.close()
    check(sql_batch.connection_closed(conn), "a closed connection counts as closed")
    check(not sql_batch.connection_closed(SimpleNamespace()), "something with neither attribute counts as open")


async def run_many_on_real_cursor():
    answers = {
        "SELECT SUM(a) FROM t": [(decimal.Decimal("42"), decimal.Decimal("3.50"))],
        "UPDATE t SET a = 1 WHERE b = 'it''s'": 2,
    }

    def answer(sql):
        return answers.get(sql, 0) if not sql.startswith("SELECT 7") else [(7,)]

    conn = W.make_connection(answer)
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        outcomes = await db.run_many(
            [("SELECT SUM(a) FROM t", ()), ("UPDATE t SET a = ? WHERE b = ?", (1, "it's")), ("SELECT 7", ())]
        )
    first = conn.wire.trips[0]
    check(
        first == "START TRANSACTION;\nSELECT SUM(a) FROM t;\nUPDATE t SET a = 1 WHERE b = 'it\\'s';\nSELECT 7",
        f"run_many sends the statements as one query, escaped by asyncmy's mogrify, opening the transaction in it ({first!r})",
    )
    check(
        [o.rows for o in outcomes] == [[(42, 3.5)], [], [(7,)]],
        f"each statement's result comes back in order through nextset, Decimal as int or float ({[o.rows for o in outcomes]})",
    )
    check(
        isinstance(outcomes[0].rows[0][0], int) and isinstance(outcomes[0].rows[0][1], float),
        "a whole Decimal becomes int and the rest float",
    )


async def pool_flags():
    given = {}

    def make_pool(**kwargs):
        given.update(kwargs)
        return SimpleNamespace(cond=asyncio.Condition(), fill_free_pool=mock.AsyncMock())

    with (
        mock.patch.object(asyncmy, "Pool", make_pool),
        mock.patch.object(M.config, "MYSQL_HOST", "db.example"),
        mock.patch.object(M.config, "MYSQL_USER", "u"),
    ):
        await M.create_pool()
    check(
        given.get("client_flag", 0) & CLIENT.FOUND_ROWS and given["client_flag"] & CLIENT.MULTI_STATEMENTS,
        "the pool asks for FOUND_ROWS (rowcount counts matched rows) and multi-statement queries",
    )
    check(
        given.get("autocommit") is True
        and given.get("minsize") == min(M.POOL_MIN, M.config.MYSQL_POOL_MAX)
        and given.get("maxsize") == M.config.MYSQL_POOL_MAX
        and given.get("database") is not None
        and given.get("charset") == "utf8mb4",
        f"up to MYSQL_POOL_MAX connections ({given.get('maxsize')}), POOL_MIN kept open ({given.get('minsize')}), autocommit on, the database by asyncmy's `database` name, utf8mb4",
    )
    check(
        M.POOL_MIN == 2 and [M.pool_min(n) for n in (1, 2, 4, 15)] == [1, 2, 2, 2],
        "the pool keeps 2 connections open, or 1 when MYSQL_POOL_MAX is 1, so asyncmy never gets a minsize above its maxsize",
    )
    check(
        given.get("read_timeout") == M.DATABASE_READ_SECONDS and M.DATABASE_READ_SECONDS > 50,
        f"the pool gives up on an answer after DATABASE_READ_SECONDS ({given.get('read_timeout')}), longer than the host's innodb_lock_wait_timeout of 50 s",
    )

    async def refuse(**kwargs):
        raise errors.OperationalError(1045, "Access denied")

    with (
        mock.patch.object(W.asyncmy_pool, "connect", refuse),
        mock.patch.object(M.config, "MYSQL_HOST", "db.example"),
        mock.patch.object(M.config, "MYSQL_USER", "u"),
    ):
        try:
            await M.create_pool()
            raised = None
        except errors.OperationalError as error:
            raised = error
    check(
        raised is not None and raised.args[0] == 1045,
        "a refused login (asyncmy's OperationalError 1045) is raised at once",
    )


async def partial_pools():
    """The pool's first connections open side by side, on asyncmy's own Pool; a try that ends before the last one closes those it opened."""

    async def opening(at_second, tls=False):
        """Opens the pool with a second connection that fails or hangs; returns (the pool or the error, the connections made)."""
        made, second = [], asyncio.Event()

        async def connect(**kwargs):
            await asyncio.sleep(0)
            if len(made) == 1 and at_second is not None:
                second.set()
                if isinstance(at_second, Exception):
                    raise at_second
                await asyncio.Event().wait()
            made.append(W.make_connection(lambda sql: [("Ssl_cipher", "")], columns=("name", "value")))
            return made[-1]

        with (
            mock.patch.object(W.asyncmy_pool, "connect", connect),
            mock.patch.object(M.config, "MYSQL_HOST", "db.example"),
            mock.patch.object(M.config, "MYSQL_USER", "u"),
            mock.patch.object(M.config, "MYSQL_POOL_MAX", 8),
            mock.patch.object(M.config, "MYSQL_SSL_CA", ""),
            mock.patch.object(M.config, "MYSQL_SSL_MODE", "required" if tls else "disabled"),
        ):
            task = asyncio.create_task(M.create_pool())
            if at_second == "hangs":
                await asyncio.wait_for(second.wait(), 2)
                task.cancel()
            got = (await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2))[0]
        return got, made

    unreachable = errors.OperationalError(2003, "Can't connect to MySQL server")
    for at_second, tls, expected, count, what in (
        (unreachable, False, errors.OperationalError, 1, "the second connection fails"),
        ("hangs", False, asyncio.CancelledError, 1, "the start is cancelled while the second connection opens"),
        (None, True, RuntimeError, 2, "the connection isn't encrypted though MYSQL_SSL_MODE asks for it"),
    ):
        got, made = await opening(at_second, tls)
        left = [conn for conn in made if conn.connected]
        check(
            isinstance(got, expected) and len(made) == count and not left,
            f"when {what}, every connection already open is closed ({type(got).__name__}, {len(made)} made, {len(left)} left open)",
        )
    got, made = await opening(None)
    check(
        isinstance(got, asyncmy.Pool)
        and got.minsize == M.POOL_MIN == got.freesize == len(made)
        and all(conn.connected for conn in made),
        "a pool that opens whole keeps its first connections open and free",
    )
    for conn in made:
        conn.close()

    # Each connection takes several round trips to open, so the first ones open side by side: none ends its handshake before all have begun it.
    begun, everyone = 0, asyncio.Event()

    async def connect(**kwargs):
        nonlocal begun
        begun += 1
        if begun == M.POOL_MIN:
            everyone.set()
        await everyone.wait()
        return W.make_connection()

    with (
        mock.patch.object(W.asyncmy_pool, "connect", connect),
        mock.patch.object(M.config, "MYSQL_HOST", "db.example"),
        mock.patch.object(M.config, "MYSQL_USER", "u"),
        mock.patch.object(M.config, "MYSQL_POOL_MAX", 4),
        mock.patch.object(M.config, "MYSQL_SSL_MODE", "disabled"),
    ):
        try:
            pool = await asyncio.wait_for(M.create_pool(), 1)
        except TimeoutError:
            pool = None
    check(
        pool is not None and pool.freesize == begun == M.POOL_MIN and not pool.cond.locked(),
        f"the pool's first connections open at the same time, and no more than those ({begun} begun)",
    )
    if pool is not None:
        M.close_at_once(pool)


async def host_limit():
    """The host allows a database user 5 connections and refuses the next with error 1203. With MYSQL_POOL_MAX unset the pool stops at 4, and everything past that waits its turn."""
    made, most = [], 0

    async def connect(**kwargs):
        nonlocal most
        await asyncio.sleep(0.005)
        if sum(conn.connected for conn in made) >= 5:
            raise errors.OperationalError(1203, "User already has more than 'max_user_connections' active connections")
        made.append(W.make_connection())
        made[-1].wire.delay = 0.005
        most = max(most, sum(conn.connected for conn in made))
        return made[-1]

    async def reads(sessions):
        for _ in range(3):
            async with sessions as session:
                await session.execute("SELECT 1")

    with (
        mock.patch.object(W.asyncmy_pool, "connect", connect),
        mock.patch.object(M.config, "MYSQL_HOST", "db.example"),
        mock.patch.object(M.config, "MYSQL_USER", "u"),
        mock.patch.object(M.config, "MYSQL_SSL_MODE", "disabled"),
        mock.patch.object(M.config, "MYSQL_POOL_MAX", M.config._parse_pool_max("")),
    ):
        pool = await M.create_pool()
        sessions = M.SessionPool(SimpleNamespace(pool=pool))
        warm = asyncio.create_task(keep_warm.keep_warm(pool, every=0.002))
        results = await asyncio.wait_for(
            asyncio.gather(*(reads(sessions) for _ in range(50)), return_exceptions=True), 30
        )
        warm.cancel()
        await asyncio.gather(warm, return_exceptions=True)
    failed = [result for result in results if result is not None]
    check(
        not failed and most == 4 and not pool._used,
        f"50 tasks wanting the database at once open 4 connections at most, and all of them get their turn ({most} open, {len(failed)} refused)",
    )
    for conn in made:
        conn.close()


async def close_cut_off():
    """A database that stopped answering as the bot stops: the pool's goodbye hangs, and once its time is up every connection is closed, the free ones too."""
    conns = [W.make_connection() for _ in range(4)]

    async def silent():
        await asyncio.Event().wait()

    for conn in conns:
        conn.ensure_closed = silent
    db = D.WordCounterDatabase(SimpleNamespace())
    pool = db.pool = W.make_pool(conns)
    in_use = await db.pool.acquire()
    with mock.patch.object(D, "POOL_CLOSE_SECONDS", 0.05), mock.patch.object(D.log, "warning") as warned:
        await asyncio.wait_for(db.close(), 2)
    left = [conn for conn in conns if conn.connected]
    check(
        not in_use.connected and not left and warned.call_count == 1,
        f"a pool that can't be closed in time leaves no connection open, in use or free ({len(left)} left open)",
    )
    check(pool.size == 0, f"and the pool no longer counts the connections it closed ({pool.size} counted)")


async def missing_settings():
    """What stops the start is the settings with no default, and the error names those."""
    for host, user in (("", "u"), ("db.example", "")):
        with mock.patch.object(M.config, "MYSQL_HOST", host), mock.patch.object(M.config, "MYSQL_USER", user):
            try:
                await M.create_pool()
                said = ""
            except RuntimeError as error:
                said = str(error)
        check(
            "MYSQL_HOST" in said
            and "MYSQL_USER" in said
            and not any(name in said for name in ("MYSQL_PORT", "MYSQL_DB")),
            f"with MYSQL_HOST {host!r} and MYSQL_USER {user!r} the error asks for the two that are needed ({said!r})",
        )


def added_columns_match():
    """A database made today and one upgraded to today have the same columns: each ADDED_COLUMNS definition is the one in its CREATE TABLE."""
    tables = {D.CREATED_TABLE.match(statement).group(1): statement for statement in D.EVERY_TABLE}
    differ = [
        f"{table}.{column}"
        for table, column, definition in D.ADDED_COLUMNS
        if not re.search(rf"[\s(`]{column}`? {re.escape(definition)}\s*[,)]", tables.get(table, ""))
    ]
    check(not differ, f"every column added later is written the same in its CREATE TABLE ({differ})")


async def cancelled_read():
    conn = W.make_connection()
    lock, pool, owner = lock_for(conn)
    conn.wire.delay = 5

    async def block():
        async with lock as db:
            await db.execute("SELECT 1")

    task = asyncio.create_task(block())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    check(
        sql_batch.connection_closed(conn) and lock.session is None,
        "a block cancelled mid-read leaves its connection closed (asyncmy's _close_on_cancel), the block over and a ping due",
    )
    check(pool.freesize == 0 and not pool._used, "asyncmy's pool drops the closed connection instead of keeping it")

    conn = W.make_connection(read_timeout=0.05)
    lock, pool, owner = lock_for(conn)
    conn.wire.delay = 5
    try:
        async with lock as db:
            await db.execute("UPDATE t SET a = ?", (1,))
        raised = None
    except errors.OperationalError as error:
        raised = error
    check(
        raised is not None and raised.args[0] == 2013 and sql_batch.connection_lost(raised),
        "a write with no answer within read_timeout raises asyncmy's OperationalError 2013, a broken connection",
    )
    check(
        sql_batch.connection_closed(conn)
        and lock.session is None
        and pool.freesize == 0
        and "ROLLBACK" not in conn.wire.trips,
        "after a read timeout the connection is closed and dropped, the lock is free, a ping is due, and no ROLLBACK is sent on the dead socket",
    )

    # Server hangs up after a write succeeds and before COMMIT: must raise OperationalError 2013 instead of silently dropping the transaction.
    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    raised = None
    try:
        async with lock as db:
            await db.execute("UPDATE t SET a = ?", (1,))
            conn._proto.eof = True
    except errors.OperationalError as error:
        raised = error
    check(
        raised is not None
        and raised.args[0] == 2013
        and sql_batch.connection_lost(raised)
        and not conn.connected
        and pool.freesize == 0
        and lock.session is None
        and "COMMIT" not in conn.wire.trips,
        "a write block whose server hung up before COMMIT raises 2013, closes and drops the connection, and frees the lock",
    )

    # Read-only block whose server hangs up before exit: read succeeded, so no error, but the dead connection is closed and dropped.
    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        await db.execute("SELECT 1")
        conn._proto.eof = True
    check(
        not conn.connected and pool.freesize == 0 and lock.session is None,
        "a read-only block whose server hung up before exit closes and drops the dead connection cleanly",
    )

    # Cancelled block on a half-closed socket (_stream_broken=True, connected=True) still closes the connection so the pool drops it.
    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    try:
        async with lock as db:
            await db.execute("SELECT 1")
            conn._proto.eof = True
            raise asyncio.CancelledError()
    except asyncio.CancelledError:
        pass
    check(
        not conn.connected and pool.freesize == 0 and lock.session is None,
        "a cancelled block on a hung-up socket still closes the connection so the pool drops it instead of keeping it free",
    )

    # SessionPool.__aenter__ bounds its ping(reconnect=True) by PING_TIMEOUT_SECONDS so a silent socket can't hold a block for 60 s.
    conn = W.make_connection()
    conn.wire.delay = 5
    lock, pool, _ = lock_for(conn)
    lock._broken.add(conn)
    with mock.patch.object(keep_warm, "PING_TIMEOUT_SECONDS", 0.05):
        try:
            async with lock:
                pass
            ping_err = None
        except Exception as error:
            ping_err = error
    check(
        isinstance(ping_err, errors.OperationalError)
        and ping_err.args[0] == 2013
        and not conn.connected
        and pool.freesize == 0
        and lock.session is None,
        f"SessionPool.__aenter__ cuts off a silent ping at PING_TIMEOUT_SECONDS, closes and drops the connection, and opens no block; what it raises is a lost database connection ({ping_err!r})",
    )


async def keep_warm_against_recycle():
    loop = asyncio.get_running_loop()
    conn = W.make_connection(loop=loop)
    pool = W.make_pool([conn], recycle=M.RECYCLE_SECONDS)
    conn._last_usage = loop.time() - (M.RECYCLE_SECONDS + 10)
    keep_warm.fresh(conn)
    try:
        got = await asyncio.wait_for(pool.acquire(), 0.2)
    except TimeoutError:
        got = None
    check(
        got is conn, "a connection marked fresh after a ping is handed out again by asyncmy's pool past the recycle age"
    )
    if got is not None:
        pool.release(got)
    opened = []

    def opener():
        opened.append(W.make_connection(loop=loop))
        return opened[-1]

    stale = W.make_connection(loop=loop)
    pool = W.make_pool([stale], recycle=M.RECYCLE_SECONDS, opener=opener)
    stale._last_usage = loop.time() - (M.RECYCLE_SECONDS + 10)
    got = await asyncio.wait_for(pool.acquire(), 1)
    check(
        got is not stale and opened == [got] and not stale.connected,
        "without fresh, asyncmy's pool closes a connection idle past the recycle age and opens a new one",
    )

    conn = W.make_connection()
    conn._last_usage = 0.0
    await keep_warm.ping(conn)
    check(
        conn._last_usage == 0.0 and conn.wire.trips == ["PING"],
        "a ping alone doesn't move _last_usage, which is why fresh is needed",
    )


async def escaping_and_logger():
    conn = W.make_connection()
    cur = conn.cursor()
    check(
        cur.mogrify("SELECT %s IN %s", (1, (2, 3))) == "SELECT 1 IN (2,3)",
        "asyncmy writes a tuple value as a list of values",
    )
    for value, written in (
        ([2, 3], "SELECT (2,3)"),
        ({2}, "SELECT (2)"),
        (bytearray(b"x"), "SELECT _binary X'78'"),
        (b"x", "SELECT _binary X'78'"),
    ):
        check(
            cur.mogrify("SELECT %s", (value,)) == written,
            f"asyncmy writes a {type(value).__name__} value as {written[7:]}",
        )
    check(
        logging.getLogger("asyncmy").level == logging.ERROR, "the asyncmy logger shows only errors, not MySQL's notes"
    )
    check(
        issubclass(M.DatabaseError, errors.MySQLError) and M.DatabaseError is errors.MySQLError,
        "DatabaseError is asyncmy's MySQLError",
    )
    check(
        all(
            sql_batch.connection_lost(error)
            for error in (
                errors.OperationalError(2013, "Lost connection"),
                errors.OperationalError("no number"),
                errors.InterfaceError(0, "Not connected"),
                ConnectionResetError(),
                TimeoutError(),
                EOFError(),
            )
        )
        and not any(
            sql_batch.connection_lost(error)
            for error in (
                errors.OperationalError(1213, "Deadlock"),
                errors.IntegrityError(1062, "Duplicate entry"),
                ValueError(),
            )
        ),
        "a lost connection is told from a refused statement by the error's number (2013, a read timeout, against 1213)",
    )


def refusing(code, needle):
    """An `answer` for make_connection under which the server refuses every statement that has `needle` in it with MySQL's error `code`."""

    def answer(sql):
        if needle in sql:
            raise errors.OperationalError(code, "refused")
        return 1

    return answer


async def refused_statements():
    """MySQL refusing one statement is not a lost connection: the socket is in step, so it is rolled back and used again."""
    for code in (1205, 1213, 1054, 1061, 1317, 1690, 3819):
        conn = W.make_connection(refusing(code, "b = 2"))
        lock, pool, _ = lock_for(conn)
        raised = None
        try:
            async with lock as db:
                await db.execute("UPDATE t SET a = 1")
                await db.run_many([("UPDATE t SET b = 1", ()), ("UPDATE t SET b = 2", ()), ("UPDATE t SET b = 3", ())])
        except errors.OperationalError as error:
            raised = error
        check(
            raised is not None
            and raised.args[0] == code
            and conn.connected
            and pool.freesize == 1
            and conn.wire.trips[-1] == "ROLLBACK"
            and conn not in lock._broken,
            f"error {code} keeps the connection: the block is rolled back and the pool gets it back with no ping due ({conn.wire.trips[-1]!r}, connected={conn.connected})",
        )
    for code in (2006, 2013, 2014, 1053, 1927, 4031):
        conn = W.make_connection(refusing(code, "SET b"))
        lock, pool, _ = lock_for(conn)
        raised = None
        try:
            async with lock as db:
                await db.execute("UPDATE t SET a = 1")
                await db.execute("UPDATE t SET b = 1")
        except errors.OperationalError as error:
            raised = error
        check(
            raised is not None and raised.args[0] == code and not conn.connected and pool.freesize == 0,
            f"error {code} means the connection is gone or out of step, so it is closed and the pool drops it",
        )

    # Another process added the first missing index meanwhile: it is passed over, the others are still added, and the block ends normally.
    index_name = D.ADDED_INDEXES[0][1]
    additions = [(table, f"ADD INDEX `{name}` ({columns})") for table, name, columns in D.ADDED_INDEXES]
    conn = W.make_connection(refusing(1061, f"`{index_name}`"))
    lock, pool, owner = lock_for(conn)
    layer = D.WordCounterDatabase(bot=None)
    layer.pool, layer.db_session = pool, M.SessionPool(layer)
    layer.db_session.mark_used(conn)
    failed = None
    try:
        async with layer.db_session:
            await layer._change_tables([], additions)
    except errors.MySQLError as error:
        failed = error
    alone = [trip for trip in conn.wire.trips if trip.count("ADD INDEX") == 1]
    check(
        failed is None and len(alone) == len(D.ADDED_INDEXES) and conn.connected,
        f"an index that exists already (1061) refuses the batch, so each is then added alone and that one passed over ({failed!r}, {len(alone)} sent alone)",
    )
    check(
        not any("START TRANSACTION" in trip or trip == "COMMIT" for trip in conn.wire.trips),
        f"ALTER TABLE opens no transaction, which it would end by itself ({conn.wire.trips[:2]})",
    )
    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)
    async with lock as db:
        for statement in ("ALTER TABLE `channels` ADD x INT", "DROP TABLE ignore_old", "TRUNCATE TABLE jar"):
            await db.execute(statement)
        check(db.touches_kept, "a change to the definition of a kept table still makes the layer forget its rows")
    check(len(conn.wire.trips) == 3, f"three table changes are three round trips ({conn.wire.trips})")


async def refused_counts():
    """What happens to waiting counts when the database refuses the batch: only a row refused for its own value is dropped."""
    for code, kept, saved in ((1690, 0, 1), (1292, 0, 1), (1213, 2, 0), (1205, 2, 0), (1142, 2, 0), (2013, 2, 0)):
        conn = W.make_connection(refusing(code, "777"))
        layer = D.WordCounterDatabase(bot=None)
        layer.pool, layer.db_session = W.make_pool([conn]), M.SessionPool(layer)
        layer.db_session.mark_used(conn)
        layer._activity.add(("server", (1, 2)), 777)
        layer._activity.add(("server", (1, 3)), 4)
        try:
            async with layer.db_session as session:
                await layer.flush_into(session)
        except errors.OperationalError:
            pass
        left = len(dict(layer._activity.take().items()))
        commits = conn.wire.trips.count("COMMIT")
        check(
            left == kept and commits == saved,
            f"a batch refused with {code}: {kept} rows still waiting and {saved} saved ({left} waiting, {commits} commits)",
        )


async def refused_commits():
    """What happens to waiting counts when their COMMIT fails: they go on waiting when it surely wasn't carried out, and are let go only when it may have been, so none is added twice. With one row of the batch refused, its halves are written on their own, and the same holds for the half whose COMMIT failed; the ones after it always wait."""
    for name, trouble, kept in (
        ("refused (1213)", errors.OperationalError(1213, "Deadlock"), True),
        ("never sent (2006)", errors.OperationalError(2006, "gone away"), True),
        ("never sent (Not connected)", errors.InterfaceError(0, "Not connected"), True),
        ("sent and never answered (2013)", errors.OperationalError(2013, "Lost connection"), False),
        ("cut off", asyncio.CancelledError(), False),
    ):
        for way, answer, left_when_lost in (("at once", None, 0), ("in halves", refusing(1690, "777"), 2)):
            conn = W.make_connection(answer)
            failing_ok(conn, "COMMIT", trouble)
            layer = D.WordCounterDatabase(bot=None)
            layer.pool, layer.db_session = W.make_pool([conn]), M.SessionPool(layer)
            layer.db_session.mark_used(conn)
            for user, amount in ((2, 4), (3, 5), (4, 777)):
                layer._activity.add(("server", (1, user)), amount)
            logged = mock.Mock()
            raised = None
            with mock.patch.object(D.log, "error", logged):
                try:
                    async with layer.db_session as session:
                        await layer.flush_into(session)
                except (errors.MySQLError, asyncio.CancelledError) as error:
                    raised = error
            left = len(dict(layer._activity.take().items()))
            unsure = any("outcome isn't known" in str(call.args[0]) for call in logged.call_args_list)
            check(
                raised is not None
                and left == (3 if kept else left_when_lost)
                and unsure is (not kept and isinstance(trouble, Exception))
                and conn.wire.trips.count("COMMIT") == 1,
                f"counts written {way} whose COMMIT was {name}: {left} rows still waiting, {'said to be unsure' if unsure else 'no word of doubt'} ({raised!r})",
            )


async def lost_resets():
    """Deleting a server's counts makes every total kept from before it be read again, also when the COMMIT's answer was lost: the counts may be gone."""
    for name, reset in (
        ("reset_counts", lambda db: db.reset_counts(5)),
        ("allow_reanalysis", lambda db: db.allow_reanalysis(5)),
        ("reset_entire_server", lambda db: db.reset_entire_server(5)),
    ):
        # No analysis is saved, or the reset would be refused before it wrote anything.
        conn = W.make_connection(lambda sql: [] if sql.lstrip().startswith("SELECT") else 0)
        failing_ok(conn, "COMMIT", errors.OperationalError(2013, "Lost connection"))
        layer = D.WordCounterDatabase(bot=None)
        layer.pool, layer.db_session = W.make_pool([conn]), M.SessionPool(layer)
        layer.db_session.mark_used(conn)
        before, raised = layer.counts_version(5), None
        try:
            await reset(layer)
        except errors.MySQLError as error:
            raised = error
        check(
            isinstance(raised, M.LostCommit) and layer.counts_version(5) != before,
            f"{name} whose COMMIT's answer was lost still makes the kept totals be read again ({raised!r})",
        )


async def one_server_forgotten():
    """A write to one server's settings or keywords makes the layer forget that server's kept rows and nobody else's, and a write with nothing in it doesn't borrow a connection."""

    def answer(sql):
        if sql.startswith("SELECT value FROM guild_settings"):
            return [("1000",)]
        return [] if sql.startswith("SELECT") else 1

    def layer_on(conn):
        layer = D.WordCounterDatabase(bot=None)
        layer.pool, layer.db_session = W.make_pool([conn]), M.SessionPool(layer)
        layer.db_session.mark_used(conn)
        forgotten = []
        layer.forget_kept = lambda guild_id=None: forgotten.append(guild_id)
        return layer, forgotten

    for name, write in (
        ("reset_counts", lambda db: db.reset_counts(5)),
        ("allow_reanalysis", lambda db: db.allow_reanalysis(5)),
        ("finish_analysis_run", lambda db: db.finish_analysis_run(5, {}, [], reanalysis_since=time.time())),
        ("reset_entire_server", lambda db: db.reset_entire_server(5)),
        ("add_keywords", lambda db: db.add_keywords(5, ["hello"], "server")),
        ("dismiss_update_notice", lambda db: db.dismiss_update_notice(5)),
    ):
        layer, forgotten = layer_on(W.make_connection(answer))
        await write(layer)
        check(forgotten and set(forgotten) == {5}, f"{name} forgets the kept rows of its own server only ({forgotten})")

    for name, write in (
        ("add_watched_channels", lambda db: db.add_watched_channels(5, [])),
        ("remove_watched_channels", lambda db: db.remove_watched_channels(5, [])),
        ("add_ignored_channels", lambda db: db.add_ignored_channels(5, [])),
        ("remove_keywords", lambda db: db.remove_keywords(5, [])),
    ):
        conn = W.make_connection(answer)
        layer, forgotten = layer_on(conn)
        borrowed = []
        acquire = layer.pool.acquire
        layer.pool.acquire = lambda acquire=acquire, borrowed=borrowed: borrowed.append(1) or acquire()
        await write(layer)
        check(
            not conn.wire.trips and not borrowed and not forgotten,
            f"{name} with nothing to write leaves the database alone ({len(conn.wire.trips)} trips, {len(borrowed)} connections)",
        )


async def cancelled_cleanup():
    """What a refused statement raises when closing its cursor goes wrong too: a cancellation is never swallowed, and any other error never hides the refusal."""
    calls = {
        "execute": lambda db: db.execute("INSERT INTO t (a) VALUES (?)", (1,)),
        "executemany in one statement": lambda db: db.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)]),
        "executemany in several": lambda db: db.executemany("DELETE FROM t WHERE a = ?", [(1,), (2,)]),
        "run_many": lambda db: db.run_many([("DELETE FROM t WHERE a = 1", ()), ("DELETE FROM t WHERE a = 2", ())]),
    }

    def refuse(sql):
        raise errors.IntegrityError(1062, "Duplicate entry")

    for name, call in calls.items():
        for broken, expected in ((asyncio.CancelledError(), asyncio.CancelledError), (RuntimeError("close"), None)):

            class Closing(DriverCursor):
                async def close(self, error=broken):
                    raise error

            conn = W.make_connection(refuse)
            conn.cursor = lambda conn=conn, kind=Closing: kind(conn)
            raised = None
            try:
                await call(M.Session(conn))
            except BaseException as error:
                raised = error
            check(
                isinstance(raised, expected or errors.IntegrityError) and not conn.connected,
                f"{name}: refused, and closing its cursor raises {type(broken).__name__}: {type(raised).__name__} comes out and the connection is closed (connected={conn.connected})",
            )


async def row_batches():
    """Statements of many rows: none is bigger than MAX_BYTES once the driver has escaped it, a VALUES group may hold a literal beside its placeholders, and the count of a statement run in parts is the count of all of them."""
    conn = W.make_connection()
    cursor = conn.cursor()
    insert = "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b = VALUES(b)"
    day = datetime.datetime(2026, 12, 26, 23, 59, 59, 999999)
    values = {
        "emoji": "😀" * 200,
        "double quotes": '"' * 400,
        "backslashes": "\\" * 400,
        "null characters": "\0" * 400,
        "bytes": b"\xff" * 400,
        "nothing": None,
        "a long number": -(2**63),
        "a float": -1.2345678901234567e-300,
        "a decimal": decimal.Decimal("-12345678901234567890.1234567890"),
        "a date and time": day,
        "true": True,
    }
    for name, value in values.items():
        rows = [(number, value) for number in range(300)]
        with mock.patch.object(sql_batch, "MAX_BYTES", 5_000):
            statements = sql_batch.many_rows(insert, rows)
        sizes = [len(cursor.mogrify(sql, args).encode("utf-8")) for sql, args in statements]
        sent = [args[at : at + 2] for _, args in statements for at in range(0, len(args), 2)]
        check(
            max(sizes) <= 5_000 and sent == rows,
            f"300 rows of {name}: {len(statements)} statements, the biggest {max(sizes)} bytes of 5,000, every row in order",
        )

    periods = "INSERT IGNORE INTO tracking_periods (guild_id, started, ended) VALUES (?, ?, NULL)"
    statements = sql_batch.many_rows(periods, [(number, 5) for number in range(100)], mark="?")
    check(
        len(statements) == 1 and statements[0][0].count("(?, ?, NULL)") == 100 and len(statements[0][1]) == 200,
        f"100 rows with a literal NULL among the placeholders are one statement ({len(statements)})",
    )
    for group in ("(0, ?)", "(?, -1.5, ?)", "( NULL , ? )"):
        marks = group.count("?")
        statements = sql_batch.many_rows(f"INSERT INTO t VALUES {group}", [(1,) * marks, (2,) * marks], mark="?")
        check(
            [sql for sql, _ in statements] == [f"INSERT INTO t VALUES {group}, {group}"],
            f"a group of {group} is repeated as it is written ({statements})",
        )
    for sql in ("INSERT INTO t VALUES (NOW(), ?)", "INSERT INTO t VALUES (1, 2)", "DELETE FROM t WHERE a = ?"):
        rows = [(1,), (2,)] if "?" in sql else [(), ()]
        check(len(sql_batch.many_rows(sql, rows, mark="?")) == 2, f"{sql} stays one statement a row")

    conn = W.make_connection(lambda sql: 1)
    lock, _, _ = lock_for(conn)
    async with lock as db:
        gone = await db.executemany("DELETE FROM t WHERE id = ?", [(1,), (2,), (3,)])
        one = await db.execute("DELETE FROM t WHERE id = 4")
    check(gone.rowcount == 3 and one.rowcount == 1, f"three deletes of one row each count 3 rows ({gone.rowcount})")

    # Start-up opens a tracking period for every server that has none, however many there are, in one INSERT.
    conn = W.make_connection(lambda sql: [(number,) for number in range(1, 301)] if sql.startswith("SELECT") else 300)
    layer = D.WordCounterDatabase(bot=None)
    layer.pool, layer.db_session = W.make_pool([conn]), M.SessionPool(layer)
    layer.db_session.mark_used(conn)
    await layer.ensure_tracking_periods({number: number * 10 for number in range(1, 251)})
    inserts = [trip for trip in conn.wire.trips if "INSERT" in trip]
    check(
        len(conn.wire.trips) == 4
        and len(inserts) == 1
        and inserts[0].count("INSERT") == 1
        and inserts[0].count(", NULL)") == 250
        and "(250, 2500, NULL)" in inserts[0]
        and conn.wire.trips[-1] == "COMMIT",
        f"250 servers without a tracking period get theirs in one INSERT ({len(conn.wire.trips)} trips, {sum(trip.count('INSERT') for trip in inserts)} INSERTs)",
    )


async def new_connections():
    """A connection the pool has just opened answered its handshake a moment ago, so its first block sends no ping; one that waited too long since then, or that broke, still gets one."""
    loop = asyncio.get_running_loop()

    async def first_block(conn, *, broken=False):
        lock = M.SessionPool(SimpleNamespace(pool=W.make_pool([conn]), db=None))
        if broken:
            lock._broken.add(conn)
        async with lock as db:
            await db.execute("SELECT 1")
        async with lock as db:
            await db.execute("SELECT 2")
        return conn.wire.trips

    trips = await first_block(W.make_connection(loop=loop))
    check(trips == ["SELECT 1", "SELECT 2"], f"a connection just opened isn't pinged before its first block ({trips})")

    old = W.make_connection(loop=loop)
    old._last_usage = loop.time() - (M.PING_IDLE_SECONDS + 5)
    trips = await first_block(old)
    check(
        trips == ["PING", "SELECT 1", "SELECT 2"],
        f"one opened longer ago than PING_IDLE_SECONDS is pinged once before its first block ({trips})",
    )

    trips = await first_block(W.make_connection(loop=loop), broken=True)
    check(trips == ["PING", "SELECT 1", "SELECT 2"], f"a broken one is pinged however new it is ({trips})")

    opened = []

    def opener():
        opened.append(W.make_connection(loop=loop))
        return opened[-1]

    lock = M.SessionPool(SimpleNamespace(pool=W.make_pool([], opener=opener, maxsize=2), db=None))
    async with lock as db:
        await db.execute("SELECT 1")
    check(
        len(opened) == 1 and opened[0].wire.trips == ["SELECT 1"],
        f"nor is one the pool opens for a burst, long after the start ({[conn.wire.trips for conn in opened]})",
    )

    # A stand-in that doesn't say when it was opened is asked, as before.
    check(
        M.SessionPool(SimpleNamespace(pool=None))._needs_ping(type("Plain", (), {})(), time.monotonic()),
        "a connection that can't say when it was opened is pinged",
    )


def failing_ok(conn, word, error):
    """Makes `conn` raise `error` instead of reading the answer to `word` (COMMIT or ROLLBACK), or never answer it when `error` is None."""
    read = conn._read_ok_packet

    async def read_ok_packet():
        if conn.wire_command.strip().upper() != word:
            return await read()
        if error is None:
            await asyncio.Event().wait()
        raise error

    conn._read_ok_packet = read_ok_packet


async def ended(lock, block):
    """What an `async with lock` around `block(db)` raises, or None."""
    try:
        async with lock as db:
            await db.execute("UPDATE t SET a = ?", (1,))
            await block(db)
    except BaseException as error:
        return error
    return None


async def bounded_rollbacks():
    """A ROLLBACK that fails or gets no answer closes its connection within ROLLBACK_SECONDS and never takes the place of what the block raised."""
    for error in (ValueError("block failed"), errors.IntegrityError(1062, "Duplicate entry")):
        for trouble in (None, errors.OperationalError(2014, "Command Out of Sync"), errors.InterfaceError(0, "gone")):
            conn = W.make_connection()
            failing_ok(conn, "ROLLBACK", trouble)
            lock, pool, _ = lock_for(conn)

            async def fail(db, error=error):
                raise error

            with mock.patch.object(M, "ROLLBACK_SECONDS", 0.05, create=True):
                try:
                    raised = await asyncio.wait_for(ended(lock, fail), 1)
                except TimeoutError:
                    raised = "nothing within a second"
            check(
                raised is error and not conn.connected and pool.freesize == 0 and lock.session is None,
                f"a ROLLBACK that {'gets no answer' if trouble is None else 'raises ' + type(trouble).__name__} closes the connection and {type(error).__name__} still comes out ({raised!r})",
            )
    check(
        getattr(M, "ROLLBACK_SECONDS", 60) <= 5,
        f"a ROLLBACK may take 5 seconds, not the 60 a statement may ({getattr(M, 'ROLLBACK_SECONDS', None)})",
    )

    # On a connection that is closed already nothing is sent, so nothing can hide a lost connection or a cancellation.
    for error in (errors.OperationalError(2013, "Lost connection"), asyncio.CancelledError()):
        conn = W.make_connection()
        lock, pool, _ = lock_for(conn)

        async def drop(db, error=error, conn=conn):
            conn.close()
            raise error

        raised = await ended(lock, drop)
        check(
            raised is error and "ROLLBACK" not in conn.wire.trips and pool.freesize == 0,
            f"{type(error).__name__} from a block whose socket closed comes out as it was raised ({raised!r})",
        )

    # A cancellation while the ROLLBACK runs is the one thing that does come out instead.
    conn = W.make_connection()
    failing_ok(conn, "ROLLBACK", None)
    lock, pool, _ = lock_for(conn)

    async def fail(db):
        raise ValueError("block failed")

    task = asyncio.ensure_future(ended(lock, fail))
    while "ROLLBACK" not in conn.wire.trips:
        await asyncio.sleep(0)
    task.cancel()
    raised = await task
    check(
        isinstance(raised, asyncio.CancelledError) and not conn.connected and pool.freesize == 0,
        f"a cancellation during the ROLLBACK is raised and the connection closed ({raised!r})",
    )

    # The rollback of a batch of waiting counts has the same limit.
    conn = W.make_connection()
    failing_ok(conn, "ROLLBACK", None)
    session = M.Session(conn)
    await session.execute("UPDATE t SET a = ?", (1,))
    with mock.patch.object(M, "ROLLBACK_SECONDS", 0.05, create=True):
        try:
            await asyncio.wait_for(D.WordCounterDatabase._rollback(session), 1)
            took = "in time"
        except TimeoutError:
            took = "a second"
    check(took == "in time" and not conn.connected, f"a batch's ROLLBACK that gets no answer is given up ({took})")


async def explicit_commits():
    """`await self.db.commit()` inside a block: one that failed closes its connection, so nothing is committed on it again, and one that worked makes the layer forget the rows it kept at once."""
    for trouble in (errors.OperationalError(2014, "Command Out of Sync"), asyncio.CancelledError()):
        conn = W.make_connection()
        failing_ok(conn, "COMMIT", trouble)
        lock, pool, _ = lock_for(conn)
        seen = []

        async def swallow(db, conn=conn, seen=seen):
            try:
                await db.commit()
            except BaseException:
                seen.append(conn.connected)

        await ended(lock, swallow)
        check(
            seen == [False] and conn.wire.trips.count("COMMIT") == 1 and pool.freesize == 0,
            f"a commit that raised {type(trouble).__name__} closes the connection there and then, and the block's end doesn't commit again (connected={seen}, {conn.wire.trips})",
        )

    conn = W.make_connection(lambda sql: 1)
    lock, pool, owner = lock_for(conn)
    forgotten = []
    owner.forget_kept = lambda guild_id=None: forgotten.append(guild_id)
    async with lock as db:
        db.kept_scope = 5
        await db.execute("DELETE FROM keyword WHERE guild_id = ?", (5,))
        early = list(forgotten)
        await db.commit()
        after_commit = list(forgotten)
        await db.execute("SELECT 1")
    check(
        early == [] and after_commit == [5] and forgotten == [5],
        f"the rows kept in memory are forgotten right after the commit, once ({early}, {after_commit}, {forgotten})",
    )
    forgotten.clear()
    async with lock as db:
        db.kept_scope = 5
        await db.execute("DELETE FROM keyword WHERE guild_id = ?", (5,))
        await db.commit()
        db.kept_scope = None
        await db.execute("DELETE FROM keyword WHERE word = ?", ("a",))
    check(forgotten == [5, None], f"a write after the commit is forgotten at the block's end ({forgotten})")


async def lost_commits():
    """A COMMIT that was sent and whose answer was lost may have been carried out, so it raises LostCommit. Every other failure of a block means nothing was saved, and comes out as it was raised."""
    lost = getattr(M, "LostCommit", None)
    if lost is None:
        check(False, "mysql.py has a LostCommit")
        return

    async def nothing(db):
        return None

    async def commit(db):
        await db.commit()

    async def swallow(db):
        try:
            await db.commit()
        except errors.MySQLError, asyncio.CancelledError:
            pass

    for name, block in (("at the block's end", nothing), ("inside the block", commit), ("caught in it", swallow)):
        for trouble in (errors.OperationalError(2013, "Lost connection"), errors.OperationalError(2014, "Out of Sync")):
            conn = W.make_connection()
            failing_ok(conn, "COMMIT", trouble)
            lock, pool, _ = lock_for(conn)
            raised = await ended(lock, block)
            check(
                type(raised) is lost
                and raised.args[0] == 2013
                and raised.__cause__ is trouble
                and resilience.is_transient_error(raised)
                and conn.wire.trips.count("COMMIT") == 1
                and pool.freesize == 0,
                f"a COMMIT {name} that fails with {trouble.args[0]} is a LostCommit, still an outage, and is sent once ({raised!r})",
            )
        for trouble in (errors.OperationalError(2006, "gone away"), errors.OperationalError(1213, "Deadlock")):
            conn = W.make_connection()
            failing_ok(conn, "COMMIT", trouble)
            lock, pool, _ = lock_for(conn)
            raised = await ended(lock, block)
            check(
                isinstance(raised, errors.OperationalError) and type(raised) is not lost and pool.freesize == 0,
                f"a COMMIT {name} that fails with {trouble.args[0]} (never sent, or refused) isn't one ({raised!r})",
            )

    conn = W.make_connection()
    failing_ok(conn, "COMMIT", asyncio.CancelledError())
    lock, pool, _ = lock_for(conn)
    raised = await ended(lock, swallow)
    check(type(raised) is lost, f"a block that goes on after its COMMIT was cut off ends in a LostCommit ({raised!r})")

    conn = W.make_connection()
    lock, pool, _ = lock_for(conn)

    async def hang_up(db, conn=conn):
        conn._proto.eof = True

    raised = await ended(lock, hang_up)
    check(
        type(raised) is errors.OperationalError and "COMMIT" not in conn.wire.trips,
        f"a connection lost before the COMMIT was sent isn't one: nothing was saved ({raised!r})",
    )

    for error, said in (
        (lost("x"), "may or may not have been saved"),
        (D.CommitOutcomeUnknown("x"), "may or may not have been saved"),
        (errors.OperationalError(2013, "Lost connection"), "nothing was saved"),
        (ValueError("x"), "nothing was saved"),
    ):
        text = A.stopped_text(error)
        check(said in text, f"/analyze_chat says after {type(error).__name__}: {text}")


def no_old_driver():
    root = Path(os.getcwd())
    found = []
    for path in root.rglob("*.py"):
        if any(part.startswith(".") or part in ("venv", "__pycache__") for part in path.relative_to(root).parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                if name.split(".")[0] in ("aiomysql", "pymysql"):
                    found.append(f"{path.relative_to(root)}: {name}")
    check(not found, f"no WordCounter file imports aiomysql or pymysql ({found})")
    reqs = (root / "requirements.txt").read_text(encoding="utf-8").lower()
    check(
        any(line.startswith("asyncmy==") for line in reqs.splitlines())
        and "aiomysql" not in reqs
        and "pymysql" not in reqs,
        "requirements.txt pins asyncmy and lists neither aiomysql nor PyMySQL",
    )


async def main():
    await lazy_transactions()
    await sync_cursor_and_closed()
    await run_many_on_real_cursor()
    await pool_flags()
    await partial_pools()
    await host_limit()
    await close_cut_off()
    await missing_settings()
    added_columns_match()
    await cancelled_read()
    await keep_warm_against_recycle()
    await escaping_and_logger()
    await refused_statements()
    await refused_counts()
    await refused_commits()
    await lost_resets()
    await one_server_forgotten()
    await cancelled_cleanup()
    await row_batches()
    await new_connections()
    await bounded_rollbacks()
    await explicit_commits()
    await lost_commits()
    no_old_driver()
    print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED'}")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
