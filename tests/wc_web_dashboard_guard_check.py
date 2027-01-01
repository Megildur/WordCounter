r"""Checks for WordCounter dashboard_guard parity: guild-blacklist existence oracle fix, POST-only CSRF fallback, unchunked guild visibility, and write rate limits.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_dashboard_guard_check.py
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import sys
import types
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from web import auth, core, dashboard  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def make_member(uid: int, manage_guild: bool = True, timed_out: bool = False):
    return types.SimpleNamespace(
        id=uid,
        display_name=f"User{uid}",
        name=f"user{uid}",
        bot=False,
        roles=[],
        guild_permissions=types.SimpleNamespace(manage_guild=manage_guild),
        is_timed_out=lambda: timed_out,
    )


async def handlers_check_themselves() -> None:
    """Every page of a server but someone's own stats is shut to a person without Manage Server by its own handler too, should the guard before it ever let them through."""
    person, server = make_member(5, manage_guild=False), types.SimpleNamespace(id=1, name="Server")
    pages, opened = 0, []
    for route in wc_web.create_app(types.SimpleNamespace(blacklisted=set())).router.routes():
        pattern = route.resource.canonical if route.resource is not None else ""
        if not pattern.startswith("/dashboard/{guild_id}/") or route.method == "HEAD":
            continue
        pages += 1
        for timed_out, wanted in ((False, dashboard.NotManager), (True, dashboard.TimedOut)):
            request = {"access": (server, person, False), "timed_out": timed_out}
            try:
                await route.handler(request)
            except wanted:
                continue
            except Exception as error:
                opened.append((pattern, route.method, type(error).__name__))
            else:
                opened.append((pattern, route.method, "answered"))
    check(pages >= 20 and not opened, f"each of the {pages} manager handlers refuses by itself ({opened})")


class FakeGuild:
    def __init__(self, gid: int, name: str, members=None, chunked: bool = True, fetch_result=None):
        self.id = gid
        self.name = name
        self._members = members or {}
        self.chunked = chunked
        self.icon = None
        self.members = list(self._members.values())
        self._fetch_result = fetch_result

    def get_member(self, uid: int):
        return self._members.get(uid)

    async def fetch_member(self, uid: int):
        if self._fetch_result is not None:
            return self._fetch_result
        import discord

        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")


def server_pages(app: web.Application):
    """Every address under /dashboard/<server>, as one in server 1, with the methods it takes."""
    taken: dict[str, set[str]] = {}
    for resource in app.router.resources():
        if resource.canonical.startswith("/dashboard/{guild_id}"):
            # A part that takes only certain words gets the first of them.
            path = re.sub(
                r"\(\?P<\w+>([^)]*)\)",
                lambda part: "1" if "[0-9]" in part[1] else part[1].split("|")[0],
                resource.get_info()["pattern"].pattern,
            )
            taken.setdefault(path.replace("\\", ""), set()).update(route.method for route in resource)
    return taken


