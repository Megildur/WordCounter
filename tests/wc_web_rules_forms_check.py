"""Checks for the forms of a server's Rules, Keywords, Quick setups and Count lookup pages on the real website, with a real discord.py server that never connects and WordCounter's database on SQLite: who and what may be put in their lists, how members are looked up, and what a page says when it comes back with a problem.

Run from the repo root: python tests/wc_web_rules_forms_check.py [part ...]
"""

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import sys
from datetime import timedelta
from html import unescape
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from live_site import (
    MANAGE_SERVER,
    ME,
    add_guild,
    guild_payload,
    live_bot,
    member_payload,
    role_payload,
    sign_in,
    user_payload,
)  # noqa: E402
from markupsafe import escape  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils import lookup  # noqa: E402
from cogs.utils.rules import SETTINGS, setting_value  # noqa: E402
from web import core, dashboard, rules_pages  # noqa: E402

FAILS = []
MANAGER, GUILD = 42, 1
# Two channels everybody can use, one the manager can't see but WordCounter can post in, one it can't post in, a voice channel and a category.
ONE, TWO, HIDDEN, QUIET, VOICE, FUN = 101, 102, 110, 111, 112, 200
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
        # What only a voice channel has.
        "bitrate": 64000,
        "user_limit": 0,
        "rtc_region": None,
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
    hidden = channel(HIDDEN, "owner-only", deny=discord.Permissions(view_channel=True).value)
    may = discord.Permissions(view_channel=True, send_messages=True).value
    hidden["permission_overwrites"].append({"id": str(ME), "type": 1, "allow": str(may), "deny": "0"})
    payload["channels"] = [
        channel(ONE, "general"),
        channel(TWO, "memes", parent=FUN),
        hidden,
        channel(QUIET, "news", deny=discord.Permissions(send_messages=True).value),
        channel(VOICE, "lounge", 2),
        channel(FUN, "Fun", 4),
    ]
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

        more = range(3000, 3026)
        for n in more:
            s.guild._add_role(discord.Role(guild=s.guild, state=s.bot._connection, data=role_payload(n)))
            s.guild._add_channel(
                discord.TextChannel(guild=s.guild, state=s.bot._connection, data=channel(n + 100, f"room-{n}"))
            )
        for path, form, field, first in (
            ("/rules/who", WHO, "ignored_role", 0),
            ("/keywords", IGNORING, "role", 0),
            ("/keywords", {**RULE, "channel_mode": "only"}, "channel", 100),
            ("/rules/display", {"utc_offset": "0"}, "command_channel", 100),
        ):
            answer = await s.script(path, [*form.items(), *((field, str(n + first)) for n in more)])
            said = answer["errors"].get(field, "")
            check("at most 25" in said, f"{path}: 26 of {field} are too many, said by the field ({answer['errors']})")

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


def options(page: str, select: str) -> dict[str, str]:
    """A menu's options, by value."""
    menu = re.search(rf'<select[^>]* name="{select}".*?</select>', page, re.S)
    return dict(re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)</option>', menu[0])) if menu else {}


def selected(page: str, select: str) -> str:
    menu = re.search(rf'<select[^>]* name="{select}".*?</select>', page, re.S)
    found = re.findall(r'<option value="([^"]*)" selected>', menu[0]) if menu else []
    return found[0] if found else ""


def marked(page: str, field: str, input_id: str) -> tuple[bool, bool]:
    """Whether a field of a page that came back is marked as wrong: (its row, its input)."""
    row = re.search(rf'<[^>]*data-field="{field}"[^>]*>', page)
    typed = re.search(rf'<(?:input|select)[^>]* id="{input_id}"[^>]*>', page)
    return bool(row and "has-error" in row[0]), bool(typed and 'aria-invalid="true"' in typed[0])


