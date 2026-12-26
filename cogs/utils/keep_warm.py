"""Keeps a few of the database pool's idle connections open while the bot is quiet, and lets the rest close.

The host's MySQL drops a connection that has been idle for 180 seconds (its wait_timeout), and the pool replaces one idle for RECYCLE_SECONDS (mysql.py) when it hands it out, so after a quiet few minutes the next message would wait for a new connection, about four round trips to a server about 90 ms away. So every EVERY_SECONDS the connections the pool means to keep (its `minsize`) are each sent a ping, one round trip that nobody waits on, and one that doesn't answer is closed and replaced. The others were opened for a burst: they aren't pinged, so they close once they have been idle for RECYCLE_SECONDS, because the host allows each database user only a few connections. It also tells the outage tracker when the database stops answering, and when it answers again, so a quiet bot notices both. Botzilla's Source/Utils/KeepWarm.py does the same for its pool.
"""

import asyncio
import logging
from typing import Any
from collections.abc import Callable

from cogs.utils import resilience

log = logging.getLogger(__name__)

# Checked every minute, so a connection last used just after a check is pinged by its 120th second, before the pool's 170.
EVERY_SECONDS = 60.0
# A ping is one round trip of about 90 ms; one with no answer by then is on a socket that died without closing, which would otherwise hold the connection for the pool's whole read timeout (mysql.DATABASE_READ_SECONDS, 60 s). SessionPool bounds its own ping by it too; that one reconnects when the connection is gone, about five more round trips, still far inside the bound.
PING_TIMEOUT_SECONDS = 10.0


def fresh(connection: Any) -> None:
    """Marks a connection that just answered a ping as used now. asyncmy's pool replaces a free connection by the time its last cursor was opened (`_last_usage`), which a ping doesn't move, so without this a connection kept open by pings is still replaced at RECYCLE_SECONDS. Botzilla's KeepWarm.fresh is the same."""
    loop = getattr(connection, "_loop", None)
    if loop is not None and hasattr(connection, "_last_usage"):
        connection._last_usage = loop.time()


async def ping(connection: Any, timeout: float | None = None) -> None:
    """Pings without reconnecting; raises when the connection doesn't answer within `timeout` seconds (PING_TIMEOUT_SECONDS when none is given), and the caller then closes it. Botzilla's KeepWarm.ping is the same."""
    await asyncio.wait_for(connection.ping(reconnect=False), PING_TIMEOUT_SECONDS if timeout is None else timeout)


async def ping_idle(pool: Any, on_answer: Callable[[Any], None] | None = None) -> int:
    """Pings the waiting connections the pool keeps when it is idle (its `minsize`), one at a time so a block meanwhile still finds one free, and returns how many answered. `on_answer` is told of each connection that answered (SessionPool.mark_used), so the next block doesn't ping it again. Botzilla's KeepWarm.ping_idle is the same.

    They are the ones used last, so each turn reaches the same ones and the rest, opened for a burst, reach RECYCLE_SECONDS. Once one doesn't answer, the others are asked too, since whatever ended it probably ended them.
    """
    answered, lost = 0, False
    for connection in sorted(pool._free, key=lambda waiting: waiting.last_usage, reverse=True):
        if answered >= pool.minsize and not lost:
            break
        if not await _borrow(pool, connection):
            continue
        try:
            await ping(connection)
            if answered < pool.minsize:
                fresh(connection)
            if on_answer is not None:
                on_answer(connection)
            answered += 1
        except BaseException as error:
            # Dropped, silent, or cut off with its answer unread (the keeper stopped at shutdown): closed, so the pool doesn't hand it out again.
            connection.close()
            if not isinstance(error, Exception):
                raise
            lost = True
        finally:
            pool.release(connection)
    return answered


async def _borrow(pool: Any, connection: Any) -> bool:
    """Takes this connection out of the waiting ones and returns whether it was still there. `pool.acquire()` can't be used for it: below `minsize` it opens connections before it hands one out, and while the database is down that fails and leaves the dead ones waiting for the next block. The pool's condition is held because its own sweep for old connections counts them first. Botzilla's KeepWarm._borrow is the same."""
    async with pool.cond:
        if connection not in pool._free:
            return False
        pool._free.remove(connection)
        pool._used.add(connection)
        return True


async def probe(pool: Any, on_answer: Callable[[Any], None] | None = None) -> None:
    """Borrows one connection, which the pool opens when none is free, and pings it; raises when the database doesn't answer. For a database in an outage when ping_idle had none that answered. Botzilla's KeepWarm.probe is the same."""
    connection = await pool.acquire()
    try:
        await ping(connection)
        fresh(connection)
        if on_answer is not None:
            on_answer(connection)
    except BaseException:
        connection.close()
        raise
    finally:
        pool.release(connection)


async def keep_warm(pool: Any, every: float | None = None, on_answer: Callable[[Any], None] | None = None) -> None:
    """Runs until cancelled. Every `every` seconds (EVERY_SECONDS when none is given) it pings the connections the pool keeps, then has the pool close those past RECYCLE_SECONDS and open what is missing up to `minsize`. While the database is in an outage, a ping that answers ends it, and with no idle connection that answered, `probe` borrows one to ask. A connection that can't be opened starts the outage or is counted on it, without a traceback."""
    outage = resilience.tracker("database")
    while True:
        await asyncio.sleep(EVERY_SECONDS if every is None else every)
        # asyncmy's pool has no `closed`; `_closing` is set as soon as close() is called.
        if getattr(pool, "_closing", False):
            return
        try:
            if await ping_idle(pool, on_answer):
                outage.record_recovery()
            async with pool.cond:
                await pool.fill_free_pool(False)
            if outage.offline:
                await probe(pool, on_answer)
                outage.record_recovery()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if resilience.is_transient_error(error):
                outage.record_failure(error, "keeping connections open")
            else:
                log.debug("Could not ping the idle database connections", exc_info=True)
