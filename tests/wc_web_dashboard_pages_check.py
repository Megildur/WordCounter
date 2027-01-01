"""Checks for a server's dashboard pages on the real website, with a real discord.py server that never connects and WordCounter's database on SQLite: where a login leads after a form that was sent signed out, what the settings page asks before it clears a whole list, and what the site says when the database stops answering."""

import asyncio
import contextlib
import logging
import os
import re
import sys
import types
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer
from asyncmy import errors as mysql_errors

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from live_site import (
    MANAGE_SERVER,
    add_guild,
    guild_payload,
    live_bot,
    member_payload,
    role_payload,
    sign_in,
    user_payload,
)  # noqa: E402
from wc_sqlite_db import Block, SqliteSession  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils import mysql  # noqa: E402
from web import core, dashboard  # noqa: E402

FAILS = []
MANAGER, GUILD = 42, 1
ONE, TWO, GONE = 101, 102, 199


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def server() -> dict:
    payload = guild_payload(GUILD, [member_payload(MANAGER, 11)], [role_payload(11, MANAGE_SERVER)])
    payload["roles"][0]["permissions"] = str(discord.Permissions(view_channel=True).value)
    payload["channels"].append({**payload["channels"][0], "id": str(TWO), "name": "memes", "position": 1})
    return payload


class Site:
    """The website, asked as the server's manager."""

    def __init__(self, bot, client):
        self.bot, self.db, self.client = bot, bot.db, client
        self.headers, self.token = sign_in(bot, MANAGER)

    async def get(self, path: str):
        page = await self.client.get(f"/dashboard/{GUILD}{path}", headers=self.headers, allow_redirects=False)
        return page.status, await page.text()

    async def send(self, path: str, **fields):
        """Sends a form as a browser without the script does, and returns (status, the ?msg= code, the body)."""
        sent = await self.client.post(
            f"/dashboard/{GUILD}{path}",
            headers=self.headers,
            data={"csrf": self.token, **fields},
            allow_redirects=False,
        )
        code = parse_qs(urlsplit(sent.headers.get("Location", "")).query).get("msg", [""])[0]
        return sent.status, code, await sent.text()

    async def script(self, path: str, **fields):
        """Sends a form as the dashboard's script does, and returns (status, the JSON)."""
        headers = {**self.headers, "Accept": "application/json", "X-CSRF-Token": self.token}
        sent = await self.client.post(f"/dashboard/{GUILD}{path}", headers=headers, data=fields, allow_redirects=False)
        return sent.status, await sent.json()

    async def lists(self) -> tuple[set[int], set[int]]:
        return await self.db.get_guild_tracking_config(GUILD)


