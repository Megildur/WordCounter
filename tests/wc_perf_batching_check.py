"""Checks WordCounter Section 3 Group B query batching (round-trip and lock-hold reductions)."""

import asyncio
import decimal
import os
import sys
import time
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
from cogs import swear_jar as J
from cogs.utils import database as D
from cogs.utils import web_sessions as W
from cogs.utils.sql_batch import Outcome, plain

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class RecordingSession:
    def __init__(self, handler=None):
        self.handler = handler or (lambda sql, params: Outcome(1, [], 0))
        self.run_many_batches = []
        self.exec_calls = []
        self.execmany_calls = []
        self.commits = 0
        self.kept_scope = None

    async def execute(self, sql, params=()):
        self.exec_calls.append((sql, tuple(params)))
        out = self.handler(sql, tuple(params))
        rows = list(out.rows)
        return types.SimpleNamespace(
            rowcount=out.rowcount,
            description=(("v",),) if rows else None,
            fetchall=lambda r=rows: _ret(list(r)),
            fetchone=lambda r=rows: _ret(r[0] if r else None),
        )

    async def executemany(self, sql, rows):
        rows_list = [tuple(r) for r in rows]
        self.execmany_calls.append((sql, rows_list))
        return types.SimpleNamespace(rowcount=len(rows_list))

    async def run_many(self, statements):
        batch = [(sql, tuple(params)) for sql, params in statements]
        self.run_many_batches.append(batch)
        return [self.handler(sql, params) for sql, params in batch]

    async def commit(self):
        self.commits += 1

    @property
    def round_trips(self):
        return len(self.exec_calls) + len(self.execmany_calls) + len(self.run_many_batches)


async def _ret(val):
    return val


class RecordingLock:
    def __init__(self, db, handler=None):
        self.db = db
        self.handler = handler
        self.acquires = 0
        self.sessions = []

    async def __aenter__(self):
        self.acquires += 1
        session = RecordingSession(self.handler)
        self.sessions.append(session)
        self.db.db = session
        return session

    async def __aexit__(self, *args):
        self.db.db = None
        return False


def make_db(handler=None):
    db = D.WordCounterDatabase(types.SimpleNamespace())
    lock = RecordingLock(db, handler)
    db.db_session = lock
    db.ensure_connected = lambda: _ret(None)
    return db, lock


async def test_jar_record_fine_and_member_and_bundle() -> None:
    def handler(sql, params):
        if "SELECT swears, amount, units FROM jar_fines" in sql:
            return Outcome(0, [], 0)
        if sql.startswith("UPDATE jar_goals"):
            return Outcome(1, [], 0)
        if "FROM jar_goals" in sql:
            return Outcome(1, [("Trip", 10, 555, 1, 10, 100.0, 200.0)], 0)
        if "SELECT balance, streak, best_streak, fines, spam_until FROM jar_members" in sql:
            return Outcome(1, [(-5, 0, 3, 5, 0.0)], 0)
        if "FROM swears_users" in sql:
            return Outcome(1, [(7,)], 0)
        if "SUM(amount)" in sql:
            return Outcome(1, [(plain(decimal.Decimal("4")),)], 0)
        if "FROM jar_settings" in sql:
            return Outcome(1, [(1, 0, "money", 25, "token", "tokens", 1, 1, 4, 10, 1, 1, 0, None, None, 0, 0, 12)], 0)
        if "FROM jar_words" in sql:
            return Outcome(1, [("heck", 1, 0)], 0)
        if "FROM jar_channels" in sql:
            return Outcome(1, [(99, "exclude")], 0)
        if "FROM channels" in sql:
            return Outcome(1, [(1,)], 0)
        if "FROM `ignore`" in sql:
            return Outcome(1, [(88,)], 0)
        if "FROM jar_coverage" in sql:
            return Outcome(1, [(1000, None)], 0)
        return Outcome(1, [], 0)

    db, lock = make_db(handler)
    member, goal, delta, spam = await db.jar_record_fine(1, 2, 3, 100, swears=2, amount=5, day=50)
    s = lock.sessions[-1]
    check(
        lock.acquires == 1 and s.round_trips == 2,
        f"jar_record_fine takes 1 lock hold and 2 RTs (got {lock.acquires}, {s.round_trips})",
    )
    check(
        member["balance"] == -5 and goal is not None and goal["completed_at"] == 200.0 and delta == 5 and not spam,
        "jar_record_fine returns member and completed goal",
    )

    # The daily pay holds the flush lock, so its writes go in one round trip after its read: 2 RTs and a commit for 30 credited members.
    def pay_handler(sql, params):
        if "SELECT d.user_id" in sql:
            return Outcome(30, [(uid, 0, 1, 2) for uid in range(30)], 0)
        return Outcome(1, [], 0)

    dbp, lockp = make_db(pay_handler)
    credited = await dbp.jar_credit_day(1, 99, 3, lambda streak: streak)
    sp = lockp.sessions[-1]
    batch = sp.run_many_batches[0] if sp.run_many_batches else []
    check(
        sp.round_trips == 2
        and sp.commits == 1
        and len(batch) == 3
        and batch[0][0].count("(?, ?, ?, ?, ?)") == 30
        and len(batch[0][1]) == 150
        and credited[0] == (0, 2),
        f"jar_credit_day pays 30 members in 2 RTs: the read, then one multi-row upsert with processed_day and the prune ({sp.round_trips} RTs, {len(batch)} statements)",
    )

    db2, lock2 = make_db(handler)
    jm = await db2.jar_member(1, 2, 0.0)
    check(
        lock2.acquires == 1 and lock2.sessions[-1].round_trips == 1 and jm["week_fines"] == 4 and jm["swears"] == 7,
        f"jar_member takes 1 lock hold and 1 RT (got {lock2.sessions[-1].round_trips})",
    )

    db3, lock3 = make_db(handler)
    jar = J.SwearJar.__new__(J.SwearJar)
    jar.states, jar._building = {}, {}
    jar.bot = types.SimpleNamespace(db=db3)
    state = await jar.state(1)
    check(J.STATE_TTL == 300.0, f"SwearJar STATE_TTL is 300.0s (got {J.STATE_TTL})")
    check(
        lock3.acquires == 1
        and lock3.sessions[-1].round_trips == 1
        and state.live_since == 1000
        and state.watched == {1}
        and state.ignored == {88},
        f"SwearJar._build_state takes 1 lock hold and 1 RT (got {lock3.acquires}, {lock3.sessions[-1].round_trips})",
    )