async def wrong_methods(client: TestClient, app: web.Application, login_as) -> None:
    """An address asked for with a method it doesn't take goes through the guard like any other, so it never tells someone outside the server that the page exists."""
    manager, plain, stranger = (login_as(uid)[1] for uid in (42, 43, 99))
    pages = server_pages(app)
    check(len(pages) > 10, f"the dashboard's own addresses are tried ({len(pages)})")
    wrong = []
    for path, taken in pages.items():
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            if method in taken:
                continue
            for who, headers, expected in (
                # Nobody can log in from what a script gets from an /api/ address, so it is told instead of sent there.
                ("signed out", {}, 401 if "/api/" in path else 302),
                ("a stranger", stranger, 404),
                ("a member without Manage Server", plain, 403),
                ("a manager", manager, 405),
            ):
                dashboard.REQUESTS.hits.clear()
                answer = await client.request(method, path, headers=headers, allow_redirects=False)
                if answer.status != expected or (expected != 405 and "Allow" in answer.headers):
                    wrong.append(f"{who}: {method} {path} gave {answer.status} {answer.headers.get('Allow', '')}")
    check(not wrong, f"a wrong method never passes the guard ({len(wrong)} did, such as {wrong[:3]})")
    nowhere = [
        (await client.put(f"/dashboard/{number}/members", headers=manager)).status for number in (0, 555, "9" * 19)
    ]
    check(nowhere == [404] * 3, f"nor does it for an ID that is no server here ({nowhere})")
    lists = [(await client.put("/dashboard", headers=who, allow_redirects=False)).status for who in ({}, manager)]
    check(lists == [302, 405], f"the server list asks for a login first ({lists})")
    owner_page = set()
    for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
        for headers in ({}, manager):
            answer = await client.request(method, dashboard.OWNER_PAGE, headers=headers, allow_redirects=False)
            owner_page.add((answer.status, "Allow" in answer.headers))
    check(owner_page == {(404, False)}, f"the owner's page is a 404 for every method ({owner_page})")
    dashboard.REQUESTS.hits.clear()
    tries = [(await client.put("/dashboard/1/members", headers=manager)).status for _ in range(91)]
    check(tries[-1] == 429, f"wrong methods count toward the request limit ({tries[-1]})")
    dashboard.REQUESTS.hits.clear()


async def another_server(client: TestClient, app: web.Application, login_as) -> None:
    """Somebody who manages a server of their own gets the same 404 at every address of another one as at a server that isn't there, with each method the address takes and the token their own pages carry."""
    user, headers = login_as(77)
    token = auth.csrf_token(user)
    own = await client.post("/dashboard/4/save-only", data={"csrf": token}, headers=headers, allow_redirects=False)
    check(own.status == 200, f"their own server takes their forms ({own.status})")
    told, tried = [], 0
    for path, taken in server_pages(app).items():
        for method in sorted(taken | {"OPTIONS"}):
            answers = []
            for number in (1, 555):
                dashboard.REQUESTS.hits.clear()
                address = path.replace("/dashboard/1", f"/dashboard/{number}", 1)
                form = {"csrf": token} if method == "POST" else None
                answer = await client.request(method, address, data=form, headers=headers, allow_redirects=False)
                answers.append((answer.status, answer.content_type, "Allow" in answer.headers))
                if "AllowedServer" in await answer.text():
                    told.append(f"{method} {path} names the server")
            tried += 1
            if answers[0] != answers[1] or answers[0][0] != 404:
                told.append(f"{method} {path} gave {answers}")
    check(tried > 30, f"every address is tried with every method it takes ({tried})")
    check(not told, f"another server's ID is a 404 everywhere ({len(told)} weren't, such as {told[:3]})")


async def unavailable_server(client: TestClient, guild: FakeGuild, login_as) -> None:
    """A server Discord has an outage in has no channels or roles to go by, so its pages say so instead of showing every setting as deleted."""
    user, manager = login_as(42)
    _, stranger = login_as(99)
    guild.unavailable = True
    try:
        for method, path in (("GET", "/dashboard/1"), ("HEAD", "/dashboard/1"), ("POST", "/dashboard/1/save-only")):
            form = {"csrf": auth.csrf_token(user)} if method == "POST" else None
            told = await client.request(method, path, data=form, headers=manager, allow_redirects=False)
            check(
                told.status == 503 and told.headers.get("Retry-After"),
                f"{method} {path} in an unavailable server is a 503 ({told.status})",
            )
        words = html.unescape(await (await client.get("/dashboard/1", headers=manager)).text())
        check("isn't available on Discord" in words, "and it says that Discord is why")
        told = await client.get("/dashboard/1", headers=stranger, allow_redirects=False)
        check(told.status == 404, f"someone outside the server still gets a 404 ({told.status})")
    finally:
        guild.unavailable = False


