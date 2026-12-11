"""Checks WordCounter startup composite index migration (ADDED_INDEXES, 1-RT metadata read, and 1061 idempotency)."""

import asyncio
import os
import sys
import types

from asyncmy import errors

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D
from cogs.utils import swear_store as S
from cogs.utils.sql_batch import Outcome

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeSession:
    def __init__(self, col_rows, idx_rows, duplicate_on=()):
        self.col_rows = list(col_rows)
        self.idx_rows = list(idx_rows)
        self.duplicate_on = set(duplicate_on)
        self.executed = []
        self.run_many_calls = 0

    async def run_many(self, statements):
        self.run_many_calls += 1
        self.executed.append(("run_many", [sql for sql, _ in statements]))
        return [Outcome(0, self.col_rows, 0), Outcome(0, self.idx_rows, 0)]

    async def execute(self, sql, params=()):
        self.executed.append(("execute", sql))
        if "ADD INDEX" in sql.upper():
            idx_name = sql.split("ADD INDEX", 1)[1].strip().split()[0].strip("`").lower()
            if idx_name in self.duplicate_on:
                raise errors.OperationalError(1061, f"Duplicate key name '{idx_name}'")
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
    for stmt in (
        *D.SCHEMA,
        *S.JAR_SCHEMA,
        *D.BLACKLIST_SCHEMA,
        *D.META_SCHEMA,
        *D.WEB_SESSION_SCHEMA,
        *D.STATS_PANEL_SCHEMA,
        *D.BANNER_SCHEMA,
    ):
        m = D.CREATED_TABLE.match(stmt)
        if m:
            all_tables.append(m.group(1))
    col_rows = [(t, "dummy") for t in all_tables]
    for tbl, col, _ in D.ADDED_COLUMNS:
        col_rows.append((tbl, col))

    # 1. Pre-existing tables missing all 7 indexes -> 1 run_many metadata read + 7 ADD INDEX alters.
    db = D.WordCounterDatabase(types.SimpleNamespace())
    session = FakeSession(col_rows, idx_rows=[("counters", "PRIMARY")])
    db.db_session = FakeLock(session, db)
    await db.create_tables()
    alters = [sql for kind, sql in session.executed if kind == "execute" and "ADD INDEX" in sql]
    check(
        session.run_many_calls == 1,
        f"create_tables reads COLUMNS + STATISTICS in 1 run_many RT ({session.run_many_calls})",
    )
    check(len(alters) == 7, f"create_tables adds all 7 missing indexes on pre-existing tables ({len(alters)})")

    # 2. All 7 indexes already present -> 0 DDL alters.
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

    # 4. Every ADDED_INDEXES entry is also declared in SCHEMA or JAR_SCHEMA.
    ddl_blob = "\n".join((*D.SCHEMA, *S.JAR_SCHEMA))
    for table, index_name, cols_sql in D.ADDED_INDEXES:
        check(
            index_name in ddl_blob and cols_sql in ddl_blob,
            f"CREATE TABLE schema defines {table}.{index_name} ({cols_sql})",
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