async def test_database_batching() -> None:
    # 1. add_keywords: 50 keywords -> 2 RTs (1 SELECT + 1 executemany)
    def kw_handler(sql, params):
        if "SELECT keyword FROM keyword" in sql:
            return Outcome(1, [("existing",)], 0)
        return Outcome(1, [], 0)

    db, lock = make_db(kw_handler)
    added, skipped = await db.add_keywords(1, ["existing"] + [f"kw{i}" for i in range(50)])
    s = lock.sessions[-1]
    check(
        len(added) == 50 and skipped == ["existing"] and s.round_trips == 2 and len(s.execmany_calls) == 1,
        f"add_keywords(50) runs in 2 RTs ({s.round_trips})",
    )

    # 2. reset_entire_server -> 1 RT
    db, lock = make_db()
    await db.reset_entire_server(1, counts=True, jar=True)
    s = lock.sessions[-1]
    check(
        lock.acquires == 1 and s.round_trips == 1 and len(s.run_many_batches[0]) >= 25,
        f"reset_entire_server runs all deletes in 1 RT ({s.round_trips}, {len(s.run_many_batches[0])} statements)",
    )

    # 2b. start_analysis_run: the old run's three deletes and the new run row in 1 RT, then the members' executemany
    db, lock = make_db()
    await db.start_analysis_run(1, "member", 99, None, None, [5, 6])
    s = lock.sessions[-1]
    first = [sql.split(" WHERE")[0].split(" (")[0] for sql, _ in s.run_many_batches[0]] if s.run_many_batches else []
    check(
        s.round_trips == 2
        and first
        == [
            "DELETE FROM `analysis_runs`",
            "DELETE FROM `analysis_run_members`",
            "DELETE FROM `analysis_run_channels`",
            "INSERT INTO analysis_runs",
        ]
        and len(s.execmany_calls[0][1]) == 2,
        f"start_analysis_run runs in 2 RTs ({s.round_trips}, {first})",
    )

    # 2c. finish_analysis_run clears the two remaining run tables in 1 RT
    db, lock = make_db()
    db._flush_held = lambda: _ret(None)
    finished = await db.finish_analysis_run(1, {}, [])
    s = lock.sessions[-1]
    last = [sql for sql, _ in s.run_many_batches[-1]] if s.run_many_batches else []
    check(
        finished
        and last
        == [
            "DELETE FROM `analysis_run_members` WHERE guild_id = ?",
            "DELETE FROM `analysis_run_channels` WHERE guild_id = ?",
        ],
        f"finish_analysis_run clears the run tables in one batch ({last})",
    )

    # 3. _clear_counts guild vs channel
    db, lock = make_db()
    await db.reset_counts(1)
    check(lock.sessions[-1].round_trips == 1, f"reset_counts(guild) runs in 1 RT ({lock.sessions[-1].round_trips})")

    def ch_handler(sql, params):
        if "SELECT user_id" in sql and "keyword_channel" not in sql:
            return Outcome(1, [(10, 5)], 0)
        if "FROM keyword_channel" in sql:
            return Outcome(1, [(10, "word", 2)], 0)
        return Outcome(1, [], 0)

    db, lock = make_db(ch_handler)
    await db.reset_counts(1, channel_id=55)
    check(lock.sessions[-1].round_trips == 2, f"reset_counts(channel) runs in 2 RTs ({lock.sessions[-1].round_trips})")

    # 4. _write_results -> 1 RT
    db, lock = make_db()
    results = {10: ({(55, 2026, 11): [10, 2, 1, 1]}, {(55, "hi", 2026, 11): 1})}
    await db.save_retroactive_results(1, results, [10])
    s = lock.sessions[-1]
    # _write_results (1 run_many) + _mark_analyzed (1 executemany)
    check(
        len(s.run_many_batches) == 1 and len(s.execmany_calls) == 1,
        f"_write_results folds all upserts into 1 run_many RT ({len(s.run_many_batches)})",
    )

    # 5. get_user_full_stats & get_global_totals -> 1 RT each
    def stats_handler(sql, params):
        if "FROM keyword_user" in sql:
            return Outcome(1, [("hi", 3)], 0)
        return Outcome(1, [(42,)], 0)

    db, lock = make_db(stats_handler)
    res = await db.get_user_full_stats(1, 2)
    check(
        lock.sessions[-1].round_trips == 1 and res == (42, 42, 42, 42, [("hi", 3)]),
        f"get_user_full_stats runs in 1 RT ({lock.sessions[-1].round_trips})",
    )

    # 5b. /stats user: the totals and the months after one flush, in 1 RT, the same answers as the two reads it replaces
    def user_handler(sql, params):
        if "FROM keyword_user" in sql:
            return Outcome(1, [("hi", 3)], 0)
        if "FROM monthly_user_stats" in sql:
            return Outcome(1, [(2026, 11, 55, 40, 4, 1, 0), (2026, 10, 55, 2, 1, 0, 0)], 0)
        if "FROM monthly_user_keywords" in sql:
            return Outcome(1, [(2026, 11, 55, "hi", 3)], 0)
        if "FROM voice_monthly" in sql:
            return Outcome(1, [(2026, 11, 600)], 0)
        return Outcome(1, [(42,)], 0)

    db, lock = make_db(user_handler)
    flushes = []

    async def counted_flush():
        flushes.append(1)

    db.flush_activity = counted_flush
    both = await db.get_user_stats_with_monthly(1, 2)
    one_trip = lock.sessions[-1].round_trips
    apart = (await db.get_user_full_stats(1, 2), await db.get_user_monthly_breakdown(1, 2))
    check(
        one_trip == 1
        and len(flushes) == 3
        and both[:2] == apart
        and both[1][0]["keywords"] == {"hi": 3}
        and both[2] == (42, {(2026, 11): 600}),
        f"get_user_stats_with_monthly reads totals, months and voice time in 1 RT after 1 flush, matching the separate reads ({one_trip} RTs)",
    )

    from cogs import counter as C

    calls = []

    class StatsDb:
        async def has_tracking_enabled(self, guild_id):
            return True

        async def get_user_stats_with_monthly(self, guild_id, user_id):
            calls.append("both")
            return (5, 1, 0, 0, []), [], (0, {})

        async def get_user_full_stats(self, guild_id, user_id):
            calls.append("totals")
            return (5, 1, 0, 0, [])

        async def get_user_monthly_breakdown(self, guild_id, user_id):
            calls.append("months")
            return []

    started = []

    async def fake_start(self, interaction, **kwargs):
        started.append(self.months)

    async def deferred(**kwargs):
        pass

    async def fake_avatar(*args):
        return None

    press = types.SimpleNamespace(
        guild_id=1,
        guild=types.SimpleNamespace(name="Lab"),
        user=types.SimpleNamespace(id=2),
        app_permissions=types.SimpleNamespace(attach_files=True),
        response=types.SimpleNamespace(defer=deferred),
    )
    member = types.SimpleNamespace(id=2, bot=False, display_name="Ann")
    cog = C.Counter.__new__(C.Counter)
    cog.bot = types.SimpleNamespace(db=StatsDb())
    with (
        mock.patch.object(C.UserStatsPaginator, "start", fake_start),
        mock.patch.object(C.cards, "avatar", fake_avatar),
        mock.patch.object(C.cards, "stats_card", lambda *a: b""),
        mock.patch.object(C.cards, "picture_file", lambda *a: None),
    ):
        await cog._send_user_stats(press, member)
    check(calls == ["both"] and started == [[]], f"/stats user makes one stats read, the combined one ({calls})")

    # 5c. the dashboard's former members: everyone's words and messages in 1 RT
    db, lock = make_db(lambda sql, p: Outcome(1, [(7, 30)] if "FROM server" in sql else [(7, 4), (8, 1)], 0))
    db.flush_activity = counted_flush
    words_by, messages_by = await db.get_member_totals(1)
    check(
        lock.sessions[-1].round_trips == 1 and words_by == {7: 30} and messages_by == {7: 4, 8: 1},
        f"get_member_totals reads words and messages for the whole server in 1 RT ({lock.sessions[-1].round_trips})",
    )

    db, lock = make_db(lambda sql, p: Outcome(1, [(100,)], 0))
    totals = await db.get_global_totals()
    check(
        lock.sessions[-1].round_trips == 1 and totals == (100, 100),
        f"get_global_totals runs in 1 RT ({lock.sessions[-1].round_trips})",
    )

    # 6. create_web_session -> 1 lock hold, 1 RT; second login within 300s skips expired DELETE
    db, lock = make_db()
    await db.create_web_session("hash1", 42, 3600)
    b1 = lock.sessions[-1].run_many_batches[0]
    await db.create_web_session("hash2", 42, 3600)
    b2 = lock.sessions[-1].run_many_batches[0]
    check(
        lock.acquires == 2 and len(b1) == 3 and len(b2) == 2,
        f"create_web_session runs 1 RT per login and throttles expired cleanup ({len(b1)}, {len(b2)})",
    )

    # The session this one replaces goes in the same round trip and before the oldest ones are dropped, so someone at the limit who signs in again on one browser isn't signed out on another.
    db, lock = make_db()
    db._web_kept["old"] = (time.monotonic(), 41)
    await db.create_web_session("hash6", 42, 3600, replace_hash="old")
    batch = lock.sessions[-1].run_many_batches[0]
    spots = [at for at, (sql, params) in enumerate(batch) if sql.startswith("DELETE") and tuple(params) == ("old",)]
    limit = [at for at, (sql, _) in enumerate(batch) if sql == W.KEEP_NEWEST]
    check(
        lock.acquires == 1 and len(spots) == len(limit) == 1 and spots[0] < limit[0],
        f"create_web_session ends the session it replaces in its own round trip, before the limit ({spots}, {limit})",
    )
    check("old" not in db._web_kept, "and memory no longer says the replaced session is alive")

    # Tidying is only tidying: when the batch fails (its block is rolled back), the session is saved by itself in a second block and the login stands; only a session that can't be saved raises.
    KEEP_NEWEST = W.KEEP_NEWEST
    INSERT_SESSION = W.INSERT_SESSION
    INSERT_IF_MISSING = W.INSERT_SESSION_IF_MISSING

    def tidy_fails(sql, params):
        if sql == KEEP_NEWEST:
            raise RuntimeError("deadlock in the tidy")
        return Outcome(1, [], 0)

    db, lock = make_db(tidy_fails)
    failed = None
    try:
        await db.create_web_session("hash3", 43, 3600)
    except Exception as error:
        failed = error
    retry = lock.sessions[-1]
    check(
        failed is None
        and lock.acquires == 2
        and any(sql == INSERT_IF_MISSING and p[0] == "hash3" for sql, p in retry.exec_calls)
        and retry.commits == 1,
        f"create_web_session keeps the login when the tidy fails (raised {failed!r}, blocks {lock.acquires})",
    )

    # The commit went through although the block raised: the session is already there, so the retry is an INSERT IGNORE that leaves it (a plain INSERT would hit the primary key and fail the login).
    def saved_anyway(sql, params):
        if sql == KEEP_NEWEST:
            raise RuntimeError("raised after the commit")
        if sql == INSERT_SESSION and lock.acquires > 1:
            raise RuntimeError("Duplicate entry for key PRIMARY")
        return Outcome(0 if sql == INSERT_IF_MISSING else 1, [], 0)

    db, lock = make_db(saved_anyway)
    failed = None
    try:
        await db.create_web_session("hash5", 45, 3600)
    except Exception as error:
        failed = error
    retry = lock.sessions[-1]
    check(
        failed is None
        and lock.acquires == 2
        and not any(sql == INSERT_SESSION for sql, _ in retry.exec_calls)
        and any(sql == INSERT_IF_MISSING for sql, _ in retry.exec_calls),
        f"create_web_session's retry is one INSERT IGNORE, never a plain INSERT of a session that may be saved already (raised {failed!r})",
    )

    def nothing_works(sql, params):
        raise RuntimeError("database down")

    db, lock = make_db(nothing_works)
    failed = None
    try:
        await db.create_web_session("hash4", 44, 3600)
    except Exception as error:
        failed = error
    check(failed is not None, "create_web_session raises when the session itself can't be saved")


async def main() -> int:
    await test_jar_record_fine_and_member_and_bundle()
    await test_database_batching()
    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
