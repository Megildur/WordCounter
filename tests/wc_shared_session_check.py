"""The web session WordCounter shares (http.get_session, for the Discord login on the website and the log webhook): no cookie is carried from one person's request to the next, a session that is closing is never handed out, one is never used on another event loop, and none is opened after the shutdown.

The website asked is one on this machine. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_shared_session_check.py
"""

import asyncio
import inspect
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from cogs.utils import http, resilience  # noqa: E402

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


async def closing():
    started, go_on = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await go_on.wait()

    old = http.get_session()
    real_close = old.close
    with mock.patch.object(old, "close", slow):
        ending = asyncio.create_task(http.close_session())
        await started.wait()
        new = http.get_session()
        check(new is not old, "a session that is closing is never handed out")
        go_on.set()
        await ending
    check(new.closed, "and one made meanwhile is closed as well")
    await real_close()
    await new.close()

    async def fails():
        raise OSError("no")

    broken = http.get_session()
    with mock.patch.object(broken, "close", fails), mock.patch.object(http.log, "warning") as logged:
        try:
            await http.close_session()
            got = None
        except OSError as error:
            got = error
    check(got is None and logged.called, f"one that can't be closed is logged, not raised ({got!r})")
    await broken.close()
    http._session = None


def another_loop():
    """What a second start in one process sees: the first loop has ended without closing its session."""

    async def opened():
        return http.get_session()

    async def again():
        found = http.get_session()
        async with Site() as site, found.get(site.url + "/login") as resp:
            works = resp.status == 200
        await http.close_session()
        return found, works

    first = asyncio.run(opened())
    second, works = asyncio.run(again())
    check(first is not second and works, "a new event loop gets a session of its own, and it works")
    first.detach()


async def after_shutdown():
    await http.close_session(for_good=True)
    try:
        got = http.get_session()
        await got.close()
    except aiohttp.ClientConnectionError as error:
        got = error
    check(isinstance(got, aiohttp.ClientConnectionError), f"nothing opens a session after the shutdown ({got!r:.80})")
    from web import auth

    with mock.patch.object(auth, "DISCORD_CLIENT_SECRET", "secret"):
        got = await auth.fetch_login("code", 1)
    check(got == (None, None), f"a login that arrives then fails like one Discord didn't answer ({got!r})")
    import Server_log

    address = "https://discord.com/api/webhooks/1551875701748277299/" + "a" * 68
    with (
        mock.patch.object(Server_log, "WEBHOOK_URL", address),
        mock.patch.dict(resilience._trackers, clear=True),
        mock.patch.object(resilience.log, "warning") as warned,
    ):
        await Server_log.ServerJoinLogger.send_webhook_message(types.SimpleNamespace(), None)
    check(warned.call_count == 1, f"and a log post that can't be sent is one logged line ({warned.call_args_list})")


for part in (cookies, closing, another_loop, after_shutdown):
    try:
        if inspect.iscoroutinefunction(part):
            asyncio.run(part())
        else:
            part()
    except Exception as error:
        check(False, f"{part.__name__} stopped: {error!r}")
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
