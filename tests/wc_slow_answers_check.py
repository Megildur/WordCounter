"""The log lines that say why an answer to Discord was slow: nettrace (a slow address lookup, connection or request, never with an ID or a token in it) and timing (the event loop running late, an interaction that arrives late), and that nothing is logged when all is quick.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_slow_answers_check.py
"""

import asyncio
import datetime
import logging
import os
import sys
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402
from multidict import CIMultiDict  # noqa: E402
from yarl import URL  # noqa: E402

from cogs.utils import nettrace, timing  # noqa: E402

FAILS = []
NOTES = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Catch(logging.Handler):
    def emit(self, record):
        NOTES.append(record.getMessage())


for module in (nettrace, timing):
    logging.getLogger(module.__name__).addHandler(Catch())
    logging.getLogger(module.__name__).setLevel(logging.INFO)

TOKEN = "aW50ZXJhY3Rpb24tdG9rZW4tbm90LXRvLWJlLWxvZ2dlZA"
SHORT_ID = "12345"


def routes():
    address = f"https://discord.com/api/v10/webhooks/1551875701748277299/{TOKEN}/messages/@original?wait=true&token={TOKEN}#{TOKEN}"
    route = nettrace.route_of(address)
    check(
        route == "discord.com/api/v10/webhooks/…/…/messages/@original",
        f"tokens, IDs and the query are left out of a route ({route})",
    )
    route = nettrace.route_of(f"https://discord.com/api/v10/guilds/{SHORT_ID}/members")
    check(route == "discord.com/api/v10/guilds/…/members", f"a short number is left out too ({route})")
    for path, wanted in (
        ("webhooks/5/short/messages/@original", "webhooks/…/…/messages/@original"),
        ("webhooks/5/webhooks/messages/7", "webhooks/…/…/messages/…"),
        ("interactions/5/short/callback", "interactions/…/…/callback"),
        ("invites/prUsgFHvRS", "invites/…"),
        ("guilds/templates/hgM48av5Q69A", "guilds/templates/…"),
        ("attachments/5/6/cat.png", "attachments/…/…/…"),
        ("guilds/5/invites", "guilds/…/invites"),
        ("channels/5/webhooks", "channels/…/webhooks"),
        ("channels/5/thread-members/@me", "channels/…/thread-members/@me"),
        ("guilds/5/auto-moderation/rules", "guilds/…/auto-moderation/rules"),
        ("guilds/5/threads/active-threads", "guilds/…/threads/active-threads"),
        ("applications/5/role-connections/metadata", "applications/…/role-connections/metadata"),
        ("some-long-unknown-part", "…"),
    ):
        route = nettrace.route_of(f"https://discord.com/api/v10/{path}")
        check(route == f"discord.com/api/v10/{wanted}", f"{path} is logged as {wanted} ({route})")
    check(nettrace.route_of("not-a-url") == "not-a-url", "an address without a host doesn't get the word None")


class Resolver(aiohttp.abc.AbstractResolver):
    """Looks a name up for `wait` seconds and then finds nothing."""

    def __init__(self, wait):
        self.wait = wait

    async def resolve(self, host, port=0, family=0):
        await asyncio.sleep(self.wait)
        raise OSError("no such host")

    async def close(self):
        pass


async def failures():
    path = f"/api/v10/interactions/1551875701748277299/{TOKEN}/callback"

    async def hangs(request):
        await asyncio.sleep(0.4)
        return web.Response(text="late")

    async def failed(url, wait, total):
        NOTES.clear()
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=Resolver(wait)),
            trace_configs=[nettrace.trace_config()],
            timeout=aiohttp.ClientTimeout(total=total),
        ) as session:
            try:
                async with session.post(url):
                    pass
            except aiohttp.ClientError, TimeoutError:
                return list(NOTES)
        return ["it didn't fail"]

    app = web.Application()
    app.router.add_post(path, hangs)
    with mock.patch.multiple(nettrace, LOOKUP_SLOW=0.05, CONNECT_SLOW=0.05, REQUEST_SLOW=0.05):
        async with TestServer(app) as server:
            lines = await failed(server.make_url(path), 0, 0.15)
        check(
            len(lines) == 1
            and "A POST request to 127.0.0.1/api/v10/interactions/…/…/callback failed after 0." in lines[0]
            and "waiting for the answer (TimeoutError)" in lines[0],
            f"a request that is never answered is logged, without its token ({lines})",
        )
        address = f"http://discord.example{path}"
        lines = await failed(address, 5, 0.15)
        check(
            len(lines) == 1 and "discord.example/" in lines[0] and "looking up its address (TimeoutError)" in lines[0],
            f"so is a lookup that never ends ({lines})",
        )
        lines = await failed(address, 0.15, 5)
        check(
            len(lines) == 1
            and "looking up its address (ClientConnectorDNSError)" in lines[0]
            and "no such host" not in lines[0]
            and TOKEN not in lines[0],
            f"and one that fails late, by the kind of error alone ({lines})",
        )
        lines = await failed(address, 0, 5)
        check(lines == [], f"a request that fails at once isn't ({lines})")