async def main() -> None:
    await handlers_check_themselves()
    mgr = make_member(42, manage_guild=True)
    allowed_guild = FakeGuild(1, "AllowedServer", {42: mgr, 43: make_member(43, manage_guild=False)}, chunked=True)
    banned_guild = FakeGuild(2, "BannedServer", {42: mgr}, chunked=True)
    unchunked_guild = FakeGuild(3, "UnchunkedServer", {}, chunked=False, fetch_result=mgr)
    someone_elses = FakeGuild(4, "SomeoneElses", {77: make_member(77, manage_guild=True)}, chunked=True)
    guilds_map = {g.id: g for g in (allowed_guild, banned_guild, unchunked_guild, someone_elses)}

    sessions = {}
    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(side_effect=lambda th: sessions.get(th)),
        web_servers=lambda uid: [{"id": 3, "name": "UnchunkedServer", "icon_url": None}] if uid == 42 else [],
    )
    bot = types.SimpleNamespace(
        db=db,
        guilds=list(guilds_map.values()),
        blacklisted={2},
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        get_guild=lambda gid: guilds_map.get(gid),
        get_user=lambda _: None,
        get_cog=lambda _: None,
        tree=types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: []),
    )
    app = wc_web.create_app(bot)

    async def post_only(_req):
        return web.Response(text="saved")

    app.router.add_post(r"/dashboard/{guild_id:[0-9]{1,19}}/save-only", post_only)

    def login_as(uid: int):
        u = {
            "id": str(uid),
            "username": f"u{uid}",
            "name": f"U{uid}",
            "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        }
        sid = auth.new_session_id()
        sessions[auth.session_hash(sid)] = uid
        return {**u, "sid": sid}, {"Cookie": f"{auth.SESSION_COOKIE}={auth.sign_session(u, sid)}"}

    u42, h42 = login_as(42)
    u99, h99 = login_as(99)

    async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:
        # 1. Guild-blacklist existence oracle closed: non-member gets 404, member gets 403
        r_stranger = await client.get("/dashboard/2", headers=h99)
        r_member = await client.get("/dashboard/2", headers=h42)
        check(r_stranger.status == 404, f"non-member probing blacklisted guild gets 404 ({r_stranger.status})")
        check(
            r_member.status == 403 and "Banned from WordCounter" in await r_member.text(),
            f"member of blacklisted guild gets 403 ({r_member.status})",
        )

        # 2. POST-only route with bad CSRF redirects to safe GET /dashboard/{guild_id}?msg=expired_form
        r_csrf = await client.post("/dashboard/1/save-only", data={"csrf": "bad"}, headers=h42, allow_redirects=False)
        check(
            r_csrf.status == 302 and r_csrf.headers["Location"] == "/dashboard/1?msg=expired_form",
            f"POST-only CSRF redirects safely ({r_csrf.headers.get('Location')})",
        )

        # 3. Unchunked guild appears on /dashboard
        r_dash = await client.get("/dashboard", headers=h42)
        dash_body = await r_dash.text()
        check(
            r_dash.status == 200 and "UnchunkedServer" in dash_body and "/dashboard/3" in dash_body,
            "unchunked guild resolved via bounded find_member appears on /dashboard",
        )

        await another_server(client, app, login_as)
        await wrong_methods(client, app, login_as)
        await unavailable_server(client, allowed_guild, login_as)

        # 4. Write rate limit enforced on POSTs
        core.USER_WRITE_LIMIT.hits.clear()
        core.GUILD_WRITE_LIMIT.hits.clear()
        dashboard.REQUESTS.hits.clear()
        tok = auth.csrf_token(u42)
        for _ in range(core.USER_WRITE_LIMIT.limit):
            ok = await client.post("/dashboard/1/save-only", data={"csrf": tok}, headers=h42)
            assert ok.status == 200
        slow = await client.post("/dashboard/1/save-only", data={"csrf": tok}, headers=h42)
        check(
            slow.status == 429 and "Retry-After" in slow.headers,
            f"dashboard_guard enforces USER_WRITE_LIMIT ({slow.status})",
        )

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
