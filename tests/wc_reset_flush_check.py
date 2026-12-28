"""Swear jar resets against a day-count flush already under way, through the real code: SwearJar._flush_days, jar_add_day_messages, jar_reset_members and WordCounterDatabase._write over a database that records what it runs, plus the forget calls before and after the delete in the six reset paths, what the owner's data deletion makes it forget (`forget_target`), and that nothing in the real `_write` can suspend before it queues for `_flush_lock` (the check's own session is a plain asyncio.Lock).

`_write` reads the flush's rows before it queues for `_flush_lock`, with no await in between, and a reset's delete takes that lock too, so a flush that has its counts is always queued ahead of a later reset's delete and the delete removes what it wrote. The mutation run puts a wait between reading and queueing, and the check must fail then. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_reset_flush_check.py
"""

import ast
import asyncio
import os
import pathlib
import sys
import types

sys.path.insert(0, os.getcwd())
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import swear_store as S  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class RecordingSession:
    """Keeps jar_days as {(guild, user, day): messages} and applies each statement in the order the lock lets it run."""

    def __init__(self):
        self.days = {}
        self.order = []
        self.kept_scope = None

    async def run_many(self, statements):
        for sql, params in statements:
            text = " ".join(sql.split())
            if text.startswith("INSERT INTO jar_days"):
                # One multi-row statement: the values come in fives (guild, user, day, messages, fined).
                for i in range(0, len(params), 5):
                    g, u, d, n, _ = params[i : i + 5]
                    self.days[(g, u, d)] = self.days.get((g, u, d), 0) + n
                self.order.append("insert")
            elif text.startswith("DELETE FROM `jar_days`"):
                g, u = params[0], params[1] if len(params) > 1 else None
                for key in [k for k in self.days if k[0] == g and (u is None or k[1] == u)]:
                    del self.days[key]
                self.order.append("delete")
        return []

    async def commit(self):
        pass


class Store(S.SwearJarQueries):
    _write = D.WordCounterDatabase._write
    _guild_lock = D.WordCounterDatabase._guild_lock

    def __init__(self, slow_connect=False):
        self.db = RecordingSession()
        self.db_session = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._guild_locks = __import__("weakref").WeakValueDictionary()
        self.slow_connect = slow_connect

    async def _flush_held(self):
        pass

    async def ensure_connected(self):
        # The mutation: a wait between reading the rows and queueing for the lock (the first caller only, the flush).
        if self.slow_connect:
            self.slow_connect = False
            await asyncio.sleep(0.02)


async def race(slow_connect, member):
    store = Store(slow_connect)
    bot = types.SimpleNamespace(
        db=store, tree=types.SimpleNamespace(add_command=lambda c: None), get_cog=lambda name: None
    )
    jar = SJ.SwearJar(bot)
    jar.day_counts[(10, 20, 500)] = 5
    jar.day_counts[(10, 21, 500)] = 3
    # Another counter write holds the flush lock, so the flush has to wait for it.
    await store._flush_lock.acquire()
    flush = asyncio.create_task(jar._flush_days())
    await asyncio.sleep(0)
    # The reset paths: forget, delete, forget.
    if member:
        jar.forget_member(10, 20)
        reset = asyncio.create_task(store.jar_reset_members(10, 20))
        await asyncio.sleep(0)
        jar.forget_member(10, 20)
    else:
        jar.forget(10)
        reset = asyncio.create_task(store.jar_reset_members(10))
        await asyncio.sleep(0)
        jar.forget(10)
    await asyncio.sleep(0.05)
    store._flush_lock.release()
    await asyncio.gather(flush, reset)
    return store.db.days, store.db.order, dict(jar.day_counts)


async def runtime_checks():
    days, order, left = await race(False, member=True)
    check(
        days == {(10, 21, 500): 3} and order == ["insert", "delete"],
        f"a member reset after a flush took its counts deletes what the flush wrote, and the other member's count stays ({days}, {order})",
    )
    check(not left, f"nothing is left in memory to flush back ({left})")
    days, order, left = await race(False, member=False)
    check(
        days == {} and order == ["insert", "delete"],
        f"a whole-jar reset after a flush took its counts leaves no day rows ({days}, {order})",
    )

    bot = types.SimpleNamespace(db=None, tree=types.SimpleNamespace(add_command=lambda c: None))
    jar = SJ.SwearJar(bot)
    jar.day_counts.update({(10, 20, 500): 5, (11, 20, 500): 2, (10, 21, 500): 3})
    await jar.forget_target(20)
    check(
        dict(jar.day_counts) == {(10, 21, 500): 3} and jar._is_forgotten(12, 20),
        f"the owner's data deletion drops a member's unsaved counts in every server and refuses late ones ({dict(jar.day_counts)})",
    )

    # Mutation: a wait before queueing lets the reset's delete go first, and the flush writes the wiped counts back.
    days, order, _ = await race(True, member=True)
    check(
        order == ["delete", "insert"] and (10, 20, 500) in days,
        f"mutation (a wait between reading the rows and queueing for the flush lock) brings the wiped count back, so the runtime check bites ({days}, {order})",
    )


