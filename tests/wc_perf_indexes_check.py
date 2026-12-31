"""Checks WordCounter startup composite index migration (ADDED_INDEXES, 1-RT metadata read, and 1061 idempotency), and that the start-up's other reads (the update note's mark and the blacklist) ride in the same round trip, with a new database that lacks their tables going the long way once (MySQL error 1146)."""

import asyncio
import os
import re
import sys
import types
from unittest.mock import patch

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
    def __init__(
        self, col_rows, idx_rows, duplicate_on=(), mark_rows=(), banned_rows=(), missing_tables=False, refused=None
    ):
        self.col_rows = list(col_rows)
        self.idx_rows = list(idx_rows)
        self.mark_rows = list(mark_rows)
        self.banned_rows = list(banned_rows)
        # A new database: db_meta and blacklist aren't there, so a read of either fails with 1146 as MySQL's does.
        self.missing_tables = missing_tables
        # Columns and indexes another process adds between this one's read of the schema and its first change.
        self.duplicate_on = set(duplicate_on)
        # {table, column or index: the error number the server refuses it with}.
        self.refused = refused or {}
        # The statements of each round trip, in order.
        self.trips = []
        self.commits = 0

    def changes(self):
        """The changes to a table's definition that were sent, in order."""
        return [sql for trip in self.trips for sql in trip if sql.lstrip().startswith(("CREATE TABLE", "ALTER TABLE"))]

    def change(self, sql):
        """Makes a table, or adds an ALTER TABLE's columns and indexes: all of them, or none when one is there already, as MySQL does."""
        created = D.CREATED_TABLE.match(sql)
        if created:
            table = created.group(1)
            if table in self.refused:
                raise errors.OperationalError(self.refused[table], f"refused {table}")
            self.missing_tables = False
            self.col_rows += [
                (table, "dummy"),
                *((table, column) for owner, column, _ in D.ADDED_COLUMNS if owner == table),
            ]
            self.idx_rows += [(table, name) for name in re.findall(r"\bINDEX (\w+) \(", sql)]
            return
        table = re.match(r"ALTER TABLE `(\w+)`", sql).group(1)
        columns = [(table, name) for name in re.findall(r"ADD COLUMN `(\w+)`", sql)]
        indexes = [(table, name) for name in re.findall(r"ADD INDEX `(\w+)`", sql)]
        for _, name in columns + indexes:
            if name in self.refused:
                raise errors.OperationalError(self.refused[name], f"refused {name}")
        for code, added, rows in ((1060, columns, self.col_rows), (1061, indexes, self.idx_rows)):
            for row in added:
                if row in rows or row[1] in self.duplicate_on:
                    raise errors.OperationalError(code, f"Duplicate name '{row[1]}'")
        self.col_rows += columns
        self.idx_rows += indexes

    def answer(self, sql):
        if "information_schema.COLUMNS" in sql:
            return Outcome(0, list(self.col_rows), 0)
        if "information_schema.STATISTICS" in sql:
            return Outcome(0, list(self.idx_rows), 0)
        if sql.lstrip().startswith(("CREATE TABLE", "ALTER TABLE")):
            self.change(sql)
            return Outcome(0, [], 0)
        if self.missing_tables:
            raise errors.ProgrammingError(1146, "Table 'wc.db_meta' doesn't exist")
        if sql.startswith("SELECT") and "db_meta" in sql:
            return Outcome(0, self.mark_rows, 0)
        if sql.startswith("SELECT") and "blacklist" in sql:
            return Outcome(0, self.banned_rows, 0)
        return Outcome(0, [], 0)

    async def run_many(self, statements):
        self.trips.append([sql for sql, _ in statements])
        return [self.answer(sql) for sql, _ in statements]

    async def execute(self, sql, params=()):
        self.trips.append([sql])
        rows = self.answer(sql).rows

        async def fetchone():
            return rows[0] if rows else None

        return types.SimpleNamespace(fetchone=fetchone, rowcount=0)

    async def commit(self):
        self.commits += 1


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

    # 1. Tables from before every added index: the first start reads the schema and adds each one once, in one round trip more.
    idx_rows = [(tbl, idx) for tbl, idx, _ in D.ADDED_INDEXES]
    db = D.WordCounterDatabase(types.SimpleNamespace())
    session = FakeSession(col_rows, idx_rows=[("counters", "PRIMARY")])
    db.db_session = FakeLock(session, db)
    await db.create_tables()
    check(
        sorted(session.idx_rows) == sorted([("counters", "PRIMARY"), *idx_rows]),
        f"the first start adds each of the {len(idx_rows)} missing indexes once ({len(session.idx_rows) - 1})",
    )
    check(len(session.trips) == 2, f"it takes two round trips, the read and the changes ({len(session.trips)})")
    altered = [re.match(r"ALTER TABLE `(\w+)`", sql).group(1) for sql in session.changes()]
    check(len(altered) == len(set(altered)), f"a table is altered once, with everything it lacks ({len(altered)})")

    # 2. The second start on what the first one left changes nothing.
    session.trips.clear()
    await db.create_tables()
    check(
        len(session.trips) == 1 and not session.changes(),
        f"the second start finds the indexes and only reads ({len(session.trips)} round trip, {len(session.changes())} changes)",
    )

    # A database from before the added columns too gets both in that one round trip.
    old = FakeSession([(table, "dummy") for table in all_tables], idx_rows=[])
    db.db_session = FakeLock(old, db)
    await db.create_tables()
    columns = {(table, column) for table, column, _ in D.ADDED_COLUMNS}
    check(
        columns <= set(old.col_rows) and set(idx_rows) == set(old.idx_rows) and len(old.trips) == 2,
        f"missing columns and indexes are added in the same round trip ({len(old.trips)} in all)",
    )

    # 3. An index (1061) or a column (1060) another process added since the schema was read is passed over, and everything else is still added.
    lacking = [row for row in col_rows if row[0] != "keyword"] + [("keyword", "dummy")]
    for what, had, taken in (
        ("index another process added (1061)", col_rows, "idx_jar_fines_at"),
        ("column another process added (1060)", lacking, "match_mode"),
    ):
        raced = FakeSession(had, idx_rows=[], duplicate_on={taken})
        db.db_session = FakeLock(raced, db)
        failed = None
        try:
            await db.create_tables()
        except errors.OperationalError as error:
            failed = error
        lacks = ({*col_rows, *idx_rows} - {*raced.col_rows, *raced.idx_rows}) if failed is None else None
        check(
            failed is None and {name for _, name in lacks} == {taken},
            f"an {what} is passed over and the rest are added ({failed!r}, not added: {lacks})".replace(
                "an column", "a column"
            ),
        )

    # An index the server won't add (a full disk, no permission, a lock waited for too long, too many indexes) only leaves reads slower, so the start goes on without it, says which one, and tries again next time.
    slow = "idx_keyword_channel_user"
    for code in (1114, 1142, 1205, 1069):
        full = FakeSession(lacking, idx_rows=[], banned_rows=[(11,)], refused={slow: code})
        db.db_session = FakeLock(full, db)
        failed = startup = None
        with patch.object(D.log, "warning") as warned, patch.object(D.log, "info") as said:
            try:
                startup = await db.create_tables()
            except errors.MySQLError as error:
                failed = error
        lacks = {*col_rows, *idx_rows} - {*full.col_rows, *full.idx_rows}
        told = [call.args[0] % call.args[1:] for call in warned.call_args_list]
        check(
            failed is None and startup == (False, {11}) and {name for _, name in lacks} == {slow},
            f"an index refused with {code} doesn't stop the start, and the rest are added ({failed!r}, {startup}, not added: {lacks})",
        )
        check(
            len(told) == 1 and slow in told[0] and str(code) in told[0],
            f"and the log names it and the reason once ({told})",
        )
        check(
            not any(slow in call.args[0] % call.args[1:] for call in said.call_args_list),
            "and never says it was added",
        )
    # What the bot can't run without, and a connection that is gone, still end the start (a lost connection is then waited for and tried again).
    for what, had, refused in (
        ("a refused column", lacking, {"match_mode": 1114}),
        ("a refused table", [row for row in col_rows if row[0] != "keyword"], {"keyword": 1142}),
        ("a connection lost while an index is added", col_rows, {slow: 2013}),
    ):
        broken = FakeSession(had, idx_rows=[], refused=refused)
        db.db_session = FakeLock(broken, db)
        failed = None
        try:
            await db.create_tables()
        except errors.MySQLError as error:
            failed = error
        check(failed is not None and failed.args[0] in refused.values(), f"{what} is raised ({failed!r})")

    # 4. The mark and the banned IDs come back from the same round trip; nothing else is read.
    session4 = FakeSession(col_rows, idx_rows=idx_rows, mark_rows=[("1700000000",)], banned_rows=[(11,), (22,)])
    db.db_session = FakeLock(session4, db)
    startup = await db.create_tables()
    check(
        len(session4.trips) == 1 and len(session4.trips[0]) == 4 and startup == (True, {11, 22}),
        f"create_tables reads the schema, the update note's mark and the blacklist in 1 round trip ({len(session4.trips)}, {startup})",
    )
    session5 = FakeSession(col_rows, idx_rows=idx_rows, banned_rows=[])
    db.db_session = FakeLock(session5, db)
    check(await db.create_tables() == (False, set()), "an unmarked database with nobody banned reads as (False, set())")

    # Turning the update note on and marking it done are one round trip, and nothing is written once it is marked.
    for marked, mark_rows, trips, commits in ((False, [], 1, 1), (None, [], 2, 1), (None, [("1700000000",)], 1, 0)):
        noted = FakeSession(col_rows, idx_rows, mark_rows=mark_rows)
        db.db_session = FakeLock(noted, db)
        await db._mark_update_notice(marked=marked)
        written = [sql for sql in noted.trips[-1] if sql.startswith("INSERT")]
        check(
            len(noted.trips) == trips and noted.commits == commits and len(written) == 2 * commits,
            f"the update note with marked={marked} and {len(mark_rows)} mark rows: {len(noted.trips)} round trips, {len(written)} writes in the last",
        )

    # 5. A new database lacks db_meta and blacklist: the schema is read again without them, every table is made in one round trip, and None tells the caller to read them now that the tables exist.
    session6 = FakeSession([], idx_rows=[], missing_tables=True)
    db.db_session = FakeLock(session6, db)
    startup6 = await db.create_tables()
    creates = session6.changes()
    check(
        startup6 is None and len(session6.trips) == 3 and len(creates) == len(all_tables),
        f"a new database: 1146 sends the start the long way ({startup6}, {len(session6.trips)} round trips, {len(creates)} tables made)",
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
        ("hourly_counts", ("day",)),
        ("hourly_counts", ("guild_id", "day")),
        ("keyword_user", ("guild_id", "keyword", "count")),
        ("server", ("guild_id", "count")),
        ("message_user", ("guild_id", "messages")),
        ("attachments_users", ("guild_id", "count")),
        ("emojis_users", ("guild_id", "count")),
        ("swears_users", ("guild_id", "count")),
        ("voice_users", ("guild_id", "seconds")),
        ("voice_monthly", ("guild_id", "channel_id")),
        ("voice_monthly", ("guild_id", "year", "month")),
        ("monthly_user_stats", ("guild_id", "year", "month")),
        ("monthly_user_keywords", ("guild_id", "year", "month", "keyword")),
        ("attachments_channels", ("guild_id", "user_id")),
        ("emojis_channels", ("guild_id", "user_id")),
        ("swears_channels", ("guild_id", "user_id")),
        ("keyword_channel", ("guild_id", "user_id")),
        # /kept_data, which anyone can use, and the owner's data commands look for a person in every server.
        ("count_ignored_users", ("user_id",)),
        ("keyword_users", ("user_id",)),
        ("daily_counts", ("user_id",)),
        ("daily_keywords", ("user_id",)),
        ("jar_days", ("user_id",)),
        ("jar_fines", ("user_id",)),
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
