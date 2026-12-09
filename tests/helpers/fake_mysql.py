"""A stand-in for bot.db_pool that runs the modules' MySQL against in-memory SQLite.

Modules that read MySQL every time need real query results in tests, so this
translates the few MySQL-only bits they use (%s, AUTO_INCREMENT, INSERT IGNORE,
ON DUPLICATE KEY UPDATE, named keys) and runs the rest as it is.
"""

import datetime
import re
import sqlite3
import weakref

from asyncmy import errors
from asyncmy.cursors import RE_INSERT_VALUES

sqlite3.register_adapter(datetime.datetime, lambda d: d.isoformat(sep=" "))
sqlite3.register_converter("DATETIME", lambda b: datetime.datetime.fromisoformat(b.decode()))


# Source/Utils/StoredData.py lists every BIGINT column from information_schema; SQLite keeps
# each column's declared type, so the same list comes from its table info.
BIGINT_COLUMNS = (
    "SELECT m.name, p.name FROM sqlite_master m JOIN pragma_table_info(m.name) p "
    "WHERE m.type = 'table' AND upper(p.type) LIKE 'BIGINT%' ORDER BY m.name, p.cid"
)


def translate(sql: str) -> str:
    if "information_schema.COLUMNS" in sql and "DATA_TYPE = 'bigint'" in sql:
        return BIGINT_COLUMNS
    if sql.startswith("SELECT TABLE_NAME FROM information_schema.TABLES"):
        return "SELECT name FROM sqlite_master WHERE type = 'table'"
    sql = sql.replace("%s", "?")
    sql = re.sub(r"\s+FOR UPDATE\b", "", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bINT AUTO_INCREMENT PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT", sql)
    sql = re.sub(r"\bBIGINT AUTO_INCREMENT PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT", sql)
    sql = re.sub(r" CHARACTER SET \w+( COLLATE \w+)?", "", sql)
    sql = sql.replace("INSERT IGNORE", "INSERT OR IGNORE")
    sql = sql.replace("RAND()", "RANDOM()")
    sql = re.sub(r",\s*KEY \w+ \([^)]*\)", "", sql)
    sql = re.sub(r"UNIQUE KEY \w+ \(", "UNIQUE (", sql)
    sql = sql.replace("ON DUPLICATE KEY UPDATE", "ON CONFLICT DO UPDATE SET")
    # MySQL's VALUES(col) in an upsert is SQLite's excluded.col.
    sql = re.sub(r"\bVALUES\((\w+)\)", r"excluded.\1", sql)
    # SQLite's standard build doesn't accept LIMIT directly on DELETE.
    sql = re.sub(
        r"^DELETE FROM (\w+) WHERE (.+) LIMIT (\?|\d+)$",
        r"DELETE FROM \1 WHERE rowid IN (SELECT rowid FROM \1 WHERE \2 LIMIT \3)",
        sql,
        flags=re.IGNORECASE,
    )
    return sql


# asyncmy escapes a tuple as a list of values and also takes a list, set or bytearray, but WordCounter passes only tuples so every call reads the same and none depends on how the driver treats the others; the fake refuses them so a call that passes one fails in the tests.
REFUSED_VALUES = (list, set, frozenset, bytearray)


def check_values(args):
    """Raises a TypeError for a value WordCounter never passes (a list, set or bytearray)."""
    values = args.values() if isinstance(args, dict) else (args or ())
    for value in values:
        if isinstance(value, REFUSED_VALUES):
            raise TypeError(f"Argument 'val' has incorrect type (expected tuple, got {type(value).__name__})")


def literal(value):
    """A value written into SQL the way the driver's mogrify writes it, in a form SQLite reads."""
    if isinstance(value, REFUSED_VALUES):
        check_values((value,))
    if isinstance(value, tuple):
        return "(" + ",".join(literal(v) for v in value) + ")"
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, bytes):
        return "X'" + value.hex() + "'"
    if isinstance(value, datetime.datetime):
        value = value.isoformat(sep=" ")
    return "'" + str(value).replace("'", "''") + "'"


def split_statements(text):
    """A multi-statement query cut at the semicolons outside quoted strings."""
    parts, current, quoted = [], [], False
    for ch in text:
        if ch == "'":
            quoted = not quoted
        if ch == ";" and not quoted:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    parts.append("".join(current).strip())
    return [p for p in parts if p]


