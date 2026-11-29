"""Keeps the database pool's idle connections open while the bot is quiet.

The host's MySQL drops a connection that has been idle for 180 seconds (its wait_timeout), and the pool replaces one idle for RECYCLE_SECONDS (mysql.py) when it hands it out, so after a quiet few minutes the next message would wait for a new connection, about four round trips to a server about 90 ms away. So every EVERY_SECONDS the connections waiting in the pool are each sent a ping, one round trip that nobody waits on, and one that doesn't answer is closed so the pool makes a fresh one when it's needed. Botzilla's Source/Utils/KeepWarm.py does the same for its pool.
"""
import asyncio
import logging
from typing import Any, Callable, Optional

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


async def ping(connection: Any, timeout: float = PING_TIMEOUT_SECONDS) -> None:
    """Pings without reconnecting; raises when the connection doesn't answer within `timeout` seconds, and the caller then closes it. Botzilla's KeepWarm.ping is the same."""
    await asyncio.wait_for(connection.ping(reconnect=False), timeout)


async def ping_idle(pool: Any, on_answer: Optional[Callable[[Any], None]] = None) -> int:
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


async def keep_warm(pool: Any, every: float = EVERY_SECONDS, on_answer: Optional[Callable[[Any], None]] = None) -> None:
    """Runs until cancelled, pinging the pool's idle connections every `every` seconds."""
    while True:
        await asyncio.sleep(every)
        # asyncmy's pool has no `closed`; `_closing` is set as soon as close() is called.
        if getattr(pool, "_closing", False):
            return
        try:
            await ping_idle(pool, on_answer)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("Could not ping the idle database connections", exc_info=True)
