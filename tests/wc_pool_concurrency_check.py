"""WordCounter's database blocks on a real asyncmy pool of several connections (only the wire faked, asyncmy_wire.py): reads run side by side while another connection is stuck inside an analysis checkpoint, each task sees only its own session, a second block in one task is refused, one server's fine and daily pay wait for each other while another server's settings write runs meanwhile, a fine and a daily pay wait for a member's data deletion that is deleting from a table, a reset can't let waiting counts land after its delete, and a connection whose ping fails or is cancelled is closed before it goes back to the pool. Callers that arrive while the database is being set up wait for its tables, and a close under way opens nothing and closes everything even when it is cancelled. Who has seen the update note isn't kept in memory when the note was hidden while that was read. Each ordering claim also runs against a mutation (the lock taken away) and must fail there.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_pool_concurrency_check.py
"""

import asyncio
import os
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import asyncmy_wire as W  # noqa: E402
from cogs.utils import config, database as D, keep_warm, mysql as M  # noqa: E402

FAILS = []
STEP = 0.05


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def answer(sql):
    text = " ".join(sql.split())
    if text.startswith("SELECT user_id FROM web_sessions"):
        return [(42,)]
    if text.startswith("SELECT balance, 0, best_streak, fines, spam_until FROM jar_members"):
        return [(-5, 0, 0, 5, 0.0)]
    if text.startswith("SELECT enabled, processed_day FROM jar_settings"):
        return [(1, 0)]
    if (
        text.startswith("SELECT swears, amount, units FROM jar_fines")
        or text.startswith("SELECT label, target")
        or text.startswith("SELECT d.user_id")
        or text.startswith("SELECT user_id, day FROM jar_days")
        or text.startswith("SELECT 1 FROM analysis_runs")
    ):
        return []
    if text.startswith("UPDATE analysis_runs"):
        return 1
    head = text.split(None, 1)[0].upper() if text else ""
    return [(1,)] if head == "SELECT" else 0


class Wire:
    """A pool of wire connections whose statements can be held at a gate, with the order every statement reached the wire and how many were in flight at once."""

    def __init__(self, size):
        self.connections = [W.make_connection(answer) for _ in range(size)]
        self.pool = W.make_pool(self.connections, maxsize=size)
        self.gates = {}
        self.arrived = {}
        self.order = []
        self.ran = []
        self.in_flight = 0
        self.most = 0
        for conn in self.connections:
            self._wrap(conn)

    def gate(self, prefix):
        self.gates[prefix] = asyncio.Event()
        self.arrived[prefix] = asyncio.Event()
        return self.gates[prefix]

    def _wrap(self, conn):
        inner = conn.query

        async def query(sql, unbuffered=False):
            text = sql.decode() if isinstance(sql, (bytes, bytearray)) else sql
            flat = " ".join(text.split())
            self.order.append(flat)
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
            try:
                for prefix, gate in self.gates.items():
                    if prefix in flat:
                        self.arrived[prefix].set()
                        await gate.wait()
                result = await inner(sql, unbuffered)
                self.ran.append(flat)
                return result
            finally:
                self.in_flight -= 1

        conn.query = query

    def first(self, needle, ran=False):
        """Where the first statement holding `needle` reached the wire, or with `ran` where it ran (after any gate)."""
        return next((i for i, text in enumerate(self.ran if ran else self.order) if needle in text), None)


def database(wire):
    db = D.WordCounterDatabase(bot=None)
    db.pool = wire.pool
    for conn in wire.connections:
        db.db_session.mark_used(conn)
    return db


