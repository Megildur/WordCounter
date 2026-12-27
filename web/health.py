"""GET /health: a small readiness answer for an uptime monitor. Botzilla's Source/Web/health.py answers the same way.

It says only whether the bot is connected to Discord and whether the database answers: `{"status": "ok" | "degraded", "discord": "ready" | "starting", "database": "ok" | "error"}`, 200 when both are fine and 503 otherwise, never stored by a cache. While the bot shuts down (main.py sets `_shutting_down` before it stops the website) it answers 503 `{"status": "draining"}` at once, without asking the database, so a monitor can tell a restart from a fault. It names no server, member, count or error. The database is `error` without being asked until the start has its tables ready; after that it is asked with one `SELECT 1` of at most DATABASE_SECONDS, and the answer is kept for CACHE_SECONDS, with one check at a time, so monitors polling together never send more than one query a few seconds. It isn't in the sitemap, and site_middleware gives it the same security headers as every page (it is JSON, which is never compressed).
"""

from __future__ import annotations
import asyncio
import logging
import time
from typing import Any
from aiohttp import web

log = logging.getLogger(__name__)

# How long the database check may take, and how long its answer is used before the next request asks again.
DATABASE_SECONDS = 3.0
CACHE_SECONDS = 5.0


class HealthCheck:
    """The kept answer of the database check and the lock that lets one request at a time make it. Botzilla's HealthCheck is the same."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._checked_at: float | None = None
        self._database_ok = False

    async def _probe(self, bot: Any) -> None:
        db = getattr(bot, "db", None)
        # The pool is open before the start has its tables, and stays open while the start tries them again; until then nothing else can use the database.
        if db is None or getattr(db, "pool", None) is None or getattr(db, "waiting_at_start", False):
            raise ConnectionError("the database isn't ready yet")
        async with db.db_session:
            cursor = await db.db.execute("SELECT 1")
            await cursor.fetchone()

    async def database_ok(self, bot: Any) -> bool:
        """Whether the database answered, from the kept answer when it is younger than CACHE_SECONDS. A request that arrives while another checks waits for that check instead of starting its own."""
        if self._checked_at is not None and time.monotonic() - self._checked_at < CACHE_SECONDS:
            return self._database_ok
        async with self._lock:
            if self._checked_at is not None and time.monotonic() - self._checked_at < CACHE_SECONDS:
                return self._database_ok
            try:
                await asyncio.wait_for(self._probe(bot), DATABASE_SECONDS)
                ok = True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                ok = False
                # Only when it changes, so a monitor polling a database that is down doesn't fill the log.
                if self._database_ok or self._checked_at is None:
                    log.warning("Health check: the database didn't answer (%s)", type(error).__name__)
            self._database_ok, self._checked_at = ok, time.monotonic()
            return ok


HEALTH = web.AppKey("health", HealthCheck)


async def health(request: web.Request) -> web.Response:
    bot = request.app["bot"]
    if getattr(bot, "_shutting_down", False):
        return web.json_response({"status": "draining"}, status=503, headers={"Cache-Control": "no-store"})
    discord_ready = bool(bot is not None and callable(getattr(bot, "is_ready", None)) and bot.is_ready())
    database = await request.app[HEALTH].database_ok(bot) if bot is not None else False
    ok = discord_ready and database
    body = {
        "status": "ok" if ok else "degraded",
        "discord": "ready" if discord_ready else "starting",
        "database": "ok" if database else "error",
    }
    return web.json_response(body, status=200 if ok else 503, headers={"Cache-Control": "no-store"})


def install(app: web.Application) -> None:
    """Adds GET (and HEAD) /health and the check behind it to the website."""
    app[HEALTH] = HealthCheck()
    app.router.add_get("/health", health)
