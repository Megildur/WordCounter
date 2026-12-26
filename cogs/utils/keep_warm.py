"""Keeps the database pool's idle connections open while the bot is quiet.

The host's MySQL drops a connection that has been idle for 180 seconds (its wait_timeout), and the pool replaces one idle for RECYCLE_SECONDS (mysql.py) when it hands it out, so after a quiet few minutes the next message would wait for a new connection, about four round trips to a server about 90 ms away. So every EVERY_SECONDS the connections waiting in the pool are each sent a ping, one round trip that nobody waits on, and one that doesn't answer is closed so the pool makes a fresh one when it's needed. During a database outage it also tells the outage tracker when the database answers again: a ping that answers ends the outage, and with no connection left to ping it opens one (`probe`), so a quiet bot still notices. Botzilla's Source/Utils/KeepWarm.py does the same for its pool.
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
    """Pings each connection that is waiting in the pool now, one at a time so a block meanwhile still finds one free, and returns how many answered. `on_answer` is told of each connection that answered (SessionPool.mark_used), so the next block doesn't ping it again. Botzilla's KeepWarm.ping_idle is the same.

    The pool hands out the connection that has waited longest and takes one back at the end of the line, so each turn reaches the next one. Only as many turns as were free: more would open new connections, which is what this saves.
    """
    answered = 0
    for _ in range(pool.freesize):
        if pool.freesize <= 0:
            break
        connection = await pool.acquire()
        try:
            await ping(connection)
            fresh(connection)
            if on_answer is not None:
                on_answer(connection)
            answered += 1
        except asyncio.CancelledError:
            # Cancelled mid-ping (the keeper stopped at shutdown): its answer may be unread, so the connection mustn't go back to the pool open.
            connection.close()
            raise
        except Exception:
            # A dropped or silent connection: closed, so the pool doesn't hand it out again.
            connection.close()
        finally:
            pool.release(connection)
    return answered


async def probe(pool: Any, on_answer: Callable[[Any], None] | None = None) -> None:
    """Borrows one connection, which the pool opens when none is free, and pings it; raises when the database doesn't answer. For a database in an outage whose idle connections are all gone, so there is nothing for ping_idle to ping. Botzilla's KeepWarm.probe is the same."""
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


async def keep_warm(pool: Any, every: float = EVERY_SECONDS, on_answer: Callable[[Any], None] | None = None) -> None:
    """Runs until cancelled, pinging the pool's idle connections every `every` seconds. While the database is in an outage, a ping that answers ends it, and with no idle connection that answered, `probe` opens one to ask; a probe that fails is counted on the outage, without a traceback."""
    outage = resilience.tracker("database")
    while True:
        await asyncio.sleep(every)
        # asyncmy's pool has no `closed`; `_closing` is set as soon as close() is called.
        if getattr(pool, "_closing", False):
            return
        try:
            if await ping_idle(pool, on_answer):
                outage.record_recovery()
            elif outage.offline:
                await probe(pool, on_answer)
                outage.record_recovery()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if resilience.is_transient_error(error):
                outage.record_failure(error, "keeping connections open")
            else:
                log.debug("Could not ping the idle database connections", exc_info=True)