class FakeCursor:
    def __init__(self, pool):
        self.pool = pool
        self._cur = pool.db.cursor()
        self.lastrowid = 0
        self.rowcount = 0
        # A multi-statement query's results after the current one: (description, rows, rowcount, lastrowid).
        self._results = []
        self._description = None
        self._rows = None

    @property
    def description(self):
        return self._description if self._rows is not None else self._cur.description

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def mogrify(self, sql, args=None):
        # As asyncmy: with no arguments (None) the text goes as it is; with arguments, even none, %s takes each value and %% is one %.
        if args is None:
            return sql
        if isinstance(args, dict):
            return re.sub(r"%\((\w+)\)s|%%", lambda m: "%" if m.group(0) == "%%" else literal(args[m.group(1)]), sql)
        values = iter(args)
        return re.sub(r"%s|%%", lambda m: "%" if m.group(0) == "%%" else literal(next(values)), sql)

    def _one(self, sql, args):
        """Runs one statement and logs it; START TRANSACTION, COMMIT and ROLLBACK act on SQLite's own transaction."""
        self.pool.log.append((sql, tuple(args or ())))
        word = sql.strip().upper()
        if word in ("START TRANSACTION", "BEGIN"):
            self.rowcount = 0
            return
        if word == "COMMIT":
            self.pool.db.commit()
            self.rowcount = 0
            return
        if word == "ROLLBACK":
            self.pool.db.rollback()
            self.rowcount = 0
            return
        try:
            self._cur.execute(translate(sql), tuple(args or ()))
        except sqlite3.IntegrityError as error:
            # What asyncmy raises for a duplicate key.
            raise errors.IntegrityError(1062, str(error)) from error
        except sqlite3.OperationalError as error:
            # What MySQL raises for a table that doesn't exist yet.
            if "no such table" in str(error):
                raise errors.ProgrammingError(1146, str(error)) from error
            raise
        self.lastrowid = self._cur.lastrowid
        self.rowcount = self._cur.rowcount

    async def execute(self, sql, args=()):
        if self.pool.fail:
            raise RuntimeError("database down")
        # One call to execute is one round trip to the server, however many statements it holds.
        self.pool.trips += 1
        check_values(args)
        self._results, self._rows, self._description = [], None, None
        parts = split_statements(sql) if not args and ";" in sql else [sql]
        if len(parts) == 1:
            assert sql.count("%s") == len(tuple(args or ())), (sql, args)
            self._one(sql, args)
            return
        # Like MySQL: each statement's result is kept for nextset, and a failing one stops the rest.
        for part in parts:
            self._one(part, ())
            description = (
                self._cur.description
                if part.strip().upper() not in ("START TRANSACTION", "BEGIN", "COMMIT", "ROLLBACK")
                else None
            )
            rows = [tuple(r) for r in self._cur.fetchall()] if description else []
            self._results.append((description, rows, self.rowcount, self.lastrowid))
        self._load_result()

    def _load_result(self):
        self._description, rows, self.rowcount, self.lastrowid = self._results.pop(0)
        self._rows = list(rows)

    async def nextset(self):
        if not self._results:
            self._rows, self._description = None, None
            return None
        self._load_result()
        return True

    async def executemany(self, sql, rows):
        # asyncmy folds INSERT ... VALUES (...) into one multi-row statement. It fills in only
        # the placeholders inside VALUES (...); anything after it, like ON DUPLICATE KEY UPDATE
        # x = %s, goes to MySQL unfilled. Fail the same way, so tests catch it.
        match = RE_INSERT_VALUES.match(sql)
        if match:
            values, postfix = match.group(2), match.group(3) or ""
            for args in rows:
                if len(args) != values.count("%s"):
                    raise TypeError("not all arguments converted during string formatting")
            if "%s" in postfix:
                raise errors.ProgrammingError(1064, "You have an error in your SQL syntax near '%s'")
        for args in rows:
            await self.execute(sql, args)

    async def fetchall(self):
        if self._rows is not None:
            rows, self._rows = self._rows, []
            return rows
        return [tuple(r) for r in self._cur.fetchall()]

    async def fetchone(self):
        if self._rows is not None:
            return self._rows.pop(0) if self._rows else None
        row = self._cur.fetchone()
        return tuple(row) if row else None


class FakeConn:
    def __init__(self, pool):
        self.pool = pool

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def cursor(self, *a, **kw):
        return FakeCursor(self.pool)

    async def commit(self):
        self.pool.trips += 1
        self.pool.db.commit()

    async def begin(self):
        self.pool.trips += 1

    async def rollback(self):
        self.pool.trips += 1
        self.pool.db.rollback()


class FakePool:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        # Closed with the pool (or at exit), so no test leaves a database open for Python to warn about.
        weakref.finalize(self, self.db.close)
        self.log = []
        self.fail = False
        # Round trips to the server: each execute, begin, commit and rollback, however many statements an execute holds.
        self.trips = 0

    def acquire(self):
        if self.fail:
            raise RuntimeError("database down")
        return FakeConn(self)

    def queries(self, start: int = 0):
        return [sql for sql, _ in self.log[start:]]


def answers_like_mysql(cursor_class):
    """Makes a test's hand-written fake cursor (one that keeps a SELECT's answer in `_one` or `_all`) answer as the driver does: fetchall and fetchone both see the rows, whichever the fake filled, and a query of several statements (SqlBatch.run_many) runs each one through the fake and gives each result in turn with nextset. Each call to execute counts in `trips` on the class."""
    original = cursor_class.execute
    cursor_class.trips = 0

    def mogrify(self, sql, args=None):
        held = self.__dict__.setdefault("_held", [])
        held.append((sql, () if args is None else tuple(args)))
        return f"\x00{len(held) - 1}\x00"

    async def run_one(self, sql, args):
        self._one, self._all = None, []
        await original(self, sql, args)
        rows = list(self._all) or ([self._one] if self._one is not None else [])
        return rows, getattr(self, "rowcount", 0), getattr(self, "lastrowid", 0)

    async def execute(self, sql, args=()):
        type(self).trips += 1
        held = self.__dict__.get("_held", [])
        keys = re.findall(r"\x00(\d+)\x00", sql)
        if keys:
            self._results = []
            for key in keys:
                statement, values = held[int(key)]
                self._results.append(await run_one(self, statement, values))
            self._held = []
            self._rows, self.rowcount, self.lastrowid = self._results.pop(0)
            return
        self._results = []
        self._rows, self.rowcount, self.lastrowid = await run_one(self, sql, args)

    async def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    async def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    async def nextset(self):
        if not getattr(self, "_results", None):
            return None
        self._rows, self.rowcount, self.lastrowid = self._results.pop(0)
        return True

    cursor_class.mogrify = mogrify
    cursor_class.execute = execute
    cursor_class.fetchall = fetchall
    cursor_class.fetchone = fetchone
    cursor_class.nextset = nextset
    cursor_class.description = property(lambda self: ("rows",) if getattr(self, "_rows", None) is not None else None)
    return cursor_class
