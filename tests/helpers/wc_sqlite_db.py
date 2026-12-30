"""A WordCounterDatabase whose blocks run on in-memory SQLite, for checks that call the real database methods (settings, keyword rules, counting, lookups) without MySQL.

The tables are WordCounter's own (`database.EVERY_TABLE`, plain indexes left out), translated by the fake MySQL helper. A block commits when it ends well and is rolled back when it fails or is cancelled, and one inside another of the same task raises RuntimeError, as with MySQL's session; blocks of different tasks take turns, because SQLite has one connection here. stored_data's read of information_schema.COLUMNS is answered from SQLite's own list of tables and columns, so the data commands' search and deletion run too. A block that wrote to a kept table makes the layer forget what it kept, as MySQL's session does: only the servers named by `kept_scope` when every such write set it, otherwise every server.
"""

import asyncio
import re
import sqlite3

from fake_mysql import translate
from cogs.utils import database as D
from cogs.utils import mysql as M


class Cursor:
    """asyncmy's cursor, as far as the database methods use it: awaited fetches and the rowcount."""

    def __init__(self, cursor):
        self.rows = cursor.fetchall() if cursor.description else []
        self.rowcount = cursor.rowcount
        self.description = cursor.description

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None


class _Answer:
    """A finished read of rows the helper made up itself, shaped like a sqlite3 cursor for Cursor."""

    description = (("answer",),)
    rowcount = -1

    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def schema_columns(conn, views=False):
    """What stored_data's information_schema.COLUMNS read returns on MySQL, (table, column, data type) in table and column order, from SQLite's own list of tables and columns. MySQL lists a view's columns there too, which `views` asks for."""
    rows = []
    for (table,) in conn.execute(
        f"SELECT name FROM sqlite_master WHERE type IN ('table'{", 'view'" if views else ''}) AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall():
        for _, column, kind, *_ in conn.execute(f"PRAGMA table_info(`{table.replace('`', '``')}`)").fetchall():
            rows.append((table, column, kind.split("(")[0].lower()))
    return rows


class SqliteSession:
    def __init__(self, conn):
        self.conn = conn
        self.kept_scope = None
        self.kept_guilds = set()
        self.kept_all = False
        self.touches_kept = False

    async def execute(self, sql, args=()):
        if "FROM information_schema.COLUMNS" in sql and "TABLE_SCHEMA = DATABASE()" in sql:
            return Cursor(_Answer(schema_columns(self.conn, views="'BASE TABLE'" not in sql)))
        cleaned = M._LEADING_COMMENTS.sub("", sql)
        if M._WRITES.match(cleaned) and M._KEPT_TABLE.search(cleaned):
            self.touches_kept = True
            if self.kept_scope is not None:
                self.kept_guilds.add(self.kept_scope)
            else:
                self.kept_all = True
        # The translation gives SQLite a DELETE with a LIMIT only when the table's name has no backticks.
        plain = re.sub(r"^DELETE FROM `(\w+)` (?=WHERE .+ LIMIT \d+$)", r"DELETE FROM \1 ", sql)
        return Cursor(self.conn.execute(translate(plain), tuple(args)))

    async def executemany(self, sql, rows):
        for row in rows:
            await self.execute(sql, row)

    async def run_many(self, statements):
        return [await self.execute(sql, args) for sql, args in statements]

    async def commit(self):
        self.conn.commit()


class Block:
    def __init__(self, owner, conn):
        self.owner, self.conn = owner, conn
        self._turn = asyncio.Lock()

    async def __aenter__(self):
        if self.owner.db is not None:
            raise RuntimeError("db_session is not re-entrant")
        await self._turn.acquire()
        # What a check wrote through the connection itself is saved already, so a block that fails takes back only its own writes.
        self.conn.commit()
        self.owner.db = session = SqliteSession(self.conn)
        return session

    async def __aexit__(self, kind, error, trace):
        session = self.owner.db
        try:
            if kind is None:
                self.conn.commit()
            else:
                self.conn.rollback()
            if session.touches_kept:
                if not session.kept_all and session.kept_guilds:
                    for guild_id in session.kept_guilds:
                        self.owner.forget_kept(guild_id)
                else:
                    self.owner.forget_kept()
        finally:
            self.owner.db = None
            self._turn.release()


def sqlite_table(statement):
    """A CREATE TABLE of WordCounter's as SQLite takes it: a unique index becomes a UNIQUE rule, and the plain indexes, which SQLite can't take inside the statement and which change no result, are left out."""
    plain = re.sub(r"\bUNIQUE (?:INDEX|KEY) \w+ \(", "UNIQUE (", statement.replace(D.TABLE_OPTIONS, ""))
    return translate(re.sub(r",\s*(?:INDEX|KEY) \w+ \([^)]*\)", "", plain))


def make_db():
    """Returns (database, sqlite connection) with every table the bot makes at start."""
    conn = sqlite3.connect(":memory:")
    conn.create_function("GREATEST", -1, max)
    for statement in D.EVERY_TABLE:
        conn.execute(sqlite_table(statement))
    # MySQL's stand-in for "no table", which has one row. A temporary table isn't listed with the bot's own.
    conn.executescript("CREATE TEMP TABLE DUAL (x); INSERT INTO DUAL VALUES (1);")
    db = D.WordCounterDatabase(None)
    db.pool = object()
    db.db_session = Block(db, conn)
    return db, conn