@contextlib.asynccontextmanager
async def site(payload: dict | None = None):
    bot = live_bot(payload or server())
    with (
        mock.patch.object(dashboard, "REQUESTS", core.RateLimit(10_000, 30.0)),
        mock.patch.object(core, "USER_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
        mock.patch.object(core, "GUILD_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
        mock.patch.object(core, "PAGE_LIMIT", core.RateLimit(10_000, 60.0)),
    ):
        async with TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:
            yield Site(bot, client)


async def signed_out_forms() -> None:
    async with site() as s:
        for method, path, back in (
            (
                "GET",
                "/dashboard/1/leaderboard?metric=messages&force=1",
                "/dashboard/1/leaderboard?metric=messages&force=1",
            ),
            ("POST", "/dashboard/1/settings?reset_channel=5", "/dashboard/1/settings?reset_channel=5&msg=expired_form"),
        ):
            answer = await s.client.request(method, path, allow_redirects=False)
            asked = parse_qs(urlsplit(answer.headers.get("Location", "")).query)
            check(asked == {"next": [back]}, f"a signed-out {method} {path} comes back to {back} ({asked})")
        # No form may lead a login to an address that takes nothing but forms, which is a 405.
        routes = [
            route
            for route in s.client.app.router.routes()
            if route.method == "POST" and (route.resource.canonical or "").startswith("/dashboard/{guild_id}")
        ]
        check(len(routes) > 5, f"the forms' addresses are found ({len(routes)})")
        pages = {route.resource.canonical for route in s.client.app.router.routes() if route.method == "GET"}
        apart = {
            route.resource.canonical
            for route in routes
            if route.resource.canonical in pages and not any(other.method == "GET" for other in route.resource)
        }
        check(not apart, f"a page and its forms are one address to aiohttp ({apart})")
        for route in routes:
            path = route.resource.canonical.replace("{guild_id}", "1").replace("{member_id}", "42")
            if "{" in path:
                continue
            sent = await s.client.post(path, allow_redirects=False)
            back = parse_qs(urlsplit(sent.headers["Location"]).query)["next"][0]
            page = await s.client.get(back, headers=s.headers, allow_redirects=False)
            check(page.status == 200, f"a login after a form to {path} opens {back} ({page.status})")


async def whole_lists() -> None:
    """Clearing the tracked channels or the keywords in one press needs a yes, by what the database holds then."""
    async with site() as s:
        await s.db.add_watched_channels(GUILD, [ONE, TWO])
        _, page = await s.get("/settings")
        check(
            'id="mode-confirm"' in page and "last-channel-confirm" not in page,
            "two picked channels: a box for whole server only",
        )
        _, code, _ = await s.send("/settings", action="mode", mode="whole")
        check(
            (code, await s.lists()) == ("confirm_whole", ({ONE, TWO}, set())),
            f"whole server without a yes keeps the picked channels ({code})",
        )
        _, code, _ = await s.send("/settings", action="remove_channel", list="tracked", channel=str(TWO))
        check(
            (code, await s.lists()) == ("channels_saved", ({ONE}, set())),
            f"taking one of two off needs no yes ({code})",
        )
        _, page = await s.get("/settings")
        check("last-channel-confirm" in page, "the last picked channel has a box to tick")
        _, code, _ = await s.send("/settings", action="remove_channel", list="tracked", channel=str(ONE))
        check(
            (code, await s.lists()) == ("confirm_last_channel", ({ONE}, set())),
            f"the last one stays without a yes ({code})",
        )
        _, code, _ = await s.send("/settings", action="remove_channel", list="tracked", channel=str(ONE), confirm="yes")
        check(
            (code, await s.lists()) == ("tracking_off", (set(), set())),
            f"with a yes it goes, and the answer says tracking is off ({code})",
        )
        _, code, _ = await s.send("/settings", action="mode", mode="specific")
        check(code == "mode_specific", f"specific channels with none picked says nothing is counted ({code})")
        _, code, _ = await s.send("/settings", action="mode", mode="whole")
        check(
            (code, await s.lists()) == ("mode_saved", ({1}, set())),
            f"nothing picked: the whole server needs no yes ({code})",
        )
        _, code, _ = await s.send("/settings", action="mode", mode="specific")
        check(
            (code, await s.lists()) == ("mode_specific", (set(), set())),
            f"leaving the whole server says so too ({code})",
        )
        await s.db.add_watched_channels(GUILD, [ONE])
        _, code, _ = await s.send("/settings", action="mode", mode="specific")
        check(code == "mode_saved", f"specific channels again, with one picked, is just saved ({code})")
        _, code, _ = await s.send("/settings", action="mode", mode="whole", confirm="yes")
        check(
            (code, await s.lists()) == ("mode_saved", ({1}, set())), f"whole server with a yes replaces them ({code})"
        )

        # Two presses at once: the look and the write are one step, so neither goes by a list the other has changed.
        await s.db.switch_to_specific_mode(GUILD)
        await s.db.add_watched_channels(GUILD, [ONE, TWO])
        codes = await asyncio.gather(
            *(s.send("/settings", action="remove_channel", list="tracked", channel=str(cid)) for cid in (ONE, TWO))
        )
        left, _ = await s.lists()
        check(
            len(left) == 1 and sorted(code for _, code, _ in codes) == ["channels_saved", "confirm_last_channel"],
            f"two channels taken off at once: one stays ({left}, {[c[1] for c in codes]})",
        )

        await s.db.replace_keywords(GUILD, ["pog", "kek"])
        _, page = await s.get("/settings")
        check('id="keywords-confirm"' in page, "a keyword list has a box for removing all of it")
        for text in ("", " , \r\n", "x" * 300):
            _, code, _ = await s.send("/settings", action="keywords", keywords=text, seen="kek, pog")
            check(
                (code, sorted(await s.db.get_keywords(GUILD))) == ("confirm_no_keywords", ["kek", "pog"]),
                f"{text[:5]!r} as the whole list needs a yes ({code})",
            )
        _, code, _ = await s.send("/settings", action="keywords", keywords="wow", seen="kek, pog")
        check(
            (code, await s.db.get_keywords(GUILD)) == ("keywords_saved", ["wow"]),
            f"another list in its place needs none ({code})",
        )
        _, code, _ = await s.send("/settings", action="keywords", keywords="", seen="wow", confirm="yes")
        check(
            (code, await s.db.get_keywords(GUILD)) == ("keywords_saved", []), f"with a yes the list is emptied ({code})"
        )
        _, code, _ = await s.send("/settings", action="keywords", keywords="", seen="")
        check(code == "keywords_saved", f"an empty list saved again needs none ({code})")


async def channel_answers() -> None:
    """A change that did nothing, or only part of what was asked, isn't called saved."""
    async with site() as s:
        await s.db.add_watched_channels(GUILD, [ONE, TWO])
        for channel in (GONE, 1):
            _, code, _ = await s.send("/settings", action="remove_channel", list="tracked", channel=str(channel))
            check(
                (code, await s.lists()) == ("channel_unlisted", ({ONE, TWO}, set())),
                f"{channel} isn't on the list ({code})",
            )
        await s.db.remove_watched_channels(GUILD, [TWO])
        _, code, _ = await s.send(
            "/settings", action="add_channels", list="tracked", channel=[str(TWO), str(TWO), str(GONE)]
        )
        check(
            (code, await s.lists()) == ("channels_saved_some", ({ONE, TWO}, set())),
            f"a gone channel among the ticked ones is told ({code})",
        )
        _, code, _ = await s.send("/settings", action="add_channels", list="tracked", channel=str(GONE))
        check(code == "channels_unusable", f"only a gone one is told too ({code})")
        _, code, _ = await s.send("/settings", action="add_channels", list="tracked")
        check(code == "nothing_selected", f"nothing ticked is something else ({code})")

        # A reset of a channel that went away since the page loaded, on both pages that have one.
        for path in ("/resets", f"/members/{MANAGER}"):
            action = "reset_channel" if path == "/resets" else "reset_member"
            status, code, _ = await s.send(path, action=action, channel=str(GONE), confirm="yes")
            check((status, code) == (302, "channels_unusable"), f"{path} says it is gone ({status}, {code})")
            status, said = await s.script(path, action=action, channel=str(GONE), confirm="yes")
            check(
                status == 422 and said["location"] == f"/dashboard/{GUILD}{path}" and said.get("reload") is True,
                f"and the script loads the page again, without that channel ({status}, {said})",
            )
        _, code, _ = await s.send("/resets", action="reset_channel", channel="", confirm="yes")
        check(code == "nothing_selected", f"no channel picked is something else ({code})")
        await s.db.clear_watched_channels(GUILD)
        await s.db.add_watched_channels(GUILD, [ONE])
        for fields, reload in (
            ({"action": "remove_channel", "list": "tracked", "channel": str(TWO)}, True),
            ({"action": "remove_channel", "list": "tracked", "channel": str(ONE)}, True),
            ({"action": "mode", "mode": "whole"}, True),
            ({"action": "add_channels", "list": "tracked"}, None),
            ({"action": "mode", "mode": "specific"}, None),
        ):
            _, said = await s.script("/settings", **fields)
            check(
                said.get("reload") is reload, f"{fields} {'loads the page again' if reload else 'leaves it'} ({said})"
            )


async def long_keywords() -> None:
    async with site() as s:
        lines = [f"word{n:04}" for n in range(1766)]
        text = "\r\n".join(lines)
        check(
            len(text) > 16_000 > len(text.replace("\r\n", "\n")),
            "the list fits a browser's 16,000 characters, not once it is sent",
        )
        _, code, _ = await s.send("/settings", action="keywords", keywords=text, seen="")
        check(
            code == "keywords_saved_some" and len(await s.db.get_keywords(GUILD)) == 500,
            f"line breaks count as one character ({code})",
        )
        long = "tooLong" + "y" * 16_000
        status, _, page = await s.send("/settings", action="keywords", keywords=long, seen="as opened")
        check(
            status == 400 and long in page and 'value="as opened"' in page and "over 16,000 characters" in page,
            f"a list that is too long comes back as it was typed ({status})",
        )
        status, said = await s.script("/settings", action="keywords", keywords=long, seen="")
        check(
            status == 422 and "over 16,000" in said["errors"].get("keywords", ""),
            f"the script gets it by its field ({status}, {said['message']})",
        )
        check(len(await s.db.get_keywords(GUILD)) == 500, "nothing of it was saved")


@contextlib.contextmanager
def no_log():
    logging.disable(logging.ERROR)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)


async def outages() -> None:
    """Every page and every form answers a database that is gone with a 503, and a form never says that nothing was saved."""
    lost = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")
    commit = SqliteSession.commit

    async def cut_off(self):
        await commit(self)
        raise mysql.LostCommit(2013, "Lost connection to MySQL server during query")

    async with site() as s:
        for path in (
            "",
            "/leaderboard",
            "/members",
            "/members/42",
            "/settings",
            "/resets",
            "/swearjar",
            "/keywords",
            "/count?what=words",
        ):
            for name in ("_config_kept", "_rules_kept", "_keywords_kept"):
                getattr(s.db, name, {}).clear()
            with no_log(), mock.patch.object(s.db, "ensure_connected", mock.AsyncMock(side_effect=lost)):
                status, page = await s.get(path)
            check(
                status == 503 and "database didn&#39;t answer" in page,
                f"{path or 'the first page'} is a 503 while the database is gone ({status})",
            )
        with no_log(), mock.patch.object(SqliteSession, "commit", cut_off):
            status, _, page = await s.send("/settings", action="add_channels", list="tracked", channel=str(ONE))
            check(
                status == 503 and "can&#39;t tell whether your change was saved" in page,
                f"a save whose answer was lost says so ({status})",
            )
            status, said = await s.script("/settings", action="add_channels", list="tracked", channel=str(TWO))
            check(
                status == 503 and "can't tell whether your change was saved" in said["message"],
                f"the script says so too ({status}, {said})",
            )
            status, _, page = await s.send("/settings", action="reset_server", what="stats", confirm="yes")
            check(status == 503 and "can&#39;t tell whether" in page, f"so does a reset ({status})")
        broken = mock.AsyncMock(side_effect=RuntimeError("a bug"))
        with no_log(), mock.patch.object(s.db, "dismiss_update_notice", broken):
            status, _, page = await s.send("/settings", action="dismiss_update_notice")
        check(
            status == 500 and "while saving" in page and "load this page" not in page,
            f"a bug in a save isn't called a page that didn't load ({status})",
        )


@contextlib.contextmanager
def database_blocks():
    """Counts the database blocks that are entered, each of which waits for a connection."""
    entered, enter = [], Block.__aenter__

    async def counted(self):
        entered.append(1)
        return await enter(self)

    with mock.patch.object(Block, "__aenter__", counted):
        yield entered


async def round_trips() -> None:
    async with site() as s:
        now = discord.utils.utcnow()
        s.bot.conn.executemany(
            "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)",
            [(GUILD, MANAGER, ONE, now.year, now.month, 1234, 56), (GUILD, 7, ONE, now.year, now.month, 1000, 4)],
        )
        s.bot.conn.commit()
        await s.db.replace_keywords(GUILD, ["zebra", "Apple", "mango"], [])
        pages = [f"/leaderboard?metric={metric}&channel={ONE}" for metric in ("words", "voice", "overall", "keywords")]
        asked = {"/settings": 0}
        for path in ("", "/members", f"/members/{MANAGER}", "/settings", "/resets", *pages):
            # Every message asks for the lists the server is counted by, so they are in memory already.
            await s.db.get_guild_tracking_config(GUILD)
            await s.db.get_keywords(GUILD)
            await s.db.get_rules(GUILD)
            with database_blocks() as entered:
                status, page = await s.get(path)
            check(
                status == 200 and len(entered) == asked.get(path, 1),
                f"{path or 'the first page'} asks the database once, or not at all ({status}, {len(entered)})",
            )
            if path in pages:
                check("2,234" in page and "60" in page, f"{path} has the channel's months, summed over its members")
        s.db.forget_kept()
        with database_blocks() as entered:
            status, page = await s.get("/settings")
        check(status == 200 and len(entered) == 1, f"/settings with nothing in memory asks once ({len(entered)})")
        check("Apple, mango, zebra" in page, "and lists the keywords in order")

        s.bot.conn.execute(
            "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'server', 1, 1, '{}')",
            (GUILD,),
        )
        s.bot.conn.commit()
        for path in ("/resets", f"/members/{MANAGER}"):
            _, page = await s.get(path)
            check("An interrupted analysis is saved" in page, f"{path} says why its resets are off")


async def member_list() -> None:
    names = ["zoe", "Bob", "bob", "ALICE", "Émile", *(f"m{number:03}" for number in range(60))]
    payload = server()
    for user_id, name in enumerate(names, start=500):
        entry = member_payload(user_id)
        entry["nick"] = name
        payload["members"].append(entry)
    async with site(payload) as s:
        members = [m for m in s.bot.get_guild(GUILD).members if not m.bot]
        whole = [m.display_name for m in sorted(members, key=lambda m: m.display_name.casefold())]
        for number in (1, 2, 3, 99):
            _, page = await s.get(f"/members?page={number}")
            shown = re.findall(rf'<a href="/dashboard/{GUILD}/members/\d+"><bdi>([^<]+)</bdi></a>', page)
            at = min(number, 3) - 1
            check(
                shown == whole[at * 25 : at * 25 + 25],
                f"page {number} of the members is its part of the list by name ({len(shown)}, {shown[:3]})",
            )
        s.bot.conn.executemany(
            "INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, ?)",
            [(GUILD, uid, uid) for uid in range(500, 565)],
        )
        s.bot.conn.commit()
        for path, kept in (
            ("/members?page=2", set()),
            ("/members?q=m0&page=2", {("q", "m0")}),
            ("/leaderboard?metric=words&page=2", {("metric", "words")}),
        ):
            _, page = await s.get(path)
            jump = next((form for form in forms(page) if 'name="page"' in form), "")
            hidden = set(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', jump))
            check(
                'method="get"' in jump and 'max="3"' in jump and 'value="2"' in jump and hidden == kept,
                f"{path} has a field to go to any page, which keeps what is shown ({hidden})",
            )
        _, page = await s.get("/members?q=zoe")
        check(not any('name="page"' in form for form in forms(page)), "a list of one page has none")


def people(page: str) -> list[str]:
    """The members a page's table lists, by ID, in order."""
    table = page.partition("<table")[2]
    return re.findall(rf'<a href="/dashboard/{GUILD}/members/(\d+)">', table)


LEFT, SPOKE, HERE, CACHED = 555, 556, 43, 900


async def seeded(s: Site) -> None:
    """Someone here and two people who left. LEFT has a count of everything, and SPOKE was only ever in voice."""
    await s.db.add_watched_channels(GUILD, [ONE])
    await s.db.add_keywords(GUILD, ["cat"])
    for table, rows in (
        ("server (guild_id, user_id, count)", [(LEFT, 90), (HERE, 50)]),
        ("message_user (guild_id, user_id, messages)", [(LEFT, 9), (HERE, 25)]),
        ("keyword_user (guild_id, user_id, keyword, count)", [(LEFT, "cat", 8), (HERE, "cat", 5)]),
        ("voice_users (guild_id, user_id, seconds)", [(HERE, 3600), (SPOKE, 7200)]),
        ("voice_channels (guild_id, user_id, channel_id, seconds)", [(HERE, ONE, 3600), (SPOKE, TWO, 7200)]),
        (
            "voice_monthly (guild_id, user_id, channel_id, year, month, seconds)",
            [(HERE, ONE, 2026, 11, 3600), (SPOKE, TWO, 2026, 12, 7200)],
        ),
        (
            "monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis)",
            [(HERE, ONE, 2026, 11, 50, 25, 0, 0), (HERE, ONE, 2026, 10, 7, 3, 0, 0)],
        ),
    ):
        marks = ", ".join("?" * (len(rows[0]) + 1))
        s.bot.conn.executemany(f"INSERT INTO {table} VALUES ({marks})", [(GUILD, *row) for row in rows])
    s.bot.conn.commit()


def discord_finds(found: dict):
    """Discord's answer about members: these ones, and nobody else."""

    async def fetch(self, user_id):
        if user_id not in found:
            raise discord.NotFound(mock.Mock(status=404, reason="Not Found"), "Unknown Member")
        return found[user_id]

    return mock.patch.object(discord.Guild, "fetch_member", fetch)


async def who_left() -> None:
    payload = server()
    payload["members"].append(member_payload(HERE))
    async with site(payload) as s:
        await seeded(s)
        for metric, everyone, staying in (
            ("words", [LEFT, HERE], [HERE]),
            ("overall", [SPOKE, HERE, LEFT], [HERE]),
            ("voice", [SPOKE, HERE], [HERE]),
            ("keywords", [LEFT, HERE], [HERE]),
        ):
            await s.db.save_settings(GUILD, {"include_left": True})
            _, page = await s.get(f"/leaderboard?metric={metric}")
            listed = people(page)
            check(listed == [str(uid) for uid in everyone], f"the {metric} leaderboard ranks who left too ({listed})")
            check("left the server aren't ranked" not in page, "and says nothing about them")
            await s.db.save_settings(GUILD, {"include_left": False})
            _, page = await s.get(f"/leaderboard?metric={metric}")
            check(
                people(page) == [str(uid) for uid in staying],
                f"and not in a server that hides them ({people(page)})",
            )
            check("left the server aren't ranked" in page, "which it says")
        await s.db.save_settings(GUILD, {"include_left": True})

        _, page = await s.get("/members?former=1")
        check(
            set(people(page)) == {str(LEFT), str(SPOKE)}, f"former members include one only in voice ({people(page)})"
        )
        with discord_finds({}):
            _, page = await s.get(f"/members?q={SPOKE}")
        check(people(page) == [str(SPOKE)], f"who is found by ID as well ({people(page)})")
        _, page = await s.get("/members?former=1&q=nobody")
        everyone = re.search(r'<a class="link" href="([^"]+)">Show everyone</a>', page)
        check(
            everyone is not None and everyone.group(1) == f"/dashboard/{GUILD}/members?former=1",
            f"everyone, from a search of former members, is every former member ({everyone and everyone.group(1)})",
        )


async def not_in_the_list() -> None:
    """A search by ID for someone in the server whom the bot's member list doesn't have."""
    payload = server()
    payload["member_count"] = 50
    async with site(payload) as s:
        guild = s.bot.get_guild(GUILD)
        member = discord.Member(data=member_payload(CACHED, name="faraway"), guild=guild, state=s.bot._connection)
        robot = member_payload(CACHED + 1, name="robot")
        robot["user"]["bot"] = True
        found = {CACHED: member, CACHED + 1: discord.Member(data=robot, guild=guild, state=s.bot._connection)}
        with discord_finds(found):
            _, page = await s.get(f"/members?q={CACHED}")
            check(people(page) == [str(CACHED)] and ">faraway</bdi></a>" in page, f"is found by it ({people(page)})")
            s.bot.conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 5)", (GUILD, CACHED))
            s.bot.conn.commit()
            _, page = await s.get(f"/members?q={CACHED}")
            check(">faraway</bdi></a>" in page and ">Former member<" not in page, "and isn't called a former one")
            await s.db.save_settings(GUILD, {"count_bots": False})
            _, page = await s.get(f"/members?q={CACHED + 1}")
            check(not people(page), "a bot isn't, where bots aren't counted")
            await s.db.save_settings(GUILD, {"count_bots": True})
            _, page = await s.get(f"/members?q={CACHED + 1}")
            check(people(page) == [str(CACHED + 1)], "and is where they are")
            _, page = await s.get("/members?q=77")
            check(not people(page) and "No members match" in page, "nobody is made up for an ID that isn't here")


async def voice_history() -> None:
    payload = server()
    payload["members"].append(member_payload(HERE))
    async with site(payload) as s:
        await seeded(s)
        for metric in ("words", "voice", "overall", "keywords"):
            _, page = await s.get(f"/leaderboard?metric={metric}&channel={ONE}")
            months = page.partition("Monthly history for")[2]
            rows = [re.findall(r">([^<>]+)</t[hd]>", row) for row in re.findall(r"<tr>.*?</tr>", months, re.S)[1:]]
            check(
                rows == [["November 2026", "50", "25", "0", "0", "1h 00m"], ["October 2026", "7", "3", "0", "0", "0s"]],
                f"the {metric} leaderboard's history has the voice time ({rows})",
            )
        _, page = await s.get(f"/leaderboard?metric=voice&channel={TWO}")
        check("December 2026" in page and "2h 00m" in page, "a channel with only voice time has a history")
        s.bot.conn.execute("DELETE FROM voice_monthly")
        s.bot.conn.commit()
        _, page = await s.get(f"/leaderboard?channel={ONE}")
        check(
            'class="num">Voice time</th>' not in page and "October 2026" in page,
            "one without any has no column for it",
        )
        await s.db.save_settings(GUILD, {"track_voice": False})
        _, page = await s.get(f"/leaderboard?metric=attachments&channel={TWO}")
        check("Counts show up here as soon as" in page, "an empty leaderboard says when it fills")
        s.bot.conn.execute("DELETE FROM voice_users")
        s.bot.conn.commit()
        _, page = await s.get("/leaderboard?metric=voice")
        check(
            "Counting voice time is turned off" in page and "Counts show up here as soon as" not in page,
            "or that what it ranks isn't counted",
        )


async def count_lookups() -> None:
    payload = server()
    payload["members"] += [member_payload(uid, name=f"m{uid}") for uid in (HERE, *range(1000, 1060))]
    async with site(payload) as s:
        await seeded(s)
        s.bot.conn.executemany(
            "INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 1)",
            [(GUILD, uid) for uid in range(1000, 1060)],
        )
        s.bot.conn.commit()

        def title(page: str) -> str:
            return re.sub("</?bdi>", "", re.search(r'id="result-title">(.*?)</h3>', page).group(1))

        _, page = await s.get(f"/count?what=words&member=m{HERE}&timeframe=all")
        check(f"m{HERE}" in title(page), f"a lookup of one member names them ({title(page)})")
        elsewhere = 123456789012345678
        s.bot._connection.store_user(user_payload(elsewhere, "stranger"))
        _, page = await s.get(f"/count?what=words&member={elsewhere}&timeframe=all")
        check(
            str(elsewhere) in title(page) and "stranger" not in page,
            f"and not someone who was never in this server ({title(page)})",
        )
        _, page = await s.get("/count?what=words&view=members&timeframe=all")
        listed = people(page)
        check(len(listed) == 50 and str(HERE) in listed, f"the members of a lookup lead to their pages ({len(listed)})")
        check("Top 50 of 62 members." in page, "and it says how many more there are")
        check("Tracking is off" not in page, "a server that tracks something isn't told it doesn't")
        await s.db.disable_server_tracking(GUILD)
        _, page = await s.get("/count?what=words&timeframe=all")
        check(
            "Tracking is off" in page and "result-title" in page, "with tracking off it says so, beside the old counts"
        )
        _, page = await s.get("/count?what=words&timeframe=all&scope=global")
        check("Tracking is off" not in page, "which doesn't matter for every server's")


def forms(page: str) -> list[str]:
    return re.findall(r"<form.*?</form>", page, re.S)


def action_form(page: str, action: str) -> str:
    return next((form for form in forms(page) if f'name="action" value="{action}"' in form), "")


async def shell() -> None:
    async with site() as s:
        name = s.bot.get_guild(GUILD).name
        await s.db.add_watched_channels(GUILD, [ONE])
        for path, title, current in (
            ("", "Your stats", "Your stats"),
            ("/leaderboard", "Leaderboard", "Leaderboard"),
            ("/members", "Members", "Members"),
            (f"/members/{MANAGER}", None, "Members"),
            ("/settings", "Tracking &amp; channels", "Tracking &amp; channels"),
            ("/resets", "Data &amp; resets", "Data &amp; resets"),
        ):
            status, page = await s.get(path)
            title = title or dashboard.person(s.bot.get_guild(GUILD), MANAGER)["name"]
            check(
                status == 200 and f"<title>{title}, {name}, WordCounter</title>" in page,
                f"{path or 'the first page'} has a title of its own ({status}, {re.findall('<title>.*?</title>', page)})",
            )
            marked = re.findall(r'<a [^>]*aria-current="page"[^>]*>([^<]+)</a>', page.split('id="side-nav"')[-1])
            check(marked == [current], f"and its place in the menu is marked ({marked})")
            crumbs = re.search(r'<nav class="eyebrow" aria-label="Breadcrumb">.*?</nav>', page, re.S)
            crumbs = crumbs.group(0) if crumbs else ""
            check(
                (f'href="/dashboard/{GUILD}"' in crumbs) == bool(path)
                and (f'href="/dashboard/{GUILD}/members"' in crumbs) == path.startswith("/members/"),
                f"and the path above its title leads back ({re.findall('href=.([^ >]+).>', crumbs)})",
            )
        _, page = await s.get("/members")
        check(re.search(r"<h2[^>]*>Members</h2>", page) is not None, "the members page has a heading")
        _, page = await s.get("/members?former=1")
        check(re.search(r"<h2[^>]*>Former members</h2>", page) is not None, "and so has the list of former members")
        _, page = await s.get("/leaderboard?metric=keywords")
        check(
            f'href="/dashboard/{GUILD}/keywords"' in page.split('class="empty"')[1],
            "an empty keyword leaderboard leads to the keywords",
        )

        # What is typed in one form of the settings page has to outlive a save of another one, which the script does for the forms that have a name.
        _, page = await s.get("/settings")
        for action, tracked in (("mode", "mode"), ("add_channels", "tracked channels"), ("keywords", "keywords")):
            check(
                f'data-track="{tracked}"' in action_form(page, action),
                f"changes to the {action} form are kept track of",
            )
        check(
            re.search(r'name="seen" [^>]*data-as-typed="keywords"', action_form(page, "keywords")) is not None,
            "the list the keywords were typed over goes with them",
        )
        check(
            f'href="/dashboard/{GUILD}/keywords"' in page.split('id="keywords-title"')[1],
            "the keywords lead to their rules",
        )

        # Everything that deletes is on a page of its own, where no unsaved-changes bar may send it.
        _, resets = await s.get("/resets")
        _, member = await s.get(f"/members/{MANAGER}")
        deleting = ("reset_channel", "reanalyze_all", "tracking_off", "reset_server")
        check(
            all(action_form(resets, action) and not action_form(page, action) for action in deleting),
            "the resets are on their own page",
        )
        check("data-track" not in resets + member, "and the unsaved-changes bar never sends one")
        for shown, action, first in (
            (resets, "reset_channel", "Pick a channel"),
            (member, "reset_member", "Every channel"),
        ):
            form = action_form(shown, action)
            check(
                re.search(
                    rf'<select [^>]*name="channel".*?<option value="">{first}</option>.*?value="{ONE}"', form, re.S
                )
                is not None,
                f"{action} picks its channel in a menu of the form",
            )
            check(
                "<select" in form
                and ("required" in form.split("<select")[1].split(">")[0]) == (action == "reset_channel"),
                "which has to be used only where nothing else is meant",
            )
        wipe = action_form(resets, "reset_server")
        check(
            wipe.count("<button") == 1
            and set(re.findall(r'type="radio" name="what" value="(\w+)" required', wipe)) == {"stats", "jar", "both"},
            "what a reset of everything deletes is picked before its one button, so Enter can't pick it",
        )

        for path in ("/resets", "/settings"):
            for fields in (
                {"action": "reset_channel", "channel": str(ONE)},
                {"action": "reanalyze_all"},
                {"action": "tracking_off"},
                {"action": "reset_server", "what": "stats"},
            ):
                sent, said = await s.script(path, **fields)
                check(
                    sent == 422 and said["location"] == f"/dashboard/{GUILD}/resets",
                    f"{fields['action']} sent to {path} without its yes changes nothing and shows the resets ({sent}, {said['location']})",
                )
        sent, said = await s.script("/resets", action="reset_channel", channel=str(ONE), confirm="yes")
        check(
            sent == 200 and said["location"] == f"/dashboard/{GUILD}/resets",
            f"one that worked does too ({sent}, {said})",
        )
        sent, said = await s.script("/settings", action="keywords", keywords="cat", seen="")
        check(said["location"] == f"/dashboard/{GUILD}/settings", f"a setting stays on the settings page ({said})")


async def what_resets_take() -> None:
    """Each reset clears what its form says and nothing else, and none of them runs beside an analysis."""

    async def fill(s: Site) -> None:
        for table in ("server", "counters", "swears_users"):
            s.bot.conn.execute(f"DELETE FROM {table}")
        for sql, rows in (
            ("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, ?)", [(GUILD, HERE, 30)]),
            (
                "INSERT INTO counters (guild_id, user_id, channel_id, count) VALUES (?, ?, ?, ?)",
                [(GUILD, HERE, ONE, 10), (GUILD, HERE, TWO, 20)],
            ),
            ("INSERT INTO swears_users (guild_id, user_id, count) VALUES (?, ?, ?)", [(GUILD, HERE, 4)]),
        ):
            s.bot.conn.executemany(sql, rows)
        s.bot.conn.commit()
        await s.db.add_watched_channels(GUILD, [ONE])

    async def left(s: Site) -> tuple[int, int, set[int]]:
        """(words, swears, tracked channels)"""
        sums = [
            s.bot.conn.execute(f"SELECT COALESCE(SUM(count), 0) FROM {table}").fetchone()[0]
            for table in ("server", "swears_users")
        ]
        return *sums, (await s.lists())[0]

    payload = server()
    payload["members"].append(member_payload(HERE))
    async with site(payload) as s:
        for fields, told, kept in (
            ({"action": "reset_channel", "channel": str(TWO)}, "counts_reset", (10, 4, {ONE})),
            ({"action": "reset_server", "what": "stats"}, "reset_stats", (0, 4, set())),
            ({"action": "reset_server", "what": "jar"}, "reset_jar", (30, 0, {ONE})),
            ({"action": "reset_server", "what": "both"}, "reset_both", (0, 0, set())),
            ({"action": "reset_server", "what": "everything"}, "bad_reset", (30, 4, {ONE})),
            ({"action": "reset_server"}, "bad_reset", (30, 4, {ONE})),
            ({"action": "tracking_off"}, "tracking_off", (30, 4, set())),
            ({"action": "reanalyze_all"}, "reanalysis_ready", None),
        ):
            await fill(s)
            _, code, _ = await s.send("/resets", **fields)
            unasked = await left(s)
            check(
                code == ("confirm_needed" if told != "bad_reset" else told) and unasked == (30, 4, {ONE}),
                f"{fields} without its yes changes nothing ({code}, {unasked})",
            )
            _, code, _ = await s.send("/resets", **fields, confirm="yes")
            now = await left(s)
            check(code == told and kept in (None, now), f"{fields} takes what it says ({code}, {now})")

        busy = types.SimpleNamespace(running_guilds={GUILD})
        with mock.patch.object(s.bot, "get_cog", lambda name: busy if name == "AnalyzeChat" else None):
            for fields in (
                {"action": "reset_channel", "channel": str(TWO)},
                {"action": "reset_server", "what": "both"},
                {"action": "reanalyze_all"},
                {"action": "tracking_off"},
            ):
                await fill(s)
                _, code, _ = await s.send("/resets", **fields, confirm="yes")
                now = await left(s)
                check(
                    code == "busy" and now == (30, 4, {ONE}), f"{fields} waits for a running analysis ({code}, {now})"
                )
            for action in ("reset_member", "reanalyze_member", "reset_jar"):
                _, code, _ = await s.send(f"/members/{HERE}", action=action, confirm="yes")
                check(code == "busy" and await left(s) == (30, 4, {ONE}), f"so does {action} of a member ({code})")
        s.bot.conn.execute(
            "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'server', 1, 1.0, '{}')",
            (GUILD,),
        )
        s.bot.conn.commit()
        for fields, told in (
            ({"action": "reset_channel", "channel": str(TWO)}, "analysis_saved"),
            ({"action": "reanalyze_all"}, "analysis_saved"),
            ({"action": "tracking_off"}, "tracking_off"),
            ({"action": "reset_server", "what": "both"}, "reset_both"),
        ):
            await fill(s)
            _, code, _ = await s.send("/resets", **fields, confirm="yes")
            check(code == told, f"with an interrupted analysis saved, {fields} is {told} ({code})")
        check(
            s.bot.conn.execute("SELECT COUNT(*) FROM analysis_runs").fetchone()[0] == 0,
            "a reset of the server takes the interrupted analysis with it",
        )


async def who_has_a_page() -> None:
    """A member page is only for someone in the server or with something counted in it, so an address never says who else WordCounter knows."""
    banned, stranger = 66, 77
    payload = server()
    payload["members"] += [member_payload(HERE), member_payload(banned)]
    other = guild_payload(2, [member_payload(stranger, name="stranger")])
    async with site(payload) as s:
        add_guild(s.bot, other)
        await seeded(s)
        s.bot.blacklisted.add(banned)
        with discord_finds({}):
            for uid, wanted in ((HERE, 200), (LEFT, 200), (0, 404), (banned, 404), (stranger, 404), (10**18, 404)):
                status, page = await s.get(f"/members/{uid}")
                check(status == wanted and ">stranger" not in page, f"/members/{uid} is a {wanted} ({status})")
            for uid in (0, banned):
                status, _, _ = await s.send(f"/members/{uid}", action="reset_member", confirm="yes")
                check(status == 404, f"and so is a reset of {uid} ({status})")
        _, page = await s.get("/members")
        check(str(banned) not in people(page), "a banned member isn't listed")

        # Before Discord's first answer the bot doesn't know itself yet.
        with mock.patch.object(s.bot._connection, "user", None):
            status, page = await s.get("/members")
            check(status == 200 and str(HERE) in people(page), f"the list works before the bot knows itself ({status})")

        s.bot.conn.execute("INSERT INTO swears_users (guild_id, user_id, count) VALUES (?, ?, 4)", (GUILD, HERE))
        s.bot.conn.commit()
        _, page = await s.get("/leaderboard?metric=swears")
        check(people(page) == [str(HERE)], f"the swears have a leaderboard ({people(page)})")
        await s.db.add_keywords(GUILD, ["dog"])
        await s.db.remove_keywords(GUILD, ["cat"])
        s.bot.conn.executemany(
            "INSERT OR REPLACE INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, ?, 3)",
            [(GUILD, HERE, "cat"), (GUILD, HERE, "dog")],
        )
        s.bot.conn.commit()
        _, page = await s.get("/leaderboard?metric=keywords")
        ranked = re.findall(r'<h3 id="kw-\d+" class="cmd__name"><bdi>([^<]+)</bdi></h3>', page)
        check(ranked == ["dog"], f"a keyword that is off the list isn't ranked ({ranked})")


async def server_list() -> None:
    async with site() as s:
        add_guild(s.bot, guild_payload(3, [member_payload(MANAGER)]))
        add_guild(s.bot, guild_payload(4, []))
        add_guild(s.bot, guild_payload(5, [member_payload(MANAGER)]))
        s.bot.blacklisted |= {5, 9}
        logged_in = [{"id": gid, "name": f"Listed {gid}", "icon_url": None} for gid in (GUILD, 8, 9)]
        for listed, invited in ((logged_in, ["8"]), (None, [])):
            with mock.patch.object(s.db, "web_servers", lambda _uid, listed=listed: listed):
                page = await (await s.client.get("/dashboard", headers=s.headers)).text()
            opens = set(re.findall(r'href="/dashboard/(\d+)"', page))
            check(opens == {str(GUILD), "3"}, f"the servers they share with the bot are listed ({opens})")
            offers = re.findall(r"guild_id=(\d+)", page)
            check(offers == invited, f"and the ones it can be added to ({offers})")
        check("Listed" not in page, "none of which are known without the login's list")


async def main() -> None:
    for part in (
        what_resets_take,
        who_has_a_page,
        server_list,
        signed_out_forms,
        whole_lists,
        channel_answers,
        long_keywords,
        outages,
        round_trips,
        member_list,
        who_left,
        not_in_the_list,
        voice_history,
        count_lookups,
        shell,
    ):
        print(f"-- {part.__name__}")
        await part()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"{len(FAILS)} failed" if FAILS else "All checks passed")
    sys.exit(1 if FAILS else 0)
