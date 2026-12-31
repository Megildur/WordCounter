"""Checks for the forms of a server's Rules, Keywords, Quick setups and Count lookup pages on the real website, with a real discord.py server that never connects and WordCounter's database on SQLite: who and what may be put in their lists, how members are looked up, and what a page says when it comes back with a problem.

Run from the repo root: python tests/wc_web_rules_forms_check.py [part ...]
"""

import asyncio
import contextlib
import os
import re
import sys
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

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
)  # noqa: E402

import web as wc_web  # noqa: E402
from web import core, dashboard  # noqa: E402

FAILS = []
MANAGER, GUILD = 42, 1
ONE, TWO, FUN = 101, 102, 200
BOTS, MODS = 12, 13
# IDs as long as Discord's own: the forms take nothing shorter for one.
SAM, NICKED, HELPER, STRANGER = (10**17 + n for n in range(1, 5))


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def channel(channel_id: int, name: str, kind: int = 0, parent: int | None = None, deny: int = 0) -> dict:
    """A channel as Discord sends it, with `deny` taken from everyone in it."""
    return {
        "id": str(channel_id),
        "guild_id": str(GUILD),
        "type": kind,
        "name": name,
        "position": channel_id,
        "parent_id": str(parent) if parent else None,
        "permission_overwrites": [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(deny)}] if deny else [],
        "flags": 0,
    }


def server() -> dict:
    # Someone whose nickname is another member's username comes first, as they can in any server.
    nicked = {**member_payload(NICKED, name="nicked"), "nick": "sam"}
    sam = {**member_payload(SAM, name="sam"), "nick": "Big Sam"}
    helper = member_payload(HELPER, name="helper")
    helper["user"] |= {"discriminator": "1234", "bot": True}
    roles = [role_payload(11, MANAGE_SERVER), role_payload(BOTS), role_payload(MODS)]
    payload = guild_payload(GUILD, [member_payload(MANAGER, 11), nicked, sam, helper], roles)
    payload["roles"][0]["permissions"] = str(discord.Permissions(view_channel=True, send_messages=True).value)
    payload["channels"] = [channel(ONE, "general"), channel(TWO, "memes", parent=FUN), channel(FUN, "Fun", 4)]
    return payload


class Site:
    """The website, asked as the server's manager."""

    def __init__(self, bot, client):
        self.bot, self.db, self.client = bot, bot.db, client
        self.guild = bot.get_guild(GUILD)
        self.headers, self.token = sign_in(bot, MANAGER)

    async def get(self, path: str) -> str:
        page = await self.client.get(f"/dashboard/{GUILD}{path}", headers=self.headers, allow_redirects=False)
        return await page.text()

    async def send(self, path: str, fields):
        """Sends a form as a browser without the script does, and returns (status, the ?msg= code, the body)."""
        fields = [("csrf", self.token), *(fields.items() if isinstance(fields, dict) else fields)]
        sent = await self.client.post(
            f"/dashboard/{GUILD}{path}", headers=self.headers, data=fields, allow_redirects=False
        )
        code = parse_qs(urlsplit(sent.headers.get("Location", "")).query).get("msg", [""])[0]
        return sent.status, code, await sent.text()

    async def script(self, path: str, fields) -> dict:
        """Sends a form as the dashboard's script does, and returns the JSON."""
        headers = {**self.headers, "Accept": "application/json", "X-CSRF-Token": self.token}
        sent = await self.client.post(f"/dashboard/{GUILD}{path}", headers=headers, data=fields, allow_redirects=False)
        return await sent.json()

    async def settings(self):
        return (await self.db.get_rules(GUILD)).settings

    async def rule(self, keyword: str = "bruh"):
        return (await self.db.get_rules(GUILD)).keyword(keyword)