async def alert_channels() -> None:
    """Where a keyword's alerts go: only somewhere the manager sees and WordCounter can post, and never moved without being asked."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        rule = {**RULE, "alert_mode": "milestone"}
        page = await s.get("/keywords?keyword=bruh")
        offered = options(page, "alert_channel")
        check(set(offered) == {"", str(ONE), str(TWO), str(VOICE)}, f"only channels that work are offered ({offered})")
        check(re.search(r'<optgroup label="[^"]*Fun[^"]*">', page) is not None, "under their categories")
        await s.script("/keywords", {**rule, "alert_channel": str(ONE)})
        for typed, what in ((HIDDEN, "hidden from them"), (QUIET, "read only"), (FUN, "a category"), ("no", "no ID")):
            answer = await s.script("/keywords", {**rule, "alert_channel": str(typed)})
            check(
                "alert_channel" in answer["errors"] and (await s.rule()).alert_channel_id == ONE,
                f"a channel that is {what} is refused, and the saved one stays ({answer})",
            )
        _, _, page = await s.send("/keywords", {**rule, "alert_channel": str(TWO), "alert_step": "0"})
        check(selected(page, "alert_channel") == str(TWO), "a page that comes back keeps the channel picked")

        for channel_id, gone, said in (
            (QUIET, False, "WordCounter can&#39;t post in #news"),
            (HIDDEN, False, f"WordCounter can&#39;t post in Hidden channel {HIDDEN}"),
            (199, True, "deleted"),
        ):
            s.bot.conn.execute("UPDATE keyword SET alert_channel_id = ?, alert_mode = 'milestone'", (channel_id,))
            s.db.forget_kept(GUILD)
            page = await s.get("/keywords?keyword=bruh")
            check(selected(page, "alert_channel") == str(channel_id), f"the saved channel {channel_id} is shown")
            warned = re.search(r'id="alert-channel-problem"[^>]*>([^<]*)<', page)
            works = channel_id == HIDDEN
            check(
                (warned is None) if works else (warned is not None and said in warned[1]),
                f"and a problem with it is told ({warned and warned[1]})",
            )
            check("owner-only" not in page, "without the name of a channel they can't see")
            answer = await s.script("/keywords", {**rule, "case_sensitive": "1", "alert_channel": str(channel_id)})
            saved = await s.rule()
            check(
                answer["ok"] and saved.alert_channel_id == channel_id,
                f"another change leaves the alerts where they were ({answer['errors']}, {saved.alert_channel_id})",
            )
        page = await s.get("/keywords?keyword=bruh")
        s.bot.conn.execute("UPDATE keyword SET alert_mode = 'off'")
        s.db.forget_kept(GUILD)
        page = await s.get("/keywords?keyword=bruh")
        check("alert-channel-problem" not in page, "a keyword that posts nothing has no such problem")
        answer = await s.script("/keywords", {**rule, "alert_channel": ""})
        check(answer["ok"] and (await s.rule()).alert_channel_id == 0, "and where it was said can be picked again")


async def channel_modes() -> None:
    """A keyword's channels belong to its mode: they don't turn into their opposite, and don't count when no mode goes by them."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        exclude = {**RULE, "channel_mode": "exclude"}
        await s.script("/keywords", {**exclude, "channel": str(ONE)})

        async def now():
            rule = await s.rule()
            return rule.channel_mode, set(rule.channels)

        carried = {**RULE, "channel_mode": "only", "channel": str(ONE)}
        answer = await s.script("/keywords", carried)
        check(
            "channel" in answer["errors"] and await now() == ("exclude", {ONE}),
            f"channels left out don't become the only ones counted ({answer['errors']}, {await now()})",
        )
        status, _, page = await s.send("/keywords", carried)
        check(status == 400 and boxes(page, "channel").get(str(ONE)) is False, "the page comes back without the tick")
        check('name="channel_fresh"' in page, "and knows that what is ticked next was picked for the new mode")
        check('data-saved="exclude"' in page, "and which mode is saved")
        answer = await s.script("/keywords", [*carried.items(), ("channel", str(TWO))])
        check(answer["ok"] and await now() == ("only", {TWO}), f"what was ticked for it is taken ({await now()})")
        answer = await s.script("/keywords", {**exclude, "channel": str(TWO), "channel_fresh": "1"})
        check(answer["ok"] and await now() == ("exclude", {TWO}), f"also the same one, ticked again ({await now()})")

        for mode in ("server", "everywhere"):
            await s.script("/keywords", {**exclude, "channel": str(TWO)})
            answer = await s.script("/keywords", [*{**RULE, "channel_mode": mode}.items(), ("channel", "999")])
            check(answer["ok"] and await now() == (mode, set()), f"{mode} ignores the hidden list ({answer['errors']})")
        for form, field in (
            ({**RULE, "channel_mode": "only"}, "channel"),
            (exclude, "channel"),
            ({**RULE, "people_mode": "only"}, "add_users"),
            (IGNORING, "add_users"),
        ):
            answer = await s.script("/keywords", form)
            check(set(answer["errors"]) == {field}, f"an empty list is told by its field ({answer})")


