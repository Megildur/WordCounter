"""One shared aiohttp session for the bot's outgoing web requests (the log webhook and the Discord login on the website), and the connector it and discord.py's own session are built on."""

from __future__ import annotations
import asyncio
import logging
import os
import weakref
import aiohttp

log = logging.getLogger(__name__)

_session: aiohttp.ClientSession | None = None
_session_loop: asyncio.AbstractEventLoop | None = None
# The event loop the bot has shut down on, where no web session is opened any more.
_ended_on: weakref.ref[asyncio.AbstractEventLoop] | None = None


def make_connector(*, limit: int = 30, ttl_dns_cache: float = 300.0) -> aiohttp.TCPConnector:
    """A connector whose address lookups go through aiodns (aiohttp's AsyncResolver, which aiohttp picks itself once aiodns is installed, and closes with the connector), so a lookup never takes a thread. DNS_RESOLVER=threaded, or aiodns failing to start, gives lookups in threads instead (ThreadedResolver), with a warning for the failure. Call it from a coroutine, never at import: the resolver belongs to the running event loop. Botzilla's Http.make_connector is the same."""
    if os.getenv("DNS_RESOLVER", "").strip().lower() == "threaded":
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache, resolver=aiohttp.ThreadedResolver())
    try:
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache)
    except Exception as error:
        log.warning("Async DNS lookups couldn't start (%s: %s), so they run in threads", type(error).__name__, error)
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache, resolver=aiohttp.ThreadedResolver())


def _usable(session: aiohttp.ClientSession | None, loop: asyncio.AbstractEventLoop | None) -> bool:
    """Whether a session can still be asked: it is open and belongs to the running event loop. Raises aiohttp.ClientConnectionError once the bot has shut down on this loop: a session made then would never be closed, and callers handle that error as a website that can't be reached."""
    running = asyncio.get_running_loop()
    if _ended_on is not None and _ended_on() is running:
        raise aiohttp.ClientConnectionError("WordCounter is shutting down, so no new web request is made")
    return session is not None and not session.closed and loop is running


def get_session() -> aiohttp.ClientSession:
    """Returns the shared session, creating it on first use, after it was closed, or when it belongs to an event loop that has ended, with at most 30 connections open at once and 10 seconds for a request that names no time limit of its own."""
    global _session, _session_loop
    if not _usable(_session, _session_loop):
        _session = aiohttp.ClientSession(
            connector=make_connector(limit=30, ttl_dns_cache=300.0),
            # Everybody's requests share this session, logging in to the website included, so a cookie a site sets for one person must never go along with another's.
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=10),
        )
        _session_loop = asyncio.get_running_loop()
    return _session


async def close_session(*, for_good: bool = False) -> None:
    """Closes the shared session, and any that somebody opens meanwhile. One that can't be closed is logged. The bot's own close calls it with `for_good`, after the modules are unloaded, and then no session is opened again on this event loop, so shutdown leaves none unclosed."""
    global _session, _ended_on
    if for_good:
        _ended_on = weakref.ref(asyncio.get_running_loop())
    while (session := _session) is not None:
        # Forgotten before it is closed, so nobody is handed one that is closing.
        _session = None
        try:
            if not session.closed:
                await session.close()
        except Exception as error:
            log.warning("A web session couldn't be closed (%s: %s)", type(error).__name__, error)
