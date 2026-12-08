"""A WordCounterDatabase whose blocks run on in-memory SQLite, for checks that call the real database methods (settings, keyword rules, counting, lookups) without MySQL.

The schema is WordCounter's own (`database.SCHEMA`, indexes dropped), translated by the fake MySQL helper. A block that wrote to a kept table makes the layer forget what it kept, as MySQL's session does: only the servers named by `kept_scope` when every such write set it, otherwise every server.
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
        self.kept_scope = None
        self.kept_guilds = set()
        self.kept_all = False
        self.touches_kept = False

    async def execute(self, sql, args=()):
        cleaned = M._LEADING_COMMENTS.sub("", sql)
        if M._WRITES.match(cleaned) and M._KEPT_TABLE.search(cleaned):
            self.touches_kept = True
            if self.kept_scope is not None:
                self.kept_guilds.add(self.kept_scope)
            else:
                self.kept_all = True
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
        if self.session.touches_kept:
            if not self.session.kept_all and self.session.kept_guilds:
                for guild_id in self.session.kept_guilds:
                    self.owner.forget_kept(guild_id)
            else:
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
