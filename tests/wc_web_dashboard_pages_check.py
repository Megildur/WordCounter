"""Checks for a server's dashboard pages on the real website, with a real discord.py server that never connects and WordCounter's database on SQLite: where a login leads after a form that was sent signed out, what the settings page asks before it clears a whole list, and what the site says when the database stops answering."""

import asyncio
import contextlib
import logging
import os
import re
import sys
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

from live_site import MANAGE_SERVER, guild_payload, live_bot, member_payload, role_payload, sign_in  # noqa: E402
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
        for path in ("", "/members", f"/members/{MANAGER}", "/settings", *pages):
            # Every message asks for the lists the server is counted by, so they are in memory already.
            await s.db.get_guild_tracking_config(GUILD)
            await s.db.get_keywords(GUILD)
            await s.db.get_rules(GUILD)
            with database_blocks() as entered:
                status, page = await s.get(path)
            check(
                status == 200 and len(entered) == 1,
                f"{path or 'the first page'} asks the database once ({status}, {len(entered)})",
            )
            if path in pages:
                check("2,234" in page and "60" in page, f"{path} has the channel's months, summed over its members")
        s.db.forget_kept()
        with database_blocks() as entered:
            status, page = await s.get("/settings")
        check(status == 200 and len(entered) == 2, f"/settings with nothing in memory asks twice ({len(entered)})")
        check("Apple, mango, zebra" in page, "and lists the keywords in order")

        s.bot.conn.execute(
            "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'server', 1, 1, '{}')",
            (GUILD,),
        )
        s.bot.conn.commit()
        for path in ("/settings", f"/members/{MANAGER}"):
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
            shown = re.findall(rf'<a href="/dashboard/{GUILD}/members/\d+">([^<]+)</a>', page)
            at = min(number, 3) - 1
            check(
                shown == whole[at * 25 : at * 25 + 25],
                f"page {number} of the members is its part of the list by name ({len(shown)}, {shown[:3]})",
            )


async def main() -> None:
    for part in (
        signed_out_forms,
        whole_lists,
        channel_answers,
        long_keywords,
        outages,
        round_trips,
        member_list,
    ):
        print(f"-- {part.__name__}")
        await part()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"{len(FAILS)} failed" if FAILS else "All checks passed")
    sys.exit(1 if FAILS else 0)
