"""Several statements in one round trip to MySQL.

The database is far from the bot: each round trip takes about 90 ms, and a statement costs one whatever it does. So statements that don't wait on each other's answers go together. The connection allows multi-statement queries (CLIENT.MULTI_STATEMENTS, set in mysql.py), and `run_many` fills in each statement's values with the driver's own escaping (`mogrify`, as `execute` does for one statement), sends them joined as one query and reads each one's result in turn. Botzilla's Source/Utils/SqlBatch.py is the same.

If one of them fails, MySQL runs none after it and the error is raised here; the block it ran in rolls back as for any failed statement.

The server takes a query of at most its max_allowed_packet (16 MB on the host), so no query or statement made here is bigger than MAX_BYTES: `many_rows` cuts its rows into statements that size, and `run_many` sends its statements in as many round trips as that takes.
"""

import decimal
import re
from dataclasses import dataclass
from typing import Any
from collections.abc import Sequence

from asyncmy import errors

from cogs.utils import resilience

Statement = tuple[str, Sequence[Any]]

# A quarter of the host's 16 MB max_allowed_packet, which leaves room for one row that is bigger than this by itself.
MAX_BYTES = 4_000_000

# The numbers MySQL's own client library uses: the connection failed, was lost (2006, 2013) or is out of step (2014). The server's refusals of a statement are below and above them.
_CLIENT_ERRORS = range(2000, 3000)


def plain(value: Any) -> Any:
    """MySQL returns SUM() and some arithmetic as Decimal, so whole values become int and the rest float."""
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _row(row: Sequence[Any]) -> tuple:
    return tuple(plain(value) for value in row)


def connection_lost(error: BaseException) -> bool:
    """Whether `error` says the connection is gone or out of step, as opposed to the server refusing one statement on a connection that still works.

    asyncmy raises OperationalError for both: for a lost connection, and for every refusal it has no class of its own for (a deadlock, a lock waited for too long, an index that exists already, a number out of range), so only the error's number tells them apart.
    """
    if not isinstance(error, errors.MySQLError):
        return isinstance(error, (ConnectionError, TimeoutError, EOFError))
    if isinstance(error, (errors.InterfaceError, errors.InternalError)):
        return True
    code = error.args[0] if error.args and isinstance(error.args[0], int) else None
    if code is None:
        return isinstance(error, errors.OperationalError)
    return code in _CLIENT_ERRORS or code in resilience.DATABASE_GONE_CODES


def must_close_connection(cursor: Any, error: BaseException) -> bool:
    """True when `error` ended a query in a way that may have left unread packets or broken protocol state on the socket. After a plain refusal the connection is kept, and the block it ran in rolls back on it."""
    if not isinstance(error, Exception) or connection_lost(error):
        return True
    if isinstance(error, errors.MySQLError):
        # MySQL stops executing further statements in a multi-statement query after an ERR packet, so only close if unread results remain.
        return bool(getattr(getattr(cursor, "_result", None), "has_next", False))
    return True


def connection_closed(connection: Any) -> bool:
    """Whether `connection` can't be used any more: closed (asyncmy's `connected` is False after close(), a cancelled or timed-out read, or a failed write) or its socket already gone (`_stream_broken`: a server that hung up leaves `connected` True until the next write fails). Botzilla has no twin: its modules borrow connections only through `pool.acquire()`, and asyncmy's pool checks a connection before handing it out."""
    return not getattr(connection, "connected", True) or bool(getattr(connection, "_stream_broken", False))


