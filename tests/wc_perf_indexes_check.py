"""Checks WordCounter startup composite index migration (ADDED_INDEXES, 1-RT metadata read, and 1061 idempotency), and that the start-up's other reads (the update note's mark and the blacklist) ride in the same round trip, with a new database that lacks their tables going the long way once (MySQL error 1146)."""

import asyncio
import os
import re
import sys
import types

from asyncmy import errors

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D
from cogs.utils import swear_store as S
from cogs.utils.sql_batch import Outcome

FAILS = []

# The columns of each PRIMARY KEY (...) and INDEX name (...) in a CREATE TABLE.
KEY_COLUMNS = re.compile(r"(?:PRIMARY KEY|INDEX \w+) \(([^)]+)\)")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeSession:
    def __init__(self, col_rows, idx_rows, duplicate_on=(), mark_rows=(), banned_rows=(), missing_tables=False):
        self.col_rows = list(col_rows)
        self.idx_rows = list(idx_rows)
        self.mark_rows = list(mark_rows)
        self.banned_rows = list(banned_rows)
        # A new database: db_meta and blacklist aren't there, so a read of either fails with 1146 as MySQL's does.
        self.missing_tables = missing_tables
        self.duplicate_on = set(duplicate_on)
        self.executed = []
        self.run_many_calls = 0

    async def run_many(self, statements):
        self.run_many_calls += 1
        self.executed.append(("run_many", [sql for sql, _ in statements]))
        answers = []
        for sql, _ in statements:
            if "information_schema.COLUMNS" in sql:
                answers.append(Outcome(0, self.col_rows, 0))
            elif "information_schema.STATISTICS" in sql:
                answers.append(Outcome(0, self.idx_rows, 0))
            elif self.missing_tables:
                raise errors.ProgrammingError(1146, "Table 'wc.db_meta' doesn't exist")
            elif "db_meta" in sql:
                answers.append(Outcome(0, self.mark_rows, 0))
            elif "blacklist" in sql:
                answers.append(Outcome(0, self.banned_rows, 0))
        return answers

    async def execute(self, sql, params=()):
        self.executed.append(("execute", sql))
        if "ADD INDEX" in sql.upper():
            idx_name = sql.split("ADD INDEX", 1)[1].strip().split()[0].strip("`").lower()
            if idx_name in self.duplicate_on:
                raise errors.OperationalError(1061, f"Duplicate key name '{idx_name}'")
        if "ADD COLUMN" in sql.upper():
            col_name = sql.split("ADD COLUMN", 1)[1].strip().split()[0].strip("`").lower()
            if col_name in self.duplicate_on:
                raise errors.OperationalError(1060, f"Duplicate column name '{col_name}'")
        return types.SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None, rowcount=0)


class FakeLock:
    def __init__(self, session, db):
        self.session = session
        self.db = db

    async def __aenter__(self):
        self.db.db = self.session
        return self.session

    async def __aexit__(self, *args):
        self.db.db = None
        return False


