"""A thin async layer over asyncmy, so the rest of the code writes `?` placeholders and borrows pooled connections.

`SessionPool` is what `WordCounterDatabase.db_session` is. `async with db_session` borrows one connection from the pool and makes `owner.db` that block's `Session` for the task that opened it. The connection autocommits: a block's first write (or locking read) begins a transaction in the same round trip, and that transaction is committed when the block ends and rolled back if it raised, so a block's writes still succeed or fail together while a block that only read has nothing to commit. If the connection was lost before that commit (the server then rolls the transaction back), the block's end raises OperationalError 2013 even though the block itself finished, so its writes are never taken as saved. If the connection was lost during the commit, nobody can know which way it went, and that raises LostCommit.

Blocks run side by side, up to MYSQL_POOL_MAX connections. Reads before a block's first write run outside its transaction, so a block that reads a value and writes back what it worked out from it must not race another block doing the same: the database layer runs those under a lock per server, and every write to the counter tables under its flush lock (database.py), never under one lock for everything.

The database is about 90 ms away, so round trips are what a block costs: `Session.run_many` sends several statements as one (sql_batch.py).

A block must never open another one in the same task: it would borrow a second connection, and with the pool full the task would wait on itself. SessionPool raises RuntimeError instead.
"""

from __future__ import annotations
import asyncio
import contextvars
import logging
import re
import time
import weakref
from typing import Any
from collections.abc import Iterable, Sequence
import asyncmy
from asyncmy import errors
from asyncmy.constants import CLIENT
from asyncmy.constants.CR import CR_SERVER_GONE_ERROR, CR_SERVER_LOST
from asyncmy.cursors import Cursor as DriverCursor
from cogs.utils import config, keep_warm, resilience, runtime, sql_batch

# Every error asyncmy raises for MySQL is one of these, so this catches any MySQL failure.
DatabaseError = errors.MySQLError
# Added to every CREATE TABLE. utf8mb4_bin makes text comparisons case-sensitive.
TABLE_OPTIONS = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
# A Discord snowflake ID holds its creation time as milliseconds since this moment, 2015-01-01 UTC.
DISCORD_EPOCH_MS = 1420070400000
# A connection idle longer than this is replaced when the pool hands it out. The host's MySQL drops one idle for 180 seconds (its wait_timeout), so this comes first.
RECYCLE_SECONDS = 170
# How long one try to open a connection waits for the server before it fails. main.py's start-up tries again while the server can't be reached.
DATABASE_CONNECT_SECONDS = 10
# How long a statement's answer may take before asyncmy gives up, closes the connection and raises OperationalError 2013 (which the next block on that connection recovers from with a ping). Without it a socket that died without closing holds its block until TCP gives up, which can be many minutes. It is longer than the host's innodb_lock_wait_timeout (50 s), so a statement waiting on a row lock gets MySQL's own error first; a statement that really needs longer (an ALTER TABLE of a very big table) would be cut off, so such a change is run by hand.
DATABASE_READ_SECONDS = 60
# A connection is checked with a ping (one round trip to the server) when a block borrows it only if it has sat unused for this long (since it was opened, for one no block has had yet), or after an error that means it broke. The host's MySQL keeps an idle connection for 180 seconds, so one used less than this long ago is still open.
PING_IDLE_SECONDS = 150.0
# How long a ROLLBACK's answer may take before the connection is closed instead, which makes the server roll back as well. A socket that died without closing would otherwise hold the block, and the server's lock and flush lock around it, for the whole read_timeout. Botzilla's LazyBegin has the same limit.
ROLLBACK_SECONDS = 5.0
# A database block that held its connection longer than this is logged, with what it began with and how many round trips it made, because a pool connection held that long is one fewer for everything else.
LOCK_SLOW_SECONDS = 1.0

log = logging.getLogger(__name__)