async def turned_and_back() -> None:
    """A mode turned around on a page that came back unticked, and then turned back, keeps the list the page no longer showed."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        saved = {**IGNORING, "channel_mode": "exclude", "channel": str(ONE), "role": str(MODS), "add_users": str(SAM)}
        await s.script("/keywords", saved)
        around = {**RULE, "channel_mode": "only", "channel": str(ONE), "people_mode": "only", "role": str(MODS)}
        _, _, page = await s.send("/keywords", around)
        fresh = {name: "1" for name in ("channel_fresh", "people_fresh") if f'name="{name}"' in page}
        seen = re.search(r'name="seen" value="([^"]*)"', page)
        check(len(fresh) == 2 and seen is not None, f"the page comes back with both lists empty ({fresh})")
        back = {**IGNORING, "channel_mode": "exclude", **fresh, "seen": unescape(seen[1])}

        _, _, page = await s.send("/keywords", {**back, "alert_reaction": "not an emoji"})
        ticks = boxes(page, "channel").get(str(ONE)), boxes(page, "role").get(str(MODS)), boxes(page, "user")
        check(ticks == (True, True, {str(SAM): True}), f"turned back, another problem shows the lists again ({ticks})")
        check(re.search(r'name="\w+_fresh"', page) is None, "as lists that were never emptied")

        status, code, _ = await s.send("/keywords", {**back, "channel": str(TWO), "role": str(BOTS)})
        rule = await s.rule()
        check(code == "keyword_rule_saved", f"and it can be saved ({status}, {code})")
        check(
            (rule.channel_mode, set(rule.channels)) == ("exclude", {ONE, TWO}),
            f"with every channel left out before and the new one ({rule.channel_mode}, {set(rule.channels)})",
        )
        check(
            (rule.people_mode, set(rule.roles), set(rule.users)) == ("ignore", {MODS, BOTS}, {SAM}),
            f"and nobody left out before is counted ({rule.people_mode}, {set(rule.roles)}, {set(rule.users)})",
        )


async def shared_names() -> None:
    """A name several members show is nobody's in particular, and a value that can't be an ID is refused in a list too."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        for n, name in enumerate(("alpha", "beta"), 700):
            payload = {**member_payload(10**17 + n, name=name), "nick": "dup"}
            s.guild._add_member(discord.Member(guild=s.guild, state=s.bot._connection, data=payload))
        twin = member_payload(10**17 + 702, name="alpha")
        twin["user"] |= {"discriminator": "4321", "bot": True}
        s.guild._add_member(discord.Member(guild=s.guild, state=s.bot._connection, data=twin))
        for path, form in (("/rules/who", WHO), ("/keywords", IGNORING)):
            answer = await s.script(path, {**form, "add_users": "dup"})
            said = answer["errors"].get("add_users", "")
            check(
                "Couldn't find dup" in said, f"{path}: a nickname two members have isn't guessed ({answer['errors']})"
            )
        check(rules_pages.find_people(s.guild, ["alpha"])[0] == [10**17 + 700], "a person's username is before a bot's")
        check(rules_pages.find_people(s.guild, ["Big", "alpha#4321"])[0] == [10**17 + 702], "a bot goes by its tag")
        for path, form, field in (("/rules/who", WHO, "ignored_user"), ("/keywords", IGNORING, "user")):
            for value in ("0", "abc", "²", "9" * 19):
                answer = await s.script(path, [*form.items(), (field, value), ("add_users", str(SAM))])
                check("add_users" in answer["errors"], f"{path}: {field}={value} is refused ({answer['errors']})")