async def reads_side_by_side():
    wire = Wire(3)
    db = database(wire)
    stuck = wire.gate("UPDATE analysis_runs")
    both = wire.gate("SELECT user_id FROM web_sessions")
    stats = wire.gate("SELECT count FROM server WHERE guild_id")
    checkpoint = asyncio.create_task(db.checkpoint_analysis_run(7, {}, {}, 10, lambda: "{}"))
    await asyncio.wait_for(wire.arrived["UPDATE analysis_runs"].wait(), 2)
    session_read = asyncio.create_task(db.web_session_user("token"))
    stats_read = asyncio.create_task(db.get_user_full_stats(8, 9))
    # Both reads have to reach the wire while the checkpoint still holds its connection: only then are they let go.
    await asyncio.wait_for(
        asyncio.gather(
            wire.arrived["SELECT user_id FROM web_sessions"].wait(),
            wire.arrived["SELECT count FROM server WHERE guild_id"].wait(),
        ),
        2,
    )
    check(
        wire.in_flight == 3 and not checkpoint.done(),
        f"two reads are on the wire at once, on their own connections, while a third is held inside a checkpoint ({wire.in_flight} in flight)",
    )
    both.set()
    stats.set()
    owner = await asyncio.wait_for(session_read, 2)
    totals = await asyncio.wait_for(stats_read, 2)
    check(
        owner == 42 and totals[0] == 1 and not checkpoint.done(), "both reads finish while the checkpoint is still held"
    )
    stuck.set()
    check(await asyncio.wait_for(checkpoint, 2) is True, "the checkpoint then finishes")
    check(wire.pool.freesize == 3, f"every connection went back to the pool ({wire.pool.freesize})")


async def sessions_are_per_task():
    wire = Wire(2)
    db = database(wire)
    seen = {}
    inside = asyncio.Event()
    leave = asyncio.Event()

    async def block(name):
        async with db.db_session as session:
            seen[name] = (session, db.db)
            if len(seen) == 2:
                inside.set()
            await asyncio.wait_for(inside.wait(), 2)
            seen[name + " still"] = db.db
            await leave.wait()
        seen[name + " after"] = db.db

    one, two = asyncio.create_task(block("one")), asyncio.create_task(block("two"))
    await asyncio.wait_for(inside.wait(), 2)
    await asyncio.sleep(STEP)
    leave.set()
    await asyncio.gather(one, two)
    check(
        seen["one"][0] is seen["one"][1] and seen["two"][0] is seen["two"][1] and seen["one"][0] is not seen["two"][0],
        "two overlapping blocks each see their own session as db",
    )
    check(
        seen["one still"] is seen["one"][0] and seen["two still"] is seen["two"][0],
        "neither block's db changes while the other's is open",
    )
    check(
        seen["one after"] is None and seen["two after"] is None and db.db is None,
        "db is None once a block ends, and outside every block",
    )

    refused = None
    child_saw = "unset"
    async with db.db_session:
        try:
            async with db.db_session:
                pass
        except RuntimeError as error:
            refused = error

        async def child():
            return db.db

        child_saw = await asyncio.create_task(child())
    check(isinstance(refused, RuntimeError), "a second block in the same task raises RuntimeError")
    check(child_saw is None, "a task started inside a block doesn't see its parent's session")
    check(
        db.session_var.get() is None and db.db_session._block.get() is None and wire.pool.freesize == 2,
        "both ContextVars are reset by their tokens and the connections are back",
    )


async def fines_and_pay(mutate):
    wire = Wire(3)
    db = database(wire)
    if mutate:
        # The mutation: every call gets a server lock of its own, and the pay a flush lock of its own, so nothing waits.
        db._guild_lock = lambda guild_id: asyncio.Lock()
    hold = wire.gate("SELECT swears, amount, units FROM jar_fines")
    fine = asyncio.create_task(db.jar_record_fine(1, 2, 3, 4, swears=1, amount=5, day=100))
    await asyncio.wait_for(wire.arrived["SELECT swears, amount, units FROM jar_fines"].wait(), 2)
    if mutate:
        db._flush_lock = asyncio.Lock()
    pay = asyncio.create_task(db.jar_credit_day(1, 99, 3, lambda streak: 1))
    await asyncio.sleep(STEP)
    pay_started = wire.first("SELECT d.user_id") is not None
    hold.set()
    await asyncio.wait_for(asyncio.gather(fine, pay), 2)
    # The fine's writes go in one round trip and its block commits before the server's lock is let go, so the pay's read comes after them.
    wrote, paid = wire.first("INSERT INTO jar_fines"), wire.first("SELECT d.user_id")
    same_ok = not pay_started and wrote is not None and paid is not None and paid > wrote

    wire = Wire(3)
    db = database(wire)
    hold = wire.gate("SELECT swears, amount, units FROM jar_fines")
    fine = asyncio.create_task(db.jar_record_fine(1, 2, 3, 4, swears=1, amount=5, day=100))
    await asyncio.wait_for(wire.arrived["SELECT swears, amount, units FROM jar_fines"].wait(), 2)
    # The fine also holds the flush lock, which every server's pay takes, so the other server's write here is one that takes only its own server's lock.
    other = asyncio.create_task(db.jar_set_language(2, "polish", True))
    await asyncio.sleep(STEP)
    other_ran = other.done()
    hold.set()
    await asyncio.wait_for(asyncio.gather(fine, other), 2)
    return same_ok, other_ran


