"""One shared aiohttp session for the bot's outgoing web requests (the log webhook and the Discord login on the website), and the connector it and discord.py's own session are built on."""

from __future__ import annotations
import logging
import os
import aiohttp

log = logging.getLogger(__name__)

_session: aiohttp.ClientSession | None = None


def make_connector(*, limit: int = 30, ttl_dns_cache: float = 300.0) -> aiohttp.TCPConnector:
    """A connector whose address lookups go through aiodns (aiohttp's AsyncResolver, which aiohttp picks itself once aiodns is installed, and closes with the connector), so a lookup never takes a thread. DNS_RESOLVER=threaded, or aiodns failing to start, gives lookups in threads instead (ThreadedResolver), with a warning for the failure. Call it from a coroutine, never at import: the resolver belongs to the running event loop. Botzilla's Http.make_connector is the same."""
    if os.getenv("DNS_RESOLVER", "").strip().lower() == "threaded":
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache, resolver=aiohttp.ThreadedResolver())
    try:
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache)
    except Exception as error:
        log.warning("Async DNS lookups couldn't start (%s: %s), so they run in threads", type(error).__name__, error)
        return aiohttp.TCPConnector(limit=limit, ttl_dns_cache=ttl_dns_cache, resolver=aiohttp.ThreadedResolver())


def get_session() -> aiohttp.ClientSession:
    """Returns the shared session, creating it on first use or after it was closed. Requests time out after 10 seconds, and at most 30 connections are open at once, as in Botzilla."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            connector=make_connector(limit=30, ttl_dns_cache=300.0),
            # Everybody's requests share this session, logging in to the website included, so a cookie a site sets for one person must never go along with another's.
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=10),
        )
    return _session


async def close_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None
