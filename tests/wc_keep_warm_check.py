"""The pool's idle connections are pinged while the bot is quiet, on asyncmy's own pool with only the wire faked: the ones used last, up to the pool's minimum, once a turn, while the rest close at the recycle age. Each one that answers is marked used (so the next block doesn't ping it again), a dead or silent one is closed before it goes back, one cut off mid-ping is closed too, a database that goes away is noticed and every dead connection cleared out in one turn, the loop keeps going after an error and stops once the pool is closing, and the database starts the loop with its pool and stops it before the pool closes.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_keep_warm_check.py
"""

import asyncio
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from asyncmy import errors  # noqa: E402

import asyncmy_wire as W  # noqa: E402
from cogs.utils import database as D, keep_warm as K, mysql as M, resilience  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def pool_of(count, *, minsize=2, maxsize=4, error=None):
    """asyncmy's own pool with `count` idle connections, the last one used most recently, and the list of those it opens later; `error` is what their pings raise."""
    loop = asyncio.get_running_loop()
    conns, opened = [W.make_connection(loop=loop) for _ in range(count)], []
    for age, conn in enumerate(reversed(conns)):
        conn._last_usage = loop.time() - age
        conn.wire.error = error

    def opener():
        opened.append(W.make_connection(loop=loop))
        opened[-1]._last_usage = loop.time()
        return opened[-1]

    pool = W.make_pool(conns, recycle=M.RECYCLE_SECONDS, minsize=minsize, maxsize=maxsize, opener=opener)
    return pool, conns, opened


def pings(conns):
    return [len(conn.wire.trips) for conn in conns]


async def keeper_turns(pool, count):
    """Runs keep_warm for `count` turns, each a minute after the last as the pool's connections see it."""
    left = count

    async def minute(delay):
        nonlocal left
        if left == 0:
            raise asyncio.CancelledError
        left -= 1
        for conn in [*pool._free, *pool._used]:
            conn._last_usage -= 60

    with mock.patch.object(asyncio, "sleep", minute):
        await asyncio.gather(K.keep_warm(pool, every=60), return_exceptions=True)


async def bursts_close():
    pool, conns, opened = pool_of(4)
    await keeper_turns(pool, 2)
    check(
        all(c.connected for c in conns) and pings(conns) == [0, 0, 2, 2],
        f"only the two connections used last are pinged, the same two at every turn ({pings(conns)} pings)",
    )
    await keeper_turns(pool, 1)
    check(
        [c.connected for c in conns] == [False, False, True, True] and pool.size == 2 and not opened,
        f"a connection opened for a burst is closed once it has been idle for the recycle age ({pool.size} left)",
    )
    await keeper_turns(pool, 10)
    check(
        pool.size == 2 and not opened and conns[2].connected and conns[3].connected,
        "and the two the pool keeps stay open for as long as nothing uses them",
    )
    pool, conns, opened = pool_of(0)
    await keeper_turns(pool, 1)
    check(len(opened) == 2 and pool.freesize == 2, "a pool below its minimum is filled up to it, and no further")


async def dead_connections_go():
    lost = errors.OperationalError(2013, "Lost connection to MySQL server during query")
    resilience._trackers.clear()
    outage = resilience.tracker("database")
    pool, conns, opened = pool_of(4, error=lost)
    opener = pool._conn_kwargs.pop("wire_opener")
    await keeper_turns(pool, 1)
    check(
        pool.freesize == 0 and not any(c.connected for c in conns),
        f"when the database goes away, one turn clears out every dead connection ({pool.freesize} left)",
    )
    check(outage.offline, "and an outage nobody else has met yet is noticed")
    pool._conn_kwargs["wire_opener"] = opener
    await keeper_turns(pool, 1)
    got = await asyncio.wait_for(pool.acquire(), 1)
    check(got in opened and got.connected, "once it is back, the first block gets a live connection")
    check(not outage.offline and pool.size == 2, "the outage is over and the pool is back at its minimum")
    pool.release(got)

    resilience._trackers.clear()
    pool, conns, opened = pool_of(4, error=lost)
    await keeper_turns(pool, 1)
    check(
        len(opened) == 2 and pool.freesize == 2 and not resilience.tracker("database").offline,
        "a server that only restarted costs the old connections, and no outage is reported",
    )

    resilience._trackers.clear()
    pool, conns, opened = pool_of(1, minsize=1, maxsize=1, error=lost)
    pool._conn_kwargs.pop("wire_opener")
    await keeper_turns(pool, 1)
    check(resilience.tracker("database").offline, "with a pool of one, a quiet bot notices the outage too")