async def jar_writes_against_deletion(which, mutate):
    """A member's data deletion held in the middle of its delete from one table: a fine (or the server's daily pay) for that member must not reach the wire until that delete has run, or it works from rows that are being deleted."""
    wire = Wire(3)
    db = database(wire)

    async def id_columns():
        return {
            "jar_members": ["guild_id", "user_id"],
            "jar_days": ["guild_id", "user_id"],
            "swears_users": ["guild_id", "user_id"],
        }

    db._id_columns = id_columns
    hold = wire.gate("DELETE FROM `jar_members`")
    deleting = asyncio.create_task(db.delete_by_id(2, "user"))
    await asyncio.wait_for(wire.arrived["DELETE FROM `jar_members`"].wait(), 2)
    if mutate:
        # The mutation: the jar write takes a flush lock of its own instead of sharing the deletion's.
        db._flush_lock = asyncio.Lock()
    if which == "fine":
        writing = asyncio.create_task(db.jar_record_fine(1, 2, 3, 4, swears=1, amount=5, day=100))
        needle = "INSERT INTO jar_fines"
    else:
        writing = asyncio.create_task(db.jar_credit_day(1, 99, 3, lambda streak: 1))
        needle = "SELECT d.user_id"
    await asyncio.sleep(STEP)
    hold.set()
    await asyncio.wait_for(asyncio.gather(deleting, writing), 2)
    deleted, wrote = wire.first("DELETE FROM `jar_members`", ran=True), wire.first(needle, ran=True)
    return deleted is not None and wrote is not None and wrote > deleted, (deleted, wrote)


async def reset_against_flush(mutate):
    wire = Wire(3)
    db = database(wire)
    with mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 3600.0):
        await db.queue_activity(5, 6, 7, 2026, 11, words=3, messages=1)
    if db._flusher is not None:
        db._flusher.cancel()
    hold = wire.gate("INSERT INTO server")
    flush = asyncio.create_task(db.flush_activity())
    await asyncio.wait_for(wire.arrived["INSERT INTO server"].wait(), 2)
    if mutate:
        # The mutation: the reset as one plain block, with neither the flush lock nor the server's lock.
        async def reset():
            async with db.db_session:
                await db._clear_counts(5, None, None)
                await db.db.commit()

        resetting = asyncio.create_task(reset())
    else:
        resetting = asyncio.create_task(db.reset_counts(5))
    await asyncio.sleep(STEP)
    hold.set()
    await asyncio.wait_for(asyncio.gather(flush, resetting), 2)
    inserted, deleted = wire.first("INSERT INTO server", ran=True), wire.first("DELETE FROM `server`", ran=True)
    return inserted is not None and deleted is not None and inserted < deleted, (inserted, deleted)


class FakeConnection:
    def __init__(self, fail):
        self.fail = fail
        self.closed = False
        self.closed_when_released = None
        self.gate = asyncio.Event()

    @property
    def connected(self):
        return not self.closed

    def close(self):
        self.closed = True

    async def ping(self, reconnect=True):
        if self.fail == "cancel":
            await self.gate.wait()
        raise M.DatabaseError("gone")


class FakePool:
    def __init__(self, connection):
        self.connection = connection

    async def acquire(self):
        return self.connection

    def release(self, connection):
        connection.closed_when_released = connection.closed


