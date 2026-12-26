"""The pool's idle connections are pinged while the bot is quiet: every free one once a turn, each one that answers is marked used (so the next block doesn't ping it again), a dead or silent one is closed before it goes back, one cancelled mid-ping is closed too, the loop keeps going after an error and stops once the pool is closing, and the database starts the loop with its pool and stops it before the pool closes.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_keep_warm_check.py
"""

import asyncio
import collections
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D, keep_warm as K, mysql as M  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Connection:
    def __init__(self, name, dead=False, silent=False):
        self.name = name
        self.closed = False
        self.pings = 0
        self.dead = dead
        self.silent = silent
        self.gate = None

    async def ping(self, reconnect=False):
        self.pings += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.silent:
            await asyncio.sleep(60)
        await asyncio.sleep(0.005)
        if self.dead:
            raise M.DatabaseError("gone")

    @property
    def connected(self):
        return not self.closed

    def close(self):
        self.closed = True


class Pool:
    """As asyncmy's: hands out the connection that has waited longest, takes one back at the end of the line, and drops a closed one."""

    def __init__(self, connections):
        self.free = collections.deque(connections)
        self.used = set()
        self.released = []
        self._closing = False
        self.closed = False

    @property
    def freesize(self):
        return len(self.free)

    async def acquire(self):
        connection = self.free.popleft()
        self.used.add(connection)
        return connection

    def release(self, connection):
        self.used.discard(connection)
        self.released.append(connection)
        if not connection.closed:
            self.free.append(connection)

    def close(self):
        self.closed = self._closing = True

    async def wait_closed(self):
        pass


async def main():
    # Every free connection once, in turn: three free, three pings, all back in the pool and marked used.
    conns = [Connection(n) for n in "abc"]
    pool = Pool(conns)
    marked = []
    answered = await K.ping_idle(pool, marked.append)
    check(
        answered == 3 and [c.pings for c in conns] == [1, 1, 1] and pool.freesize == 3 and not pool.used,
        f"every free connection is pinged once and goes back ({answered}, {[c.pings for c in conns]})",
    )
    check(marked == conns, "each connection that answered is reported, so the next block skips its ping")

    # A dead one and a silent one are closed before they go back, so the pool drops them; the live one stays.
    live, dead, silent = Connection("live"), Connection("dead", dead=True), Connection("silent", silent=True)
    pool = Pool([live, dead, silent])
    began = time.monotonic()
    with mock.patch.object(K, "PING_TIMEOUT_SECONDS", 0.05):
        answered = await K.ping_idle(pool)
    took = time.monotonic() - began
    check(took < 5, f"the ping's time limit is PING_TIMEOUT_SECONDS as it is now ({took:.1f} s)")
    check(
        answered == 1 and dead.closed and silent.closed and not live.closed and list(pool.free) == [live],
        f"a dead or silent connection is closed and dropped ({answered}, {[c.name for c in pool.free]})",
    )

    # Only the connections free when the turn began: one taken by a block meanwhile isn't waited for, and none is opened.
    conns = [Connection(n) for n in "xy"]
    pool = Pool(conns)
    taken = await pool.acquire()
    answered = await K.ping_idle(pool)
    check(answered == 1 and taken.pings == 0 and conns[1].pings == 1, "a connection a block holds isn't pinged")

    # Cancelled mid-ping (shutdown): that connection is closed before it goes back, and the cancel goes on.
    mid = Connection("mid")
    mid.gate = asyncio.Event()
    pool = Pool([mid, Connection("next")])
    task = asyncio.create_task(K.ping_idle(pool))
    await asyncio.sleep(0.01)
    task.cancel()
    result = await asyncio.gather(task, return_exceptions=True)
    check(
        isinstance(result[0], asyncio.CancelledError)
        and mid.closed
        and mid in pool.released
        and mid not in pool.free
        and not pool.used,
        "a ping cancelled at shutdown closes its connection, gives it back and lets the cancel through",
    )

    # SessionPool.mark_used: a connection keep_warm pinged a moment ago isn't pinged again by the next block, and one marked broken is.
    owner = type("Owner", (), {"pool": None})()
    sessions = M.SessionPool(owner)
    fresh = Connection("fresh")
    check(sessions._needs_ping(fresh, time.monotonic()), "a connection never seen is pinged before its first block")
    sessions.mark_used(fresh)
    check(not sessions._needs_ping(fresh, time.monotonic()), "one keep_warm just pinged isn't pinged again")
    sessions._broken.add(fresh)
    check(
        sessions._needs_ping(fresh, time.monotonic()),
        "one whose block ended in a broken-connection error is pinged again",
    )
    check(
        not sessions._needs_ping(fresh, time.monotonic()) if sessions.mark_used(fresh) is None else False,
        "an answered ping clears the broken mark",
    )

    # The loop keeps going after an error, and stops once the pool is closing.
    calls = []

    class Flaky:
        _closing = False
        freesize = 0

    async def flaky_ping(pool, on_answer=None):
        calls.append(on_answer)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return 0

    with mock.patch.object(K, "ping_idle", flaky_ping):
        flaky = Flaky()
        task = asyncio.create_task(K.keep_warm(flaky, every=0.01, on_answer=print))
        await asyncio.sleep(0.1)
        check(
            len(calls) >= 4 and not task.done() and all(c is print for c in calls),
            f"the loop keeps pinging after an error and passes on_answer ({len(calls)} turns)",
        )
        flaky._closing = True
        await asyncio.sleep(0.03)
        check(task.done() and not task.cancelled(), "the loop ends by itself once the pool is closing")

    # Its timing stays inside the pool's recycle: a connection used just after a turn waits at most two turns.
    check(
        2 * K.EVERY_SECONDS < M.RECYCLE_SECONDS < 180,
        f"2 x {K.EVERY_SECONDS:.0f} s < recycle {M.RECYCLE_SECONDS} s < 180 s",
    )

    # The database starts it with the pool, once (also when two callers open the pool at the same moment), and stops it before the pool closes.
    made = []

    async def fake_pool():
        await asyncio.sleep(0.01)
        made.append(Pool([Connection("p")]))
        return made[-1]

    with mock.patch.object(D, "create_pool", fake_pool):
        database = D.WordCounterDatabase(bot=None)
        await asyncio.gather(database.connect_pool(), database.connect_pool())
        keeper = database._keeper
        await database.connect_pool()
        check(
            len(made) == 1 and keeper is not None and not keeper.done() and database._keeper is keeper,
            f"connect_pool opens one pool and starts one keeper, even when asked twice at once ({len(made)} pools)",
        )
        with mock.patch.object(database, "flush_activity", mock.AsyncMock()):
            await database.close()
        check(
            keeper.done() and database._keeper is None and made[0].closed, "close stops the keeper and closes the pool"
        )

    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