async def alert_numbers() -> None:
    """The milestone and the cooldown are read only for the choice that uses them, as plain numbers."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        typed = {**RULE, "alert_step": "100", "alert_cooldown": "90"}
        milestone, every = {**typed, "alert_mode": "milestone"}, {**typed, "alert_mode": "every"}
        await s.script("/keywords", {**milestone, "alert_step": "50"})
        await s.script("/keywords", every)

        async def now():
            rule = await s.rule()
            return rule.alert_step, rule.alert_cooldown

        check(await now() == (100, 90), f"a form that sends both saves both ({await now()})")
        for form in (typed, milestone, every):
            sent = {key: value for key, value in form.items() if key not in ("alert_step", "alert_cooldown")}
            answer = await s.script("/keywords", sent)
            check(answer["ok"] and await now() == (100, 90), f"one that sends neither keeps both ({answer['errors']})")
        for form, field, refused in (
            ({**typed, "alert_step": "", "alert_cooldown": "x"}, None, "counting silently needs neither"),
            ({**milestone, "alert_cooldown": ""}, None, "a milestone needs no cooldown"),
            ({**every, "alert_step": "0"}, None, "a reply every time needs no milestone"),
            ({**milestone, "alert_step": ""}, "alert_step", "a milestone needs its number"),
            ({**every, "alert_cooldown": ""}, "alert_cooldown", "a reply every time needs its cooldown"),
            ({**milestone, "alert_step": "\u0665\u0660"}, "alert_step", "Arabic digits are no number here"),
            ({**every, "alert_cooldown": "1_000"}, "alert_cooldown", "nor is an underscore"),
            ({**milestone, "alert_step": "9" * 5000}, "alert_step", "nor 5,000 digits"),
        ):
            answer = await s.script("/keywords", form)
            check(set(answer["errors"]) == ({field} if field else set()), f"{refused} ({answer['errors']})")
            check(await now() == (100, 90), f"and the saved numbers stay ({await now()})")
        answer = await s.script("/keywords", {**milestone, "alert_step": "1,000"})
        check(answer["ok"] and await now() == (1000, 90), "a comma in a number is fine")


async def without_the_script() -> None:
    """A page that comes back to a browser without the script says what was wrong next to its field, and keeps everything typed."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        long = "word, " * 400
        status, _, page = await s.send("/keywords", {"action": "add", "keywords": long})
        shown = re.search(r'id="err-keywords" role="alert">([^<]*)<', page)
        check(status == 400 and shown and "2,000 characters" in shown[1], f"a list that is too long says so ({shown})")
        check(f'value="{long}"' in page, "and nothing typed is cut off")
        check(marked(page, "keywords", "add-keywords") == (True, True), "and the field is marked")
        for typed, said in (("BRUH", "already tracked"), ("x" * 256, "up to 255"), (" , ", "at least one keyword")):
            status, _, page = await s.send("/keywords", {"action": "add", "keywords": typed})
            check(status == 400 and said in page, f"nothing added is said on the page ({status}, {said})")
            check(f'value="{typed}"' in page, "with what was typed still there")
        answer = await s.script("/keywords", {"action": "add", "keywords": "fresh, bruh"})
        check(answer["ok"] and "already" in answer["message"], f"one known already is told ({answer['message']})")

        wrong = {**RULE, "alert_mode": "milestone", "alert_step": "0", "alert_channel": "5", "alert_reaction": "no"}
        _, _, page = await s.send("/keywords", wrong)
        for field, input_id in (
            ("alert_step", "alert-step"),
            ("alert_channel", "alert-channel"),
            ("alert_reaction", "alert-reaction"),
        ):
            check(marked(page, field, input_id) == (True, True), f"{field} is marked as wrong on the page")
        _, _, page = await s.send("/keywords", {**RULE, "alert_mode": "every", "alert_cooldown": "x"})
        check(marked(page, "alert_cooldown", "alert-cooldown") == (True, True), "alert_cooldown is marked too")
        for path, form, input_id in (("/rules/who", WHO, "add-users"), ("/keywords", IGNORING, "rule-add-users")):
            _, _, page = await s.send(path, {**form, "add_users": "nobody"})
            check(marked(page, "add_users", input_id) == (True, True), f"{path}: add_users is marked as wrong")
        page = await s.get("/keywords?keyword=bruh")
        check("has-error" not in page and "aria-invalid" not in page, "a page with nothing wrong marks nothing")


def within(source: str, start: str, end: str) -> str:
    return source[source.index(start) : source.index(end, source.index(start))]