async def broken_pings():
    for fail in ("error", "cancel"):
        conn = FakeConnection(fail)
        owner = type("Owner", (), {"pool": FakePool(conn)})()
        sessions = M.SessionPool(owner)
        task = asyncio.create_task(sessions.__aenter__())
        await asyncio.sleep(STEP)
        if fail == "cancel":
            task.cancel()
        result = await asyncio.gather(task, return_exceptions=True)
        check(
            isinstance(result[0], BaseException) and conn.closed_when_released is True and sessions.session is None,
            f"a ping that {'fails' if fail == 'error' else 'is cancelled'} closes the connection before it goes back to the pool, and no block opens",
        )


async def failed_rollback_preserves_error():
    class DeadRollbackConnection:
        def __init__(self):
            self.closed = False
            self.closed_when_released = None

        @property
        def connected(self):
            return not self.closed

        def close(self):
            self.closed = True

        def get_transaction_status(self):
            return True

        async def rollback(self):
            raise M.errors.InterfaceError(0, "socket gone during rollback")

    for original in (ValueError("block failed"), M.errors.OperationalError(2013, "Lost connection")):
        conn = DeadRollbackConnection()
        owner = type("Owner", (), {"pool": FakePool(conn)})()
        sessions = M.SessionPool(owner)
        sessions.mark_used(conn)
        caught = None
        try:
            async with sessions:
                raise original
        except Exception as err:
            caught = err
        check(
            caught is original and conn.closed_when_released is True and sessions.session is None,
            f"a failed rollback closes the connection without masking {type(original).__name__} ({caught!r})",
        )


async def outcome_of(awaitable):
    """The error an awaitable ended with, or None."""
    return (await asyncio.wait_for(asyncio.gather(awaitable, return_exceptions=True), 2))[0]


async def connecting():
    """Everyone who asks for the database while it is being set up waits for the tables, and the set-up runs once at a time."""
    wire = Wire(2)
    db = D.WordCounterDatabase(bot=None)
    begun, ready = asyncio.Event(), asyncio.Event()
    running, most, runs = 0, 0, 0

    async def create_pool():
        return wire.pool

    async def create_tables():
        nonlocal running, most, runs
        running, runs = running + 1, runs + 1
        most = max(most, running)
        begun.set()
        await ready.wait()
        running -= 1
        return True, {11}

    with mock.patch.object(D, "create_pool", create_pool):
        db.create_tables = create_tables
        first = asyncio.create_task(db.ensure_connected())
        await asyncio.wait_for(begun.wait(), 2)
        second = asyncio.create_task(db.ensure_connected())
        await asyncio.sleep(STEP)
        check(
            db.pool is not None and not second.done(),
            "a caller that finds the pool open but the tables still being made waits for them",
        )
        ready.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        check(runs == 1, f"and doesn't make them a second time ({runs})")
        await asyncio.wait_for(db.ensure_connected(), 2)
        check(runs == 1, f"nor does anyone who asks once they are there ({runs})")

        ready.clear()
        begun.clear()
        both = [asyncio.create_task(db.connect()) for _ in range(2)]
        await asyncio.wait_for(begun.wait(), 2)
        await asyncio.sleep(STEP)
        ready.set()
        banned = await asyncio.wait_for(asyncio.gather(*both), 2)
        check(
            most == 1 and banned == [{11}, {11}],
            f"two connects at the same moment set the database up one after the other ({most} at once, {banned})",
        )

        async def refused():
            raise M.errors.OperationalError(1044, "Access denied")

        db._keeper.cancel()
        db = D.WordCounterDatabase(bot=None)
        db.create_tables = refused
        failed = await outcome_of(db.ensure_connected())
        db.create_tables = create_tables
        again = await outcome_of(db.ensure_connected())
        check(
            isinstance(failed, M.errors.OperationalError) and again is None and runs == 4,
            f"a set-up that failed with the pool open is done again by the next caller ({failed!r}, {again!r}, {runs})",
        )
        db._keeper.cancel()


