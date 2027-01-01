"""Swear jar resets against a day-count flush already under way, through the real code: SwearJar._flush_days, jar_add_day_messages, the jar resets of resets.py, jar_reset_members and WordCounterDatabase._write over a database that records what it runs (the check's own session is a plain asyncio.Lock), plus what the owner's data deletion makes it forget (`forget_target`).

A flush reads its counts once it holds `_flush_lock`, and a reset takes its own out of them first and then deletes under that lock, so neither order brings a wiped count back. The mutation run reads the counts before the lock is asked for, and the check must fail then. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_reset_flush_check.py
"""

import asyncio
import os
import sys
import types

sys.path.insert(0, os.getcwd())
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import resets  # noqa: E402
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

    async def execute(self, sql, params=()):
        """The one read a reset makes, for a saved analysis: there is none."""

        class Empty:
            async def fetchone(self):
                return None

        return Empty()

    async def commit(self):
        pass


class Store(S.SwearJarQueries):
    _write = D.WordCounterDatabase._write
    _guild_lock = D.WordCounterDatabase._guild_lock
    _free_for_reset = D.WordCounterDatabase._free_for_reset

    def __init__(self, slow_connect=False, early_read=False):
        self.db = RecordingSession()
        self.early_read = early_read
        self.db_session = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._guild_locks = __import__("weakref").WeakValueDictionary()
        self.slow_connect = slow_connect

    async def _flush_held(self):
        pass

    async def ensure_connected(self):
        # The first caller only, the flush: the reset's delete then gets the flush lock before it.
        if self.slow_connect:
            self.slow_connect = False
            await asyncio.sleep(0.02)

    async def jar_add_day_messages(self, counts):
        await super().jar_add_day_messages(dict(counts) if self.early_read else counts)


async def race(member, *, slow_connect=False, early_read=False):
    store = Store(slow_connect, early_read)
    cogs = {}
    bot = types.SimpleNamespace(
        db=store,
        tree=types.SimpleNamespace(add_command=lambda c: None),
        get_cog=cogs.get,
        get_guild=lambda guild_id: None,
    )
    jar = cogs["SwearJar"] = SJ.SwearJar(bot)
    jar.day_counts[(10, 20, 500)] = 5
    jar.day_counts[(10, 21, 500)] = 3
    # Another counter write holds the flush lock, so the flush has to wait for it.
    await store._flush_lock.acquire()
    flush = asyncio.create_task(jar._flush_days())
    await asyncio.sleep(0)
    reset = asyncio.create_task(resets.reset_jar_member(bot, 10, 20) if member else resets.reset_jar_all(bot, 10))
    await asyncio.sleep(0.05)
    store._flush_lock.release()
    _, refused = await asyncio.gather(flush, reset)
    check(refused is None, f"the reset ran ({refused})")
    return store.db.days, store.db.order, dict(jar.day_counts)


async def runtime_checks():
    days, order, left = await race(member=True)
    check(
        days == {(10, 21, 500): 3} and order == ["insert", "delete"],
        f"a member reset behind a flush that took its counts leaves none of theirs, and the other member's count stays ({days}, {order})",
    )
    check(not left, f"nothing is left in memory to flush back ({left})")
    days, order, left = await race(member=True, slow_connect=True)
    check(
        days == {(10, 21, 500): 3} and order == ["delete", "insert"],
        f"a flush that took its counts and gets the lock after a member's reset writes none of theirs ({days}, {order})",
    )
    days, order, left = await race(member=False)
    check(days == {}, f"a whole-jar reset behind a flush that took its counts leaves no day rows ({days}, {order})")
    days, order, left = await race(member=False, slow_connect=True)
    check(
        days == {} and order == ["delete"],
        f"a flush that gets the lock after a whole-jar reset has nothing left to write ({days}, {order})",
    )

    bot = types.SimpleNamespace(db=None, tree=types.SimpleNamespace(add_command=lambda c: None))
    jar = SJ.SwearJar(bot)
    jar.day_counts.update({(10, 20, 500): 5, (11, 20, 500): 2, (10, 21, 500): 3})
    await jar.forget_target(20, "user")
    check(
        dict(jar.day_counts) == {(10, 21, 500): 3},
        f"the owner's data deletion drops a member's unsaved counts in every server ({dict(jar.day_counts)})",
    )

    # Mutation: with the counts read before the lock is asked for, the reset's delete goes first and the flush writes the wiped counts back.
    days, order, _ = await race(member=True, slow_connect=True, early_read=True)
    check(
        order == ["delete", "insert"] and (10, 20, 500) in days,
        f"mutation (the counts read before the flush lock is asked for) brings the wiped count back, so the runtime check bites ({days}, {order})",
    )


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


asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
