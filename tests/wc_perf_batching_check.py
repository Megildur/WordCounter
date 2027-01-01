"""Checks WordCounter Section 3 Group B query batching (round-trip and lock-hold reductions), and what the website keeps in memory about logins and server lists."""

import asyncio
import decimal
import os
import sys
import time
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.getcwd(), "tests", "helpers"))
from asyncmy.errors import OperationalError
from cogs import swear_jar as J
from cogs.utils import database as D
from cogs.utils import web_sessions as W
from cogs.utils.sql_batch import Outcome, plain
from wc_sqlite_db import make_db as make_sqlite_db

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
        if "best_streak, fines, spam_until FROM jar_members" in sql:
            return Outcome(1, [(-5, 0, 3, 5, 0.0)], 0)
        if "FROM swears_users" in sql:
            return Outcome(1, [(7,)], 0)
        if "SUM(amount)" in sql:
            return Outcome(1, [(plain(decimal.Decimal("4")),)], 0)
        if "SELECT enabled, processed_day FROM jar_settings" in sql:
            return Outcome(1, [(1, 49)], 0)
        if "FROM jar_settings WHERE" in sql:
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
        if "SELECT enabled, processed_day" in sql:
            return Outcome(1, [(1, 98)], 0)
        return Outcome(1, [], 0)

    dbp, lockp = make_db(pay_handler)
    credited = await dbp.jar_credit_day(1, 99, 3, lambda streak: streak)
    sp = lockp.sessions[-1]
    batch = sp.run_many_batches[-1]
    check(
        sp.round_trips == 2
        and sp.commits == 1
        and len(batch) == 4
        and batch[1][0].count("(?, ?, ?, ?, ?)") == 30
        and len(batch[1][1]) == 150
        and credited[0] == (0, 2),
        f"jar_credit_day pays 30 members in 2 RTs: the read, then the streaks a fine ended, one multi-row upsert, processed_day and the prune ({sp.round_trips} RTs, {len(batch)} statements)",
    )

    db2, lock2 = make_db(handler)
    jm = (await db2.jar_lookup(1, member=2))["member"]
    check(
        lock2.acquires == 1 and lock2.sessions[-1].round_trips == 1 and jm["week_fines"] == 4 and jm["swears"] == 7,
        f"jar_lookup reads a member's jar in 1 lock hold and 1 RT (got {lock2.sessions[-1].round_trips})",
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
    change = await db.add_keywords(1, ["existing"] + [f"kw{i}" for i in range(50)])
    s = lock.sessions[-1]
    check(
        len(change.added) == 50 and change.known == ["existing"] and s.round_trips == 2 and len(s.execmany_calls) == 1,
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

    # 2b. start_analysis_run: 1 RT to ask for a saved run, then the run and its members in 1 RT
    db, lock = make_db()
    await db.start_analysis_run(1, "member", 99, None, None, [5, 6])
    s = lock.sessions[-1]
    first = [sql.split(" WHERE")[0].split(" (")[0] for sql, _ in s.run_many_batches[0]] if s.run_many_batches else []
    check(
        s.round_trips == 2
        and first
        == [
            "DELETE FROM `analysis_run_members`",
            "DELETE FROM `analysis_run_channels`",
            "INSERT INTO analysis_runs",
            "INSERT IGNORE INTO analysis_run_members",
        ]
        and s.run_many_batches[0][-1][1] == (1, 5, 1, 6),
        f"start_analysis_run runs in 2 RTs ({s.round_trips}, {first})",
    )

    # 2c. A checkpoint and the final write of an analysis: 1 RT that finds the run row, then 1 RT with everything else
    counted = {10: ({(55, 2026, 11): [10, 2, 1, 1]}, {(55, "hi", 2026, 11): 1})}
    swears = {10: {55: 3}}
    db, lock = make_db()
    db._flush_held = lambda: _ret(None)
    saved = await db.checkpoint_analysis_run(
        1, counted, {55: (900, "reading"), 56: (None, "done")}, 10, lambda: "{}", swears
    )
    s = lock.sessions[-1]
    batch = [sql for sql, _ in s.run_many_batches[-1]] if s.run_many_batches else []
    check(
        saved
        and s.round_trips == 2
        and any("swears_channels" in sql for sql in batch)
        and batch[-1].startswith("INSERT INTO analysis_run_channels")
        and "ON DUPLICATE KEY UPDATE" in batch[-1],
        f"checkpoint_analysis_run runs in 2 RTs ({s.round_trips}, {len(batch)} statements)",
    )

    def noted(sql, params):
        return Outcome(1, [("1000",)] if "SELECT value" in sql else [], 0)

    db, lock = make_db(noted)
    db._flush_held = lambda: _ret(None)
    finished = await db.finish_analysis_run(1, counted, [10], swears, [(55, 0, 99)], reanalysis_since=5.0)
    s = lock.sessions[-1]
    batch = [sql for sql, _ in s.run_many_batches[-1]] if s.run_many_batches else []
    check(
        finished
        and s.round_trips == 2
        and batch[-2:]
        == [
            "DELETE FROM `analysis_run_members` WHERE guild_id = ?",
            "DELETE FROM `analysis_run_channels` WHERE guild_id = ?",
        ]
        and all(
            any(table in sql for sql in batch)
            for table in ("update_notice_seen", "analyzed_users", "swears_users", "jar_history", "monthly_user_stats")
        ),
        f"finish_analysis_run runs in 2 RTs ({s.round_trips}, {len(batch)} statements)",
    )
    check(s.kept_scope == 1, "and has only its own server's kept settings read again")

    # 3. _clear_counts guild vs channel
    db, lock = make_db()
    await db.reset_counts(1)
    check(lock.sessions[-1].round_trips == 1, f"reset_counts(guild) runs in 1 RT ({lock.sessions[-1].round_trips})")

    db, lock = make_db()
    await db.reset_counts(1, channel_id=55)
    check(lock.sessions[-1].round_trips == 1, f"reset_counts(channel) runs in 1 RT ({lock.sessions[-1].round_trips})")

    # 4. _write_results -> 1 RT
    db, lock = make_db()
    results = {10: ({(55, 2026, 11): [10, 2, 1, 1]}, {(55, "hi", 2026, 11): 1})}
    await db.save_retroactive_results(1, results, [10])
    s = lock.sessions[-1]
    check(
        s.round_trips == 1 and any("analyzed_users" in sql for sql, _ in s.run_many_batches[0]),
        f"save_retroactive_results saves the counts and the mark in 1 RT ({s.round_trips})",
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

        async def get_keywords(self, guild_id):
            return []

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
    words_by, messages_by, counted = await db.get_member_totals(1)
    check(
        lock.sessions[-1].round_trips == 1
        and words_by == {7: 30}
        and messages_by == {7: 4, 8: 1}
        and counted == {7, 8},
        f"get_member_totals reads everyone with a count of anything in 1 RT ({lock.sessions[-1].round_trips})",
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


async def raised_by(work):
    """The error `work` ends with, or None."""
    try:
        await work
    except Exception as error:
        return error
    return None


def clears(lock) -> int:
    """How many times ended login sessions were cleared out through `lock`."""
    return sum(
        sql.startswith("DELETE FROM web_sessions WHERE expires")
        for session in lock.sessions
        for batch in session.run_many_batches
        for sql, _ in batch
    )


def clock(wall, steady):
    """Stands in for the `time` module where login sessions are kept, without stopping the event loop's own clock."""
    return mock.patch.object(W, "time", types.SimpleNamespace(time=lambda: wall, monotonic=lambda: steady))


async def test_login_sessions() -> None:
    # A revoke whose answer is lost after the row went: a look-up that read the row meanwhile must not leave the session alive in memory.
    for name, revoke in (
        ("revoke_web_session", lambda db: db.revoke_web_session("seen")),
        ("revoke_web_sessions", lambda db: db.revoke_web_sessions(7)),
    ):
        db, _ = make_db(lambda sql, params: Outcome(1, [(7,)], 0))

        async def read_then_lost(statements, db=db):
            check(await db.web_session_user("seen") == 7, f"{name}: the look-up reads the row before it goes")
            raise OperationalError(2013, "Lost connection to MySQL server during query")

        db._write = read_then_lost
        failed = await raised_by(revoke(db))
        check(
            isinstance(failed, OperationalError) and "seen" not in db._web_kept,
            f"{name} leaves nothing alive in memory when its answer is lost ({failed!r}, {dict(db._web_kept)})",
        )

    # Eleven logins in one second, and one after the clock was set back: the newest login is never the one dropped, whatever its hash sorts as.
    for name, wall in (("in the same second as", 1000), ("on a clock set back behind", 900)):
        db, conn = make_sqlite_db()
        conn.executemany(
            "INSERT INTO web_sessions (token_hash, user_id, created, expires) VALUES (?, 7, 1000, 9000)",
            [(f"a{number}",) for number in range(W.SESSIONS_PER_USER)],
        )
        with clock(wall, 50.0):
            await db.create_web_session("zz", 7, 3600)
        left = {row[0] for row in conn.execute("SELECT token_hash FROM web_sessions")}
        check(
            "zz" in left and len(left) == W.SESSIONS_PER_USER,
            f"a login {name} ten others is kept, and one of the others goes ({sorted(left)})",
        )

    # Ended rows are cleared once for logins at the same moment, by a clock that no change of the time of day moves, and again after a login whose clearing failed.
    class SlowLock(RecordingLock):
        async def __aenter__(self):
            await asyncio.sleep(0)
            return await super().__aenter__()

    db, _ = make_db()
    db.db_session = lock = SlowLock(db)
    with clock(1000, 5.0):
        await asyncio.gather(db.create_web_session("one", 7, 3600), db.create_web_session("two", 8, 3600))
    before = clears(lock)
    check(before == 1, f"two logins at the same moment clear ended sessions once ({before})")
    with clock(10, 5.0 + W.EXPIRED_PRUNE_SECONDS):
        await db.create_web_session("three", 9, 3600)
    check(clears(lock) == before + 1, f"a clock set back doesn't stop the clearing ({before}, {clears(lock)})")

    def clearing_fails(sql, params):
        if sql.startswith("DELETE FROM web_sessions WHERE expires"):
            raise RuntimeError("lock wait timeout")
        return Outcome(1, [], 0)

    db, lock = make_db(clearing_fails)
    with clock(1000, 5.0):
        first = await raised_by(db.create_web_session("one", 7, 3600))
        await raised_by(db.create_web_session("two", 7, 3600))
    check(
        first is None and clears(lock) == 2,
        f"a clearing that failed is tried again by the next login ({first!r}, {clears(lock)})",
    )

    # Without a connection nothing was sent, so there is nothing to put right and no second wait.
    class NoConnection(RecordingLock):
        async def __aenter__(self):
            self.acquires += 1
            raise OperationalError(2003, "Can't connect to MySQL server")

    db, _ = make_db()
    db.db_session = lock = NoConnection(db)
    failed = await raised_by(db.create_web_session("one", 7, 3600))
    check(
        isinstance(failed, OperationalError) and lock.acquires == 1,
        f"a login the database gives no connection for asks once ({failed!r}, {lock.acquires})",
    )

    # A ban or "sign out everywhere" that lands while the save is going wrong ended this login too, so it isn't put back.
    def ended_meanwhile(sql, params):
        if sql == W.KEEP_NEWEST:
            db.forget_web_sessions(7)
            raise RuntimeError("deadlock in the tidy")
        return Outcome(1, [], 0)

    db, lock = make_db(ended_meanwhile)
    failed = await raised_by(db.create_web_session("one", 7, 3600))
    check(
        failed is not None and lock.acquires == 1,
        f"a login ended while its save went wrong isn't saved again ({failed!r}, {lock.acquires})",
    )

    # The same while the answer arrives: the login's save went well, and memory must not say that the ended session is alive.
    def ended_after(sql, params):
        if sql == W.KEEP_NEWEST:
            db.forget_web_sessions(7)
        return Outcome(1, [], 0)

    db, lock = make_db(ended_after)
    await db.create_web_session("one", 7, 3600)
    check("one" not in db._web_kept, "a session ended just after it was saved isn't remembered as alive")

    # The tidying that fails is made up for: the session this one replaces is still ended, and when even that fails the login stands.
    for name, breaks in (("", False), (" even when that fails", True)):

        def tidy_fails(sql, params, breaks=breaks):
            if sql == W.KEEP_NEWEST or (breaks and sql == W.END_SESSION):
                raise RuntimeError("deadlock in the tidy")
            return Outcome(1, [], 0)

        db, lock = make_db(tidy_fails)
        failed = await raised_by(db.create_web_session("one", 7, 3600, replace_hash="old"))
        ended = [
            sql
            for session in lock.sessions[2:]
            for batch in session.run_many_batches
            for sql, params in batch
            if sql == W.END_SESSION and params == ("old",)
        ]
        check(
            failed is None and len(ended) == 1,
            f"a login whose tidying failed ends the session it replaces by itself{name} ({failed!r}, {len(ended)})",
        )


class HeldBlock:
    """Holds the first database block opened while it is in place, after the database has answered it and its connection went back, until `go` is set, as a slow way back from the server would."""

    def __init__(self, db):
        self.db, self.block = db, db.db_session
        self.answered, self.go = asyncio.Event(), asyncio.Event()
        self.holder = None

    def __enter__(self):
        self.db.db_session = self
        return self

    def __exit__(self, *_):
        self.go.set()
        self.db.db_session = self.block

    async def __aenter__(self):
        self.holder = self.holder or asyncio.current_task()
        return await self.block.__aenter__()

    async def __aexit__(self, *error):
        done = await self.block.__aexit__(*error)
        if self.holder is asyncio.current_task():
            self.answered.set()
            await self.go.wait()
        return done


class Unreachable:
    """A database that gives no connection."""

    async def __aenter__(self):
        raise OperationalError(2003, "Can't connect to MySQL server")

    async def __aexit__(self, *error):
        return False


async def test_kept_sessions() -> None:
    """What memory holds between look-ups of a login session, for how long, and what makes it forget."""
    steady = types.SimpleNamespace(now=100.0)
    steady.monotonic = lambda: steady.now
    steady.time = lambda: 5000.0 + steady.now
    with mock.patch.object(W, "time", steady):
        await kept_on(steady)


async def kept_on(steady) -> None:
    db, conn = make_sqlite_db()
    sent = []
    conn.set_trace_callback(sent.append)

    async def asked(work):
        """(what `work` returned, how many session look-ups it sent)"""
        start = len(sent)
        result = await work
        return result, sum(sql.startswith("SELECT user_id FROM web_sessions") for sql in sent[start:])

    def row_gone(token):
        """The row goes without the bot being told."""
        conn.execute("DELETE FROM web_sessions WHERE token_hash = ?", (token,))
        conn.commit()

    await db.create_web_session("s1", 7, 3600)
    found, reads = await asked(asyncio.gather(*(db.web_session_user("s1") for _ in range(3))))
    check(found == [7, 7, 7] and reads == 0, f"a session just made is known without asking the database ({reads})")
    steady.now += 31
    found, reads = await asked(db.web_session_user("s1"))
    again, more = await asked(db.web_session_user("s1"))
    check(
        (found, reads, again, more) == (7, 1, 7, 0),
        f"after 30 seconds it is looked up once more, then kept again ({reads} and {more} look-ups)",
    )
    row_gone("s1")
    steady.now += 29
    late = await db.web_session_user("s1")
    steady.now += 2
    check(
        late == 7 and await db.web_session_user("s1") is None,
        "a row that went without the bot being told lets someone in for 30 seconds at most",
    )

    found, reads = await asked(db.web_session_user("s2"))
    steady.now += 299
    again, more = await asked(db.web_session_user("s2"))
    steady.now += 2
    _, last = await asked(db.web_session_user("s2"))
    check(
        found is None and again is None and (reads, more, last) == (1, 0, 1),
        f"a session that doesn't exist is asked about once in five minutes ({reads}, {more}, {last})",
    )

    # Several requests of one page at the same moment
    await db.create_web_session("s3", 8, 3600)
    steady.now += 31
    with HeldBlock(db) as held:

        async def page():
            return await asyncio.gather(*(db.web_session_user("s3") for _ in range(5)))

        together = asyncio.create_task(asked(page()))
        await asyncio.wait_for(held.answered.wait(), 5)
        held.go.set()
        found, reads = await asyncio.wait_for(together, 5)
    check(found == [8] * 5 and reads == 1, f"five requests at once share one look-up ({reads} sent)")
    steady.now += 31
    with HeldBlock(db) as held:
        first, second = (asyncio.create_task(db.web_session_user("s3")) for _ in range(2))
        await asyncio.wait_for(held.answered.wait(), 5)
        first.cancel()
        held.go.set()
        check(
            await asyncio.wait_for(second, 5) == 8, "a visitor who leaves doesn't end the look-up another one waits for"
        )

    # Everything that ends a session is felt at once.
    await db.revoke_web_session("s3")
    check(await db.web_session_user("s3") is None, "a revoked session isn't remembered as alive")
    for ends, what in (
        (lambda: db.revoke_web_session("s4"), "a revoke"),
        (lambda: db.revoke_web_sessions(9), "a sign out everywhere"),
    ):
        await db.create_web_session("s4", 9, 3600)
        steady.now += 31
        with HeldBlock(db) as held:
            under_way = asyncio.create_task(db.web_session_user("s4"))
            await asyncio.wait_for(held.answered.wait(), 5)
            await ends()
            held.go.set()
            await asyncio.wait_for(under_way, 5)
        check(await db.web_session_user("s4") is None, f"a look-up {what} overtakes isn't kept")
        steady.now += 301
        # A request that comes in after the session began to end and before its row is gone
        await db.create_web_session("s4", 9, 3600)
        write, during = db._write, []

        async def asked_meanwhile(work, write=write, during=during):
            during.append(await asked(db.web_session_user("s4")))
            return await write(work)

        with mock.patch.object(db, "_write", asked_meanwhile):
            await ends()
        check(during == [(9, 1)], f"memory no longer answers for a session once {what} began ({during})")
        check(await db.web_session_user("s4") is None, f"and what was read during {what} is forgotten after it")
        steady.now += 301

    for token, owner in (("s5", 10), ("s6", 11)):
        await db.create_web_session(token, owner, 3600)
        row_gone(token)
    db.forget_web_sessions(10)
    check(
        await db.web_session_user("s5") is None and await db.web_session_user("s6") == 11,
        "forgetting one person drops their sessions from memory and nobody else's",
    )
    db.forget_web_sessions()
    check(await db.web_session_user("s6") is None, "forgetting everyone drops them all")

    # A login ends other sessions too: the one it replaces, and the oldest beyond the limit.
    await db.create_web_session("s20", 12, 3600)
    await db.create_web_session("s21", 13, 3600, replace_hash="s20")
    check(await db.web_session_user("s20") is None, "a replaced session isn't remembered as alive")
    for number in range(W.SESSIONS_PER_USER + 1):
        steady.now += 1
        await db.create_web_session(f"t{number}", 14, 3600)
    check(
        [await db.web_session_user(f"t{number}") for number in (0, 1, W.SESSIONS_PER_USER)] == [None, 14, 14],
        "nor is one that the limit on sessions dropped",
    )
    # The same at a login that clears ended rows too
    steady.now += W.EXPIRED_PRUNE_SECONDS
    await db.create_web_session("p0", 18, 3600)
    steady.now += W.EXPIRED_PRUNE_SECONDS - W.SESSIONS_PER_USER
    for number in range(1, W.SESSIONS_PER_USER + 2):
        start = len(sent)
        await db.create_web_session(f"p{number}", 19, 3600)
        cleared = any("WHERE expires <" in sql for sql in sent[start:])
        steady.now += 1
    check(
        cleared and [await db.web_session_user(token) for token in ("p1", "p2")] == [None, 19],
        f"nor is one that it dropped at a login that also cleared ended sessions (cleared: {cleared})",
    )

    # Someone else's login changes nothing for a look-up under way, and nobody's login drops a server list.
    await db.create_web_session("s7", 15, 3600)
    db.remember_web_servers(15, [{"id": 1}])
    steady.now += 31
    with HeldBlock(db) as held:
        under_way = asyncio.create_task(db.web_session_user("s7"))
        await asyncio.wait_for(held.answered.wait(), 5)
        await db.create_web_session("s22", 16, 3600)
        held.go.set()
        await asyncio.wait_for(under_way, 5)
    _, reads = await asked(db.web_session_user("s7"))
    check(reads == 0, f"someone else's login doesn't make the bot ask again ({reads})")
    await db.create_web_session("s8", 15, 3600)
    check(db.web_servers(15) == [{"id": 1}], "a login leaves the server list for the sign-in page to replace")
    db.forget_web_servers()

    # A database that can't be reached
    block, db.db_session = db.db_session, Unreachable()
    steady.now += 29
    during = await db.web_session_user("s8")
    steady.now += 2
    failures = await asyncio.gather(*(db.web_session_user("s8") for _ in range(3)), return_exceptions=True)
    db.db_session = block
    check(
        during == 15 and all(isinstance(error, OperationalError) for error in failures),
        f"in an outage a session is trusted until its 30 seconds are over, then every look-up raises ({failures})",
    )
    check(await db.web_session_user("s8") == 15, "and a failed look-up isn't remembered")

    await db.create_web_session("s9", 17, 10)
    steady.now += 11
    check(await db.web_session_user("s9") is None, "a session that ends within the 30 seconds isn't let in afterwards")


async def test_server_lists() -> None:
    """The server lists kept in memory for an hour: what drops one, and that its timer never drops a newer one."""
    db, _ = make_sqlite_db()
    one, two = {"id": 1}, {"id": 2}

    def timer(user_id):
        return db._web_servers[user_id][2]

    check(db.web_servers(7) is None, "a list that was never loaded is None, not empty")
    db.remember_web_servers(7, [one, two])
    first = timer(7)
    left = first.when() - asyncio.get_running_loop().time()
    check(3590 < left <= W.SERVERS_SECONDS == 3600, f"a list goes by itself after an hour ({left:.0f} s)")
    db.remember_web_servers(8, [two])
    db.drop_web_server(2)
    check(
        db.web_servers(7) == [one] and db.web_servers(8) == [] and timer(7) is first and not first.cancelled(),
        "a server that is gone leaves every list, and the lists keep their hour",
    )
    stamp = db._web_servers[7][0]
    db.remember_web_servers(7, [two])
    check(first.cancelled() and not timer(7).cancelled(), "a list loaded again has a new timer, and the old one ends")
    db._expire_web_servers(7, stamp - 1)
    check(db.web_servers(7) == [two], "a timer of an older list leaves the newer one")
    second = timer(7)
    db.forget_web_servers(7)
    check(
        db.web_servers(7) is None and second.cancelled() and db.web_servers(8) == [], "logging out drops only one's own"
    )
    with mock.patch.object(W, "SERVERS_SECONDS", 0.02):
        db.remember_web_servers(9, [one])
        await asyncio.sleep(0.1)
        check(9 not in db._web_servers, "a list whose time is up leaves memory with nobody asking for it")
    with mock.patch.object(W, "SERVERS_LIMIT", 3):
        for user_id in (10, 11, 12):
            db.remember_web_servers(user_id, [one])
        check(list(db._web_servers) == [10, 11, 12], f"the oldest list makes room ({list(db._web_servers)})")
    timers = [kept[2] for kept in db._web_servers.values()]
    db.forget_web_sessions()
    check(
        not db._web_servers and all(each.cancelled() for each in timers),
        "forgetting everyone ends every list and timer",
    )
    # With no event loop there is no timer, so the read itself refuses an old list.
    clock_now = types.SimpleNamespace(now=100.0)
    with mock.patch.object(W, "time", types.SimpleNamespace(monotonic=lambda: clock_now.now)):
        await asyncio.to_thread(db.remember_web_servers, 13, [one])
        check(timer(13) is None and db.web_servers(13) == [one], "a list kept outside the event loop has no timer")
        clock_now.now += 3600
        check(db.web_servers(13) is None and 13 not in db._web_servers, "and is refused once it is an hour old")


async def main() -> int:
    await test_jar_record_fine_and_member_and_bundle()
    await test_database_batching()
    await test_login_sessions()
    await test_kept_sessions()
    await test_server_lists()
    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