@contextlib.asynccontextmanager
async def site():
    bot = live_bot(server())
    with (
        mock.patch.object(dashboard, "REQUESTS", core.RateLimit(10_000, 30.0)),
        mock.patch.object(core, "USER_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
        mock.patch.object(core, "GUILD_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
        mock.patch.object(core, "PAGE_LIMIT", core.RateLimit(10_000, 60.0)),
    ):
        async with TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:
            yield Site(bot, client)


# What a page sends for each: the switches of "Who & where" left on, and a keyword's rule as it is made.
WHO = {"count_threads": "1", "count_forums": "1", "count_voice_chats": "1"}
RULE = {
    "action": "rule",
    "keyword": "bruh",
    "match_mode": "word",
    "channel_mode": "server",
    "people_mode": "everyone",
    "alert_mode": "off",
    "alert_step": "100",
    "alert_cooldown": "60",
    "alert_channel": "",
    "alert_reaction": "",
}
IGNORING = {**RULE, "people_mode": "ignore"}


def boxes(page: str, name: str) -> dict[str, bool]:
    """The tick boxes of that name on a page: each one's value, and whether it is ticked."""
    found = re.findall(rf'<input type="checkbox" name="{name}" value="(\d+)"( checked)?>', page)
    return {value: bool(ticked) for value, ticked in found}


async def who_is_named() -> None:
    """A list of members takes IDs of anyone, and tells nothing about the ones who aren't in this server."""
    async with site() as s:
        add_guild(s.bot, guild_payload(2, [member_payload(STRANGER, name="elsewhere")]))
        await s.db.add_keywords(GUILD, ["bruh"])
        for path, form, field in (("/rules/who", WHO, "ignored_user"), ("/keywords", IGNORING, "user")):
            status, _, page = await s.send(path, [*form.items(), (field, str(STRANGER)), ("add_users", "nobody")])
            check(status == 400 and str(STRANGER) in page, f"{path} comes back with who was picked ({status})")
            check("elsewhere" not in page, f"{path} doesn't name somebody from another server")
            for typed in ("000000000000000", "000000000000042", "<@000000000000000>"):
                answer = await s.script(path, {**form, "add_users": typed})
                check("add_users" in answer["errors"], f"{path} takes {typed} for nobody's ID ({answer})")
        check(not (await s.settings()).ignored_users, "and none of them is saved")
        saved = await s.script("/rules/who", {**WHO, "add_users": f"{STRANGER} <@{SAM}>"})
        users = (await s.settings()).ignored_users
        check(saved["ok"] and users == {STRANGER, SAM}, f"an ID and a mention are taken as they are ({set(users)})")
        page = await s.get("/rules/who")
        check("elsewhere" not in page and "Big Sam" in page, "the page names only the one who is here")
        for typed in ("000000000000000", f"{SAM}, {NICKED}", "@"):
            page = await s.get(f"/count?member={typed}")
            check("Couldn&#39;t find that member" in page, f"the count lookup finds nobody for {typed!r}")


async def how_members_are_found() -> None:
    """Names are looked up in one go through the members, however many are typed."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        passes = []
        everyone = discord.Guild.members.fget

        def members(guild):
            passes.append(guild.id)
            return everyone(guild)

        with mock.patch.object(discord.Guild, "members", property(members)):
            for typed, who in (
                ("sam", SAM),
                ("@sam", SAM),
                ("nicked", NICKED),
                ("Big Sam", None),
                ("helper#1234", HELPER),
                ("user42", MANAGER),
            ):
                await s.db.save_settings(GUILD, {}, ignored_users=())
                answer = await s.script("/rules/who", {**WHO, "add_users": typed})
                users = (await s.settings()).ignored_users
                check(users == ({who} if who else set()), f"{typed!r} is {who} ({set(users)}, {answer['errors']})")
            page = await s.get("/count?member=Big+Sam")
            check(
                "Big Sam" in page and "Couldn&#39;t find" not in page, "one member can be typed by a name with a space"
            )

            for path, form in (("/rules/who", WHO), ("/keywords", IGNORING)):
                passes.clear()
                answer = await s.script(path, {**form, "add_users": " ".join(f"no{n}" for n in range(25))})
                check(
                    "Couldn't find no0, no1" in answer["errors"].get("add_users", "") and len(passes) <= 1,
                    f"{path}: 25 names take one look through the members ({len(passes)})",
                )
                passes.clear()
                answer = await s.script(path, {**form, "add_users": " ".join(f"no{n}" for n in range(26))})
                check(
                    "at most 25" in answer["errors"].get("add_users", "") and not passes,
                    f"{path}: more than can be picked aren't looked up at all ({len(passes)}, {answer['errors']})",
                )
                passes.clear()
                answer = await s.script(path, {**form, "add_users": "no " * 700})
                check(
                    "2,000 characters" in answer["errors"].get("add_users", "") and not passes,
                    f"{path}: a text that is too long is refused, not cut off ({answer['errors']})",
                )
            passes.clear()
            await s.get("/count?member=" + "+".join(f"n{n}" for n in range(25)))
            check(len(passes) <= 1, f"the count lookup looks through the members once at most ({len(passes)})")
        answer = await s.script("/rules/who", {**WHO, "add_users": "user42 " * 30})
        check(answer["ok"], f"one name typed over and over is one member ({answer['errors']})")


async def picked_lists() -> None:
    """Roles and channels: each counts once, @everyone is refused by its field, and one that is gone doesn't block a save."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        for path, form, field in (("/rules/who", WHO, "ignored_role"), ("/keywords", IGNORING, "role")):
            answer = await s.script(path, [*form.items(), (field, str(GUILD))])
            check("@everyone" in answer["errors"].get(field, ""), f"{path} refuses @everyone by its field ({answer})")
            answer = await s.script(path, [*form.items(), *[(field, str(BOTS))] * 26])
            check(answer["ok"], f"{path}: a role sent 26 times is one role ({answer['errors']})")
        answer = await s.script("/rules/display", [*[("command_channel", str(ONE))] * 26, ("utc_offset", "0")])
        check("command_channel" not in answer["errors"], f"a channel sent 26 times is one channel ({answer['errors']})")

        opened = {**WHO, "ignored_role": str(BOTS)}
        rule = {**IGNORING, "role": str(BOTS), "case_sensitive": "1"}
        s.guild._remove_role(BOTS)
        for path, form in (("/rules/who", opened), ("/keywords", rule)):
            answer = await s.script(path, form)
            check(answer["ok"], f"{path}: a saved role deleted since the page was opened blocks nothing ({answer})")
        answer = await s.script("/rules/who", {**WHO, "ignored_role": "999"})
        check("ignored_role" in answer["errors"], "a role that was never picked and isn't there is refused")

        many = [10**17 + n for n in range(100, 127)]
        for n in many:
            s.bot.conn.execute("INSERT INTO count_ignored_users (guild_id, user_id) VALUES (?, ?)", (GUILD, n))
        s.db.forget_kept(GUILD)
        kept = [*WHO.items(), *(("ignored_user", str(n)) for n in many)]
        answer = await s.script("/rules/who", kept[:-1])
        check(answer["ok"], f"a list that is over the limit already can get shorter ({answer['errors']})")
        answer = await s.script("/rules/who", [*kept, ("add_users", str(SAM))])
        check("at most" in answer["errors"].get("add_users", ""), f"and not longer ({answer['errors']})")


PARTS = (who_is_named, how_members_are_found, picked_lists)


async def main() -> None:
    wanted = sys.argv[1:]
    for part in PARTS:
        if wanted and part.__name__ not in wanted:
            continue
        print(f"-- {part.__name__}")
        await part()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"{len(FAILS)} failed" if FAILS else "All checks passed")
    sys.exit(1 if FAILS else 0)
