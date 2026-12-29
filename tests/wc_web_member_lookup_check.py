r"""Checks that the dashboard goes by what Discord says about a person now: a role, a permission or a membership taken away is refused on the very next request, for someone in the member list and for someone Discord had to be asked about, and Discord is asked once however many requests want the same answer. The server list shows every server the login named that Discord can't answer about.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_member_lookup_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import types
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from live_site import (  # noqa: E402
    MANAGE_SERVER,
    add_guild,
    event,
    guild_payload,
    live_bot,
    member_payload,
    role_payload,
    sign_in,
    user_payload,
)

import web as wc_web  # noqa: E402
from cogs.utils import member_lookup, stored_data  # noqa: E402

FAILS = []
SAM, STAFF_ROLE, HOME, AWAY = 42, 500, 1, 2
SETTINGS = f"/dashboard/{HOME}/settings"


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Discord:
    """What Discord would answer about one server's members, over the network."""

    def __init__(self, bot, guild_id: int, listed=(), count: int | None = None):
        """`listed` is who the bot's member list has. `count` is Discord's own number: the same as the list by default, so `guild.chunked` is true whoever is missing."""
        self.members: dict[int, dict] = {}
        self.asked = 0
        self.error = None
        self.gate = None
        self.guild = add_guild(
            bot, guild_payload(guild_id, listed, [role_payload(STAFF_ROLE, MANAGE_SERVER)], count=count)
        )
        bot.answers[guild_id] = self

    async def member(self, user_id: int) -> dict:
        self.asked += 1
        found = self.members.get(user_id)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        if found is None:
            raise discord.NotFound(types.SimpleNamespace(status=404, reason="x"), {"code": 10007, "message": "x"})
        return found


def make_bot():
    member_lookup.forget()
    bot = live_bot()
    # Server ID to its Discord, asked through discord.py's own `Guild.fetch_member`.
    bot.answers = {}
    bot.http.get_member = lambda guild_id, user_id: bot.answers[guild_id].member(user_id)
    return bot


def website(bot, user_id: int = SAM) -> TestClient:
    headers, _ = sign_in(bot, user_id)
    return TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar(), headers=headers)


async def taken_away(listed: bool) -> None:
    """Each way a person loses the manager pages, once with them in the member list and once with a list they are missing from."""
    where = "in the member list" if listed else "missing from the member list"
    home = str(HOME)
    gone = {"guild_id": home, "user": user_payload(SAM)}
    no_role = {"guild_id": home, **member_payload(SAM)}
    timed_out = {
        "guild_id": home,
        **member_payload(SAM, STAFF_ROLE, timed_out_until="2999-01-01T00:00:00+00:00"),
    }
    no_permission = {"guild_id": home, "role": role_payload(STAFF_ROLE)}
    for what, name, data, expected in (
        ("their role was taken", "GUILD_MEMBER_UPDATE", no_role, 403),
        ("they were timed out", "GUILD_MEMBER_UPDATE", timed_out, 403),
        ("they left or were kicked", "GUILD_MEMBER_REMOVE", gone, 404),
        ("the role lost its permission", "GUILD_ROLE_UPDATE", no_permission, 403),
        ("the role was deleted", "GUILD_ROLE_DELETE", {"guild_id": home, "role_id": str(STAFF_ROLE)}, 403),
        ("the server has an outage", "GUILD_DELETE", {"id": home, "unavailable": True}, 503),
        ("WordCounter left the server", "GUILD_DELETE", {"id": home}, 404),
    ):
        bot = make_bot()
        there = Discord(bot, HOME, [member_payload(SAM, STAFF_ROLE)] if listed else [])
        there.members[SAM] = member_payload(SAM, STAFF_ROLE)
        async with website(bot) as client:
            before = (await client.get(SETTINGS)).status
            if name == "GUILD_MEMBER_REMOVE":
                del there.members[SAM]
            elif name == "GUILD_MEMBER_UPDATE":
                there.members[SAM] = {key: value for key, value in data.items() if key != "guild_id"}
            await event(bot, name, data)
            after = (await client.get(SETTINGS)).status
        check((before, after) == (200, expected), f"{where}: {what}, and the next request says so ({before}, {after})")


async def until_asked(place: Discord) -> None:
    async with asyncio.timeout(10):
        while not place.asked:
            await asyncio.sleep(0.005)


async def changed_while_asking() -> None:
    """Discord's answer was on its way when the event came: it is from before the change, so it is asked again."""
    bot = make_bot()
    there = Discord(bot, HOME)
    there.members[SAM] = member_payload(SAM, STAFF_ROLE)
    async with website(bot) as client:
        there.gate = asyncio.Event()
        asking = asyncio.create_task(client.get(SETTINGS))
        await until_asked(there)
        del there.members[SAM]
        await event(bot, "GUILD_MEMBER_REMOVE", {"guild_id": str(HOME), "user": user_payload(SAM)})
        there.gate.set()
        status = (await asking).status
    check(status == 404, f"someone kicked while Discord was answering isn't let in ({status})")