async def phases():
    trace = nettrace.trace_config()
    trace.freeze()
    context = trace.trace_config_ctx()
    url = URL("https://cdn.discordapp.com/avatars/5/6.png")
    headers = CIMultiDict()
    await trace.on_request_start.send(None, context, aiohttp.TraceRequestStartParams("GET", url, headers))

    async def phase(start, end, start_params, end_params, took):
        NOTES.clear()
        clock = SimpleNamespace(now=100.0)
        with mock.patch.object(nettrace, "time", SimpleNamespace(monotonic=lambda: clock.now)):
            await start.send(None, context, start_params)
            clock.now += took
            await end.send(None, context, end_params)
        return list(NOTES)

    lookup = (
        trace.on_dns_resolvehost_start,
        trace.on_dns_resolvehost_end,
        aiohttp.TraceDnsResolveHostStartParams("discord.com"),
        aiohttp.TraceDnsResolveHostEndParams("discord.com"),
    )
    connect = (
        trace.on_connection_create_start,
        trace.on_connection_create_end,
        aiohttp.TraceConnectionCreateStartParams(),
        aiohttp.TraceConnectionCreateEndParams(),
    )
    for name, parts, limit, words in (
        ("address lookup", lookup, nettrace.LOOKUP_SLOW, "Looking up the address of discord.com took"),
        ("connection", connect, nettrace.CONNECT_SLOW, "Opening a connection to cdn.discordapp.com took"),
    ):
        noted = await phase(*parts, limit + 0.5)
        check(len(noted) == 1 and words in noted[0], f"a slow {name} is logged ({noted})")
        noted = await phase(*parts, limit - 0.5)
        check(noted == [], f"a quick {name} isn't ({noted})")
    failure = aiohttp.TraceRequestExceptionParams("GET", url, headers, TimeoutError())
    noted = await phase(connect[0], trace.on_request_exception, connect[2], failure, nettrace.CONNECT_SLOW + 0.5)
    check(
        len(noted) == 1 and "opening a connection (TimeoutError)" in noted[0],
        f"a connection that never opens is logged ({noted})",
    )


async def requests():
    async def slow(request):
        await asyncio.sleep(0.15)
        return web.Response(status=404, text="no")

    path = f"/api/v10/interactions/1551875701748277299/{TOKEN}/callback"
    app = web.Application()
    app.router.add_get(path, slow)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(trace_configs=[nettrace.trace_config()]) as session,
    ):
        for limit, logged in ((0.05, True), (30.0, False)):
            NOTES.clear()
            with mock.patch.object(nettrace, "REQUEST_SLOW", limit):
                async with session.get(server.make_url(path)) as response:
                    await response.read()
            if logged:
                line = " ".join(NOTES)
                check(
                    "A GET request to 127.0.0.1/api/v10/interactions/…/…/callback took" in line
                    and "status 404" in line
                    and TOKEN not in line,
                    f"a real slow request is logged with its answer and without its token ({NOTES})",
                )
            else:
                check(NOTES == [], f"a quick one isn't ({NOTES})")


async def late_loop():
    cog = timing.Timing(SimpleNamespace())
    with mock.patch.multiple(timing, LOOP_INTERVAL=0.01, LOOP_LATE=0.2):
        NOTES.clear()
        await cog.cog_load()
        watcher = cog._watcher
        await asyncio.sleep(0.03)
        # Something that keeps the event loop busy, which is what the watcher is there to notice.
        time.sleep(0.5)  # noqa: ASYNC251
        async with asyncio.timeout(5):
            while not NOTES:
                await asyncio.sleep(0.01)
        check("The event loop ran 0." in NOTES[0] and "late" in NOTES[0], f"a blocked event loop is logged ({NOTES})")
        await cog.cog_unload()
        check(
            watcher.cancelled() and cog._watcher is None,
            f"unloading has waited for the watcher to stop, and lets go of it ({watcher.done()}, {cog._watcher})",
        )
        await asyncio.wait([watcher], timeout=2)
    with mock.patch.multiple(timing, LOOP_INTERVAL=0.01, LOOP_LATE=30):
        NOTES.clear()
        await cog.cog_load()
        await asyncio.sleep(0.1)
        check(NOTES == [] and not cog._watcher.done(), f"a loop that keeps up isn't, and the watcher goes on ({NOTES})")
        await cog.cog_unload()
    never_loaded = timing.Timing(SimpleNamespace())
    await never_loaded.cog_unload()
    check(never_loaded._watcher is None, "unloading before it loaded is fine")


async def late_interactions():
    cog = timing.Timing(SimpleNamespace())

    async def arrives(seconds, kind, data):
        NOTES.clear()
        sent = discord.utils.utcnow() - datetime.timedelta(seconds=seconds)
        await cog.on_interaction(SimpleNamespace(created_at=sent, type=kind, data=data))
        return " ".join(NOTES)

    kinds = discord.InteractionType
    line = await arrives(20, kinds.application_command, {"name": "count"})
    check(
        "(application_command, count)" in line and "handler 20." in line, f"a late command is logged by name ({line})"
    )
    line = await arrives(5, kinds.autocomplete, {"name": "count"})
    check("(autocomplete, count)" in line, f"so are the suggestions for a command's option ({line})")
    line = await arrives(2.6, kinds.component, {"custom_id": "secret:123", "name": "not a command"})
    check("(component)" in line and "secret" not in line, f"a late press is logged without its ID ({line})")
    line = await arrives(2.6, kinds.modal_submit, None)
    check("(modal_submit)" in line, f"one without data is logged too ({line})")
    line = await arrives(0.5, kinds.application_command, {"name": "count"})
    check(line == "", f"one that arrives in time isn't ({line!r})")
    line = await arrives(-0.5, kinds.application_command, {"name": "count"})
    check(line == "", f"nor is one that seems half a second early ({line!r})")
    line = await arrives(-3, kinds.application_command, {"name": "count"})
    check("clock is 3." in line or "clock is 2.9" in line, f"a clock that runs behind Discord's is logged ({line!r})")
    line = await arrives(-3, kinds.application_command, {"name": "count"})
    check(line == "", f"once ({line!r})")


async def main():
    routes()
    await phases()
    await requests()
    await failures()
    await late_loop()
    await late_interactions()


asyncio.run(main())
print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