async def test_indexes() -> None:
    all_tables = []
    for stmt in D.EVERY_TABLE:
        m = D.CREATED_TABLE.match(stmt)
        if m:
            all_tables.append(m.group(1))
    col_rows = [(t, "dummy") for t in all_tables]
    for tbl, col, _ in D.ADDED_COLUMNS:
        col_rows.append((tbl, col))

    # 1. Pre-existing tables missing every added index -> 1 run_many metadata read + an ADD INDEX for each.
    db = D.WordCounterDatabase(types.SimpleNamespace())
    session = FakeSession(col_rows, idx_rows=[("counters", "PRIMARY")])
    db.db_session = FakeLock(session, db)
    await db.create_tables()
    alters = [sql for kind, sql in session.executed if kind == "execute" and "ADD INDEX" in sql]
    check(
        session.run_many_calls == 1,
        f"create_tables reads COLUMNS + STATISTICS in 1 run_many RT ({session.run_many_calls})",
    )
    check(len(alters) == 20, f"create_tables adds all 20 missing indexes on pre-existing tables ({len(alters)})")

    # 2. Every added index already present -> 0 DDL alters.
    idx_rows = [(tbl, idx) for tbl, idx, _ in D.ADDED_INDEXES]
    session2 = FakeSession(col_rows, idx_rows=idx_rows)
    db.db_session = FakeLock(session2, db)
    await db.create_tables()
    alters2 = [sql for kind, sql in session2.executed if kind == "execute"]
    check(
        session2.run_many_calls == 1 and len(alters2) == 0,
        f"create_tables skips all DDL when indexes already exist ({len(alters2)})",
    )

    # 3. Duplicate key 1061 error is swallowed cleanly.
    session3 = FakeSession(col_rows, idx_rows=[], duplicate_on={"idx_jar_fines_at"})
    db.db_session = FakeLock(session3, db)
    await db.create_tables()
    check(True, "create_tables handles MySQL 1061 duplicate key name idempotently")

    # A column another process added since the schema was read (1060) is skipped too, and the columns after it are still added.
    lacking = [row for row in col_rows if row[0] != "keyword"] + [("keyword", "keyword")]
    session_dup = FakeSession(lacking, idx_rows=[], duplicate_on={"match_mode"})
    db.db_session = FakeLock(session_dup, db)
    try:
        await db.create_tables()
        raced = None
    except errors.OperationalError as error:
        raced = error
    added = " ".join(sql for kind, sql in session_dup.executed if kind == "execute" and "ADD COLUMN" in sql)
    check(
        raced is None and "`rules_at`" in added,
        f"create_tables handles MySQL 1060 duplicate column name and goes on ({raced!r})",
    )

    # 4. The mark and the banned IDs come back from the same round trip; nothing else is read.
    session4 = FakeSession(col_rows, idx_rows=idx_rows, mark_rows=[("1700000000",)], banned_rows=[(11,), (22,)])
    db.db_session = FakeLock(session4, db)
    startup = await db.create_tables()
    check(
        session4.run_many_calls == 1 and len(session4.executed[0][1]) == 4 and startup == (True, {11, 22}),
        f"create_tables reads the schema, the update note's mark and the blacklist in 1 round trip ({session4.run_many_calls}, {startup})",
    )
    session5 = FakeSession(col_rows, idx_rows=idx_rows, banned_rows=[])
    db.db_session = FakeLock(session5, db)
    check(await db.create_tables() == (False, set()), "an unmarked database with nobody banned reads as (False, set())")

    # 5. A new database lacks db_meta and blacklist: the schema is read again without them and None tells the caller to read them once the tables exist.
    session6 = FakeSession([], idx_rows=[], missing_tables=True)
    db.db_session = FakeLock(session6, db)
    startup6 = await db.create_tables()
    creates = [sql for kind, sql in session6.executed if kind == "execute" and "CREATE TABLE" in sql]
    check(
        startup6 is None and session6.run_many_calls == 2 and len(creates) == len(all_tables),
        f"a new database: 1146 sends the start the long way ({startup6}, {session6.run_many_calls} round trips, {len(creates)} tables made)",
    )
    session7 = FakeSession([], idx_rows=[], missing_tables=True)

    async def refuse(statements):
        # Only the first try is refused, so only the 1146 condition can stop the start going the long way.
        if len(statements) == 4:
            raise errors.ProgrammingError(1064, "You have an error in your SQL syntax")
        return [Outcome(0, [], 0), Outcome(0, [], 0)]

    session7.run_many = refuse
    db.db_session = FakeLock(session7, db)
    try:
        await db.create_tables()
        check(False, "any other refusal than 1146 still stops the start")
    except errors.ProgrammingError:
        check(True, "any other refusal than 1146 still stops the start")

    # 6. initialize_database: a marked database needs no other round trip; an unmarked one skips re-reading the mark; a new one reads the mark and the blacklist after making the tables.
    calls = []

    async def fake_create(result):
        calls.append("create")
        return result

    async def fake_mark(marked=None):
        calls.append(("mark", marked))

    async def fake_banned():
        calls.append("blacklist")
        return {99}

    db._mark_update_notice = fake_mark
    db.blacklisted_ids = fake_banned
    for result, want_calls, want in (
        ((True, {5}), ["create"], {5}),
        ((False, {6}), ["create", ("mark", False)], {6}),
        (None, ["create", ("mark", None), "blacklist"], {99}),
    ):
        calls.clear()
        db.create_tables = lambda result=result: fake_create(result)
        got = await db.initialize_database()
        check(calls == want_calls and got == want, f"initialize_database with {result}: {calls} -> {got}")

    # 7. Every ADDED_INDEXES entry is also declared in its own table's CREATE TABLE.
    created = {
        D.CREATED_TABLE.match(statement).group(1): statement
        for statement in (*D.SCHEMA, *S.JAR_SCHEMA)
        if D.CREATED_TABLE.match(statement)
    }
    for table, index_name, cols_sql in D.ADDED_INDEXES:
        check(
            f"INDEX {index_name} ({cols_sql})" in created[table],
            f"CREATE TABLE schema defines {table}.{index_name} ({cols_sql})",
        )

    # 8. What the pruning, the leaderboards, a keyword's totals and the resets filter and sort by starts a key of its table, so none of them reads a whole table or a whole server.
    keys = {
        table: [tuple(part.strip() for part in found.split(",")) for found in KEY_COLUMNS.findall(statement)]
        for table, statement in created.items()
    }
    for table, wanted in (
        ("daily_counts", ("day",)),
        ("daily_keywords", ("day",)),
        ("keyword_user", ("guild_id", "keyword", "count")),
        ("server", ("guild_id", "count")),
        ("message_user", ("guild_id", "messages")),
        ("attachments_users", ("guild_id", "count")),
        ("emojis_users", ("guild_id", "count")),
        ("swears_users", ("guild_id", "count")),
        ("voice_users", ("guild_id", "seconds")),
        ("voice_monthly", ("guild_id", "channel_id")),
        ("attachments_channels", ("guild_id", "user_id")),
        ("emojis_channels", ("guild_id", "user_id")),
        ("swears_channels", ("guild_id", "user_id")),
        ("keyword_channel", ("guild_id", "user_id")),
    ):
        check(
            any(key[: len(wanted)] == wanted for key in keys[table]),
            f"{table} has a key that starts with ({', '.join(wanted)})",
        )


async def main() -> int:
    await test_indexes()
    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