async def what_the_script_goes_by() -> None:
    """What the pages give the dashboard's script to go by, and the parts of it no other check runs."""
    async with site() as s:
        await s.script("/rules/who", {**WHO, "add_users": str(SAM)})
        await s.db.add_keywords(GUILD, ["bruh"])
        await s.script("/keywords", {**IGNORING, "add_users": str(SAM)})
        for path, listed in (("/rules/who", "ignored_user"), ("/keywords?keyword=bruh", "user")):
            page = await s.get(path)
            field = within(page, 'data-field="add_users"', 'id="err-add_users"')
            check(f'name="{listed}"' in page and f'name="{listed}"' not in field, f"{path}: the box has its own field")
        for name in ("channel_mode", "people_mode"):
            check(
                re.search(rf'data-show-when="{name}=[^"]*" data-unsent', page) is not None, f"{name}: unsent if hidden"
            )
        source = await (await s.client.get("/static/js/dashboard.js")).text()
        busy = within(source, "function setBusy(", "function clearErrors(")
        check(
            'on ? button.disabled : !button.hasAttribute("aria-busy")' in busy, "a button drawn switched off stays off"
        )
        errors = within(source, "function showErrors(", "function formBody(")
        check("elsewhere.push(text)" in errors, "a problem that has no place of its own goes in the form's")
        check(
            'if (field.tagName !== "FIELDSET") for (const wrong of inputs)' in errors,
            "the boxes of a list aren't each marked as wrong",
        )
        swap = within(source, "async function swap(", "async function saveAll(")
        check('changedPlace ? "pushState" : "replaceState"' in swap, "Back goes to the address shown before")
        check('addEventListener("popstate"' in source, "and loads what belongs to it")
        check(
            "await saveAll(false)" in within(source, "function askToLeave(", "function showWhen("),
            "one load on leaving",
        )


async def asked_first() -> None:
    """A quick setup, and taking a keyword with a rule of its own off the list, are done only with a yes, and the page says what is lost."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh", "gg"])
        await s.script("/keywords", {**RULE, "channel_mode": "only", "channel": str(ONE)})
        page = await s.get("/presets")
        check("The channels picked for 1 of them are cleared." in page, "a quick setup says which channels it clears")
        for path in ("rules/counted", "rules/display", "rules/voice", "keywords"):
            card = f'<a class="link" href="/dashboard/{GUILD}/{path}">'
            check(card in page, f"and its card links to {path}")
        for key in ("keywords_only", "full", "silent"):
            before = await s.settings(), await s.rule()
            answer = await s.script("/presets", {"preset": key})
            check(not answer["ok"] and "Tick" in answer["message"], f"{key} needs a yes ({answer})")
            check((await s.settings(), await s.rule()) == before, "and changes nothing without one")
        for key, wanted in (
            ("full", {"track_words": True, "track_voice": True, "count_threads": True}),
            ("silent", {"private_replies": True, "track_words": True}),
            ("keywords_only", {"track_words": False, "track_voice": False, "track_keywords": True}),
        ):
            _, code, _ = await s.send("/presets", {"preset": key, "confirm": "yes"})
            now = await s.settings()
            check(
                code == "preset_applied" and all(getattr(now, name) == value for name, value in wanted.items()),
                f"{key} is applied with one ({code})",
            )
            card = within(await s.get("/presets"), f'id="preset-{key}"', "</article>")
            check("already set up this way" in card and " disabled>" in card, "and its card says it is")
            check('name="confirm"' not in card, "with nothing left to say yes to")
        rule = await s.rule()
        check(
            (rule.channel_mode, rule.channels) == ("everywhere", frozenset()), f"the keyword counts anywhere ({rule})"
        )
        _, code, _ = await s.send("/presets", {"preset": "nope", "confirm": "yes"})
        check(code == "bad_action", f"a setup that doesn't exist is refused ({code})")

        removing = {"action": "remove", "keyword": "bruh"}
        page = await s.get("/keywords?keyword=bruh")
        check('id="remove-confirm"' in page and "rule and alerts don" in page, "losing a rule is said and asked")
        answer = await s.script("/keywords", removing)
        check(not answer["ok"] and answer.get("reload") and "rule of its own" in answer["message"], f"{answer}")
        check(answer["location"] == f"/dashboard/{GUILD}/keywords?keyword=bruh", "the page is shown again with the box")
        check(await s.rule() is not None, "and the keyword stays")
        _, code, _ = await s.send("/keywords", {**removing, "confirm": "yes"})
        check(code == "keyword_removed" and await s.rule() is None, f"with a yes it goes ({code})")
        await s.db.save_settings(GUILD, {"track_words": True})
        await s.db.add_keywords(GUILD, ["plain"])
        page = await s.get("/keywords?keyword=plain")
        check('id="remove-confirm"' not in page, "a keyword under the default rule has nothing to ask about")
        _, code, _ = await s.send("/keywords", {"action": "remove", "keyword": "plain"})
        check(code == "keyword_removed", f"and just goes ({code})")


async def looked_up() -> None:
    """The count page looks up what its address asks for, or says that it can't, and never something else."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        for query, said in (
            ("what=kw:gone", "That keyword isn&#39;t tracked any more"),
            ("what=nonsense", "That isn&#39;t something WordCounter counts"),
            ("from=2026-12-08-garbage", "isn&#39;t a date"),
            ("to=" + "9" * 300, "isn&#39;t a date"),
        ):
            with mock.patch.object(lookup, "run", mock.AsyncMock(wraps=lookup.run)) as run:
                page = await s.get(f"/count?{query}")
            check(said in page and not run.await_count, f"{query[:30]}: nothing is looked up, and the page says why")
        for query in ("", "?what=words", "?what=", "?what=kw:bruh", "?from=2026-12-01&to=2026-12-08"):
            with mock.patch.object(lookup, "run", mock.AsyncMock(wraps=lookup.run)) as run:
                page = await s.get(f"/count{query}")
            check(run.await_count == 1 and "alert--error" not in page, f"{query or 'no address'}: looked up")