def close_connection(cursor: Any) -> None:
    """Closes the cursor's underlying connection so the pool discards it instead of handing out a desynchronized socket."""
    conn = getattr(cursor, "connection", None) or getattr(cursor, "_connection", None)
    close = getattr(conn, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _one_row(mark: str) -> re.Pattern[str]:
    """An INSERT or REPLACE whose one VALUES group is `mark` placeholders, at least one, with NULL or plain numbers among them, and what comes after it (ON DUPLICATE KEY UPDATE). Such a group can be repeated for every row."""
    place = re.escape(mark)
    literal = r"(?:NULL|-?\d+(?:\.\d+)?)"
    group = rf"\(\s*(?:{literal}\s*,\s*)*{place}(?:\s*,\s*(?:{place}|{literal}))*\s*\)"
    return re.compile(rf"^(\s*(?:INSERT|REPLACE)\b.+?\bVALUES\s*)({group})(.*)$", re.IGNORECASE | re.DOTALL)


_ONE_ROW = {"%s": _one_row("%s"), "?": _one_row("?")}


class Outcomes(list):
    """The outcomes of run_many, in order, and how many queries (round trips) carried them."""

    queries = 0


@dataclass
class Outcome:
    """One statement's result: rows it changed or found, the rows of a SELECT, and the id an INSERT made."""

    rowcount: int
    rows: list[tuple]
    lastrowid: int


def _most_bytes(value: Any) -> int:
    """The most bytes `value` can take in a query. The driver puts text in quotes with at most one backslash for each character it escapes, and writes bytes as two hex digits each; the longest of the rest is a date with its time, or a Decimal of all its digits."""
    if isinstance(value, str):
        return len(value.encode("utf-8")) * 2 + 2
    if isinstance(value, (bytes, bytearray)):
        return len(value) * 2 + 12
    if isinstance(value, decimal.Decimal):
        return len(str(value)) + 2
    return 32


def many_rows(sql: str, rows: Sequence[Sequence[Any]], mark: str = "%s") -> list[Statement]:
    """The statements that write `rows` with `sql` (placeholders written as `mark`: MySQL's `%s`, or the `?` the rest of the code writes): multi-row statements of at most MAX_BYTES each when `sql` is an INSERT of one VALUES group (_one_row), or one statement a row otherwise. Only a row that is bigger by itself passes MAX_BYTES, in a statement of its own."""
    rows = [tuple(row) for row in rows]
    match = _ONE_ROW[mark].match(sql)
    if not rows or match is None or mark in match.group(3):
        return [(sql, row) for row in rows]
    head, group, tail = match.groups()
    statements: list[Statement] = []
    chunk: list[tuple] = []
    around = len((head + tail).encode("utf-8"))
    size = around
    for row in rows:
        cost = sum(map(_most_bytes, row)) + len(group) + 2
        if chunk and size + cost > MAX_BYTES:
            statements.append(
                (head + ", ".join([group] * len(chunk)) + tail, tuple(value for one in chunk for value in one))
            )
            chunk, size = [], around
        chunk.append(row)
        size += cost
    statements.append((head + ", ".join([group] * len(chunk)) + tail, tuple(value for one in chunk for value in one)))
    return statements


async def run_many(cursor: Any, statements: Sequence[Statement]) -> list[Outcome]:
    """Runs `statements` (in MySQL's `%s` form) in order on `cursor`, in one round trip unless together they pass MAX_BYTES, and returns each one's outcome."""
    if not statements:
        return []
    queries: list[list[str]] = [[]]
    size = 0
    for sql, args in statements:
        text = cursor.mogrify(sql, None if args is None else tuple(args))
        text_bytes = len(text.encode("utf-8"))
        if queries[-1] and size + text_bytes > MAX_BYTES:
            queries.append([])
            size = 0
        queries[-1].append(text)
        size += text_bytes + 2
    outcomes = Outcomes()
    outcomes.queries = len(queries)
    for query in queries:
        drained = False
        try:
            await cursor.execute(";\n".join(query))
            while True:
                rows = [_row(row) for row in await cursor.fetchall()] if cursor.description else []
                outcomes.append(Outcome(int(cursor.rowcount or 0), rows, int(cursor.lastrowid or 0)))
                if not await cursor.nextset():
                    break
            drained = True
        except BaseException as error:
            if not drained and must_close_connection(cursor, error):
                close_connection(cursor)
            raise
    if len(outcomes) != len(statements):
        raise RuntimeError(f"{len(statements)} statements gave {len(outcomes)} results")
    return outcomes
