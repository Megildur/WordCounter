"""The web session WordCounter shares (http.get_session, for the Discord login on the website and the log webhook): no cookie is carried from one person's request to the next.

The website asked is one on this machine. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_shared_session_check.py
"""

import asyncio
import os
import sys

sys.path.insert(0, os.getcwd())
from aiohttp import web  # noqa: E402
from cogs.utils import http  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Site:
    """A website on this machine that hands every visitor a login cookie and remembers what they sent."""

    def __init__(self):
        self.cookies = []

    async def __aenter__(self):
        site = web.Application()
        site.router.add_route("*", "/login", self.login)
        site.router.add_route("*", "/moved", self.moved)
        self.runner = web.AppRunner(site)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        # A name, because aiohttp's own cookie jar keeps no cookie from a bare IP address and would hide the fault.
        self.url = f"http://localhost:{self.runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    async def login(self, request):
        self.cookies.append(request.headers.get("Cookie"))
        return web.json_response({"ok": True}, headers={"Set-Cookie": "session=ALICES_LOGIN; Path=/"})

    async def moved(self, request):
        self.cookies.append(request.headers.get("Cookie"))
        return web.Response(status=302, headers={"Location": "/login", "Set-Cookie": "state=ALICE; Path=/"})


async def cookies():
    async with Site() as site:
        session = http.get_session()
        for path in ("/login", "/moved", "/login"):
            async with session.get(site.url + path) as resp:
                check(resp.status == 200, f"the website answers {path} ({resp.status})")
        check(
            len(site.cookies) == 4 and not any(site.cookies),
            f"a cookie set for one person's login never goes along with another's ({site.cookies})",
        )
        check(session.timeout.total == 10, f"a request that names no time limit has one ({session.timeout.total})")
        await http.close_session()


async def main():
    await cookies()


asyncio.run(main())
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
