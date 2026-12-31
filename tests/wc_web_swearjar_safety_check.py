"""Checks the swear jar page of the dashboard, form by form: every action does the same with the script and without it, only somebody who manages the server can use one, and nothing that is sent to it or named in Discord breaks the page.

It runs the real site and the real database code on SQLite, with a server made by discord.py, like wc_web_swearjar_forms_check.py, which has the page's own checks and the parts used here. Parts can be named after the file, to run only those.

    python tests/wc_web_swearjar_safety_check.py
"""

from __future__ import annotations

import asyncio
import html
import sys
import types
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
import discord
from wc_web_swearjar_forms_check import (
    CHANGES,
    FAILS,
    FINES,
    GUILD,
    JSON,
    LOCKED,
    MANAGER,
    MANAGER_ROLE,
    OPEN,
    OWNER,
    POTTY,
    QUIET,
    REFUSED,
    Forms,
    Page,
    check,
    main,
    server,
)
from yarl import URL

from cogs.utils.jar import WORD_TABS
from live_site import member_payload, sign_in
from web import core
from web.swearjar import ACTIONS

PATH = f"/dashboard/{GUILD}/swearjar"
PLAIN, TIMED_OUT, STRANGER = 43, 44, 45
# A form that works for every action, from the state `start` makes. The goal's forms are read from the page, because they name the goal they were opened for.
WORKS = CHANGES | {
    "words_drop": {"word": ["pog"]},
    "rule_include": {"channel": [str(QUIET)]},
    "goal_set": {"label": "Bowling", "amount": "20", "channel": str(OPEN), "currency": "money", "confirm": "yes"},
    "goal_update": {"channel": str(QUIET)},
    "goal_end": {"confirm": "yes"},
}
ODD = (
    "",
    "\x00",
    "²",
    "-1",
    "1e5",
    "9" * 400,
    "\u202e\u200b",
    "\r\nSet-Cookie: x=1",
    "<script>alert(1)</script>",
    "'\"`&",
    "😀" * 500,
)


def crowd() -> dict:
    """The server with a member who can't manage it, and one who could but is timed out."""
    payload = server()
    payload["members"] += [
        member_payload(PLAIN),
        member_payload(TIMED_OUT, MANAGER_ROLE, timed_out_until="2099-01-01T00:00:00+00:00"),
    ]
    return payload