def static_checks():
    # Every reset path forgets before and after its delete: before, so a flush that starts while the delete waits leaves the IDs out; after, for counts that came in meanwhile.
    paths = [
        ("cogs/counter_cmds.py", "forget(", "reset_entire_server"),
        ("cogs/swear_jar.py", "forget_member(", "jar_reset_members"),
        ("cogs/swear_jar.py", "forget(", "jar_reset_members"),
        ("web/dashboard.py", "forget_member(", "jar_reset_members"),
        ("web/dashboard.py", "forget(", "reset_entire_server"),
        ("web/swearjar.py", "forget(", "jar_reset_members"),
    ]
    for rel, forget_call, db_call in paths:
        text = pathlib.Path(rel).read_text(encoding="utf-8")
        ast.parse(text)
        found_ok = False
        start = 0
        while True:
            at = text.find(db_call, start)
            if at < 0:
                break
            window_before, window_after = text[max(0, at - 900) : at], text[at : at + 600]
            if forget_call in window_before and forget_call in window_after:
                found_ok = True
                break
            start = at + 1
        check(found_ok, f"{rel}: {forget_call} called both before and after {db_call}")


def session_lock_check():
    # The ordering needs `_write` to queue for the flush lock without suspending first: every await before it is one that doesn't suspend (planning, an open pool) or the server's lock, which a day-count write (no server) never takes.
    import inspect

    source = inspect.getsource(D.WordCounterDatabase._write)
    awaits = [line.strip() for line in source.splitlines() if "await " in line and not line.strip().startswith("#")]
    flush_at = next((i for i, line in enumerate(awaits) if "self._flush_lock" in line), None)
    allowed = (
        "await planned.executemany(",
        "await self.ensure_connected()",
        "await held.enter_async_context(self._guild_lock(",
    )
    check(
        flush_at is not None and all(line.startswith(allowed) for line in awaits[:flush_at]),
        f"_write queues for the flush lock with nothing that suspends before it but the server's lock ({awaits[: flush_at + 1] if flush_at is not None else awaits})",
    )
    planned = inspect.getsource(D._Planned)
    check("await " not in planned, "planning the statements never suspends")
    db = D.WordCounterDatabase(bot=None)
    db.pool = object()
    waited = True
    asking = db.ensure_connected()
    try:
        asking.send(None)
    except StopIteration:
        waited = False
    asking.close()
    check(not waited, "ensure_connected never suspends once the pool is open and the tables are there")


async def cancel_restores_buffer():
    db = D.WordCounterDatabase(bot=None)
    db._activity.add(("server", (1, 2)), 7)

    class CancelConn:
        connected = True

        async def rollback(self):
            raise asyncio.CancelledError("second cancel during rollback")

    class CancelSession:
        connection = CancelConn()

        async def run_many(self, statements):
            raise asyncio.CancelledError("cancelled mid-write")

    cancelled = False
    try:
        await db.flush_into(CancelSession())
    except asyncio.CancelledError:
        cancelled = True
    check(
        cancelled and db._activity.count == 1,
        f"a cancelled flush restores its batch even if rollback would cancel too (count={db._activity.count})",
    )


async def failed_rollback_keeps_counts(old_rollback=False):
    """A batch the database refuses part-way, whose rollback then fails without closing the socket (asyncmy's out-of-sync reply), must not let the row-by-row retry commit the batch's earlier statements along with its first row. Returns what was committed and how many changes wait."""
    errors = D.sql_batch.errors
    db = D.WordCounterDatabase(bot=None)
    db._activity.add(("server", (1, 2)), 7)
    db._activity.add(("server", (1, 3)), 4)

    class Conn:
        def __init__(self):
            self.connected = True
            self.pending, self.committed = [], []

        def close(self):
            self.connected = False

        async def rollback(self):
            raise errors.OperationalError(2014, "Command Out of Sync")

    class Sess:
        def __init__(self):
            self.connection = Conn()
            self.calls = 0

        async def run_many(self, statements):
            if not self.connection.connected:
                raise errors.OperationalError(2006, "MySQL server has gone away")
            self.calls += 1
            self.connection.pending.extend(statements)
            if self.calls == 1:
                raise errors.DataError(1264, "Out of range value")

        async def commit(self):
            self.connection.committed.extend(self.connection.pending)
            self.connection.pending.clear()

    async def swallowing_rollback(session):
        try:
            await session.connection.rollback()
        except Exception:
            pass

    session = Sess()
    real = D.WordCounterDatabase._rollback
    if old_rollback:
        D.WordCounterDatabase._rollback = staticmethod(swallowing_rollback)
    try:
        await db.flush_into(session)
    except Exception:
        pass
    finally:
        D.WordCounterDatabase._rollback = real
    return session.connection.committed, db._activity.count


async def main():
    await runtime_checks()
    await cancel_restores_buffer()
    committed, waiting = await failed_rollback_keeps_counts()
    check(
        not committed and waiting == 2,
        f"a failed rollback closes the connection, so the row-by-row retry commits nothing and both changes wait (committed {len(committed)}, waiting {waiting})",
    )
    committed, waiting = await failed_rollback_keeps_counts(old_rollback=True)
    check(
        len(committed) > 2,
        f"mutation (a rollback that swallows its failure and keeps the connection): the retry commits the refused batch's statements as well as each row's, so the check bites (committed {len(committed)})",
    )
    static_checks()
    session_lock_check()


asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
