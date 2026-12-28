r"""Checks for WordCounter zero-JS CSP parity and BREACH compression protection on private/authenticated/error routes.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_csp_breach_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import types
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from web import auth  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def make_bot():
    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(return_value=42),
        web_servers=lambda uid: [],
        get_global_totals=mock.AsyncMock(return_value=(10, 50)),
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
    # 1. No inline JavaScript anywhere: the only script tag is the dashboard's own file, in server_base.html, which only the server dashboard pages extend.
    for path in sorted(Path("web/templates").glob("*.html")):
        text = path.read_text(encoding="utf-8")
        tags = re.findall(r"<script\b[^>]*>.*?</script>", text, flags=re.IGNORECASE | re.DOTALL)
        allowed = (
            ['<script src="/static/js/dashboard.js?v={{ script_version }}" defer></script>']
            if path.name == "server_base.html"
            else []
        )
        check(tags == allowed, f"{path.name}: script tags are exactly {allowed or 'none'}")
        check(not re.findall(r"\bon[a-z]+\s*=", text, flags=re.IGNORECASE), f"{path.name}: zero inline on*= handlers")

    bot = make_bot()
    app = wc_web.create_app(bot)
    user = {"id": "42", "username": "u", "name": "U", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}
    cookie = f"{auth.SESSION_COOKIE}={auth.sign_session(user, auth.new_session_id())}"

    async with TestClient(TestServer(app)) as client:
        # 2. CSP includes script-src 'none', object-src 'none', connect-src 'self'
        resp = await client.get("/privacy", headers={"Accept-Encoding": "gzip"})
        csp = resp.headers.get("Content-Security-Policy", "")
        check(
            "script-src 'none'" in csp
            and "object-src 'none'" in csp
            and "connect-src 'self'" in csp
            and "default-src 'self'" in csp,
            f"WordCounter enforces strict zero-JS CSP ({csp})",
        )
        check(resp.headers.get("Content-Encoding") == "gzip", "public unauthenticated HTML still compresses")

        # 3. Authenticated public page disables compression + sets no-store (BREACH defense)
        auth_pub = await client.get("/privacy", headers={"Accept-Encoding": "gzip", "Cookie": cookie})
        check(
            "Content-Encoding" not in auth_pub.headers and auth_pub.headers.get("Cache-Control") == "no-store",
            "authenticated public HTML disables compression (BREACH) and sets no-store",
        )

        # 4. Private dashboard disables compression + sets no-store + noindex
        dash = await client.get("/dashboard", headers={"Accept-Encoding": "gzip", "Cookie": cookie})
        check(
            dash.status == 200
            and "Content-Encoding" not in dash.headers
            and dash.headers.get("Cache-Control") == "no-store"
            and dash.headers.get("X-Robots-Tag") == "noindex, nofollow",
            "private /dashboard disables compression (BREACH), sets no-store and noindex",
        )

        # 5. Error page disables compression
        err = await client.get("/no-such-page", headers={"Accept-Encoding": "gzip"})
        check(err.status == 404 and "Content-Encoding" not in err.headers, "404 error page disables compression")

        # 6. Static CSS still compresses even with session cookie (contains no CSRF/secret)
        css = await client.get("/static/css/style.css", headers={"Accept-Encoding": "gzip", "Cookie": cookie})
        check(css.status == 200 and css.headers.get("Content-Encoding") == "gzip", "static CSS still compresses")

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
