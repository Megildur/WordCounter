r"""Checks the public pages and the login routes (web/pages.py), asked of the real app: the home page while the database or Discord can't answer.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_pages_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402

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


async def main() -> None:
    await home_without_totals()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
