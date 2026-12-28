"""Checks what keeps WordCounter's background work going through an outage, quietly.

Every `tasks.loop` has `keep_running` right under it. KeepWarm ends a database outage when a ping answers, opens a connection to ask when none is idle, and counts a probe that fails without a traceback. A database block that the server answered and that worked to its end ends a database outage; one that sent nothing or lost its connection doesn't. The activity flusher keeps the counts through an outage and waits longer each time (5 s doubling to 60 s), counted on the tracker instead of logged, and goes back to its normal pace once a write works. It waits longer the same way when the database refuses the write, and tries nothing while the start hasn't set the database up. The activity buffer merges each row's neighbouring additions when it is full, which writes exactly the same counts (also with subtractions and the floor of zero, over random sequences), so new counts are kept instead of dropped; it drops only when the rows alone fill it, and doesn't walk the buffer again at every message then.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_outage_loops_check.py
"""

import ast
import asyncio
import logging
import os
import random
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from asyncmy import errors as mysql_errors  # noqa: E402

from asyncmy_wire import make_connection, make_pool  # noqa: E402
from cogs.utils import activity_buffer as AB  # noqa: E402
from cogs.utils import config, keep_warm, resilience  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import mysql as M  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def every_loop_kept_running():
    missing, total = [], 0
    root = Path(os.getcwd())
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).parts
        if parts[0] == "tests" or "__pycache__" in parts or any(part.startswith(".") for part in parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                names = [ast.unparse(d) for d in node.decorator_list]
                for i, name in enumerate(names):
                    if name.startswith("tasks.loop("):
                        total += 1
                        if i + 1 >= len(names) or not names[i + 1].endswith("keep_running"):
                            missing.append(f"{path.name}:{node.name}")
    check(
        total >= 3 and not missing, f"every tasks.loop ({total}) has keep_running right under it ({missing or 'all'})"
    )


def pool_of(*conns, minsize=0, can_open=True):
    """asyncmy's own pool with these idle connections, and the list of those it opens; one that can't open any is refused as a server that is down does."""
    opened = []

    def opener():
        opened.append(make_connection())
        return opened[-1]

    return make_pool(list(conns), minsize=minsize, maxsize=4, opener=opener if can_open else None), opened


async def run_keeper(pool, turns=3):
    task = asyncio.ensure_future(keep_warm.keep_warm(pool, every=0.01))
    await asyncio.sleep(0.01 * turns + 0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def keep_warm_recovery():
    resilience._trackers.clear()
    outage = resilience.tracker("database")
    outage.record_failure(mysql_errors.OperationalError(2003, "down"), "test")
    await run_keeper(pool_of(make_connection(), minsize=1)[0])
    check(not outage.offline, "a ping that answers ends a database outage")

    outage.record_failure(mysql_errors.OperationalError(2003, "down"), "test")
    pool, opened = pool_of()
    await run_keeper(pool)
    check(
        not outage.offline and len(opened) == 1,
        f"with no idle connection, the keeper opens one to ask, and its answer ends the outage ({len(opened)} opened)",
    )

    resilience._trackers.clear()
    outage = resilience.tracker("database")
    outage.record_failure(mysql_errors.OperationalError(2003, "down"), "test")
    logged = Collect()
    keep_warm.log.addHandler(logged)
    keep_warm.log.setLevel(logging.DEBUG)
    try:
        dead = make_connection()
        dead.wire.error = mysql_errors.OperationalError(2013, "Lost connection")
        await run_keeper(pool_of(dead, minsize=1, can_open=False)[0], turns=5)
    finally:
        keep_warm.log.removeHandler(logged)
    check(
        outage.offline and outage.failures >= 3 and not logged.records,
        f"while the database stays down each probe is counted on the outage, with nothing logged ({outage.failures} counted)",
    )

    resilience._trackers.clear()
    pool, opened = pool_of(make_connection(), minsize=1)
    await run_keeper(pool)
    check(not opened, "with no outage, the keeper opens no connection beyond the pool's minimum")


async def block_success_recovers():
    """A block ends a database outage only when the server answered it, and only then does its connection count as just used."""

    def outage():
        resilience._trackers.clear()
        found = resilience.tracker("database")
        found.record_failure(mysql_errors.OperationalError(2013, "Lost"), "test")
        return found

    def idle_for(seconds):
        """A pool with one connection, last used this long ago."""
        conn = make_connection()
        sessions = M.SessionPool(SimpleNamespace(pool=pool_of(conn)[0]))
        used = sessions._last_used[conn] = time.monotonic() - seconds
        return conn, sessions, used

    found = outage()
    conn, sessions, used = idle_for(140)
    async with sessions:
        pass
    check(
        found.offline and not conn.wire.trips,
        f"a block that sent nothing to the server doesn't end the outage ({conn.wire.trips})",
    )
    check(
        sessions._last_used[conn] == used,
        f"nor does it make a connection idle for 140 s look just used, so the next block still pings it in time ({sessions._last_used[conn] - used:.0f} s later)",
    )

    try:
        async with sessions as db:
            await db.execute("SELECT 1")
            raise ValueError("a block that fails")
    except ValueError:
        pass
    check(found.offline, "a block that fails doesn't end it either")

    async with sessions as db:
        await db.execute("SELECT 1")
        conn._proto.eof = True
    check(
        found.offline and not conn.connected,
        "nor does one whose connection the server dropped before the block ended",
    )

    conn, sessions, used = idle_for(140)
    async with sessions as db:
        await db.execute("SELECT 1")
    check(
        not found.offline and sessions._last_used[conn] > used + 130,
        "a block that read something and worked to its end does, and its connection counts as just used",
    )

    found = outage()
    conn, sessions, used = idle_for(200)
    async with sessions:
        pass
    check(
        not found.offline and conn.wire.trips == ["PING"] and sessions._last_used[conn] > used + 130,
        f"so does one whose connection answered the ping it was borrowed with ({conn.wire.trips})",
    )


async def flusher_backoff():
    resilience._trackers.clear()
    db = D.WordCounterDatabase(bot=None)
    db._activity.add(("counters", (1, 2, 3)), 5)
    waits, tries = [], []
    plan = [mysql_errors.OperationalError(2003, "down")] * 6 + [None, None]

    async def flush_activity():
        tries.append(len(tries))
        error = plan.pop(0) if plan else None
        if error is not None:
            raise error
        if len(tries) == 8:
            db._activity.take()

    async def sleep(seconds):
        waits.append(seconds)

    steps = iter([5.0, 10.0, 20.0, 40.0, 60.0, 60.0])
    logged = Collect()
    D.log.addHandler(logged)
    try:
        with (
            mock.patch.object(db, "flush_activity", flush_activity),
            mock.patch.object(D.asyncio, "sleep", sleep),
            mock.patch.object(D.resilience.Backoff, "next_delay", lambda self: next(steps)),
        ):
            await db._flush_regularly()
    finally:
        D.log.removeHandler(logged)
    normal = config.ACTIVITY_FLUSH_SECONDS
    check(
        waits == [normal, 5.0, 10.0, 20.0, 40.0, 60.0, 60.0, normal],
        f"while the database is down the flusher waits longer each time up to a minute, then goes back to its pace ({waits})",
    )
    check(
        not [r for r in logged.records if r.levelno >= logging.WARNING]
        and resilience.tracker("database").failures == 6,
        f"those failures are counted on the outage, not logged ({len(logged.records)} lines)",
    )
    check(not db._activity, "the counts it kept are written by the first write that works")


async def flusher_refused():
    """A write the database refuses for a reason no outage explains (a deadlock, say) is tried again after a growing wait too, and logged once a minute at most."""
    resilience._trackers.clear()
    db = D.WordCounterDatabase(bot=None)
    db._activity.add(("counters", (1, 2, 3)), 5)
    waits, tries = [], []

    async def flush_activity():
        tries.append(len(tries))
        if len(tries) <= 6:
            raise mysql_errors.OperationalError(1213, "Deadlock found when trying to get lock")
        if len(tries) == 8:
            db._activity.take()

    async def sleep(seconds):
        waits.append(seconds)

    steps = iter([5.0, 10.0, 20.0, 40.0, 60.0, 60.0])
    logged = Collect()
    D.log.addHandler(logged)
    try:
        with (
            mock.patch.object(db, "flush_activity", flush_activity),
            mock.patch.object(D.asyncio, "sleep", sleep),
            mock.patch.object(D.resilience.Backoff, "next_delay", lambda self: next(steps)),
        ):
            await db._flush_regularly()
    finally:
        D.log.removeHandler(logged)
    normal = config.ACTIVITY_FLUSH_SECONDS
    check(
        waits == [normal, 5.0, 10.0, 20.0, 40.0, 60.0, 60.0, normal],
        f"a write refused over and over is tried again after a growing wait, up to a minute, then at the normal pace ({waits})",
    )
    warned = [record for record in logged.records if record.levelno >= logging.WARNING]
    check(
        len(warned) == 1 and not resilience.offline(),
        f"it is logged once and isn't taken for an outage ({len(warned)} lines, {resilience.offline()})",
    )


async def flusher_at_start():
    """The website answers before the database is set up, so counts can wait before anything can be written: that is no outage, and they are written once the start is over."""
    resilience._trackers.clear()
    db = D.WordCounterDatabase(bot=None)
    db.waiting_at_start = True
    db._activity.add(("counters", (1, 2, 3)), 5)
    slept, written = [], []

    async def flush_held():
        written.append(len(slept))
        db._activity.take()

    async def connected():
        if db.waiting_at_start:
            raise resilience.DatabaseUnavailable("the database isn't ready yet")

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 4:
            db.waiting_at_start = False

    with (
        mock.patch.object(db, "ensure_connected", connected),
        mock.patch.object(db, "_flush_held", flush_held),
        mock.patch.object(D.asyncio, "sleep", sleep),
    ):
        await db._flush_regularly()
    normal = config.ACTIVITY_FLUSH_SECONDS
    check(
        not resilience.offline() and slept == [normal] * 4 and written == [4],
        f"counts that wait for the start are no outage, and are written as soon as it is over ({resilience.offline()}, {slept}, written after {written})",
    )


async def flusher_without_a_connection():
    """The host refuses the pool another connection (1203, the user has all it is allowed): the counts wait, and the refusal is counted on the outage like any other."""
    resilience._trackers.clear()
    db = D.WordCounterDatabase(bot=None)
    db._activity.add(("counters", (1, 2, 3)), 5)
    db._activity.add(("monthly_user_stats", (1, 2, 3, 2026, 11)), [10, 1, 0, 2])
    refused = mysql_errors.OperationalError(1203, "User already has more than 'max_user_connections'")
    db.pool = mock.Mock(acquire=mock.AsyncMock(side_effect=refused))
    before, slept = (db._activity.count, dict(db._activity.ops)), []

    async def connected():
        return None

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 4:
            raise asyncio.CancelledError

    logged = Collect()
    D.log.addHandler(logged)
    try:
        with (
            mock.patch.object(db, "ensure_connected", connected),
            mock.patch.object(D.asyncio, "sleep", sleep),
        ):
            await asyncio.gather(db._flush_regularly(), return_exceptions=True)
    finally:
        D.log.removeHandler(logged)
    check(
        db.pool.acquire.await_count == 3 and (db._activity.count, dict(db._activity.ops)) == before,
        f"counts a write got no connection for, because the user has all the host allows (1203), are all kept ({db._activity.count} waiting)",
    )
    check(
        not logged.records and resilience.tracker("database").failures == 3 and slept[1] < slept[3],
        f"and those refusals are counted on the outage, with a longer wait each time ({len(logged.records)} lines, {slept})",
    )


def apply(changes, start):
    """Applies changes one by one the way the database does: a count never goes below zero."""
    value = start
    for change in changes:
        if isinstance(change, int):
            value = max(0, value + change)
        else:
            value = [max(0, a + b) for a, b in zip(value, change)]
    return value


def compaction():
    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    key = ("counters", (1, 2, 3))
    for _ in range(10):
        buffer.add(key, 3)
    buffer.add(key, -4)
    buffer.add(key, 2)
    buffer.add(key, 2)
    month = ("monthly_user_stats", (1, 2, 3, 2026, 11))
    for _ in range(5):
        buffer.add(month, [10, 1, 0, 2])
    buffer.add(month, [-3, 0, 0, 0])
    saved = buffer.compact()
    check(
        buffer.ops[key] == [30, -4, 4] and buffer.ops[month] == [[50, 5, 0, 10], [-3, 0, 0, 0]],
        f"neighbouring additions merge and subtractions stay where they were ({buffer.ops[key]}, {buffer.ops[month]})",
    )
    check(saved == 14 and buffer.count == 5, f"the count drops by what was merged ({saved} saved, {buffer.count} left)")

    rng = random.Random(7)
    wrong = 0
    for _ in range(2000):
        changes = [rng.choice([rng.randint(0, 5), rng.randint(-6, 5)]) for _ in range(rng.randint(1, 12))]
        start = rng.randint(0, 6)
        buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
        for change in changes:
            buffer.add(key, change)
        buffer.compact()
        wrong += apply(changes, start) != apply(buffer.ops[key], start)
        months = [
            [rng.randint(-3, 4) if rng.random() < 0.2 else rng.randint(0, 4) for _ in range(4)]
            for _ in range(rng.randint(1, 8))
        ]
        buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
        for change in months:
            buffer.add(month, change)
        buffer.compact()
        wrong += apply(months, [2, 2, 2, 2]) != apply(buffer.ops[month], [2, 2, 2, 2])
    check(
        wrong == 0,
        f"over 4,000 random sequences, the merged changes give exactly the counts the originals give ({wrong} differ)",
    )

    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    for i in range(100):
        buffer.add(key, 1)
    check(buffer.make_room(100) and buffer.count == 1, "a full buffer of one row's additions makes room")
    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    for i in range(100):
        buffer.add(("counters", (1, 2, i)), 1)
    calls = []
    real = buffer.compact
    buffer.compact = lambda: calls.append(1) or real()
    first = buffer.make_room(100)
    buffer.add(("counters", (1, 2, 500)), 1)
    second = buffer.make_room(100)
    check(
        not first and not second and len(calls) == 1,
        f"a buffer whose rows alone fill it has no room, and isn't walked again until a tenth more arrives ({len(calls)} walks)",
    )
    taken = buffer.take()
    check(buffer.compacted_at == 0 and len(taken) == 101, "taking the changes starts the count over")

    # Dropping rows via forget() after a full compaction must lower compacted_at so later mergeable additions can compact again instead of being dropped.
    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    for i in range(100):
        buffer.add(("counters", (1 if i < 50 else 2, 10, i)), 1)
    check(
        not buffer.make_room(100) and buffer.compacted_at == 100,
        "100 distinct rows fill the buffer and record compacted_at",
    )
    buffer.forget("guild_id", 1)
    for _ in range(50):
        buffer.add(("counters", (2, 10, 50)), 1)
    check(
        buffer.make_room(100) and buffer.count == 50,
        f"after forget() frees room, new mergeable additions compact again when the limit is hit ({buffer.count} left, compacted_at={buffer.compacted_at})",
    )


async def queue_keeps_counts_when_full():
    db = D.WordCounterDatabase(bot=None)
    with (
        mock.patch.object(D, "ACTIVITY_LIMIT", 200),
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0),
        mock.patch.object(db, "_flush_regularly", lambda: asyncio.sleep(0)),
    ):
        for _ in range(500):
            await db.queue_activity(1, 2, 3, 2026, 11, words=4, messages=1)
    keys = {key for key in db._activity.ops if key[0] == "counters" or key[0] == "monthly_user_stats"}
    total_messages = sum(change[1] for change in db._activity.ops.get(("monthly_user_stats", (1, 2, 3, 2026, 11)), []))
    check(
        total_messages == 500 and db._activity.count < 200,
        f"500 messages from one member while the database is down are all kept, merged, under a limit of 200 ({total_messages} kept, {db._activity.count} changes, {len(keys)} rows)",
    )


async def main():
    every_loop_kept_running()
    await keep_warm_recovery()
    await block_success_recovers()
    await flusher_backoff()
    await flusher_refused()
    await flusher_at_start()
    await flusher_without_a_connection()
    compaction()
    await queue_keeps_counts_when_full()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