async def asked_once() -> None:
    bot = make_bot()
    home, away = Discord(bot, HOME), Discord(bot, AWAY, count=50)
    home.members[SAM] = member_payload(SAM, STAFF_ROLE)
    async with website(bot) as client:
        home.gate = asyncio.Event()
        pages = [asyncio.create_task(client.get(SETTINGS)) for _ in range(5)]
        await until_asked(home)
        await asyncio.sleep(0.1)
        home.gate.set()
        first = [(await page).status for page in pages]
        later = (await client.get(SETTINGS)).status
        check(
            first == [200] * 5 and later == 200,
            f"someone missing from a list that looks whole is still let in ({first}, {later})",
        )
        check(home.asked == 1, f"Discord is asked once for all of them ({home.asked})")
        nowhere = [(await client.get(f"/dashboard/{AWAY}")).status for _ in range(3)]
        check(nowhere == [404] * 3 and away.asked == 1, f"and once about a stranger ({nowhere}, {away.asked})")
        member_lookup.forget()
        home.error = discord.HTTPException(types.SimpleNamespace(status=500, reason="x"), "x")
        failed = (await client.get(SETTINGS)).status
        home.error = None
        back = (await client.get(SETTINGS)).status
        check((failed, back) == (503, 200), f"no answer is a 'try again' that is never kept ({failed}, {back})")
        # A new gateway session makes a new object for the server.
        again = Discord(bot, HOME)
        moved = (await client.get(SETTINGS)).status
        check(moved == 404 and again.asked == 1, f"an answer for the server's old object isn't used ({moved})")


async def the_list() -> None:
    """The server list, for someone Discord has to be asked about."""
    bot = make_bot()
    for guild_id, roles in ((1, (STAFF_ROLE,)), (2, ()), (3, None)):
        place = Discord(bot, guild_id, count=50)
        if roles is not None:
            place.members[SAM] = member_payload(SAM, *roles)
    whole, silent = Discord(bot, 4), Discord(bot, 5)
    whole.members[SAM] = silent.members[SAM] = member_payload(SAM, STAFF_ROLE)
    named: list[dict] = []
    bot.db.web_servers = lambda user_id: named

    async with website(bot) as client:

        async def shown() -> list[str]:
            page = await (await client.get("/dashboard")).text()
            return sorted(set(re.findall(r'href="/dashboard/(\d+)"', page)))

        listed = await shown()
        check(listed == ["1", "2"], f"servers with a partial member list are asked about, manager or not ({listed})")
        check(whole.asked == 0, "a server whose list looks whole isn't asked about without a reason")
        named += [{"id": gid, "name": f"Server {gid}", "icon_url": None} for gid in (3, 4)]
        listed = await shown()
        check(listed == ["1", "2", "4"], f"one the login named is, however whole its list looks ({listed})")
        named.append({"id": 5, "name": "Server 5", "icon_url": None})
        silent.gate = asyncio.Event()
        with mock.patch.object(wc_web.dashboard, "LIST_LOOKUP_SECONDS", 0.2):
            listed = await shown()
        check(listed == ["1", "2", "4", "5"], f"and one Discord doesn't answer about in time stays listed ({listed})")
        member_lookup.forget()
        silent.gate = None
        silent.asked = whole.asked = 0
        with mock.patch.object(wc_web.dashboard, "LIST_LOOKUPS", 1):
            listed = await shown()
        asked = sum(place.asked for place in bot.answers.values())
        check("5" in listed and whole.asked + silent.asked <= 1, f"one visit asks about a few at most ({asked})")


async def closed_page() -> None:
    """Someone who closes the page while Discord is asked doesn't end the wait for anyone else."""
    bot = make_bot()
    place = Discord(bot, HOME)
    place.members[SAM] = member_payload(SAM, STAFF_ROLE)
    place.gate = asyncio.Event()
    leaving, staying = (asyncio.create_task(member_lookup.find_member(place.guild, SAM)) for _ in range(2))
    await until_asked(place)
    leaving.cancel()
    await asyncio.gather(leaving, return_exceptions=True)
    place.gate.set()
    (found,) = await asyncio.gather(staying, return_exceptions=True)
    check(
        getattr(found, "id", None) == SAM and leaving.cancelled() and place.asked == 1,
        f"one closed page doesn't end the lookup another waits for ({found!r}, asked {place.asked})",
    )


async def kept_in_bounds() -> None:
    """What is kept is limited, ends by itself, and goes with a person's or a server's data."""
    bot = make_bot()
    place = Discord(bot, HOME)
    place.members = {n: member_payload(n) for n in range(100, 110)}
    with mock.patch.object(member_lookup, "KEPT_LIMIT", 3):
        for n in (100, 101, 102, 100, 103):
            await member_lookup.find_member(place.guild, n)
    kept = [user_id for _, user_id in member_lookup._kept]
    check(kept == [102, 100, 103], f"past the limit the answer used longest ago goes ({kept})")
    await stored_data.forget_in_memory(bot, 100, "user")
    check((HOME, 100) not in member_lookup._kept, "deleting someone's data drops what is kept about them")
    await stored_data.forget_in_memory(bot, HOME, "server")
    check(not member_lookup._kept, "and deleting a server's drops all of it")
    now = member_lookup.time.monotonic()
    with mock.patch.object(member_lookup.time, "monotonic", lambda: now):
        await member_lookup.find_member(place.guild, 100)
    asked = place.asked
    with mock.patch.object(member_lookup.time, "monotonic", lambda: now + member_lookup.FOUND_SECONDS):
        await member_lookup.find_member(place.guild, 100)
    check(asked + 1 == place.asked, "a found member is asked about again after a few seconds")
    member_lookup.forget()
    listening = {name: len(found) for name, found in bot.extra_events.items()}
    async with website(bot):
        check(len(bot.extra_events) > len(listening), "the website listens for changes while it runs")
    left = {name: len(found) for name, found in bot.extra_events.items() if found}
    check(left == listening, f"and leaves nothing listening when it stops ({left})")


async def main() -> None:
    await taken_away(listed=True)
    await taken_away(listed=False)
    await changed_while_asking()
    await asked_once()
    await the_list()
    await closed_page()
    await kept_in_bounds()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
