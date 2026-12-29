r"""Checks for WordCounter web site_middleware: safe 500 handling, MultiDict redirect headers, HEAD answers never compressed, a 503 that keeps the cookie when the database can't check a session, and Cancellation propagation.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_middleware_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import types
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from web import auth, core  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def make_bot():
    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(return_value=None),
        get_global_totals=mock.AsyncMock(return_value=(0, 0)),
    )
    tree = types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: [])
    return types.SimpleNamespace(
        db=db,
        guilds=[],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        tree=tree,
        get_guild=lambda _: None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
    )


async def main() -> None:
    bot = make_bot()
    app = wc_web.create_app(bot)

    async def boom(_request):
        raise RuntimeError("transient db error")

    async def multi_redirect(_request):
        exc = web.HTTPFound("/target")
        exc.headers.add("Set-Cookie", "a=1; Path=/")
        exc.headers.add("Set-Cookie", "b=2; Path=/")
        raise exc

    async def private_boom(_request):
        raise TimeoutError("db timeout")

    app.router.add_get("/test-boom", boom)
    app.router.add_get("/test-multi-redir", multi_redirect)
    app.router.add_get("/dashboard/test-boom", private_boom)

    async with TestClient(TestServer(app)) as client:
        # 1. Unhandled 500 on public route gets themed error page + SECURITY_HEADERS + no-store + noindex
        resp = await client.get("/test-boom")
        body = await resp.text()
        check(resp.status == 500, f"unhandled exception returns 500 ({resp.status})")
        check(
            body.lower().startswith("<!doctype html>")
            and "Something went wrong" in body
            and "WordCounter couldn&#39;t load this page right now" in body
            and "transient db error" not in body,
            "500 returns the themed HTML error page, without the error's own words",
        )
        for header, expected in core.SECURITY_HEADERS.items():
            check(resp.headers.get(header) == expected, f"500 carries {header}")
        check(resp.headers.get("Cache-Control") == "no-store", "500 sets Cache-Control: no-store")
        check(resp.headers.get("X-Robots-Tag") == "noindex, nofollow", "500 sets X-Robots-Tag: noindex, nofollow")

        # 2. Unhandled 500 when template rendering itself fails still returns 500 with SECURITY_HEADERS + no-store
        with mock.patch.object(core, "render", side_effect=RuntimeError("template boom")):
            resp = await client.get("/test-boom")
            check(resp.status == 500, f"fallback plain 500 returns 500 ({resp.status})")
            check(resp.headers.get("Cache-Control") == "no-store", "fallback 500 sets Cache-Control: no-store")
            check("script-src 'none'" in resp.headers.get("Content-Security-Policy", ""), "fallback 500 carries CSP")

        # 3. Private route unhandled 500 drops ended session cookie too
        user = {
            "id": "42",
            "username": "u",
            "name": "U",
            "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        }
        sid = auth.new_session_id()
        cookie = auth.sign_session(user, sid)
        resp = await client.get(
            "/dashboard/test-boom", headers={"Cookie": f"{auth.SESSION_COOKIE}={cookie}"}, allow_redirects=False
        )
        # Note: dashboard_guard redirects unauthenticated users first, so test with session_ended on a /login-prefix private boom
        app2 = wc_web.create_app(bot)
        app2.router.add_get("/login/boom", private_boom)
        async with TestClient(TestServer(app2)) as client2:
            resp2 = await client2.get(
                "/login/boom", headers={"Cookie": f"{auth.SESSION_COOKIE}={cookie}"}, allow_redirects=False
            )
            cookies = resp2.headers.getall("Set-Cookie", [])
            dropped = any(
                c.startswith(f"{auth.SESSION_COOKIE}=") and ("Max-Age=0" in c or "1970" in c) for c in cookies
            )
            check(resp2.status == 500 and dropped, "private 500 clears ended session cookie")
            check(resp2.headers.get("Cache-Control") == "no-store", "private 500 sets Cache-Control: no-store")

        # 4. Raised HTTPRedirection with multiple Set-Cookie headers preserves all of them
        resp = await client.get("/test-multi-redir", allow_redirects=False)
        set_cookies = resp.headers.getall("Set-Cookie", [])
        check(
            resp.status == 302 and resp.headers.get("Location") == "/target",
            "MultiDict redirect preserves status and Location",
        )
        check(
            any("a=1" in c for c in set_cookies) and any("b=2" in c for c in set_cookies),
            f"MultiDict redirect preserves duplicate Set-Cookie headers ({set_cookies})",
        )
        check(resp.headers.get("X-Frame-Options") == "DENY", "redirect carries security headers")

        # 4b. HEAD of a page and of the stylesheet answers like GET minus the body, never compressed (aiohttp can't compress an empty body and drops the connection)
        for path in ("/", "/static/css/style.css"):
            try:
                resp = await client.head(path, headers={"Accept-Encoding": "gzip"})
                status, encoding = resp.status, resp.headers.get("Content-Encoding")
            except Exception as error:  # a dropped connection
                status, encoding = repr(error), None
            check(status == 200 and encoding is None, f"HEAD {path} answers 200 uncompressed ({status}, {encoding})")
            resp = await client.get(path, headers={"Accept-Encoding": "gzip"})
            check(
                resp.status == 200 and resp.headers.get("Content-Encoding") == "gzip",
                f"GET {path} is still compressed ({resp.status}, {resp.headers.get('Content-Encoding')})",
            )

    # 4c. The database is down: a signed-in person's private page is a 503 that keeps the cookie, never a redirect to log in again (which would loop through Discord); without a cookie the database isn't asked
    from asyncmy import errors as mysql_errors

    down = make_bot()
    down.db.web_session_user = mock.AsyncMock(
        side_effect=mysql_errors.OperationalError(2003, "Can't connect to MySQL server")
    )
    async with TestClient(TestServer(wc_web.create_app(down))) as client3:
        for path in ("/dashboard", "/dashboard/123", "/login"):
            resp = await client3.get(path, headers={"Cookie": f"{auth.SESSION_COOKIE}={cookie}"}, allow_redirects=False)
            body = await resp.text()
            cookies = resp.headers.getall("Set-Cookie", [])
            check(
                resp.status == 503
                and "Location" not in resp.headers
                and not any(c.startswith(f"{auth.SESSION_COOKIE}=") for c in cookies),
                f"{path} with a valid cookie while the database is down is a 503 that keeps the cookie ({resp.status}, {resp.headers.get('Location')})",
            )
            check(
                "database didn" in body
                and resp.headers.get("Retry-After") == "30"
                and resp.headers.get("Cache-Control") == "no-store",
                f"{path}'s 503 says the database didn't answer, with Retry-After and no-store",
            )
            check(
                resp.headers.get("Content-Security-Policy") == core.SECURITY_HEADERS["Content-Security-Policy"]
                and "<script" not in body,
                f"{path}'s 503 keeps the zero-JS CSP (script-src 'none') and has no script",
            )
        asked = down.db.web_session_user.await_count
        resp = await client3.get("/dashboard", allow_redirects=False)
        check(
            resp.status == 200
            and 'href="/login?next=/dashboard"' in await resp.text()
            and down.db.web_session_user.await_count == asked,
            f"/dashboard without a cookie still shows its login button and the database isn't asked ({resp.status})",
        )

    # 5. asyncio.CancelledError propagates instead of being swallowed into a 500
    fake_req = types.SimpleNamespace(
        method="GET",
        path="/cancelled",
        path_qs="/cancelled",
        host="localhost",
        headers={},
        cookies={},
        remote="127.0.0.1",
        app={"bot": bot},
        get=lambda *a, **k: None,
    )

    async def cancelled_handler(_req):
        raise asyncio.CancelledError()

    try:
        await core.site_middleware(fake_req, cancelled_handler)
        cancelled_ok = False
    except asyncio.CancelledError:
        cancelled_ok = True
    check(cancelled_ok, "asyncio.CancelledError is re-raised by site_middleware")

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