def tables(page: Page) -> dict[str, list]:
    """Every row of the jar's tables, without when it was written."""
    names = [name for (name,) in page.bot.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    kept = {}
    for name in sorted(name for name in names if name.startswith("jar_")):
        rows = page.bot.conn.execute(f"SELECT * FROM `{name}`")
        columns = [column[0] for column in rows.description]
        times = {"started", "ended"} if name == "jar_coverage" else {"started_at", "completed_at"}
        kept[name] = sorted(
            str({key: value for key, value in zip(columns, row) if key not in times}) for row in rows.fetchall()
        )
    return kept


async def start(page: Page) -> None:
    """The same jar every time: on, with a word of its own, a default word taken off, a channel exception, a member who owes and a goal with something in it."""
    for name in tables(page):
        page.bot.conn.execute(f"DELETE FROM `{name}`")
    page.bot.conn.execute("INSERT INTO jar_members (guild_id, user_id, balance) VALUES (?, ?, -3)", (GUILD, OWNER))
    page.bot.conn.commit()
    await page.send("jar_on")
    await page.db.jar_set_channel_rule(GUILD, [OPEN], "include")
    await page.send("words_add", words="pog", tier="2")
    await page.send("words_drop", word=["hell"])
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    async with page.db.db_session:
        await page.db.db.execute("UPDATE jar_goals SET progress = 3")
        await page.db.db.commit()


async def form_for(page: Page, action: str) -> dict:
    """The form that works for this action, as the page is now."""
    opened = await page.opened(action) if action.startswith("goal_") else {}
    return opened | WORKS[action]


async def same_without_the_script(page: Page) -> None:
    """Every action writes the same and says the same with the script and without it, and a form that is refused writes nothing either way."""
    check(set(WORKS) == set(ACTIONS), f"every action is tried ({set(WORKS) ^ set(ACTIONS)})")
    for action in ACTIONS:
        await start(page)
        before = tables(page)
        status, said = await page.send(action, **await form_for(page, action))
        with_script = tables(page)
        check(status == 200 and said["ok"], f"{action} works with the script ({status}, {said})")
        # Turning a jar on that is on changes nothing.
        check((with_script != before) == (action != "jar_on"), f"{action} writes something")
        await start(page)
        status, to = await page.send(action, script=False, **await form_for(page, action))
        code = parse_qs(urlsplit(to).query).get("msg", [""])[0]
        check(
            status == 302 and to.startswith(f"{PATH}?"), f"{action} leads back to the page without it ({status}, {to})"
        )
        check(core.MESSAGES.get(code, ("", ""))[1] == said["message"], f"{action}: with the same message ({code})")
        check(said["location"].partition("#")[0] == to.replace(f"&msg={code}", ""), f"{action}: at the same address")
        check(tables(page) == with_script, f"{action} writes the same without it")
        page_text = await page.read(to.removeprefix(PATH))
        check(said["message"] in page_text, f"{action}: and the page says so")
    await start(page)
    before = tables(page)
    for action, fields in REFUSED:
        # A goal runs here, so its settings are refused for being another goal's.
        fields = {"started_at": "1.5"} if action == "goal_update" else fields
        status, said = await page.send(action, **fields)
        plain, shown = await page.send(action, script=False, **fields)
        what = f"{action} with {fields}"
        if plain == 302:
            code = parse_qs(urlsplit(shown).query).get("msg", [""])[0]
            check(core.MESSAGES[code] == ("error", said["message"]), f"{what}: refused by the same message ({code})")
        else:
            told = [said["message"], *said["errors"].values()]
            check(plain == 400 and all(text in shown for text in told), f"{what}: told the same ({plain}, {told})")
        check(status == 422 and tables(page) == before, f"{what}: nothing is written ({status})")


async def ask(page: Page, headers: dict, data=None) -> aiohttp.ClientResponse:
    """Opens the page as somebody, or sends it a form."""
    send = page.client.get if data is None else page.client.post
    answer = await send(PATH, headers=headers, allow_redirects=False, **({} if data is None else {"data": data}))
    await answer.read()
    return answer


async def who_may(page: Page) -> None:
    """The page and each of its forms are for a member with Manage Server as Discord has it now. Anyone else, a form without this login's token and one from another site change nothing."""
    await start(page)
    before = tables(page)

    async def unknown(*_):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="x"), {"code": 10007, "message": "x"})

    page.bot.http.get_member = unknown
    people = {user: sign_in(page.bot, user) for user in (PLAIN, TIMED_OUT, STRANGER)}
    manager, token = page.headers, page.token

    async def refused(who: str, headers: dict, sent: str | None, expected: int, script: int, opens: int | None) -> None:
        if opens is not None:
            answer = await ask(page, headers)
            check(answer.status == opens, f"{who}: the page answers {opens} ({answer.status})")
            check("jar-status-title" not in await answer.text(), f"{who}: and shows nothing of it")
        page.cog.reset_mock()
        got = set()
        for action, fields in WORKS.items():
            data = [("action", action)] + ([("csrf", sent)] if sent is not None else [])
            for name, value in fields.items():
                data += [(name, one) for one in (value if isinstance(value, list) else [value])]
            got.add(((await ask(page, headers, data)).status, (await ask(page, headers | JSON, data)).status))
        check(got == {(expected, script)}, f"{who}: every form is refused with {expected} and {script} ({got})")
        check(tables(page) == before and not page.cog.mock_calls, f"{who}: and nothing changed")

    await refused("a member who can't manage the server", *people[PLAIN], 403, 403, 403)
    await refused("a manager who is timed out", *people[TIMED_OUT], 403, 403, 403)
    await refused("somebody who isn't in the server", *people[STRANGER], 404, 404, 404)
    await refused("somebody signed out", {}, token, 302, 401, 302)
    await refused("a form with another login's token", manager, people[PLAIN][1], 302, 403, None)
    await refused("a form without a token", manager, None, 302, 403, None)
    for name, value in (("Origin", "https://evil.example"), ("Sec-Fetch-Site", "cross-site")):
        await refused(f"a form sent with {name}: {value}", manager | {name: value}, token, 403, 403, None)
    for banned in (MANAGER, GUILD):
        page.bot.blacklisted.add(banned)
        await refused(f"with {banned} banned from the bot", manager, token, 403, 403, 403)
        page.bot.blacklisted.discard(banned)
    # The permission is asked about at every form, not only at the login.
    role = page.guild.get_role(MANAGER_ROLE)
    had, role._permissions = role._permissions, 0
    await refused("a manager who lost the permission meanwhile", manager, token, 403, 403, 403)
    role._permissions = had
    status, _ = await page.send("mode", mode="delete")
    check(status == 200, f"and the manager's own form is saved ({status})")
    # An expired form leads back to the word list that was open.
    page.token = "expired"
    for query, back in (
        ("", "?msg=expired_form"),
        ("?lang=pl", "?lang=pl&msg=expired_form"),
        ("?msg=fines_saved&lang=yours", "?lang=yours&msg=expired_form"),
        ("?lang=%0d%0ax%26msg%3dy", "?lang=%0D%0Ax%26msg%3Dy&msg=expired_form"),
    ):
        _, to = await page.send("mode", script=False, query=query, mode="react")
        check(to == PATH + back, f"an expired form sent from {query!r} leads to {to}")
        status, said = await page.send("mode", query=query, mode="react")
        check((status, said["location"]) == (403, PATH + back), f"also with the script ({status}, {said['location']})")
    # Bytes that are no text can't be sent on as they are, and are no error either.
    broken = URL(f"{PATH}?lang=%ff%ed%a0%80", encoded=True)
    answer = await page.client.post(broken, headers=page.headers, data={"csrf": "x"}, allow_redirects=False)
    check(answer.status == 302, f"a broken address leads back too ({answer.status}, {answer.headers.get('Location')})")


