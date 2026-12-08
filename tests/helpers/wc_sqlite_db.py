"""A WordCounterDatabase whose blocks run on in-memory SQLite, for checks that call the real database methods (settings, keyword rules, counting, lookups) without MySQL.

The schema is WordCounter's own (`database.SCHEMA`, indexes dropped), translated by the fake MySQL helper. A block that wrote anything makes the layer forget what it kept, as a block that touched the kept tables does on MySQL.
"""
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


class SqliteSession:
    def __init__(self, conn):
        self.conn = conn
        self.wrote = False

    async def execute(self, sql, args=()):
        if M._WRITES.match(sql):
            self.wrote = True
        return Cursor(self.conn.execute(translate(sql), tuple(args)))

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

    async def __aenter__(self):
        self.session = SqliteSession(self.conn)
        self.owner.db = self.session
        return self.session

    async def __aexit__(self, *exc):
        self.owner.db = None
        if self.session.wrote:
            self.owner.forget_kept()


def make_db():
    """Returns (database, sqlite connection) with every table of the tracking side created."""
    conn = sqlite3.connect(":memory:")
    conn.create_function("GREATEST", -1, max)
    for statement in D.SCHEMA:
        plain = re.sub(r",\s*(UNIQUE )?(INDEX|KEY) \w+ \([^)]*\)", "", statement.replace(D.TABLE_OPTIONS, ""))
        conn.execute(translate(plain))
    db = D.WordCounterDatabase(None)
    db.pool = object()
    db.db_session = Block(db, conn)
    return db, conn
