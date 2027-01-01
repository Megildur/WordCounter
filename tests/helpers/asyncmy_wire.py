"""asyncmy's own Connection, Pool and cursors with only the wire faked, for offline tests of what depends on the driver.

A `WireConnection` is a real `asyncmy.Connection` (so `type(conn) is Connection`, as the pool's fast paths check) whose `query`, `next_result`, `_execute_command` and `_read_ok_packet` are replaced on the instance: each query is cut into statements at the semicolons outside its strings, each statement gets a real `MySQLResult`, and the server status follows START TRANSACTION, BEGIN, COMMIT and ROLLBACK as the server would. Everything above that (Cursor.execute, executemany's folding, nextset, DictCursor, Pool.release, the recycle check) is asyncmy's code.

`answer(sql)` decides each statement's rows: return a list of tuples for a SELECT, an int for rows changed, or raise an asyncmy error. Not modelled: the packet reads (`_fill_buffer`), so read_timeout and a cancel mid-read are checked against the real server instead.

Botzilla (tests/) and WordCounter (tests/helpers/) keep the same copy of this file, so a change goes to both.
"""

import asyncio
from typing import Any
from collections.abc import Callable

from asyncmy import errors
from asyncmy.connection import Connection, MySQLResult, _MySQLProtocol
from asyncmy import pool as asyncmy_pool
from asyncmy.pool import Pool

from fake_mysql import split_statements

IN_TRANS = 1
AUTOCOMMIT = 2


class _Field:
    def __init__(self, name: str) -> None:
        self.name = name
        self.table_name = "t"


class _Transport:
    def __init__(self, proto) -> None:
        self.closing = False
        self.proto = proto

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        # As asyncio's transport does once it has closed: the protocol hears the connection is gone, so ensure_closed's wait ends.
        if not self.closing:
            self.closing = True
            self.proto.connection_lost(None)

    def write(self, data: bytes) -> None:
        pass


def _default_answer(sql: str) -> Any:
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    return [(1,)] if head in ("SELECT", "SHOW") else 0


class Wire:
    """What one fake connection was sent, in order (each query as the text it was, each command such as COMMIT as its word)."""

    def __init__(self) -> None:
        self.trips: list[str] = []
        self.delay = 0.0
        # What every ping and query on this connection raises, for one whose server has gone.
        self.error: Exception | None = None


