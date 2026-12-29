r"""Checks what every request to the website goes through (web/core.py), asked of the real app: a Host that can't be one, and the security headers on whatever is sent.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_core_check.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402
from web import core  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Records(logging.Handler):
    """Keeps what is logged at WARNING and above while it is attached to the root logger."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")

    def __enter__(self) -> Records:
        logging.getLogger().addHandler(self)
        return self

    def __exit__(self, *_) -> None:
        logging.getLogger().removeHandler(self)


def has_security_headers(response) -> bool:
    return all(response.headers.get(name) for name in core.SECURITY_HEADERS)


async def malformed_hosts() -> None:
    """A Host whose port can't exist, or that isn't a host at all."""
    bot = web_site.make_bot()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for host in ("wordcounter.dev:99999", "wordcounter.dev:abc", "[::1", "evil.example:99999"):
            with Records() as log:
                response = await client.get("/privacy", headers={"Host": host}, allow_redirects=False)
            check(
                response.status == 400
                and has_security_headers(response)
                and response.headers.get("Cache-Control") == "no-store"
                and not log.lines,
                f"Host {host}: a 400 with the security headers and nothing in the log ({response.status}, {log.lines})",
            )
        response = await client.get("/dashboard", headers={"Host": "wordcounter.dev:abc"}, allow_redirects=False)
        check(
            response.status == 400 and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS,
            f"a private page keeps its X-Robots-Tag on that 400 ({response.status})",
        )
        response = await client.get("/health", headers={"Host": "wordcounter.dev:99999"})
        check(response.status in (200, 503), f"/health answers whatever the Host is ({response.status})")
        for host, status in (("wordcounter.dev:8443", 200), ("other.example:81", 301), ("", 200), ("[::1]:80", 200)):
            response = await client.get("/privacy", headers={"Host": host}, allow_redirects=False)
            check(response.status == status, f"Host {host!r} is still a {status} ({response.status})")

        # The address asked for is what a form's Origin is compared with when SITE_URL can't be read, and it raised there too.
        headers, token = web_site.sign_in(bot)
        with mock.patch.object(core, "SITE_URL", "not an address"), Records() as log:
            response = await client.post(
                "/logout",
                headers={**headers, "Origin": f"http://127.0.0.1:{client.port}"},
                data={"csrf": token},
                allow_redirects=False,
            )
        check(
            response.status == 302 and not log.lines,
            f"without a readable SITE_URL a form's Origin is compared with the address asked for ({response.status}, {log.lines})",
        )


async def headers_on_anything() -> None:
    """An answer nothing in the website made still carries the security headers."""
    app = wc_web.create_app(web_site.make_bot())

    @web.middleware
    async def broken(request, handler):
        raise RuntimeError("a middleware failed")

    app.middlewares.insert(0, broken)
    async with TestClient(TestServer(app)) as client:
        logging.getLogger("aiohttp.server").disabled = True
        response = await client.get("/privacy")
        logging.getLogger("aiohttp.server").disabled = False
        check(
            response.status == 500
            and has_security_headers(response)
            and response.headers.get("Cache-Control") == "no-store"
            and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS,
            f"aiohttp's own 500 has the security headers, no-store and noindex ({response.status}, {dict(response.headers)})",
        )


async def main() -> None:
    await malformed_hosts()
    await headers_on_anything()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
