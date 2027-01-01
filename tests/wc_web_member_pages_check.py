r"""Checks that the member pages of a server's dashboard are only about that server's people: someone who was never in it, a banned person and an ID that can't exist get the 404 of a missing page, with no name or avatar in it, and a reset for them writes nothing. A former member with counts, an analysis or a jar there still has a page, and so does a member the bot's own list is missing. The member list also opens while the bot has no user yet, a timed-out administrator is told about their timeout, and no reset can be for the member 0.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_member_pages_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import types
from dataclasses import replace
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from live_site import (  # noqa: E402
    ADMINISTRATOR,
    MANAGE_SERVER,
    guild_payload,
    live_bot,
    member_payload,
    role_payload,
    sign_in,
)

import web as wc_web  # noqa: E402

FAILS = []
MANAGER, MEMBER, STRANGER, BANNED, LEFT, ANALYZED, FINED = 42, 43, 777777, 888888, 501, 502, 503
BANNED_HERE, TIMED_OUT_ADMIN, TIMED_OUT = 44, 45, 46
# Someone in the server whom the bot's member list doesn't have, and a former member whose reset is pressed twice.
UNLISTED, PRESSED_TWICE = 47, 504
# Long enough to be read as IDs in a list of people.
FAR_AWAY, FAR_AWAY_BANNED = 123456789012345678, 223456789012345678


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def main() -> None:
    bot = live_bot(
        guild_payload(
            1,
            [
                member_payload(MANAGER, 11),
                member_payload(MEMBER),
                member_payload(BANNED_HERE),
                member_payload(TIMED_OUT_ADMIN, 12, timed_out_until="2999-01-01T00:00:00+00:00"),
                member_payload(TIMED_OUT, timed_out_until="2999-01-01T00:00:00+00:00"),
            ],
            [role_payload(11, MANAGE_SERVER), role_payload(12, ADMINISTRATOR)],
        ),
        guild_payload(
            2,
            [
                member_payload(STRANGER, name="SecretStranger"),
                member_payload(BANNED, name="SecretBanned"),
                member_payload(FAR_AWAY, name="SecretFarAway"),
                member_payload(FAR_AWAY_BANNED, name="SecretFarAwayBanned"),
            ],
        ),
    )

    async def ask_discord(guild_id, user_id):
        if (int(guild_id), int(user_id)) == (1, UNLISTED):
            return member_payload(UNLISTED, name="Not on the list")
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="x"), {"code": 10007, "message": "x"})

    bot.http.get_member = ask_discord
    bot.blacklisted |= {BANNED, BANNED_HERE, FAR_AWAY_BANNED}
    bot.conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (1, ?, 5)", (LEFT,))
    bot.conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (1, ?, 5)", (BANNED,))
    bot.conn.execute("INSERT INTO analyzed_users (guild_id, user_id) VALUES (1, ?)", (ANALYZED,))
    bot.conn.execute("INSERT INTO jar_members (guild_id, user_id, balance) VALUES (1, ?, -3)", (FINED,))
    bot.conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (2, ?, 5)", (STRANGER,))
    bot.conn.commit()
    headers, token = sign_in(bot, MANAGER)
    wiped = lambda: bot.conn.execute("SELECT user_id FROM count_resets ORDER BY user_id").fetchall()  # noqa: E731

    async with TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:
        for label, target in (
            ("someone only in another server", STRANGER),
            ("a banned person with counts here", BANNED),
            ("a banned person who is in the server", BANNED_HERE),
            ("an ID nobody has", 999999),
            ("the ID 0", 0),
        ):
            page = await client.get(f"/dashboard/1/members/{target}", headers=headers)
            body = await page.text()
            check(page.status == 404, f"{label} has no member page ({page.status})")
            check(
                "Secret" not in body and f"avatars/{target}/" not in body,
                f"the answer about {label} says nothing of them",
            )
            for action in ("reset_member", "reanalyze_member", "reset_jar"):
                sent = await client.post(
                    f"/dashboard/1/members/{target}",
                    headers=headers,
                    data={"csrf": token, "action": action, "confirm": "yes"},
                    allow_redirects=False,
                )
                if target in (STRANGER, 999999):
                    # The same answer as for a former member whose last record a reset has just taken.
                    refused = sent.status == 302 and "msg=nothing_recorded" in sent.headers["Location"]
                else:
                    refused = sent.status == 404
                check(refused, f"{action} for {label} is refused ({sent.status}, {sent.headers.get('Location')})")
        check(wiped() == [], f"no reset is noted for any of them ({wiped()})")

        page = await client.get(f"/dashboard/1/members/{UNLISTED}", headers=headers)
        body = await page.text()
        check(
            page.status == 200 and "Not on the list" in body and "Former member" not in body,
            f"a member the bot's list is missing has a page, under their name ({page.status})",
        )
        sent = await client.post(
            f"/dashboard/1/members/{UNLISTED}",
            headers=headers,
            data={"csrf": token, "action": "reset_member", "confirm": "yes"},
            allow_redirects=False,
        )
        after = await client.get(sent.headers.get("Location", "/nowhere"), headers=headers)
        check(
            f"members/{UNLISTED}?msg=counts_reset" in sent.headers.get("Location", "") and after.status == 200,
            f"and can be reset ({sent.status}, {after.status})",
        )
        bot.conn.execute("DELETE FROM count_resets")
        bot.conn.commit()

        bot.conn.execute("INSERT INTO message_user (guild_id, user_id, messages) VALUES (1, ?, 5)", (PRESSED_TWICE,))
        bot.conn.commit()
        presses = [
            await client.post(
                f"/dashboard/1/members/{PRESSED_TWICE}",
                headers=headers,
                data={"csrf": token, "action": "reset_member", "confirm": "yes"},
                allow_redirects=False,
            )
            for _ in range(2)
        ]
        told = [re.search(r"msg=(\w+)", press.headers.get("Location", "")) for press in presses]
        told = [found and found[1] for found in told]
        check(
            told == ["counts_reset", "nothing_recorded"],
            f"a second press of a former member's reset says there is nothing left ({told}, {presses[1].status})",
        )
        after = await client.get(presses[1].headers.get("Location", "/nowhere"), headers=headers)
        check(
            after.status == 200 and "Nothing is recorded about that person" in await after.text(),
            f"on the member list ({after.status})",
        )

        for label, target in (
            ("a member with nothing counted", MEMBER),
            ("a former member with counts", LEFT),
            ("a former member who was analyzed", ANALYZED),
            ("a former member with a jar, also while the jar is off", FINED),
        ):
            page = await client.get(f"/dashboard/1/members/{target}", headers=headers)
            check(page.status == 200, f"{label} has a page ({page.status})")
            sent = await client.post(
                f"/dashboard/1/members/{target}",
                headers=headers,
                data={"csrf": token, "action": "reset_member", "confirm": "yes"},
                allow_redirects=False,
            )
            check(
                sent.status == 302 and "msg=counts_reset" in sent.headers["Location"] and (target,) in wiped(),
                f"{label} can be reset ({sent.status}, {sent.headers.get('Location')})",
            )
            after = await client.get(sent.headers["Location"], headers=headers)
            check(after.status == 200, f"the page after the reset of {label} opens ({after.status})")

        # An ID is taken as it is in a list of people, so the list can't be a way to read the name of anyone elsewhere.
        saved = await client.post(
            "/dashboard/1/rules/who",
            headers=headers,
            data={"csrf": token, "add_users": f"{FAR_AWAY}, {FAR_AWAY_BANNED}"},
            allow_redirects=False,
        )
        body = await (await client.get("/dashboard/1/rules/who", headers=headers)).text()
        check(
            saved.status == 302 and body.count(f"Not in this server ({FAR_AWAY})") == 1 and "Secret" not in body,
            f"the ignored members list gives only the ID of someone who isn't in the server ({saved.status})",
        )

        # The list never links to a page that isn't there.
        for address in ("/dashboard/1/members", f"/dashboard/1/members?q={BANNED}", "/dashboard/1/members?former=1"):
            body = await (await client.get(address, headers=headers)).text()
            check(
                f"/members/{BANNED}" not in body and f"/members/{BANNED_HERE}" not in body,
                f"{address} lists no banned person",
            )

        # While the bot has no user of its own yet (it starts, or a new session is on its way), in a server that counts bots.
        rules = await bot.db.get_rules(1)
        counting_bots = replace(rules, settings=replace(rules.settings, count_bots=True))
        with (
            mock.patch.object(bot.db, "get_rules", mock.AsyncMock(return_value=counting_bots)),
            mock.patch.object(bot._connection, "user", None),
        ):
            page = await client.get("/dashboard/1/members", headers=headers)
        check(page.status == 200, f"the member list opens before the bot knows its own user ({page.status})")

        for label, who, words in (
            ("a timed-out member with an administrator role", TIMED_OUT_ADMIN, "when your timeout ends"),
            ("a timed-out member with nothing to manage", TIMED_OUT, "Managers only"),
        ):
            theirs, _ = sign_in(bot, who)
            page = await client.get("/dashboard/1/settings", headers=theirs)
            body = await page.text()
            check(page.status == 403 and words in body, f"{label} is told what is in the way ({page.status})")

    # The website asks about a timeout as the commands do, which holds for a member that can't say.
    partial = types.SimpleNamespace(guild_permissions=discord.Permissions(manage_guild=True))
    check(wc_web.dashboard.manages(partial), "a member that can't say whether they are timed out goes by permissions")

    # An ID of 0 is how a reset for the whole server is noted, so nobody's reset may use it.
    before = wiped()
    for what, wipe in (
        ("reset", bot.db.reset_counts(1, 0)),
        ("a channel's reset", bot.db.reset_counts(1, 0, 101)),
        ("re-analysis", bot.db.allow_reanalysis(1, 0)),
    ):
        try:
            await wipe
            refused = None
        except Exception as error:
            refused = type(error)
        check(refused is ValueError and wiped() == before, f"{what} of the member 0 is refused ({refused})")

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