async def errors_as_json() -> None:
    """The settings as JSON: a script gets its errors as JSON too, and a browser a page."""
    async with site() as s:

        async def ask(path, headers, accept):
            answer = await s.client.get(path, headers={**headers, "Accept": accept}, allow_redirects=False)
            return answer.status, answer.content_type, await answer.text()

        outsider, _ = sign_in(s.bot, SAM)
        mine, other = f"/dashboard/{GUILD}/api/settings", "/dashboard/77/api/settings"
        for path, headers, status in ((mine, outsider, 403), (other, s.headers, 404), (mine, {}, 401)):
            for accept in ("application/json", "*/*"):
                got, kind, body = await ask(path, headers, accept)
                check(
                    (got, kind) == (status, "application/json") and json.loads(body)["ok"] is False,
                    f"a script asking for {path} gets a {status} as JSON ({got}, {kind})",
                )
            got, kind, _ = await ask(path, headers, "text/html,application/xhtml+xml,*/*;q=0.8")
            check(kind != "application/json" and got == {401: 302}.get(status, status), f"a browser a page ({got})")
        got, kind, body = await ask(mine, s.headers, "*/*")
        check((got, kind) == (200, "application/json") and "settings" in json.loads(body), "and a manager the settings")


async def few_reads() -> None:
    """How often a save goes to the database: once for the save, and once more for the page that is drawn after it."""
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        real, asked = type(s.db.db_session).__aenter__, []

        async def noted(block):
            asked.append(1)
            return await real(block)

        settings = await s.settings()
        typed = {item.name: str(getattr(settings, item.name)) for item in SETTINGS if item.kind != "bool"}
        for path, form in (
            ("/rules/counted", {**typed, "track_words": "1"}),
            ("/rules/voice", {**typed, "track_voice": "1"}),
            ("/keywords", {"action": "add", "keywords": "gg"}),
            ("/keywords", {**RULE, "case_sensitive": "1"}),
            ("/presets", {"preset": "full", "confirm": "yes"}),
        ):
            if form.get("action") == "rule":
                await s.get("/keywords")
            else:
                # Nothing is kept from the page that was opened a while ago.
                s.db.forget_kept(GUILD)
            asked.clear()
            with mock.patch.object(type(s.db.db_session), "__aenter__", noted):
                answer = await s.script(path, form)
                saving = len(asked)
                await s.get(answer["location"].removeprefix(f"/dashboard/{GUILD}").partition("#")[0])
            check(
                answer["ok"] and (saving, len(asked)) == (1, 2),
                f"{path} {form.get('action', '')}: one block saves and one draws ({saving}, {len(asked)}, {answer})",
            )


