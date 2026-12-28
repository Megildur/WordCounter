r"""Checks for WordCounter dashboard_guard parity: guild-blacklist existence oracle fix, POST-only CSRF fallback, unchunked guild visibility, and write rate limits.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_dashboard_guard_check.py
"""

from __future__ import annotations

import asyncio
import os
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


async def main() -> None:
    mgr = make_member(42, manage_guild=True)
    allowed_guild = FakeGuild(1, "AllowedServer", {42: mgr}, chunked=True)
    banned_guild = FakeGuild(2, "BannedServer", {42: mgr}, chunked=True)
    unchunked_guild = FakeGuild(3, "UnchunkedServer", {}, chunked=False, fetch_result=mgr)
    guilds_map = {g.id: g for g in (allowed_guild, banned_guild, unchunked_guild)}

    sessions = {}
    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(side_effect=lambda th: sessions.get(th)),
        web_servers=lambda uid: [{"id": 3, "name": "UnchunkedServer", "icon_url": None}] if uid == 42 else [],
    )
    bot = types.SimpleNamespace(
        db=db,
        guilds=[allowed_guild, banned_guild, unchunked_guild],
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
