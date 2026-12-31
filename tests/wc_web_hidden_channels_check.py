r"""No page of a server's dashboard names a channel or category to someone who can't see it: not one Discord hides from the person, nor one Discord hides from WordCounter, which arrives with a made-up name. A channel like that can't be picked, looked up or reset either, and a saved one stays saved. A keyword taken off the server's list shows on no page either, though its counts are kept. The app, its middleware and the real database methods run, on SQLite, with discord.py's own servers, channels and members.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_hidden_channels_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from html import unescape
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from hidden_channels import channel_payload, overwrite  # noqa: E402
from live_site import (  # noqa: E402
    ADMINISTRATOR,
    MANAGE_SERVER,
    ME,
    guild_payload,
    live_bot,
    member_payload,
    role_payload,
    sign_in,
)

import web as wc_web  # noqa: E402
from cogs.utils import discord_shims  # noqa: E402
from cogs.utils.jar import utc_day  # noqa: E402
from web import core, dashboard, rules_pages  # noqa: E402

FAILS = []
GUILD, OPEN = 1, 101
OWNER, MANAGER, ADMIN, WRITER = 1, 42, 43, 44
SEE = discord.Permissions(view_channel=True, send_messages=True).value
# Kept from everyone but WordCounter and administrators, with one channel in it that everyone sees.
STAFF_AREA, LOUNGE, DESK = 400, 401, 402
# Hidden from WordCounter, with one channel in it that WordCounter sees.
VAULT, SAFE, WINDOW = 410, 411, 412
MADE_UP = "___hidden___"
SECRET = ("Staff Secrets", "moderator-lounge")
KEYWORD, REMOVED = "pizza", "codeword-raven"
JSON = {"Accept": "application/json"}


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def server() -> dict:
    payload = guild_payload(
        GUILD,
        [
            member_payload(OWNER),
            member_payload(MANAGER, 11),
            member_payload(ADMIN, 12),
            member_payload(WRITER),
        ],
        [role_payload(11, MANAGE_SERVER), role_payload(12, ADMINISTRATOR)],
    )
    payload["roles"][0]["permissions"] = str(SEE)
    kept = [overwrite(GUILD, deny=SEE), overwrite(ME, allow=SEE, member=True)]
    stand_in = {"hidden": True, "permission_overwrites": [overwrite(GUILD, deny=1 << 10)]}
    payload["channels"] += [
        channel_payload("category", STAFF_AREA, name=SECRET[0], permission_overwrites=kept),
        channel_payload("text", LOUNGE, name=SECRET[1], permission_overwrites=kept, parent_id=str(STAFF_AREA)),
        channel_payload("text", DESK, name="front-desk", parent_id=str(STAFF_AREA)),
        channel_payload("category", VAULT, **stand_in),
        channel_payload("text", SAFE, **stand_in, parent_id=str(VAULT)),
        channel_payload("text", WINDOW, name="window", parent_id=str(VAULT)),
    ]
    return payload


async def fill(bot) -> None:
    """Counts in every channel, and each of the lists and settings that can hold a channel holding all of them."""
    db, conn = bot.db, bot.conn
    everywhere = (OPEN, LOUNGE, DESK, SAFE, WINDOW)
    now = datetime.now(UTC)
    await db.add_watched_channels(GUILD, [OPEN, LOUNGE, STAFF_AREA, SAFE, VAULT, DESK, WINDOW])
    await db.replace_keywords(GUILD, [KEYWORD])
    rule = (await db.get_rules(GUILD)).keyword(KEYWORD)
    trouble = await db.save_keyword_rule(
        GUILD,
        replace(
            rule,
            channel_mode="only",
            channels=frozenset({LOUNGE, STAFF_AREA, SAFE, VAULT, DESK}),
            alert_mode="milestone",
            alert_channel_id=LOUNGE,
        ),
    )
    check(trouble is None, f"the keyword's rule is saved ({trouble})")
    await db.save_settings(GUILD, {}, command_channels=[LOUNGE, SAFE, DESK])
    await db.jar_set_enabled(GUILD, True, utc_day(), 0)
    await db.jar_set_channel_rule(GUILD, [LOUNGE, STAFF_AREA, SAFE, VAULT, DESK], "exclude")
    await db.jar_set_goal(GUILD, "Movie night", 500, LOUNGE, False)
    for channel_id in everywhere:
        amount = channel_id % 100 + 7
        for user_id in (WRITER, MANAGER):
            conn.execute(
                "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (GUILD, user_id, channel_id, now.year, now.month, amount * 10, amount),
            )
            for table, column in (("counters", "count"), ("message_channels", "messages")):
                conn.execute(
                    f"INSERT INTO {table} (guild_id, user_id, channel_id, {column}) VALUES (?, ?, ?, ?)",
                    (GUILD, user_id, channel_id, amount),
                )
            for keyword in (KEYWORD, REMOVED):
                conn.execute(
                    "INSERT INTO monthly_user_keywords (guild_id, user_id, channel_id, keyword, year, month, count) VALUES (?, ?, ?, ?, ?, ?, 3)",
                    (GUILD, user_id, channel_id, keyword, now.year, now.month),
                )
                conn.execute(
                    "INSERT INTO keyword_channel (guild_id, channel_id, keyword, user_id, count) VALUES (?, ?, ?, ?, 3)",
                    (GUILD, channel_id, keyword, user_id),
                )
            for metric in ("messages", "words", "attachments"):
                conn.execute(
                    "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (?, ?, ?, ?, ?, ?)",
                    (GUILD, user_id, channel_id, int(f"{now:%Y%m%d}"), metric, amount),
                )
    for user_id in (WRITER, MANAGER):
        conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (?, ?, 50)", (GUILD, user_id))
        for keyword in (KEYWORD, REMOVED):
            conn.execute(
                "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, ?, 15)",
                (GUILD, user_id, keyword),
            )
    conn.commit()


class Site:
    def __init__(self, client, bot):
        self.client, self.bot = client, bot
        self.logins = {}

    def login(self, who: int):
        if who not in self.logins:
            self.logins[who] = sign_in(self.bot, who)
        return self.logins[who]

    async def get(self, path: str, who: int) -> tuple[int, str]:
        answer = await self.client.get(f"/dashboard/{GUILD}{path}", headers=self.login(who)[0], allow_redirects=False)
        return answer.status, unescape(await answer.text())

    async def post(self, path: str, who: int, **fields) -> tuple[int, str]:
        """Sends a form as the script does. Returns (status, the answer's text)."""
        headers, token = self.login(who)
        answer = await self.client.post(
            f"/dashboard/{GUILD}{path}",
            headers=headers | JSON,
            data={"csrf": token, **{name: value for name, value in fields.items()}},
            allow_redirects=False,
        )
        return answer.status, unescape(await answer.text())

    async def walk(self, who: int, *more: str) -> dict[str, str]:
        """Every page this person reaches by its links, without what comes after a question mark, and the addresses in `more`."""
        found, waiting = {}, ["", *more]
        while waiting:
            path = waiting.pop()
            if path in found:
                continue
            status, text = await self.get(path, who)
            found[path] = text if status == 200 else ""
            for link in re.findall(rf'href="/dashboard/{GUILD}((?:/[^"#?]*)?)["#?]', text):
                if link not in found:
                    waiting.append(link)
        return {path: text for path, text in found.items() if text}


LOOKUPS = (
    f"/members/{WRITER}",
    f"/keywords?keyword={KEYWORD}",
    "/leaderboard?metric=keywords",
    "/count?view=channels",
    f"/count?what=keyword:{KEYWORD}&view=channels",
    f"/count?channel={DESK}",
    "/analytics?days=30",
    *(
        f"/{page}={channel}"
        for page in (
            "leaderboard?channel",
            "leaderboard?metric=keywords&channel",
            "count?view=channels&channel",
            "count?view=members&channel",
            "settings?reset_channel",
            f"members/{WRITER}?channel",
        )
        for channel in (STAFF_AREA, LOUNGE, VAULT, SAFE)
    ),
)


async def pages(site: Site) -> None:
    for who, user, never in (
        ("the owner", OWNER, (MADE_UP, REMOVED)),
        ("an administrator", ADMIN, (MADE_UP, REMOVED)),
        ("a manager without access", MANAGER, (MADE_UP, REMOVED, *SECRET)),
        ("a member without access", WRITER, (MADE_UP, REMOVED, *SECRET)),
    ):
        manager = user != WRITER
        found = await site.walk(user, *(LOOKUPS if manager else ()))
        check(len(found) > (30 if manager else 0), f"{who} opens the pages ({len(found)})")
        for name in never:
            told = [path or "/" for path, text in found.items() if name in text]
            check(not told, f"no page tells {who} about {name!r} ({told})")
        check(any("front-desk" in text for text in found.values()), f"{who} still finds the channels both see")
        check(any(KEYWORD in text for text in found.values()), f"and the keyword that is counted ({who})")
        if user in (OWNER, ADMIN):
            check(any(SECRET[1] in text for text in found.values()), f"{who} still reads the private channel's name")


def section(text: str, start: str, end: str) -> str:
    return text[text.index(start) :].split(end, 1)[0]


async def lists(site: Site) -> None:
    """What a page says of a saved channel the person can't see: that it is hidden, by its ID, and it stays saved."""
    for who, user, unseen in (
        ("an administrator", ADMIN, {SAFE: "channel", VAULT: "category"}),
        ("a manager", MANAGER, {SAFE: "channel", VAULT: "category", LOUNGE: "channel", STAFF_AREA: "category"}),
    ):
        for path in ("/settings", "/swearjar", f"/keywords?keyword={KEYWORD}"):
            _, text = await site.get(path, user)
            for channel_id, kind in unseen.items():
                check(f"Hidden {kind} {channel_id}" in text, f"{path} calls {channel_id} a hidden {kind} for {who}")
            check("No longer in the server" not in text, f"{path} never says a hidden one is gone ({who})")
            offered = set(re.findall(r'value="(4\d\d)"', text))
            check(str(DESK) in offered or path == "/swearjar", f"{path} offers the channels {who} can see")
        _, text = await site.get("/analytics", user)
        check("Hidden channels" in text and "Hidden channel " not in text, f"{who} reads one row for the hidden ones")
    _, text = await site.get("/settings", MANAGER)
    check("A category you can't see" in text, "a menu says a channel is in a category the person can't see")


async def added_up(site: Site) -> None:
    """What was counted in the channels the person can't see is one row wherever counts are listed, so nobody reads how busy one of them is or what a member wrote in it."""
    for who, user, rank, everyone, words, keywords in (
        ("an administrator", ADMIN, 2, 36, 180, 3),
        ("a manager", MANAGER, 1, 52, 260, 6),
    ):
        _, text = await site.get("/count?view=channels&timeframe=all", user)
        row = f'<tr><td>{rank}</td><td>Hidden channels</td><td class="num">{everyone}</td></tr>'
        check(row in text, f"/count ranks {who}'s hidden channels as one")
        check("Hidden channel " not in text, f"and lists none of them ({who})")
        _, text = await site.get(f"/members/{WRITER}", user)
        months_say(text, words, keywords, f"a member's months for {who}")
    _, text = await site.get("", WRITER)
    months_say(text, 260, 6, "someone's own months")


def months_say(text: str, words: int, keywords: int, what: str) -> None:
    rows = re.findall(r"<tr>\s*<th scope=\"row\">(.*?)</th>\s*<td class=\"num\">([\d,]+)</td>", text, re.S)
    hidden = [(name, count) for name, count in rows if name.startswith("Hidden")]
    expected = [(f'Hidden channels<br><span class="muted">{KEYWORD} {keywords}</span>', str(words))]
    check(hidden == expected, f"{what} have one row for the hidden channels ({hidden})")
    check(any(name.startswith("#front-desk") for name, _ in rows), f"and one for each other channel ({len(rows)})")


async def refused(site: Site) -> None:
    """A channel the person can't see is refused like one that isn't there, wherever a page or a form takes one."""
    db = site.bot.db
    for who, user, targets in (("an administrator", ADMIN, (SAFE,)), ("a manager", MANAGER, (SAFE, LOUNGE))):
        for target in targets:
            for page, missing in (
                (f"/leaderboard?channel={target}", "/leaderboard?channel=999"),
                (f"/settings?reset_channel={target}", "/settings?reset_channel=999"),
                (f"/members/{WRITER}?channel={target}", f"/members/{WRITER}?channel=999"),
                (f"/count?channel={target}&view=members", "/count?channel=999&view=members"),
            ):
                (status, text), (gone_status, gone) = await site.get(page, user), await site.get(missing, user)
                same = re.sub(r"\d{3,}|[\w-]{40,}", "#", text) == re.sub(r"\d{3,}|[\w-]{40,}", "#", gone)
                check(
                    status == gone_status == 200 and same,
                    f"{page.split('?')[0]} treats {target} like a gone one ({who})",
                )
            with mock.patch.object(db, "reset_counts", mock.AsyncMock()) as reset:
                await site.post(f"/members/{WRITER}", user, action="reset_member", channel=str(target), confirm="yes")
                await site.post("/settings", user, action="reset_channel", channel=str(target), confirm="yes")
            check(not reset.await_count, f"and {who} can't reset the counts in {target}")

    before = await db.jar_bundle(GUILD, include_tracking=True)
    await db.remove_watched_channels(GUILD, [SAFE, LOUNGE])
    await db.jar_set_channel_rule(GUILD, [SAFE, LOUNGE], None)
    await site.post("/settings", MANAGER, action="add_channels", channel=str(LOUNGE))
    await site.post("/settings", ADMIN, action="add_channels", channel=str(SAFE))
    await site.post("/swearjar", MANAGER, action="rule_exclude", channel=str(LOUNGE))
    watched, _ = await db.get_guild_tracking_config(GUILD)
    check(not watched & {SAFE, LOUNGE}, f"nobody adds a channel they can't see to the list ({watched})")
    check(LOUNGE not in (await db.jar_bundle(GUILD))["rules"], "nor to the swear jar's")
    await db.add_watched_channels(GUILD, [SAFE, LOUNGE])
    await db.jar_set_channel_rule(GUILD, [SAFE, LOUNGE], "exclude")
    after = await db.jar_bundle(GUILD, include_tracking=True)
    check(before == after, "(the lists are as they were)")


async def goal(site: Site) -> None:
    db = site.bot.db
    _, text = await site.get("/swearjar", MANAGER)
    check(f"Hidden channel {LOUNGE}" in section(text, 'id="jar-goal-title"', "</section>"), "the goal's hidden channel")
    await site.post("/swearjar", MANAGER, action="goal_update", channel=str(LOUNGE))
    check(
        (await db.jar_goal(GUILD))["channel_id"] == LOUNGE, "a goal's saved channel stays when the form sends it back"
    )
    await site.post("/swearjar", MANAGER, action="goal_set", label="Bowling", amount="20", channel=str(LOUNGE))
    saved = await db.jar_goal(GUILD)
    check((saved["label"], saved["channel_id"]) == ("Bowling", LOUNGE), f"in a new goal too ({saved})")
    with mock.patch("web.swearjar.can_ping_everyone", return_value=False):
        for action in ("goal_update", "goal_set"):
            status, text = await site.post(
                "/swearjar", MANAGER, action=action, label="Loud", amount="20", channel=str(LOUNGE), ping="yes"
            )
            check(
                status == 422 and "Mention Everyone" in text and SECRET[1] not in text,
                f"why it can't ping everyone there doesn't name it ({action}, {status}, {text})",
            )
    await site.post("/swearjar", MANAGER, action="goal_update", channel=str(DESK))
    check((await db.jar_goal(GUILD))["channel_id"] == DESK, "one they can see can be picked")
    for action in ("goal_update", "goal_set"):
        await site.post(
            "/swearjar", MANAGER, action=action, label="Sneaky", amount="20", confirm="yes", channel=str(LOUNGE)
        )
        saved = await db.jar_goal(GUILD)
        check((saved["label"], saved["channel_id"]) == ("Bowling", DESK), f"but not a hidden one ({action}: {saved})")
    await db.jar_set_goal(GUILD, "Pizza party", 500, SAFE, False)
    for who, user in (("an administrator", ADMIN), ("a manager", MANAGER)):
        _, text = await site.get("/swearjar", user)
        check(
            f"Hidden channel {SAFE}" in section(text, 'id="jar-goal-title"', "</section>"),
            f"a goal's channel that WordCounter can't see any more is still listed for {who}",
        )
        for action in ("goal_update", "goal_set"):
            status, _ = await site.post(
                "/swearjar",
                user,
                action=action,
                label=f"Goal of {user}",
                amount="500",
                confirm="yes",
                channel=str(SAFE),
            )
            saved = await db.jar_goal(GUILD)
            check(
                status == 200 and saved["channel_id"] == SAFE,
                f"and the form that sends it back is saved with it ({action}: {status}, {saved})",
            )
        check(saved["label"] == f"Goal of {user}", f"in a goal that replaces it ({who}: {saved})")


async def keyword_rule(site: Site) -> None:
    db = site.bot.db
    before = (await db.get_rules(GUILD)).keyword(KEYWORD)

    async def send(channel, alert, **more):
        return await site.post(
            "/keywords",
            MANAGER,
            action="rule",
            keyword=KEYWORD,
            match_mode=before.match_mode,
            channel_mode="only",
            people_mode="everyone",
            alert_mode="milestone",
            alert_step=str(before.alert_step),
            alert_cooldown=str(before.alert_cooldown),
            alert_channel=str(alert),
            channel=str(channel),
            **more,
        )

    _, text = await site.get(f"/keywords?keyword={KEYWORD}", MANAGER)
    alerts = section(text, 'name="alert_channel"', "</select>")
    check(f'value="{LOUNGE}" selected' in alerts, "the saved alert channel stays picked on the page")
    check(str(SAFE) not in alerts, "and no other hidden channel is offered")
    status, _ = await send(LOUNGE, LOUNGE)
    now = (await db.get_rules(GUILD)).keyword(KEYWORD)
    check(
        status == 200 and now.channels == {LOUNGE} and now.alert_channel_id == LOUNGE,
        f"a rule's hidden channels stay when the form sends them back ({status}, {now.channels})",
    )
    await send(DESK, DESK)
    for channel, alert, what in ((LOUNGE, DESK, "count in"), (DESK, LOUNGE, "post alerts to")):
        status, text = await send(channel, alert)
        now = (await db.get_rules(GUILD)).keyword(KEYWORD)
        check(
            status == 422 and now.channels == {DESK} and now.alert_channel_id == DESK,
            f"a manager can't {what} a channel they can't see ({status}, {now.channels}, {now.alert_channel_id})",
        )
        check(SECRET[1] not in text, "and the refusal doesn't name it")
    # The record of how the page was opened comes from the browser, so a channel written into it by hand is no more allowed than one ticked by hand.
    desk_rule = replace((await db.get_rules(GUILD)).keyword(KEYWORD), channel_mode="server", channels=frozenset())
    await db.save_keyword_rule(GUILD, desk_rule)
    forged = replace(desk_rule, channels=frozenset({LOUNGE}), alert_channel_id=LOUNGE)
    status, _ = await send(LOUNGE, LOUNGE, seen=rules_pages.seen_text(forged, rules_pages.RULE_FIELDS))
    now = (await db.get_rules(GUILD)).keyword(KEYWORD)
    check(
        status == 422 and not now.channels and now.alert_channel_id == DESK,
        f"nor by saying the page was opened with it ({status}, {now.channels}, {now.alert_channel_id})",
    )
    await db.save_settings(GUILD, {}, command_channels=[DESK])
    settings = (await db.get_rules(GUILD)).settings
    forged = replace(settings, command_channels=frozenset({LOUNGE}))
    names = rules_pages.page_fields("display")
    sent = {name: str(getattr(settings, name)) for name in names if type(getattr(settings, name)) in (int, str)}
    for opened, channel, wanted in ((settings, DESK, 200), (forged, LOUNGE, 422)):
        seen = rules_pages.seen_text(opened, names)
        status, _ = await site.post("/rules/display", MANAGER, **sent, command_channel=str(channel), seen=seen)
        now = (await db.get_rules(GUILD)).settings
        check(
            status == wanted and now.command_channels == {DESK},
            f"command channels are checked against the saved ones too ({status}, {now.command_channels})",
        )
    await db.save_settings(GUILD, {}, command_channels=[LOUNGE, SAFE, DESK])
    await db.save_keyword_rule(GUILD, before)


async def a_category(site: Site) -> None:
    """A lookup in a category reads the channels the person sees in it, and says when that isn't all of them."""
    _, text = await site.get(f"/count?what=messages&timeframe=all&channel={STAFF_AREA}&view=channels", ADMIN)
    check("front-desk" in text and SECRET[1] in text, "an administrator counts both channels in the private category")
    guild = site.bot.get_guild(GUILD)
    area = guild.get_channel(STAFF_AREA)
    with mock.patch.object(area, "_overwrites", []):
        _, text = await site.get(f"/count?what=messages&timeframe=all&channel={STAFF_AREA}&view=channels", MANAGER)
        shown = section(text, 'id="result-title"', "</section>")
        check("front-desk" in shown, "a manager who sees the category counts the channel they see in it")
        check(SECRET[1] not in shown and str(LOUNGE) not in shown, "and not the one they don't")
        check("can't see" in shown, "and is told that some of it is left out")
        _, text = await site.get(f"/count?what=messages&channel={DESK}", MANAGER)
        check(
            "can't see" not in section(text, 'id="result-title"', "</section>"), "a single channel says nothing of it"
        )


async def keyword_back(site: Site) -> None:
    """A keyword put back on the list, in any case, shows with the counts it had."""
    db = site.bot.db
    await db.add_keywords(GUILD, [REMOVED.upper()])
    # A keyword's list and its counts can hold two spellings, from databases that counted each one apart.
    site.bot.conn.execute("UPDATE keyword SET keyword = ? WHERE keyword = ?", (REMOVED.upper(), REMOVED))
    site.bot.conn.commit()
    listed = await db.get_keywords(GUILD)
    check(REMOVED.upper() in listed, f"(it is on the list in another case: {listed})")
    for path, user in (("", WRITER), (f"/members/{WRITER}", OWNER), ("/leaderboard?metric=keywords", OWNER)):
        _, text = await site.get(path, user)
        check(REMOVED in text, f"{path or '/'} shows a keyword that is back on the list")
    await db.replace_keywords(GUILD, [])
    _, text = await site.get("/leaderboard?metric=keywords", OWNER)
    check("No keywords to show." in text, "with no keyword on the list, the leaderboard says there is none to show")
    check(KEYWORD not in text and REMOVED not in text, "and names none")


async def main() -> None:
    discord_shims.install_channel_obfuscation_shim()
    bot = live_bot(server())
    await fill(bot)
    check(
        discord_shims.is_obfuscated_channel(bot.get_guild(GUILD).get_channel(SAFE)), "the server has a hidden channel"
    )
    app = wc_web.create_app(bot)
    # More pages are opened here at once than the site lets one person open.
    with mock.patch.object(dashboard, "REQUESTS", core.RateLimit(1000, 30.0)):
        await run(app, bot)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


async def run(app, bot) -> None:
    async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:
        site = Site(client, bot)
        await pages(site)
        await lists(site)
        await added_up(site)
        await refused(site)
        await goal(site)
        await keyword_rule(site)
        await a_category(site)
        await keyword_back(site)


asyncio.run(main())
sys.exit(1 if FAILS else 0)