async def kept_to_the_browser(page: Page) -> None:
    """The page and every answer to a form are never stored or listed, and may only run the site's own script."""
    await start(page)
    token = page.token
    answers = {
        "the page": await ask(page, page.headers),
        "a saved form": await ask(page, page.headers, {"csrf": token, "action": "mode", "mode": "react"}),
        "a refused form": await ask(page, page.headers, {"csrf": token, "action": "fines"} | FINES | {"unit": "0"}),
        "the script's answer": await ask(page, page.headers | JSON, {"csrf": token, "action": "mode", "mode": "react"}),
    }
    for what, answer in answers.items():
        policy = answer.headers.get("Content-Security-Policy", "")
        check(answer.headers.get("Cache-Control") == "no-store", f"{what} isn't stored")
        check("noindex" in answer.headers.get("X-Robots-Tag", ""), f"{what} isn't listed")
        check(answer.headers.get("X-Content-Type-Options") == "nosniff", f"{what} is what it says it is")
        allowed = "script-src 'self'" if what == "the page" else "script-src '"
        check(allowed in policy and "unsafe-inline" not in policy, f"{what} runs no script put into it ({policy})")
        check("frame-ancestors 'none'" in policy, f"{what} can't be framed")
    check([answer.status for answer in answers.values()] == [200, 302, 400, 200], "each answer is the one meant")
    check("Accept" in answers["the script's answer"].headers.get("Vary", ""), "the script's answer is told apart")


async def odd_values(page: Page) -> None:
    """Whatever is sent in place of a field, a file included, is a message or a saved form, never a server error, and never leads out of the page."""
    await start(page)
    for value in (*ODD, "//evil.example", "EN", "en&lang=pl", "yours/../..", "a" * 3000):
        answer = await ask(page, page.headers)
        shown = await page.client.get(f"{PATH}?lang={quote(value, safe='')}", headers=page.headers)
        check(shown.status == 200, f"?lang={value[:20]!r} opens the page ({shown.status})")
        check(
            await shown.text() == await answer.text() or value in WORD_TABS, f"?lang={value[:20]!r}: on the first list"
        )
        status, to = await page.send("mode", script=False, mode="react", tab=value)
        lang = parse_qs(urlsplit(to).query).get("lang")
        check(
            status == 302 and to.startswith(f"{PATH}?") and lang == [next(iter(WORD_TABS))], f"tab={value[:20]!r}: {to}"
        )
    wrong = []
    for action in ACTIONS:
        fields = await form_for(page, action)
        whole = [("csrf", page.token), ("action", action)]
        for name, value in fields.items():
            whole += [(name, one) for one in (value if isinstance(value, list) else [value])]
        for field in {name for name, _ in whole} - {"csrf"}:
            rest = [pair for pair in whole if pair[0] != field]
            sent = [aiohttp.FormData([*rest, (field, odd)]) for odd in ODD]
            sent.append(aiohttp.FormData([*rest, (field, ODD[4]), (field, ODD[5])]))
            upload = aiohttp.FormData(rest)
            upload.add_field(field, b"\x89PNG", filename="a.png", content_type="image/png")
            for data in (*sent, upload):
                answer = await ask(page, page.headers, data)
                to = answer.headers.get("Location", PATH)
                if answer.status not in (302, 400) or not to.startswith(PATH) or "Set-Cookie" in answer.headers:
                    wrong.append((action, field, answer.status, to))
    check(not wrong, f"odd values and files are answered on the page ({len(wrong)}: {wrong[:4]})")
    for field in ("csrf", "action"):
        await start(page)
        before = tables(page)
        data = aiohttp.FormData([("mode", "delete"), ("csrf" if field == "action" else "action", page.token)])
        data.add_field(field, b"mode", filename="a.txt", content_type="text/plain")
        to = (await ask(page, page.headers, data)).headers.get("Location", "")
        check("msg=" in to and tables(page) == before, f"a file for {field} changes nothing ({to})")


