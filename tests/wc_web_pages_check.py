r"""Checks the public pages and the login routes (web/pages.py), asked of the real app: the home page while the database or Discord can't answer.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_pages_check.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils.mysql import errors  # noqa: E402
from web import auth  # noqa: E402

OperationalError = errors.OperationalError

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def home_without_totals() -> None:
    """The home page while the connection pool is closing."""
    bot = web_site.make_bot()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        bot.db.get_global_totals = mock.AsyncMock(
            side_effect=RuntimeError("Cannot acquire connection after closing pool")
        )
        response = await client.get("/")
        check(
            response.status == 200,
            f"a pool that is closing leaves the home page without its totals ({response.status})",
        )

        bot.db.get_global_totals = mock.AsyncMock(return_value=(1, 2))
        bot.db.waiting_at_start = True
        response = await client.get("/")
        check(
            response.status == 200 and not bot.db.get_global_totals.await_count,
            f"the totals aren't asked for while the bot is still starting ({response.status}, {bot.db.get_global_totals.await_count})",
        )


class Outage(logging.Handler):
    """Every record that gets past the outage filter, which is on this handler as it is on the log file's."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []
        self.addFilter(resilience.OutageLogFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")


async def database_down() -> None:
    """What the website logs about a database that can't be reached: the outage's own line, and none for each request."""
    lost = OperationalError(2013, "Lost connection to MySQL server during query")
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    handler, root = Outage(), logging.getLogger()
    outage = resilience.tracker("database")
    user = {"id": "7", "username": "new", "name": "New", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}
    expired = auth.sign_session(user, auth.new_session_id())
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:

        async def home() -> int:
            bot.db.get_global_totals = mock.AsyncMock(side_effect=lost)
            return (await client.get("/")).status

        async def session_check() -> int:
            with mock.patch.object(bot.db, "web_session_user", mock.AsyncMock(side_effect=lost)):
                return (await client.get("/dashboard", headers=headers)).status

        async def old_cookie() -> int:
            bot.db.revoke_web_session = mock.AsyncMock(side_effect=lost)
            with mock.patch.object(auth, "read_session", lambda _: None):
                return (await client.get("/privacy", headers={"Cookie": f"{auth.SESSION_COOKIE}={expired}"})).status

        async def banned() -> int:
            bot.db.revoke_web_sessions = mock.AsyncMock(side_effect=lost)
            bot.blacklisted.add(web_site.MANAGER)
            try:
                return (await client.get("/dashboard", headers=headers)).status
            finally:
                bot.blacklisted.clear()

        async def logging_out() -> int:
            return (await client.post("/logout", data={"csrf": token}, headers=headers, allow_redirects=False)).status

        async def logging_in() -> int:
            bot.db.create_web_session = mock.AsyncMock(side_effect=lost)
            with (
                mock.patch.object(auth, "check_state", lambda *_: ("/dashboard", "verifier", False)),
                mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(user, []))),
            ):
                return (await client.get("/callback?code=abc&state=xyz", allow_redirects=False)).status

        root.addHandler(handler)
        try:
            for step, expected in (
                (home, 200),
                (session_check, 503),
                (old_cookie, 200),
                (banned, 403),
                (logging_out, 302),
                (logging_in, 302),
            ):
                outage.record_failure(lost)
                counted, handler.lines = outage.failures, []
                status = await step()
                check(
                    status == expected and not handler.lines and outage.failures == counted + 1,
                    f"{step.__name__}: counted on the outage instead of logged ({status}, {handler.lines}, {outage.failures - counted} counted)",
                )
        finally:
            root.removeHandler(handler)
            outage.record_recovery()


async def main() -> None:
    await home_without_totals()
    await database_down()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
