"""GET /health: a small readiness answer for an uptime monitor. Botzilla's Source/Web/health.py answers in the same words, so one monitor reads both.

Reports only Discord readiness and database health (`{"status": "ok" | "degraded", "discord": "ready" | "starting", "database": "ok" | "error"}`), returning 200 when both are healthy and 503 otherwise, uncached and unindexed, with no server, user, count or error details. Discord reports `starting` until guild caches load (and during disconnects). During shutdown (`bot._shutting_down`), returns 503 `{"status": "draining"}` immediately without touching the database. Until startup finishes table checks, database reports `error` without querying; afterward, runs a single-flight `SELECT 1` (timeout `DATABASE_SECONDS`, cached for `CACHE_SECONDS`). Excluded from the sitemap and served with standard security headers.
"""

from __future__ import annotations
import asyncio
import logging
import time
from typing import Any
from aiohttp import web
from cogs.utils import startup
from web.core import NO_ROBOTS

log = logging.getLogger(__name__)

# How long the database check may take, and how long its answer is used before the next request asks again.
DATABASE_SECONDS = 3.0
CACHE_SECONDS = 5.0


class NotReady(Exception):
    """The start hasn't got the database's tables ready, which it logs itself."""


class HealthCheck:
    """The kept answer of the database check, and the task that is asking for a new one."""

    def __init__(self) -> None:
        self._check: asyncio.Task[bool] | None = None
        self._checked_at: float | None = None
        self._database_ok = False
        self._told = False

    async def _probe(self, bot: Any) -> None:
        db = getattr(bot, "db", None)
        # The pool is open before the start has its tables, and stays open while the start tries them again; until then nothing else can use the database.
        if db is None or getattr(db, "pool", None) is None or getattr(db, "waiting_at_start", False):
            raise NotReady()
        async with db.db_session:
            cursor = await db.db.execute("SELECT 1")
            await cursor.fetchone()

    async def _ask(self, bot: Any) -> bool:
        try:
            await asyncio.wait_for(self._probe(bot), DATABASE_SECONDS)
            ok = True
        except NotReady:
            ok = False
        except Exception as error:
            ok = False
            # Only when it changes, so a monitor polling a database that is down doesn't fill the log.
            if not self._told:
                self._told = True
                log.warning("Health check: the database didn't answer (%s)", type(error).__name__, exc_info=True)
        finally:
            self._check = None
        if ok and self._told:
            self._told = False
            log.info("Health check: the database answers again")
        self._database_ok, self._checked_at = ok, time.monotonic()
        return ok

    async def database_ok(self, bot: Any) -> bool:
        """Whether the database answered, from the kept answer when it is younger than CACHE_SECONDS. A request that arrives while another checks waits for that check instead of starting its own, and the check is a task of its own, so it goes on for the others when the request that started it is cancelled."""
        if self._checked_at is not None and time.monotonic() - self._checked_at < CACHE_SECONDS:
            return self._database_ok
        if self._check is None:
            self._check = asyncio.create_task(self._ask(bot), name="health check")
        return await asyncio.shield(self._check)

    async def stop(self, _app: web.Application) -> None:
        """Ends a check still under way when the website stops, before the database closes."""
        if self._check is not None:
            self._check.cancel()


HEALTH = web.AppKey("health", HealthCheck)


def connected(bot: Any) -> bool:
    """Whether the bot has an open connection to Discord and its servers are loaded. `is_ready()` alone isn't enough: discord.py sets it once and it stays True while the connection is lost."""
    if bot is None or startup.loading(bot):
        return False
    return bot.ws is not None and bot.ws.open


async def health(request: web.Request) -> web.Response:
    bot = request.app["bot"]
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": NO_ROBOTS}
    if getattr(bot, "_shutting_down", False):
        return web.json_response({"status": "draining"}, status=503, headers=headers)
    discord_ready = connected(bot)
    database = await request.app[HEALTH].database_ok(bot) if bot is not None else False
    ok = discord_ready and database
    body = {
        "status": "ok" if ok else "degraded",
        "discord": "ready" if discord_ready else "starting",
        "database": "ok" if database else "error",
    }
    return web.json_response(body, status=200 if ok else 503, headers=headers)


def install(app: web.Application) -> None:
    """Adds GET (and HEAD) /health and the check behind it to the website."""
    app[HEALTH] = HealthCheck()
    app.on_cleanup.append(app[HEALTH].stop)
    app.router.add_get("/health", health)