async def main():
    # Every connection the pool keeps, once: three free, three pings, all back in the pool and marked used.
    pool, conns, opened = pool_of(3, minsize=3)
    marked = []
    answered = await K.ping_idle(pool, marked.append)
    check(
        answered == 3 and pings(conns) == [1, 1, 1] and pool.freesize == 3 == pool.size,
        f"every connection the pool keeps is pinged once and goes back ({answered}, {pings(conns)})",
    )
    check(set(marked) == set(conns), "each connection that answered is reported, so the next block skips its ping")

    # A dead one and a silent one are closed before they go back, so the pool drops them; the live one stays.
    pool, (live, dead, silent), opened = pool_of(3, minsize=3)
    dead.wire.error = errors.OperationalError(2006, "MySQL server has gone away")
    silent.wire.delay = 60
    began = time.monotonic()
    with mock.patch.object(K, "PING_TIMEOUT_SECONDS", 0.05):
        answered = await K.ping_idle(pool)
    took = time.monotonic() - began
    check(took < 5, f"the ping's time limit is PING_TIMEOUT_SECONDS as it is now ({took:.1f} s)")
    check(
        answered == 1 and not dead.connected and not silent.connected and list(pool._free) == [live],
        f"a dead or silent connection is closed and dropped ({answered}, {pool.freesize} left)",
    )

    # Only the connections free when the turn began: one held by a block isn't waited for, and none is opened, also when the block borrows it in the middle of the turn.
    pool, conns, opened = pool_of(2)
    taken = await pool.acquire()
    answered = await K.ping_idle(pool)
    check(answered == 1 and pings([taken]) == [0] and pings(conns) == [0, 1], "a connection a block holds isn't pinged")
    pool.release(taken)
    pool, conns, opened = pool_of(2)

    async def ping(reconnect=True):
        await pool.acquire()

    for conn in conns:
        conn.ping = ping
    answered = await asyncio.wait_for(K.ping_idle(pool), 1)
    check(answered == 1 and not opened and pool.size == 2, "one borrowed meanwhile isn't replaced by a new connection")

    # Cut off mid-ping (shutdown, Ctrl+C): that connection is closed before it goes back, and the error goes on.
    pool, conns, opened = pool_of(2)
    conns[1].wire.delay = 60
    task = asyncio.create_task(K.ping_idle(pool))
    await asyncio.sleep(0.01)
    task.cancel()
    result = await asyncio.gather(task, return_exceptions=True)
    check(
        isinstance(result[0], asyncio.CancelledError)
        and not conns[1].connected
        and list(pool._free) == [conns[0]]
        and not pool._used,
        "a ping cancelled at shutdown closes its connection, gives it back and lets the cancel through",
    )
    pool, conns, opened = pool_of(1, minsize=1)

    async def interrupted(reconnect=True):
        raise KeyboardInterrupt

    conns[0].ping = interrupted
    try:
        await K.ping_idle(pool)
        raised = False
    except KeyboardInterrupt:
        raised = True
    check(
        raised and not conns[0].connected and pool.freesize == 0, "a ping cut off by Ctrl+C closes its connection too"
    )

    await bursts_close()
    await dead_connections_go()

    # SessionPool.mark_used: a connection keep_warm pinged a moment ago isn't pinged again by the next block, and one marked broken is.
    owner = type("Owner", (), {"pool": None})()
    sessions = M.SessionPool(owner)
    fresh = W.make_connection()
    fresh._last_usage -= M.PING_IDLE_SECONDS + 5
    check(
        sessions._needs_ping(fresh, time.monotonic()),
        "a connection opened long ago that no block has had yet is pinged before its first one",
    )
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
        # As long as a busy machine needs, and no longer than it takes when all is well.
        for _ in range(1000):
            if len(calls) >= 4 or task.done():
                break
            await asyncio.sleep(0.01)
        check(
            len(calls) >= 4 and not task.done() and all(c is print for c in calls),
            f"the loop keeps pinging after an error and passes on_answer ({len(calls)} turns)",
        )
        flaky._closing = True
        await asyncio.wait([task], timeout=10)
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
        made.append(pool_of(1, minsize=1)[0])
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
            keeper.done() and database._keeper is None and made[0]._closed, "close stops the keeper and closes the pool"
        )

    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