# The database layer keeps the rows of channels, ignore, keyword and the counting rules (guild_settings, count_ignored_roles, count_ignored_users, command_channels, keyword_scope, keyword_roles, keyword_users) in memory, because every message reads them. A statement that changes one of those tables is spotted here, whoever wrote it, and the layer is told to forget what it kept when the block commits and when it ends, however it ends. The table's name has to follow INTO, UPDATE, FROM, JOIN or TABLE, so keyword_channel, a column called keyword and INSERT IGNORE don't count.
_LEADING_COMMENTS = re.compile(r"^(?:\s|--[^\n]*\n|/\*.*?\*/)+", re.DOTALL)
_WRITES = re.compile(r"^\s*(?:INSERT|REPLACE|UPDATE|DELETE|TRUNCATE|ALTER|DROP)\b", re.IGNORECASE)
# The ones among them that MySQL commits by itself as they run, so a transaction around one protects nothing and would cost a COMMIT after it.
_CHANGES_TABLES = re.compile(r"^\s*(?:TRUNCATE|ALTER|DROP)\b", re.IGNORECASE)
# A read that takes row locks, which only hold inside a transaction.
_LOCKING_READ = re.compile(r"\bFOR\s+UPDATE\b|\bLOCK\s+IN\s+SHARE\s+MODE\b", re.IGNORECASE)
_KEPT_TABLE = re.compile(
    r"\b(?:INTO|UPDATE|FROM|JOIN|TABLE)\s+`?(?:channels|ignore|keyword|guild_settings|count_ignored_roles|count_ignored_users|command_channels|keyword_scope|keyword_roles|keyword_users|tracking_periods|count_resets|list_history)`?(?!\w)",
    re.IGNORECASE,
)

# asyncmy logs each note MySQL attaches to a statement (such as "table already exists" from CREATE TABLE IF NOT EXISTS) as a warning on its own logger; they are expected, so only its errors are shown.
logging.getLogger("asyncmy").setLevel(logging.ERROR)


def now_snowflake() -> int:
    """The current time as a Discord snowflake, so a moment can be compared with message IDs. Tracking periods, reset markers and the swear jar's coverage use it."""
    return (int(time.time() * 1000) - DISCORD_EPOCH_MS) << 22


def mysql_sql(sql: str) -> str:
    """Turns `?` placeholders into MySQL's `%s`, after doubling any `%` so the driver doesn't read it as a placeholder. A `?` inside a string literal would be rewritten too, so keep question marks out of SQL text."""
    return sql.replace("%", "%%").replace("?", "%s")


def _plain(value: Any) -> Any:
    """MySQL returns SUM() and some arithmetic as Decimal, so whole values become int and the rest float."""
    return sql_batch.plain(value)


def _row(row: Sequence[Any] | None) -> tuple[Any, ...] | None:
    return None if row is None else tuple(_plain(value) for value in row)


class Cursor:
    def __init__(self, cursor: DriverCursor, rowcount: int | None = None) -> None:
        self._cursor = cursor
        # The rows of every statement together when the cursor ran several, because the driver's own count is one statement's.
        self._rowcount = rowcount

    @property
    def rowcount(self) -> int:
        # Rows matched, not rows changed, because create_pool sets CLIENT.FOUND_ROWS. An UPDATE that writes the same values still counts.
        return self._cursor.rowcount if self._rowcount is None else self._rowcount

    @property
    def description(self):
        return self._cursor.description

    async def fetchone(self) -> tuple[Any, ...] | None:
        return _row(await self._cursor.fetchone())

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return [_row(row) for row in await self._cursor.fetchall()]

    async def close(self) -> None:
        await self._cursor.close()

    async def __aenter__(self) -> Cursor:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()


class LostCommit(errors.OperationalError):
    """A COMMIT was sent and its answer never came, so MySQL may or may not have saved the block's writes: nothing that would count twice is written again. It is an OperationalError 2013 too, so whatever handles an outage handles it without knowing this class. Any other error out of a block means that what it hadn't committed yet wasn't saved."""


def answer_lost(error: BaseException) -> bool:
    """Whether a COMMIT that failed with `error` may have been carried out: it was cut off, or its answer was lost or couldn't be read. One that never left (2006, asyncmy's "Not connected") or that the server refused wasn't."""
    if not isinstance(error, Exception):
        return True
    if isinstance(error, errors.InterfaceError) or error.args[:1] == (CR_SERVER_GONE_ERROR,):
        return False
    return sql_batch.connection_lost(error)


def _lost_commit() -> LostCommit:
    return LostCommit(CR_SERVER_LOST, "The connection was lost before MySQL said whether the writes were saved")


