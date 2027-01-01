r"""Checks the public pages and the login routes (web/pages.py), asked of the real app: the home page while the database can't answer, what is logged about that, the address each page names and how long an answer may be kept, the command list, and where /login and /logout send people.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_pages_check.py
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sys
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils.config import SITE_URL  # noqa: E402
from cogs.utils.mysql import errors  # noqa: E402
from web import auth, core, pages  # noqa: E402

OperationalError = errors.OperationalError

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def home_without_totals() -> None:
    """The home page while the connection pool is closing."""
    bot = web_site.make_bot()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        bot.db.get_global_totals = mock.AsyncMock(
            side_effect=RuntimeError("Cannot acquire connection after closing pool")
        )
        response = await client.get("/")
        check(
            response.status == 200,
            f"a pool that is closing leaves the home page without its totals ({response.status})",
        )

        # The database's side raises one kept error to everyone who asks soon after a failed read, and a new one for the next read.
        handler, root = Outage(), logging.getLogger()
        root.addHandler(handler)
        try:
            for _ in range(2):
                bot.db.get_global_totals = mock.AsyncMock(side_effect=RuntimeError("closing"))
                for _ in range(5):
                    await client.get("/")
        finally:
            root.removeHandler(handler)
        check(
            len(handler.lines) == 2,
            f"two failed reads that ten visitors ran into are logged twice ({len(handler.lines)} lines)",
        )

        bot.db.get_global_totals = mock.AsyncMock(return_value=(1, 2))
        bot.db.waiting_at_start = True
        response = await client.get("/")
        check(
            response.status == 200 and not bot.db.get_global_totals.await_count,
            f"the totals aren't asked for while the bot is still starting ({response.status}, {bot.db.get_global_totals.await_count})",
        )


async def addresses_and_caches() -> None:
    """What the public addresses say about where they live and how long an answer may be kept."""
    bot = web_site.make_bot()
    headers, _ = web_site.sign_in(bot)
    core.load_templates()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for path, own in (("/tos", "/terms"), ("/terms", "/terms"), ("/privacy", "/privacy")):
            text = await (await client.get(path)).text()
            check(
                f'<link rel="canonical" href="{SITE_URL}{own}">' in text
                and f'<meta property="og:url" content="{SITE_URL}{own}">' in text,
                f"{path} names {own} as its address",
            )
        for path in ("/robots.txt", "/sitemap.xml"):
            for who in ({}, headers):
                response = await client.get(path, headers=who)
                check(
                    response.status == 200 and response.headers["Cache-Control"] == "public, max-age=3600",
                    f"{path} may be kept for an hour ({response.headers.get('Cache-Control')})",
                )
            response = await client.get(path, headers={"Cookie": f"{auth.SESSION_COOKIE}=stale"})
            check(
                auth.SESSION_COOKIE in response.cookies and "public" not in response.headers["Cache-Control"],
                f"{path} isn't kept for others when it takes a dead login cookie away ({response.headers.get('Cache-Control')})",
            )
        for path in ("/invite", "/support"):
            response = await client.get(path, allow_redirects=False)
            check(
                response.status == 302 and response.headers.get("Cache-Control") == "private, no-cache",
                f"{path} is asked for each time ({response.status}, {response.headers.get('Cache-Control')})",
            )
        for path in ("/embed/nope.json", "/embed/Not-one"):
            response = await client.get(path, headers=headers)
            text = await response.text()
            check(
                response.status == 404
                and response.content_type == "text/plain"
                and response.headers["Cache-Control"] == "no-store"
                and len(text) < 50,
                f"{path} is a line of text ({response.status}, {response.content_type}, {len(text)} characters)",
            )


async def command_list() -> None:
    """The command reference, before the commands are loaded and after."""
    bot = web_site.make_bot()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        response = await client.get("/commands")
        text = await response.text()
        check(
            response.status == 503 and response.headers.get("Retry-After") and "All 0" not in text,
            f"/commands says to try again while no command is loaded ({response.status})",
        )
        text = await (await client.get("/")).text()
        check(
            ">All commands</a>" in text and "All 0 commands" not in text, "and the home page's link to it has no count"
        )

        bot.tree = web_site.commands("stats", "count", menus=("User Stats", "Keyword Counts"))
        bot.all_loaded = False
        response, home = await client.get("/commands"), await (await client.get("/")).text()
        check(
            response.status == 503 and ">All commands</a>" in home,
            f"a list that is still growing isn't shown or counted as the whole one ({response.status})",
        )
        bot.all_loaded = True
        text = await (await client.get("/commands")).text()
        names = re.findall(r'<h3 class="cmd__name">([^<]+)</h3>', text)
        check(
            names == ["/count", "/stats", "Keyword Counts", "User Stats"],
            f"commands and right-click apps are in alphabetical order ({names})",
        )
        check(">All 2 commands</a>" in await (await client.get("/")).text(), "the home page counts the slash commands")
        for query, found in (("TIMEFRAME", 2), ("how far back", 2), ("about count", 1), ("nothing like it", 0)):
            text = await (await client.get("/commands", params={"q": query})).text()
            count = text.count('<h3 class="cmd__name">')
            check(count == found, f"searching {query!r} finds {count} (options are searched too)")
        text = await (await client.get("/commands", params={"anywhere": "1"})).text()
        check(" that work anywhere</span>" in text, "a list of what works anywhere says that it is one")


async def signing_in_and_out() -> None:
    """The answers of /login and /logout that a person can end up looking at."""
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:

        async def goes_to(path: str, headers=headers, data=None) -> str:
            method = "GET" if data is None else "POST"
            response = await client.request(method, path, data=data, headers=headers, allow_redirects=False)
            return response.headers.get("Location") or f"({response.status})"

        with mock.patch.object(pages, "DISCORD_CLIENT_SECRET", ""):
            place = await goes_to("/login")
            text = await (await client.get(place)).text()
            check(
                "Discord login isn&#39;t set up on this site yet." in text and "SECRET" not in text,
                "a site with no login set up says so, without the names of its settings",
            )
        with mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "secret"):
            for query, expected in (("", None), ("&refresh=1", "none"), ("&force=1", "consent")):
                place = await goes_to(f"/login?next=/dashboard{query}")
                prompt = parse_qs(urlsplit(place).query).get("prompt", [None])[0]
                check(
                    prompt == expected and (expected or place == "/dashboard"),
                    f"/login?next=/dashboard{query} for someone signed in: prompt {prompt}",
                )
            place = await goes_to("/login?next=/dashboard", headers={})
            check(parse_qs(urlsplit(place).query).get("prompt") == ["none"], "a first login asks Discord for no screen")
        text = await (await client.get("/dashboard", headers=headers)).text()
        check(
            "/login?next=/dashboard&amp;refresh=1" in text and "force=1" not in text,
            "the server list is loaded again without Discord's consent screen",
        )

        check(await goes_to("/logout") == "/", "opening /logout goes to the home page, and signs nobody out")
        check(not bot.db.revoke_web_session.await_count, "and no session was ended")
        place = await goes_to("/logout", data={"csrf": "old"})
        check(place == "/?msg=expired_form", f"an old Log out button says that it expired ({place})")
        check(not bot.db.revoke_web_session.await_count, "and it ended no session")
        check(
            "That form expired" in await (await client.get(place, headers=headers)).text(), "the home page shows that"
        )
        check(await goes_to("/logout", headers={}, data={"csrf": "old"}) == "/", "someone signed out just goes home")
        check(await goes_to("/logout", data={"csrf": token}) == "/?msg=logged_out", "a good one signs out")
        check(bot.db.revoke_web_session.await_count == 1, "and ends the session")

        # Each way a real Log out can go: (what, the form, extra headers, whether the session still exists, whether the database answers) and (where it leads, sessions ended: this one, all of them)
        form, everywhere = {"csrf": token}, {"csrf": token, "everywhere": "yes"}
        elsewhere = {"Origin": "https://evil.example"}
        for what, data, extra, alive, answers, leads, ended in (
            ("on every device", everywhere, {}, True, True, "/?msg=logged_out_everywhere", (0, 1)),
            ("on every device in an outage", everywhere, {}, True, False, "/?msg=logged_out_here", (0, 1)),
            ("on this device in an outage", form, {}, True, False, "/?msg=logged_out", (1, 0)),
            ("with a session that has ended", form, {}, False, True, "/?msg=logged_out", (1, 0)),
            ("on every device with one that has ended", everywhere, {}, False, True, "/?msg=logged_out_here", (1, 0)),
            ("on every device, nothing known of it", everywhere, {}, False, False, "/?msg=logged_out_here", (1, 0)),
            ("from another site", everywhere, elsewhere, True, True, None, (0, 0)),
        ):
            lost = None if answers else OperationalError(2013, "Lost connection to MySQL server during query")
            bot.db.revoke_web_session = mock.AsyncMock(side_effect=lost)
            bot.db.revoke_web_sessions = mock.AsyncMock(side_effect=lost)
            with mock.patch.dict(bot.db.sessions, clear=not alive):
                response = await client.post("/logout", data=data, headers={**headers, **extra}, allow_redirects=False)
            done = (bot.db.revoke_web_session.await_count, bot.db.revoke_web_sessions.await_count)
            cookie = response.cookies.get(auth.SESSION_COOKIE)
            check(
                response.headers.get("Location") == leads
                and response.status == (302 if leads else 403)
                and done == ended
                and (cookie is not None and cookie["max-age"] == "0") == bool(leads),
                f"logging out {what} ({response.status}, {response.headers.get('Location')}, {done}, {cookie})",
            )
        closed = "You've been banned from using WordCounter, so the dashboard is closed to you."
        for method, path, leads, status in (
            ("GET", "/dashboard", None, 403),
            ("POST", "/logout", "/?msg=logged_out", 302),
        ):
            bot.db.revoke_web_sessions = mock.AsyncMock()
            with mock.patch.object(bot, "blacklisted", {web_site.MANAGER}):
                response = await client.request(
                    method, path, data=everywhere if leads else None, headers=headers, allow_redirects=False
                )
            said = html.unescape(await response.text())
            check(
                (response.status, response.headers.get("Location")) == (status, leads)
                and bot.db.revoke_web_sessions.await_count == 1
                and (leads or ("Banned from WordCounter" in said and closed in said)),
                f"{method} {path} by a banned person, whose logins the ban ends ({response.status}, {response.headers.get('Location')})",
            )
        for code, words in (
            ("logged_out", "You're signed out."),
            ("logged_out_everywhere", "You're signed out on every browser and device."),
            (
                "logged_out_here",
                "You're signed out on this browser, but your other logins couldn't be ended, so they may still work. Log in again and press Log out everywhere to try once more.",
            ),
            ("login_banned", "You've been banned from using WordCounter, so the dashboard is closed to you."),
        ):
            shown = html.unescape(await (await client.get(f"/?msg={code}")).text())
            check(words in shown, f"?msg={code} says what happened, in the words Botzilla uses too")


class Outage(logging.Handler):
    """Every record that gets past the outage filter, which is on this handler as it is on the log file's."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []
        self.addFilter(resilience.OutageLogFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")


async def database_down() -> None:
    """What the website logs about a database that can't be reached: the outage's own line, and none for each request."""
    lost = OperationalError(2013, "Lost connection to MySQL server during query")
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    handler, root = Outage(), logging.getLogger()
    outage = resilience.tracker("database")
    user = {"id": "7", "username": "new", "name": "New", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}
    expired = auth.sign_session(user, auth.new_session_id())
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:

        async def home() -> int:
            bot.db.get_global_totals = mock.AsyncMock(side_effect=lost)
            return (await client.get("/")).status

        async def session_check() -> int:
            with mock.patch.object(bot.db, "web_session_user", mock.AsyncMock(side_effect=lost)):
                return (await client.get("/dashboard", headers=headers)).status

        async def old_cookie() -> int:
            bot.db.revoke_web_session = mock.AsyncMock(side_effect=lost)
            with mock.patch.object(auth, "read_session", lambda _: None):
                return (await client.get("/privacy", headers={"Cookie": f"{auth.SESSION_COOKIE}={expired}"})).status

        async def banned() -> int:
            bot.db.revoke_web_sessions = mock.AsyncMock(side_effect=lost)
            bot.blacklisted.add(web_site.MANAGER)
            try:
                return (await client.get("/dashboard", headers=headers)).status
            finally:
                bot.blacklisted.clear()

        async def logging_out() -> int:
            return (await client.post("/logout", data={"csrf": token}, headers=headers, allow_redirects=False)).status

        async def logging_in() -> int:
            bot.db.create_web_session = mock.AsyncMock(side_effect=lost)
            with (
                mock.patch.object(auth, "check_state", lambda *_: ("/dashboard", "verifier", False)),
                mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(user, []))),
            ):
                return (await client.get("/callback?code=abc&state=xyz", allow_redirects=False)).status

        root.addHandler(handler)
        try:
            for step, expected in (
                (home, 200),
                (session_check, 503),
                (old_cookie, 200),
                (banned, 403),
                (logging_out, 302),
                (logging_in, 302),
            ):
                outage.record_failure(lost)
                counted, handler.lines = outage.failures, []
                status = await step()
                check(
                    status == expected and not handler.lines and outage.failures == counted + 1,
                    f"{step.__name__}: counted on the outage instead of logged ({status}, {handler.lines}, {outage.failures - counted} counted)",
                )
        finally:
            root.removeHandler(handler)
            outage.record_recovery()


async def main() -> None:
    await home_without_totals()
    await addresses_and_caches()
    await command_list()
    await signing_in_and_out()
    await database_down()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