async def connecting_while_closing():
    """Nothing opens a pool or a keep-warm task once `close` has begun, and a close that is cancelled still closes everything."""
    wire = Wire(2)
    db = database(wire)
    flushing, go_on = asyncio.Event(), asyncio.Event()

    async def flush_held():
        flushing.set()
        await go_on.wait()

    db._flush_held = flush_held
    db._activity.add(("server", (1, 2)), 3)
    with mock.patch.object(D.log, "error"), mock.patch.object(D.log, "warning"):
        closing = asyncio.create_task(db.close())
        await asyncio.wait_for(flushing.wait(), 2)
        late = await outcome_of(db.connect_pool())
        check(
            isinstance(late, D.resilience.DatabaseClosed) and db._keeper is None,
            f"a connect during the last write is refused and starts no keep-warm task ({late!r}, {db._keeper})",
        )
        closing.cancel()
        ended = await outcome_of(closing)
        check(
            isinstance(ended, asyncio.CancelledError) and db._closed and db.pool is None,
            f"a close cancelled during its last write still marks the database closed and lets go of the pool ({ended!r}, {db._closed}, {db.pool})",
        )
        check(
            all(M.sql_batch.connection_closed(conn) for conn in wire.connections),
            "and its connections are closed",
        )

    # The pool is closed under a caller that is about to borrow from it.
    wire = Wire(1)
    db = database(wire)
    wire.pool.close()

    async def block():
        async with db.db_session:
            pass

    refused = await outcome_of(block())
    check(
        isinstance(refused, D.resilience.DatabaseClosed) and db.db_session.session is None,
        f"a block on a pool that is closing raises DatabaseClosed, which every caller handles ({refused!r})",
    )


async def notice_hidden_while_read():
    """The update note is hidden while a read of who has seen it is on the wire: the read's answer is about rows that are gone, so memory must not keep it."""
    wire = Wire(2)
    db = database(wire)
    held = wire.gate("SELECT 1 FROM update_notice_seen")
    reading = asyncio.create_task(db.update_notice_seen(77, 88))
    await asyncio.wait_for(wire.arrived["SELECT 1 FROM update_notice_seen"].wait(), 2)
    await asyncio.wait_for(db.dismiss_update_notice(77), 2)
    held.set()
    seen = await asyncio.wait_for(reading, 2)
    check(
        seen and (77, 88) not in db._notice_seen,
        "a member read as having seen the update note while it was being hidden isn't kept in memory",
    )
    del wire.gates["SELECT 1 FROM update_notice_seen"]
    check(
        await db.update_notice_seen(77, 88) and (77, 88) in db._notice_seen,
        "the next read, with nothing hidden meanwhile, is kept",
    )

    with mock.patch.object(D, "MAX_NOTICE_SEEN", 2):
        db._notice_seen.clear()
        for user in (1, 2):
            db._remember_notice_seen((5, user))
        await db.update_notice_seen(5, 1)
        db._remember_notice_seen((5, 3))
    check(
        list(db._notice_seen) == [(5, 1), (5, 3)],
        f"a full memory of who has seen the note lets go of the pair unused for longest ({list(db._notice_seen)})",
    )


async def main():
    with mock.patch.object(keep_warm, "PING_TIMEOUT_SECONDS", 1.0):
        await connecting()
        await connecting_while_closing()
        await notice_hidden_while_read()
        await reads_side_by_side()
        await sessions_are_per_task()
        same_ok, other_ran = await fines_and_pay(mutate=False)
        check(same_ok, "one server's daily pay waits until its fine has committed")
        check(other_ran, "another server's settings write (its own server lock only) runs while the fine is held")
        same_mutated, _ = await fines_and_pay(mutate=True)
        check(
            not same_mutated,
            "mutation (no server lock, the pay without the flush lock): the daily pay reads the balances while the fine is still open, so the check bites",
        )
        for which in ("fine", "pay"):
            ordered, where = await jar_writes_against_deletion(which, mutate=False)
            check(
                ordered,
                f"a member's {which} waits for a data deletion that is deleting from a table (flush lock), so it lands after the delete ({where})",
            )
            ordered, where = await jar_writes_against_deletion(which, mutate=True)
            check(
                not ordered,
                f"mutation (the {which} without the deletion's flush lock): it lands before the delete, so the check bites ({where})",
            )
        ordered, where = await reset_against_flush(mutate=False)
        check(ordered, f"counts a flush already took are written before the reset's delete, never after it ({where})")
        ordered, where = await reset_against_flush(mutate=True)
        check(
            not ordered,
            f"mutation (a reset with neither lock): the waiting counts land after the delete and bring the row back, so the check bites ({where})",
        )
        await broken_pings()
        await failed_rollback_preserves_error()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