async def names_stay_text(page: Page) -> None:
    """What people named in Discord or typed into a form is shown as text."""
    bad = "<img src=x onerror=alert(1)>\"'&"
    await start(page)
    page.guild.name = bad
    page.guild.get_channel(QUIET).name = bad
    page.guild.get_channel(LOCKED).name = bad
    page.guild.get_role(POTTY).name = bad
    await page.db.jar_update(GUILD, currency="tokens", token_name=bad, token_plural=bad, potty_role_id=POTTY)
    await page.db.jar_set_channel_rule(GUILD, [QUIET], "exclude")
    await page.db.jar_set_goal(GUILD, bad, 40, LOCKED, False)
    raw = await (await ask(page, page.headers)).text()
    seen = html.unescape(raw).count(bad)
    check("<img src=x" not in raw and seen >= 8, f"names are text on the page ({seen} of them)")
    typed = {
        "fines": FINES | {"unit": bad, "token_name": bad, "token_plural": bad, "tier1": bad},
        "words_add": {"words": bad, "tier": bad},
        "goal_set": {"label": bad, "amount": bad, "channel": bad},
        "roles": {"potty_role_id": bad, "clean_role_id": bad},
    }
    for action, fields in typed.items():
        answer = await ask(page, page.headers, {"csrf": page.token, "action": action} | fields)
        raw = await answer.text()
        check(answer.status == 400 and "<img src=x" not in raw, f"{action}: what was typed is text ({answer.status})")
    answer = await ask(
        page, page.headers | JSON, {"csrf": page.token, "action": "words_add", "words": bad, "tier": "1"}
    )
    check(answer.content_type == "application/json", f"the script gets data and not a page ({answer.content_type})")


async def every_state(page: Page) -> None:
    """The page opens in every state the jar can be in, and between them its forms offer every action there is and no other."""
    offered = set()

    async def opens(what: str, *has: str) -> None:
        for tab in WORD_TABS:
            answer = await page.client.get(f"{PATH}?lang={tab}", headers=page.headers)
            text = html.unescape(await answer.text())
            check(answer.status == 200 and all(part in text for part in has), f"{what}, {tab}: opens ({answer.status})")
            for form in Forms(await answer.text()).found:
                offered.update(form.get("action", ()))

    await opens("before anything is set", "The jar is off", "Set goal")
    await start(page)
    await opens(
        "with a goal and words of its own", "The jar is on", "Pizza", "Your changes: 1 added, 0 moved, 1 taken off"
    )
    await page.send("fines", **FINES | {"currency": "tokens"})
    await opens("fined in tokens", "Jar Dimes")
    await page.send("language", lang="pl", state="on")
    await opens("in both languages", "Turn off English", "Turn off Polish")
    await page.send("language", lang="en", state="off")
    await opens("in Polish only", "Turn on English", "Turn off Polish")
    async with page.db.db_session:
        await page.db.db.execute("UPDATE jar_goals SET progress = target, completed_at = started_at")
        await page.db.db.commit()
    await opens("with a goal that was reached", "Pizza")
    for channel in list(page.guild.channels):
        page.guild._remove_channel(channel)
    await opens("in a server without a channel", "Deleted channel")
    check(offered - {""} == set(ACTIONS), f"every action has its form ({offered ^ set(ACTIONS)})")


PARTS = (same_without_the_script, who_may, kept_to_the_browser, odd_values, names_stay_text, every_state)

if __name__ == "__main__":
    asyncio.run(main(PARTS, crowd))
    sys.exit(1 if FAILS else 0)