async def what_the_pages_say() -> None:
    """The words and links of the pages, and how a result is marked up for a screen reader."""
    emoji = "<a:pog:123456789012345678>"
    async with site() as s:
        await s.db.add_keywords(GUILD, ["bruh"])
        rule = await s.rule()
        await s.db.save_keyword_rule(GUILD, dataclasses.replace(rule, alert_reaction=emoji), base=rule)
        page = await s.get("/keywords?keyword=bruh")
        check(f'href="/dashboard/{GUILD}/keywords">All keywords</a>' in page, "the editor links back to the list")
        check('href="#add-keywords">Add another</a>' in page, "and to the form for the next keyword")
        listed = within(page, 'id="keyword-list"', "</ul>")
        check("reacts :pog:" in listed and "123456789012345678" not in listed, "a server emoji is listed by its name")
        check("&lt;a:pog:123456789012345678&gt;" in page, "and written in full in its field")
        for field, modes in (
            ("alert_step", "milestone"),
            ("alert_cooldown", "every"),
            ("alert_channel", "milestone,every"),
        ):
            wanted = f'data-field="{field}" data-show-when="alert_mode={modes}" data-unsent'
            check(wanted in page, f"{field} shows for the alerts it is for")
        check('id="keyword-filter-count" role="status"' in page, "the filter says what it left")

        off = "Everything here is off, so nothing in messages is counted"
        check(off not in await s.get("/rules/counted"), "nothing is said while something is counted")
        kept = {setting.name: "1" for setting in SETTINGS if setting.group == "voice" and setting.kind == "bool"}
        await s.script("/rules/voice", kept)
        started = await s.settings()
        numbers = {
            setting.name: str(getattr(started, setting.name))
            for setting in SETTINGS
            if setting.group in rules_pages.PAGES["counted"][1] and setting.kind != "bool"
        }
        await s.script("/rules/counted", numbers)
        page = await s.get("/rules/counted")
        check(not (await s.settings()).counts_anything(), "everything can be switched off")
        check(off in page and "Voice time is still counted." in page, "the page says so, and what is left")
        await s.script("/rules/voice", {name: text for name, text in kept.items() if name != "track_voice"})
        page = await s.get("/rules/counted")
        check(off in page and "Voice time is still counted." not in page, "or that nothing is")
        later = "Changes count from now on."
        check(later in page and later not in await s.get("/rules/display"), "how it looks changes at once")

        s.bot.conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 5)", (GUILD, SAM))
        page = await s.get("/count?what=words&view=members&timeframe=all")
        check('<h3 id="result-title">' in page, "a result has a heading")
        check('<caption class="sr-only">Words by member</caption>' in page, "its table says what it lists")
        named = within(page, '<th scope="row">', "</th>")
        check("Big Sam" in named, f"and each row goes by its name ({named[:200]})")
    zone = next(setting for setting in SETTINGS if setting.name == "utc_offset")
    try:
        setting_value(zone, "9000")
        said = ""
    except ValueError as error:
        said = str(error)
    check("UTC-12 and UTC+14" in said and "720" not in said, f"a time zone's limits are said in hours ({said})")
    macros = (core.ROOT / "templates" / "_macros.html").read_text(encoding="utf-8")
    check(macros.count('id="err-') == 1, "a field's problem is written in one place")


async def voice_page() -> None:
    """Voice time's page shows and saves its own switches, and nothing else."""
    async with site() as s:
        switches = [setting.name for setting in SETTINGS if setting.group == "voice"]
        started = await s.settings()
        page = await s.get("/rules/voice")
        drawn = re.findall(r'<input type="checkbox"[^>]*? name="(\w+)"', page)
        check(sorted(drawn) == sorted(switches), f"its switches are drawn ({drawn})")
        for on in (switches, [], switches[:1]):
            status, code, _ = await s.send("/rules/voice", dict.fromkeys(on, "1"))
            saved = await s.settings()
            check((status, code) == (302, "counting_saved"), f"{len(on)} on: saved ({status}, {code})")
            check([name for name in switches if getattr(saved, name)] == on, f"{len(on)} on: as they were sent")
            ticked = re.findall(r'<input type="checkbox"[^>]*? name="(\w+)"[^>]*? checked', await s.get("/rules/voice"))
            check(sorted(ticked) == sorted(on), f"{len(on)} on: and drawn so ({ticked})")
        check(
            dataclasses.replace(saved, **{name: getattr(started, name) for name in switches}) == started,
            "nothing else changed",
        )