class Session:
    def __init__(self, connection: asyncmy.Connection, owner: Any = None) -> None:
        self.connection = connection
        # What a COMMIT failed with when nobody can know whether it was carried out.
        self.lost_commit: BaseException | None = None
        # The database layer, told to forget the rows it keeps in memory once this block changed them.
        self._owner = owner
        # The start of the first statement of the block, so a lock held for too long can say what held it. Never the values.
        self.first_sql: str | None = None
        # True once the block has written to a table whose rows the database layer keeps in memory.
        self.touches_kept = False
        # When every kept-table write in the block sets `kept_scope = guild_id`, only those guilds are invalidated instead of every server.
        self.kept_scope: int | None = None
        self._kept_guilds: set[int] = set()
        self._kept_all = False
        # How many round trips went to the server, so a slow block's warning can tell many trips from one slow one.
        self.trips = 0
        # Open raw cursors from execute/executemany, closed when the session ends so unread results can't poison the next block.
        self._cursors: list[DriverCursor] = []

    def _note(self, sql: str) -> bool:
        """Keeps what the warnings and the kept tables need, and says whether this statement has to run inside the block's transaction (a write to rows or a locking read, not a change to a table's definition)."""
        cleaned = _LEADING_COMMENTS.sub("", sql)
        if self.first_sql is None:
            self.first_sql = " ".join(cleaned.split())[:80]
        writes = bool(_WRITES.match(cleaned))
        if writes and _KEPT_TABLE.search(cleaned):
            self.touches_kept = True
            if self.kept_scope is not None:
                self._kept_guilds.add(self.kept_scope)
            else:
                self._kept_all = True
        return (writes and not _CHANGES_TABLES.match(cleaned)) or bool(_LOCKING_READ.search(cleaned))

    def _beginning(self, needs_transaction: bool) -> bool:
        """Whether this round trip has to open the block's transaction first: it needs one and none is open yet."""
        return needs_transaction and not self.connection.get_transaction_status()

    async def _close_cursor(self, cursor: Any) -> None:
        close = getattr(cursor, "close", None)
        if callable(close):
            await close()

    def _close_connection(self) -> None:
        close = getattr(self.connection, "close", None)
        if callable(close) and getattr(self.connection, "connected", True):
            close()

    async def _drop_cursor(self, cursor: Any) -> None:
        """Closes the cursor of a statement that failed, and the connection too when that goes wrong. Only a cancellation comes out of it, so the caller's `raise` reports the statement's own error for anything else."""
        if sql_batch.connection_closed(self.connection):
            return
        try:
            await self._close_cursor(cursor)
        except Exception:
            self._close_connection()
        except BaseException:
            self._close_connection()
            raise

    async def _run_single(self, cursor: DriverCursor, sql: str, params: tuple[Any, ...], begin: bool) -> None:
        try:
            if begin:
                # START TRANSACTION and the statement in one query; the cursor then moves on to the statement's own result.
                await cursor.execute("START TRANSACTION;\n" + cursor.mogrify(sql, params))
                await cursor.nextset()
            else:
                await cursor.execute(sql, params)
        except BaseException as error:
            if sql_batch.must_close_connection(cursor, error):
                sql_batch.close_connection(cursor)
            await self._drop_cursor(cursor)
            raise

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor:
        begin = self._beginning(self._note(sql))
        self.trips += 1
        cursor = self.connection.cursor()
        await self._run_single(cursor, mysql_sql(sql), tuple(params), begin)
        self._cursors.append(cursor)
        return Cursor(cursor)

    async def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> Cursor | None:
        """Runs one statement for many rows and returns None when there are no rows.

        An `INSERT ... VALUES (...)` of placeholders, NULL and plain numbers becomes multi-row statements, cut so none passes the server's packet limit (sql_batch.MAX_BYTES). One with a `?` after its VALUES list too, such as in `ON DUPLICATE KEY UPDATE`, is one statement a row, so bulk upserts write `VALUES(col)` there. Anything else is one statement a row as well. Several statements go through run_many, one round trip for each MAX_BYTES of them, and the cursor returned counts the rows of all of them.
        """
        rows = [tuple(row) for row in rows]
        if not rows:
            return None
        statements = sql_batch.many_rows(mysql_sql(sql), rows)
        begin = self._beginning(self._note(sql))
        if len(statements) == 1:
            self.trips += 1
            cursor = self.connection.cursor()
            await self._run_single(cursor, statements[0][0], tuple(statements[0][1]), begin)
            self._cursors.append(cursor)
            return Cursor(cursor)
        batch = ([("START TRANSACTION", ())] if begin else []) + statements
        cursor = self.connection.cursor()
        try:
            outcomes = await sql_batch.run_many(cursor, batch)
        except BaseException:
            await self._drop_cursor(cursor)
            raise
        self.trips += outcomes.queries
        self._cursors.append(cursor)
        return Cursor(cursor, sum(outcome.rowcount for outcome in outcomes))

    async def run_many(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> list[sql_batch.Outcome]:
        """Runs `statements` (with `?` placeholders) in one round trip (more only past sql_batch.MAX_BYTES), opening the block's transaction in it if one of them needs it, and returns each one's outcome with Decimal values normalized."""
        statements = [(sql, tuple(params)) for sql, params in statements]
        if not statements:
            return []
        needs = [self._note(sql) for sql, _ in statements]
        begin = self._beginning(any(needs))
        batch = ([("START TRANSACTION", ())] if begin else []) + [
            (mysql_sql(sql), params) for sql, params in statements
        ]
        cursor = self.connection.cursor()
        try:
            outcomes = await sql_batch.run_many(cursor, batch)
        except BaseException:
            await self._drop_cursor(cursor)
            raise
        if not sql_batch.connection_closed(self.connection):
            try:
                await self._close_cursor(cursor)
            except BaseException:
                self._close_connection()
                raise
        self.trips += outcomes.queries
        return outcomes[1:] if begin else outcomes

    async def close(self) -> None:
        """Closes every cursor opened during this block, discarding the connection if closing fails so unread results never leak."""
        cursors, self._cursors = self._cursors, []
        if not cursors or sql_batch.connection_closed(self.connection):
            return
        for cursor in cursors:
            try:
                await self._close_cursor(cursor)
            except BaseException:
                self._close_connection()
                raise

    async def commit(self) -> None:
        """Commits the block's transaction; with none open (nothing written yet) there is nothing to send. A commit that fails closes the connection, so nothing commits again on a socket that may be out of step, and one whose answer was lost raises LostCommit (a cancellation stays one)."""
        if self.connection.get_transaction_status():
            self.trips += 1
            try:
                await self.connection.commit()
            except BaseException as error:
                self._close_connection()
                if answer_lost(error):
                    self.lost_commit = error
                    if isinstance(error, Exception):
                        raise _lost_commit() from error
                raise
        # At once, so a block that goes on after its commit doesn't leave the old rows in memory until it ends.
        self.forget_kept()

    def forget_kept(self) -> None:
        """Makes the database layer forget the rows it keeps in memory of the kept tables written since the last call: the servers named by `kept_scope`, or every server when a write named none."""
        if not self.touches_kept:
            return
        guilds, everything = self._kept_guilds, self._kept_all or not self._kept_guilds
        self.touches_kept, self._kept_guilds, self._kept_all = False, set(), False
        forget = getattr(self._owner, "forget_kept", None)
        if forget is None:
            return
        if everything:
            forget()
        else:
            for guild_id in guilds:
                forget(guild_id)


class _Block:
    """One open `async with db_session` block: the task that opened it, its session and connection, the pool the connection goes back to, when it asked for the connection, when it got it (`held_since`, so the time held includes the ping) and how long the ping took."""

    __slots__ = ("task", "session", "connection", "pool", "token", "owner_token", "asked", "held_since", "ping_took")

    def __init__(
        self,
        task: asyncio.Task | None,
        session: Session,
        connection: Any,
        pool: Any,
        asked: float,
        held_since: float,
        ping_took: float,
    ) -> None:
        self.task = task
        self.session = session
        self.connection = connection
        self.pool = pool
        self.token: contextvars.Token | None = None
        self.owner_token: contextvars.Token | None = None
        self.asked = asked
        self.held_since = held_since
        self.ping_took = ping_took


def running_task() -> asyncio.Task | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class SessionPool:
    """The async context manager behind `db_session`. Each block borrows its own connection from the pool as a `Session`, so blocks run side by side, sets it as the owner's `db` for the task that opened it (through the owner's `session_var`, a ContextVar, when it has one), and commits the block's transaction on a clean exit or rolls it back when the block raised (a block that wrote nothing has none). A clean exit whose transaction can't be committed because the connection is gone raises OperationalError 2013, and one whose COMMIT got no answer raises LostCommit.

    The open block is kept in a ContextVar with the task that opened it, so each task sees only its own session and a task started from inside a block (which copies the context) never sees its parent's. Both ContextVars are reset by their tokens when the block ends, however it ends. Opening a block inside a block of the same task raises RuntimeError, because the second would take a second connection and the first could wait on it forever.
    """

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self._block: contextvars.ContextVar[_Block | None] = contextvars.ContextVar("wc_db_session", default=None)
        # When each connection last ended a block, and the connections that must be pinged before they are trusted again (one whose block ended in an error that means the connection broke). Weak, so a connection the pool dropped is forgotten with it.
        self._last_used: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()
        self._broken: weakref.WeakSet[Any] = weakref.WeakSet()

    def mark_used(self, connection: Any) -> None:
        """Records that `connection` just answered (keep_warm pings it while it waits in the pool), so the next block that borrows it doesn't ping it again."""
        self._last_used[connection] = time.monotonic()
        self._broken.discard(connection)

    @property
    def session(self) -> Session | None:
        """The session of the block the current task has open, or None outside one."""
        block = self._block.get()
        return block.session if block is not None and block.task is running_task() else None

    def _needs_ping(self, connection: Any, now: float) -> bool:
        if connection in self._broken:
            return True
        used = self._last_used.get(connection)
        if used is None:
            # No block has had it yet. asyncmy notes when it opened a connection (`_last_usage`, on the event loop's clock), and the handshake was its answer.
            opened, loop = getattr(connection, "_last_usage", None), getattr(connection, "_loop", None)
            return opened is None or loop is None or loop.time() - opened > PING_IDLE_SECONDS
        return now - used > PING_IDLE_SECONDS

    async def __aenter__(self) -> Session:
        task = running_task()
        open_block = self._block.get()
        if open_block is not None and open_block.task is task:
            raise RuntimeError("db_session is not re-entrant")
        asked = time.monotonic()
        if self.owner.pool is None:
            await self.owner.connect_pool()
        # Kept with the block, so the connection goes back to the pool it came from even if `owner.pool` was set to None by `close` while the block ran. asyncmy's `wait_closed` waits for every connection to be given back.
        pool = self.owner.pool
        if pool is None:
            # A ConnectionError, which every caller handles, rather than an AttributeError on None.
            raise resilience.DatabaseClosed("database is closed")
        try:
            connection = await pool.acquire()
        except RuntimeError as error:
            # asyncmy's answer to anyone who asks a closing pool for a connection, also while waiting for a free one.
            if not getattr(pool, "_closing", False):
                raise
            raise resilience.DatabaseClosed("database is closed") from error
        ping_took = 0.0
        try:
            started = time.monotonic()
            # Reopens this connection if the server closed it while it sat idle, or checks it after an error that said it broke. A connection used a moment ago isn't asked again, and the ping is bounded by PING_TIMEOUT_SECONDS so a silent half-open socket can't hold a block for the whole read_timeout (60 s).
            if self._needs_ping(connection, started):
                self._broken.add(connection)
                try:
                    await asyncio.wait_for(connection.ping(reconnect=True), keep_warm.PING_TIMEOUT_SECONDS)
                except TimeoutError as error:
                    # As asyncmy reports a connection that stopped answering, so it is counted as the database's outage and not the network's.
                    raise errors.OperationalError(
                        2013, "Lost connection to MySQL server (a ping got no answer)"
                    ) from error
                ping_took = time.monotonic() - started
                self._broken.discard(connection)
        except BaseException:
            # Also covers a cancelled ping, whose answer may still be on the socket: the connection is closed before it goes back, so the pool never hands out a half-dead one.
            _close(connection)
            pool.release(connection)
            raise
        block = _Block(task, Session(connection, self.owner), connection, pool, asked, started, ping_took)
        block.token = self._block.set(block)
        owner_var = getattr(self.owner, "session_var", None)
        if owner_var is not None:
            block.owner_token = owner_var.set((task, block.session))
        return block.session

    async def __aexit__(self, kind, error, trace) -> None:
        block = self._block.get()
        if block is None or block.token is None:
            return
        connection, session = block.connection, block.session
        try:
            if kind is not None and not issubclass(kind, Exception):
                # A cancelled block can leave an in-flight read on the socket; discard the connection so the pool opens a clean one.
                _close(connection)
            elif kind is not None and sql_batch.connection_lost(error):
                # The next block to borrow it checks it before trusting it.
                self._broken.add(connection)
            await session.close()
            closed = sql_batch.connection_closed(connection)
            if closed:
                _close(connection)
                if kind is None and session.lost_commit is not None:
                    # The block caught its own commit's failure and went on, but its writes still can't be called saved.
                    raise _lost_commit() from session.lost_commit
                # A write block that ended cleanly on a dead socket never committed; raise instead of silently pretending it did.
                if kind is None and connection.get_transaction_status():
                    raise errors.OperationalError(CR_SERVER_LOST, "Lost connection to MySQL server before commit")
            # Only a block that opened a transaction has one to end; one that only read sends nothing here.
            elif connection.get_transaction_status():
                if kind is None:
                    await session.commit()
                else:
                    session.trips += 1
                    await roll_back(connection)
                    closed = sql_batch.connection_closed(connection)
            # A block that sent nothing, or whose connection is gone, says nothing about the server: its connection has been idle for as long as before, and an outage isn't over.
            if not closed and (session.trips > 0 or block.ping_took > 0):
                self._last_used[connection] = time.monotonic()
                if kind is None:
                    # A block that worked from start to end proves the database answers, which ends an outage (one check while there is none).
                    resilience.tracker("database").record_recovery()
        except Exception:
            # A cursor close or commit that failed leaves the connection in an unknown state, so it is closed and the pool opens a fresh one. When the block already raised, closing rolls the transaction back on the server without masking the block's own error.
            _close(connection)
            if kind is None:
                raise
        except BaseException:
            # A cancelled close, commit or rollback still discards the connection before propagating the cancel.
            _close(connection)
            raise
        finally:
            try:
                # Right after the commit or rollback, so nobody reads the old rows from memory any longer than that took. A block that wrote to a kept table makes the layer forget however it ended, because a commit that failed may still have saved it.
                session.forget_kept()
            finally:
                try:
                    if block.owner_token is not None:
                        self.owner.session_var.reset(block.owner_token)
                    self._block.reset(block.token)
                finally:
                    block.token = block.owner_token = None
                    held = time.monotonic() - block.held_since
                    block.pool.release(connection)
                    if held > LOCK_SLOW_SECONDS:
                        # Last, so the commit or rollback is part of the time and of the round trips, and nothing waits for the log.
                        _warn(
                            "A database block held its connection for %.1f s, beginning with: %s (waited %.2f s for a connection; ping %.2f s; %d round trips)",
                            held,
                            session.first_sql or "no statement",
                            block.held_since - block.asked,
                            block.ping_took,
                            session.trips,
                        )


def _close(connection: Any) -> None:
    """Closes a connection that may already be closed; the pool then drops it instead of handing it out."""
    if connection is not None and getattr(connection, "connected", True):
        close = getattr(connection, "close", None)
        if callable(close):
            close()


async def roll_back(connection: Any) -> None:
    """Rolls back the open transaction, waiting ROLLBACK_SECONDS at most. A ROLLBACK that fails or gets no answer closes the connection, and the server then rolls back by itself. Only a cancellation comes out, so what made the caller roll back is never hidden."""
    try:
        await asyncio.wait_for(connection.rollback(), ROLLBACK_SECONDS)
    except Exception:
        _close(connection)
    except BaseException:
        _close(connection)
        raise


def _warn(text: str, *args: Any) -> None:
    """Logs a warning and swallows anything the logging itself raises: a log line must never be the reason a connection isn't given back or a block isn't committed."""
    try:
        log.warning(text, *args)
    except Exception:
        pass


# The connections the pool keeps open even when idle (Botzilla keeps as many), never more than MYSQL_POOL_MAX.
POOL_MIN = 2


def pool_min(pool_max: int) -> int:
    """The pool's minsize: POOL_MIN, or MYSQL_POOL_MAX when that is smaller (asyncmy refuses a minsize above maxsize)."""
    return max(1, min(POOL_MIN, pool_max))


def close_at_once(pool: asyncmy.Pool) -> None:
    """Closes the pool and every connection it holds here and now, without the goodbye `wait_closed` sends and waits on, for when the server may not be answering. asyncmy's `terminate` alone closes only the connections in use and leaves the free ones open."""
    pool.terminate()
    for connection in list(pool._free):
        _close(connection)
    # The pool counts what is on this list as open.
    pool._free.clear()


async def fill_at_once(pool: asyncmy.Pool, count: int) -> None:
    """Opens a new pool's first `count` connections (its minsize) side by side, since each takes several round trips. asyncmy's own `fill_free_pool` opens them one after another, but counts the ones being opened, so `count` calls of it open one each. A failure or a cancellation stops the others before it is raised; the ones already open stay in the pool for `close_at_once`."""
    async with pool.cond:
        opening = [asyncio.create_task(pool.fill_free_pool(False)) for _ in range(count)]
        try:
            await asyncio.gather(*opening)
        except BaseException:
            for task in opening:
                task.cancel()
            await asyncio.gather(*opening, return_exceptions=True)
            raise


async def create_pool() -> asyncmy.Pool:
    """Opens the MySQL pool (up to MYSQL_POOL_MAX connections) in one try with a bounded connect timeout. A server that can't be reached raises, and main.py's start-up waits and tries again (resilience.Backoff), while a refused login, a missing database or a TLS handshake that can't succeed ends the start. With MYSQL_SSL_MODE set to a TLS mode, every connection is encrypted (a server without TLS fails the handshake) and the first one is checked to be. A try that fails or is cancelled partway closes every connection it opened."""
    if not (config.MYSQL_HOST and config.MYSQL_USER):
        raise RuntimeError(
            "MySQL isn't set up. Add MYSQL_HOST and MYSQL_USER to .env, with the other MySQL settings the README lists."
        )
    # Built before the try, so a mode that isn't one of the four stops the start at once.
    tls = runtime.build_ssl_context(config.MYSQL_SSL_MODE, config.MYSQL_SSL_CA)
    # Pool and not create_pool, which fills the pool itself and, when a connection fails or the start is cancelled partway, drops the ones it has opened without closing them.
    pool = asyncmy.Pool(
        host=config.MYSQL_HOST,
        port=config.MYSQL_PORT,
        user=config.MYSQL_USER,
        password=config.MYSQL_PASSWORD,
        database=config.MYSQL_DB,
        charset="utf8mb4",
        # Each statement commits by itself unless a block has begun a transaction (Session), so reads cost no COMMIT.
        autocommit=True,
        # FOUND_ROWS makes an UPDATE's rowcount count matched rows, so 0 means the row isn't there even when no value changed; MULTI_STATEMENTS lets several statements cost one round trip (sql_batch.py).
        client_flag=CLIENT.FOUND_ROWS | CLIENT.MULTI_STATEMENTS,
        # POOL_MIN connections open at start (`fill_at_once`, while main.py loads the extensions), so the cogs starting together and the first commands don't each wait for a new connection; more open as blocks run side by side, up to MYSQL_POOL_MAX. keep_warm pings as many of the idle ones so the host doesn't drop them, and the others close after RECYCLE_SECONDS.
        minsize=pool_min(config.MYSQL_POOL_MAX),
        maxsize=config.MYSQL_POOL_MAX,
        connect_timeout=DATABASE_CONNECT_SECONDS,
        read_timeout=DATABASE_READ_SECONDS,
        pool_recycle=RECYCLE_SECONDS,
        ssl=tls,
    )
    try:
        await fill_at_once(pool, pool_min(config.MYSQL_POOL_MAX))
        if tls is not None:
            async with pool.acquire() as connection:
                await runtime.require_tls(connection)
    except BaseException:
        close_at_once(pool)
        raise
    return pool