def make_connection(
    answer: Callable[[str], Any] | None = None, columns=("v",), loop=None, read_timeout: float | None = None
) -> Connection:
    """A connected asyncmy Connection, autocommit on, answering through `answer`; `conn.wire.trips` lists every round trip, `conn.wire.delay` makes each answer that slow (past `read_timeout` it fails as asyncmy's does), and `conn.wire.error` is raised instead of an answer."""
    conn = Connection(host="127.0.0.1", user="test", password="", autocommit=True, read_timeout=read_timeout)
    conn._connected = True
    conn.server_status = AUTOCOMMIT
    conn._proto = _MySQLProtocol(loop or asyncio.get_event_loop())
    conn._transport = _Transport(conn._proto)
    wire = Wire()
    conn.wire = wire
    pending: list[MySQLResult] = []
    answer = answer or _default_answer

    def result_for(statement: str) -> MySQLResult:
        upper = statement.strip().upper()
        if upper in ("START TRANSACTION", "BEGIN"):
            conn.server_status |= IN_TRANS
            value: Any = 0
        elif upper in ("COMMIT", "ROLLBACK"):
            conn.server_status &= ~IN_TRANS
            value = 0
        else:
            value = answer(statement)
        result = MySQLResult(conn)
        if isinstance(value, list):
            result.rows = tuple(tuple(row) for row in value)
            result.fields = [_Field(name) for name in columns]
            result.description = tuple((name, 3, None, 11, 11, 0, True) for name in columns)
            result.affected_rows = len(value)
        else:
            result.rows = None
            result.fields = []
            result.description = None
            result.affected_rows = int(value)
        result.server_status = conn.server_status
        return result

    def check_open() -> None:
        if not conn._connected:
            raise errors.InterfaceError(0, "Not connected")

    async def query(sql: Any, unbuffered: bool = False) -> int:
        check_open()
        text = sql.decode() if isinstance(sql, (bytes, bytearray)) else sql
        wire.trips.append(text)
        if wire.error is not None:
            raise wire.error
        if wire.delay:
            limit = conn._read_timeout
            try:
                await asyncio.sleep(min(wire.delay, limit) if limit else wire.delay)
            except asyncio.CancelledError:
                # What asyncmy's _fill_buffer does when a read is cancelled.
                conn._close_on_cancel()
                raise
            if limit and wire.delay > limit:
                # What asyncmy's _fill_buffer does when no answer comes within read_timeout.
                conn.close()
                raise errors.OperationalError(2013, "Lost connection to MySQL server during query (read timeout)")
        statements = split_statements(text) or [text]
        pending.clear()
        first = result_for(statements[0])
        rest = statements[1:]
        first.has_next = 1 if rest else 0
        conn._result = first
        conn._affected_rows = first.affected_rows
        # The later statements run when the cursor asks for their results (nextset), as their answers are read in turn.
        pending.extend([None] * len(rest))
        conn.wire_rest = list(rest)
        return conn._affected_rows

    async def next_result(unbuffered: bool = False) -> int:
        check_open()
        rest = conn.wire_rest
        statement = rest.pop(0)
        result = result_for(statement)
        result.has_next = 1 if rest else 0
        conn._result = result
        conn._affected_rows = result.affected_rows
        return conn._affected_rows

    async def execute_command(command: int, sql: Any) -> None:
        check_open()
        text = sql.decode() if isinstance(sql, (bytes, bytearray)) else sql
        wire.trips.append(text)
        conn.wire_command = text

    async def read_ok_packet() -> None:
        word = conn.wire_command.strip().upper()
        if word in ("BEGIN", "START TRANSACTION"):
            conn.server_status |= IN_TRANS
        elif word in ("COMMIT", "ROLLBACK"):
            conn.server_status &= ~IN_TRANS

    async def ping(reconnect: bool = True) -> None:
        if not conn._connected:
            raise errors.Error("Already closed")
        wire.trips.append("PING")
        if wire.error is not None:
            raise wire.error
        if wire.delay:
            try:
                await asyncio.sleep(wire.delay)
            except asyncio.CancelledError:
                conn._close_on_cancel()
                raise

    conn.query = query
    conn.next_result = next_result
    conn._execute_command = execute_command
    conn._read_ok_packet = read_ok_packet
    conn.ping = ping
    return conn


async def _wire_connect(**kwargs: Any) -> Connection:
    opener = kwargs.get("wire_opener")
    if opener is None:
        raise errors.OperationalError(2003, "Can't connect to MySQL server (a test pool opens no connection)")
    return opener()


# asyncmy's pool opens a connection through its module's connect(); the test pools open theirs through `opener` instead, and asyncmy's own fill_free_pool still sweeps out the broken ones and those past the recycle age.
asyncmy_pool.connect = _wire_connect


def make_pool(
    connections: list[Connection],
    recycle: int = 170,
    opener: Callable[[], Connection] | None = None,
    maxsize: int | None = None,
    minsize: int = 0,
) -> Pool:
    """A real asyncmy Pool holding `connections` as its free ones. When it needs a new one it calls `opener` (a test makes a fresh `make_connection()` there); with none, opening fails as an unreachable server does. Below `minsize` it opens connections before it hands one out, as the bot's pool does."""
    pool = Pool(
        minsize=minsize,
        maxsize=maxsize or max(1, minsize, len(connections)),
        pool_recycle=recycle,
        wire_opener=opener,
    )
    for conn in connections:
        pool._free.append(conn)
    return pool
