r"""Checks for WordCounter RateLimit LRU eviction, Cloudflare NAT trust, proxy fallback, strict Origin check, and write rate limits.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_ratelimit_origin_check.py
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import sys
import types
from unittest import mock

from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")

from web import core  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def fake_req(remote="127.0.0.1", path="/", url="https://wordcounter.dev/", **headers):
    return types.SimpleNamespace(remote=remote, path=path, url=URL(url), headers=CIMultiDict(headers), cookies={})


async def main() -> None:
    # 1. RateLimit LRU eviction never fails open
    rl = core.RateLimit(limit=2, window=60.0, max_keys=3)
    t = 1000.0
    check(rl.wait("a", t) == 0.0 and rl.wait("b", t + 1) == 0.0 and rl.wait("c", t + 2) == 0.0, "first 3 keys admitted")
    check(rl.wait("a", t + 3) == 0.0 and rl.wait("a", t + 4) > 0.0, "'a' touched and limited")
    check(
        rl.wait("d", t + 5) == 0.0 and rl.wait("d", t + 6) == 0.0 and rl.wait("d", t + 7) > 0.0,
        "new key at capacity evicts LRU and is still rate limited",
    )
    check(len(rl.hits) == 3 and "b" not in rl.hits and "d" in rl.hits, f"LRU evicted oldest key ({list(rl.hits)})")

    # 2. Cloudflare NAT origin-secret trust + direct public peer fallback + TRUSTED_PROXY_RANGES
    orig = (core.CLIENT_IP_HEADER, core.ORIGIN_SECRET, core.ORIGIN_SECRET_MODE, core.TRUSTED_PROXY_RANGES)
    try:
        core.CLIENT_IP_HEADER = "cloudflare"
        core.ORIGIN_SECRET = "s" * 40
        core.ORIGIN_SECRET_MODE = "enforce"
        check(
            core.client_address(
                fake_req("172.17.0.1", **{"CF-Connecting-IP": "198.51.100.7", "X-Origin-Secret": "s" * 40})
            )
            == "198.51.100.7",
            "cloudflare mode trusts CF-Connecting-IP behind container NAT with verified enforcing X-Origin-Secret",
        )
        check(
            core.client_address(
                fake_req("172.17.0.1", **{"CF-Connecting-IP": "198.51.100.7", "X-Origin-Secret": "bad"})
            )
            is None,
            "NAT peer with wrong secret does not trust CF-Connecting-IP",
        )
        core.ORIGIN_SECRET_MODE = "log"
        check(
            core.client_address(
                fake_req("172.17.0.1", **{"CF-Connecting-IP": "198.51.100.7", "X-Origin-Secret": "s" * 40})
            )
            is None,
            "log mode does not grant NAT secret trust",
        )
        check(
            core.client_address(fake_req("8.8.4.4", **{"CF-Connecting-IP": "198.51.100.7"})) is None,
            "an unverified public peer (Wispbyte's front, shared by every visitor) is not counted by its own address",
        )
        core.CLIENT_IP_HEADER = "X-Forwarded-For"
        core.TRUSTED_PROXY_RANGES = (ipaddress.ip_network("10.0.0.0/8"),)
        check(
            core.client_address(fake_req("10.0.0.5", **{"X-Forwarded-For": "198.51.100.9"})) == "198.51.100.9",
            "custom header trusted from TRUSTED_PROXY_RANGES",
        )
        check(
            core.client_address(fake_req("8.8.4.4", **{"X-Forwarded-For": "198.51.100.9"})) is None,
            "a custom header from an untrusted peer is ignored, and the peer's own address isn't counted either",
        )

        # 3. AUTH_PATHS trailing slash normalization
        core.CLIENT_IP_HEADER = "peer"
        core.AUTH_LIMIT.hits.clear()
        for _ in range(core.AUTH_LIMIT.limit):
            core.limit_by_address(fake_req("8.8.8.8", path="/login/"))
        try:
            core.limit_by_address(fake_req("8.8.8.8", path="/login/"))
            auth_limited = False
        except web.HTTPTooManyRequests:
            auth_limited = True
        check(auth_limited, "/login/ hits AUTH_LIMIT via normalized prefix match")
    finally:
        core.CLIENT_IP_HEADER, core.ORIGIN_SECRET, core.ORIGIN_SECRET_MODE, core.TRUSTED_PROXY_RANGES = orig

    # 4. Strict Origin scheme/port/loopback/RFC1918 check
    orig_site = core.SITE_URL
    try:
        core.SITE_URL = "https://wordcounter.dev"
        check(not core.sent_from_other_site(fake_req(Origin="https://wordcounter.dev")), "exact HTTPS origin allowed")
        check(not core.sent_from_other_site(fake_req(Origin="https://wordcounter.dev:443")), "default 443 port allowed")
        check(core.sent_from_other_site(fake_req(Origin="http://wordcounter.dev")), "HTTP scheme downgrade refused")
        check(core.sent_from_other_site(fake_req(Origin="https://wordcounter.dev:8443")), "different port refused")
        check(core.sent_from_other_site(fake_req(Origin="http://localhost:8080")), "localhost refused on public HTTPS")
        check(core.sent_from_other_site(fake_req(Origin="http://127.0.0.1:8080")), "loopback refused on public HTTPS")
        check(core.sent_from_other_site(fake_req(Origin="http://192.168.1.5")), "RFC1918 refused on public HTTPS")
        check(core.sent_from_other_site(fake_req(Origin="https://10.0.0.2")), "RFC1918 10/8 refused on public HTTPS")
        core.SITE_URL = "http://localhost:8080"
        check(
            not core.sent_from_other_site(fake_req(Origin="http://127.0.0.1:8080")),
            "loopback allowed on same HTTP port in local dev",
        )
        check(
            core.sent_from_other_site(fake_req(Origin="http://127.0.0.1:9000")),
            "wrong loopback port refused in local dev",
        )
        check(
            core.sent_from_other_site(fake_req(Origin="http://192.168.1.5:8080")), "RFC1918 refused even in local dev"
        )
    finally:
        core.SITE_URL = orig_site

    # 5. Per-user & per-guild write rate limits
    core.USER_WRITE_LIMIT.hits.clear()
    core.GUILD_WRITE_LIMIT.hits.clear()
    for _ in range(core.USER_WRITE_LIMIT.limit):
        core.limit_write(101, 500)
    try:
        core.limit_write(101, 500)
        u_lim = False
    except web.HTTPTooManyRequests as exc:
        u_lim = "Retry-After" in exc.headers
    check(u_lim, "USER_WRITE_LIMIT enforces per-user write budget")
    core.USER_WRITE_LIMIT.hits.clear()
    core.GUILD_WRITE_LIMIT.hits.clear()
    for i in range(core.GUILD_WRITE_LIMIT.limit):
        core.limit_write(1000 + i, 777)
    try:
        core.limit_write(9999, 777)
        g_lim = False
    except web.HTTPTooManyRequests as exc:
        g_lim = "Retry-After" in exc.headers
    check(g_lim, "GUILD_WRITE_LIMIT enforces per-guild write budget")

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