async def odd_keywords() -> None:
    """A keyword of any characters opens, saves, is looked up and is removed by its links and forms, and is always text on a page."""
    odd = (
        "c++",
        "100% sure",
        "a/b",
        "../x",
        "#one?",
        "a&b=c",
        '"hi"',
        "it's",
        "<script>alert(1)</script>",
        "a*b",
        "naïve",
        "привет",
        "日本",
        "👍🏽",
    )
    async with site() as s:
        for keyword in odd:
            answer = await s.script("/keywords", {"action": "add", "keywords": keyword})
            opened = await s.client.get(answer["location"], headers=s.headers)
            page = await opened.text()
            form = {**RULE, "keyword": keyword, "once_per_message": "1"}
            check(f'name="keyword" value="{escape(keyword)}"' in page, f"{keyword}: adding it opens its rule")
            links = [unescape(href) for href in re.findall(r'href="([^"]*\?keyword=[^"]*)"', page)]
            mine = [href for href in links if parse_qs(urlsplit(href).query).get("keyword") == [keyword]]
            check(len(mine) == 1, f"{keyword}: one link of the list is its own ({mine})")
            opened = await s.client.get(mine[0].partition("#")[0], headers=s.headers)
            check(
                f'name="keyword" value="{escape(keyword)}"' in await opened.text(), f"{keyword}: and the link opens it"
            )
            check("<script>alert" not in page, f"{keyword}: it is only ever text")
            await s.send("/keywords", form)
            check((await s.rule(keyword)).once_per_message, f"{keyword}: its rule is saved")
            page = await s.get("/count?" + urlencode({"what": f"kw:{keyword}"}))
            check(f"“{escape(keyword)}”" in within(page, 'id="result-title"', "</h3>"), f"{keyword}: it is looked up")
            _, code, _ = await s.send("/keywords", {"action": "remove", "keyword": keyword, "confirm": "yes"})
            check(code == "keyword_removed" and await s.rule(keyword) is None, f"{keyword}: and removed ({code})")
        await s.db.add_keywords(GUILD, ["bruh"])
        before = await s.rule()
        for action in ("", "nonsense", "RULE"):
            _, code, _ = await s.send("/keywords", {**RULE, "action": action, "once_per_message": "1"})
            check(code == "bad_action" and await s.rule() == before, f"action {action!r} does nothing ({code})")


async def who_may() -> None:
    """Only somebody who manages the server now sees or changes these pages, and the forms change nothing for anybody else."""
    pages = (
        "/rules/counted",
        "/rules/who",
        "/rules/voice",
        "/rules/display",
        "/keywords",
        "/presets",
        "/count",
        "/api/settings",
    )
    forms = (
        ("/rules/voice", {"track_voice": "1"}),
        ("/rules/who", {}),
        ("/keywords", {"action": "add", "keywords": "mine"}),
        ("/presets", {"preset": "silent", "confirm": "yes"}),
    )
    async with site() as s:
        before = await s.db.get_rules(GUILD)
        s.bot._connection.store_user(user_payload(STRANGER, "stranger"))
        unknown = discord.NotFound(
            mock.Mock(status=404, reason="Not Found"), {"code": 10007, "message": "Unknown Member"}
        )
        s.bot.http.get_member = mock.AsyncMock(side_effect=unknown)
        manager = s.guild.get_member(MANAGER)
        for who, user, status in (
            ("a member", HELPER, 403),
            ("a stranger", STRANGER, 404),
            ("timed out", MANAGER, 403),
        ):
            headers, token = sign_in(s.bot, user)
            manager.timed_out_until = discord.utils.utcnow() + timedelta(hours=1) if user == MANAGER else None
            for path in pages:
                got = await s.client.get(f"/dashboard/{GUILD}{path}", headers=headers, allow_redirects=False)
                check(got.status == status, f"{who}: {path} is not shown ({got.status})")
            for path, form in forms:
                got = await s.client.post(
                    f"/dashboard/{GUILD}{path}", headers=headers, data={"csrf": token, **form}, allow_redirects=False
                )
                check(got.status == status, f"{who}: {path} is not saved ({got.status})")
        s.db.forget_kept(GUILD)
        after = await s.db.get_rules(GUILD)
        check((after.settings, after.keywords) == (before.settings, before.keywords), "and nothing was changed")
        manager.timed_out_until = None
        for path in pages:
            got = await s.client.get(f"/dashboard/{GUILD}{path}", headers=s.headers, allow_redirects=False)
            check(got.status == 200, f"the manager: {path} is shown ({got.status})")


PARTS = (
    voice_page,
    odd_keywords,
    who_may,
    what_the_pages_say,
    what_the_script_goes_by,
    asked_first,
    looked_up,
    errors_as_json,
    few_reads,
    who_is_named,
    how_members_are_found,
    picked_lists,
    alert_channels,
    channel_modes,
    turned_and_back,
    shared_names,
    alert_numbers,
    without_the_script,
)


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
