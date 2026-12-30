"""Checks WordCounter stored_data.find_by_id(rows=True) and delete_by_id round-trip batching."""

import asyncio
import json
import os
import sys
import types

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D
from cogs.utils.sql_batch import Outcome
from cogs.utils.stored_data import BLACKLIST_READ

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeSession:
    def __init__(self, tables):
        self.tables = tables
        self.exec_calls = 0
        self.batches = []
        self.deletes = []

    async def execute(self, sql, params=()):
        self.exec_calls += 1
        if "FROM information_schema.COLUMNS" in sql:
            rows = []
            for t, info in self.tables.items():
                for col, dtype in info["cols"]:
                    rows.append((t, col, dtype))
            return types.SimpleNamespace(fetchall=lambda r=rows: _ret(r), rowcount=0)
        if "FROM `analysis_runs`" in sql and "LIKE" in sql:
            # A deletion also asks whether the row is a past swears run, which this one isn't.
            asks = (0,) if "(kind = 'swears')" in sql else ()
            saved = json.dumps({"credited": [params[0]], "swear_members": []})
            rows = [(10, *asks, saved)] if params[0] == "%42%" else []
            return types.SimpleNamespace(fetchall=lambda r=rows: _ret(r), rowcount=0)
        if sql.startswith("UPDATE `analysis_runs`"):
            return types.SimpleNamespace(rowcount=1)
        if sql.startswith("DELETE FROM `"):
            name = sql.split("`")[1]
            self.deletes.append(name)
            kept = [r for r in self.tables[name]["rows"] if params[0] not in r]
            gone = len(self.tables[name]["rows"]) - len(kept)
            self.tables[name]["rows"] = kept
            return types.SimpleNamespace(rowcount=gone)
        return types.SimpleNamespace(fetchall=lambda: _ret([]), rowcount=0)

    async def run_many(self, statements):
        batch = [(sql, tuple(params)) for sql, params in statements]
        self.batches.append(batch)
        outcomes = []
        for sql, params in batch:
            if sql == BLACKLIST_READ:
                outcomes.append(Outcome(0, [], 0))
                continue
            tbl = sql.split("FROM `", 1)[1].split("`", 1)[0]
            rows = [r for r in self.tables[tbl]["rows"] if params[0] in r]
            if sql.startswith("SELECT COUNT(*)"):
                if "CASE WHEN" in sql:
                    id_cols = [c for c, dt in self.tables[tbl]["cols"] if c.endswith("_id") and dt == "bigint"]
                    col_names = [c for c, _ in self.tables[tbl]["cols"]]
                    counts = [sum(1 for r in rows if r[col_names.index(c)] == params[0]) for c in id_cols]
                    outcomes.append(Outcome(0, [(len(rows), *counts)], 0))
                else:
                    outcomes.append(Outcome(0, [(len(rows),)], 0))
            elif sql.startswith("SELECT *"):
                outcomes.append(Outcome(0, rows, 0))
        return outcomes

    async def commit(self):
        pass


async def _ret(val):
    return val


class FakeLock:
    def __init__(self, db, session):
        self.db = db
        self.session = session

    async def __aenter__(self):
        self.db.db = self.session
        return self.session

    async def __aexit__(self, *args):
        self.db.db = None
        return False


def make_tables():
    tables = {}
    for i in range(25):
        tables[f"t_{i:02d}"] = {
            "cols": [("guild_id", "bigint"), ("user_id", "bigint"), ("val", "bigint")],
            "rows": [(1, 42, 99)] if i in (2, 17) else [(1, 999, 1)],
        }
    tables["analysis_runs"] = {"cols": [("guild_id", "bigint"), ("totals", "mediumtext")], "rows": []}
    return tables


async def main() -> int:
    tables = make_tables()
    db = D.WordCounterDatabase(types.SimpleNamespace())
    session = FakeSession(tables)
    db.db_session = FakeLock(db, session)
    db.ensure_connected = lambda: _ret(None)

    found = await db.find_by_id(42, "user", rows=True)
    check(
        len(session.batches) == 2,
        f"find_by_id(rows=True) uses 2 run_many batches across 25 tables ({len(session.batches)})",
    )
    check(
        len(session.batches[0]) == 25 and len(session.batches[1]) == 3 and session.batches[1][-1][0] == BLACKLIST_READ,
        f"second batch reads only the 2 matching tables and the ban on the ID ({len(session.batches[1])})",
    )
    check(
        found.rows == 2 and [t.name for t in found.tables if t.name.startswith("t_")] == ["t_02", "t_17"],
        f"find_by_id(rows=True) returns exact matching tables and rows ({found.rows})",
    )
    check(
        found.tables[0].columns == ["guild_id", "user_id", "val"] and found.tables[0].rows == [(1, 42, 99)],
        "find_by_id(rows=True) preserves column order and row tuples",
    )

    # With no table hit, the second batch only looks for a ban on the ID.
    session2 = FakeSession(make_tables())
    db.db_session = FakeLock(db, session2)
    empty_found = await db.find_by_id(12345, "user", rows=True)
    check(
        empty_found.empty
        and len(session2.batches) == 2
        and [sql for sql, _ in session2.batches[1]] == [BLACKLIST_READ],
        f"find_by_id(rows=True) with 0 hits reads no table's rows, only the ban ({len(session2.batches)})",
    )

    # delete_by_id counts every table in 1 batch, before the deletes and once more after them, and deletes from the matching tables only.
    session3 = FakeSession(make_tables())
    db.db_session = FakeLock(db, session3)
    deleted = await db.delete_by_id(42, "user")
    check(
        [len(batch) for batch in session3.batches] == [25, 25] and session3.deletes == ["t_02", "t_17"],
        f"delete_by_id counts in 1 batch a look and deletes only from the 2 matching tables ({[len(batch) for batch in session3.batches]}, {session3.deletes})",
    )
    check(deleted.removed == {"t_02": 1, "t_17": 1}, f"delete_by_id removed counts accurate ({deleted.removed})")

    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
