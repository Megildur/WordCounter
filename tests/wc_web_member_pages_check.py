r"""Checks that the member pages of a server's dashboard are only about that server's people: someone who was never in it, a banned person and an ID that can't exist get the 404 of a missing page, with no name or avatar in it, and a reset for them writes nothing. A former member with counts, an analysis or a jar there still has a page.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_member_pages_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from live_site import MANAGE_SERVER, guild_payload, live_bot, member_payload, role_payload, sign_in  # noqa: E402

import web as wc_web  # noqa: E402

FAILS = []
MANAGER, MEMBER, STRANGER, BANNED, LEFT, ANALYZED, FINED = 42, 43, 777777, 888888, 501, 502, 503
BANNED_HERE = 44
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
            [member_payload(MANAGER, 11), member_payload(MEMBER), member_payload(BANNED_HERE)],
            [role_payload(11, MANAGE_SERVER)],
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
                check(sent.status == 404, f"{action} for {label} is refused ({sent.status})")
        check(wiped() == [], f"no reset is noted for any of them ({wiped()})")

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

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
