r"""Checks for WordCounter OAuth/session hardening: STATE_COOKIE cleanup on all exits, mid-login blacklist session revocation, SESSION_SECRET warnings, subkey separation, key rotation, server-side state TTL, and PKCE S256.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_oauth_hardening_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import types
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import web as wc_web  # noqa: E402
from web import auth, pages  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def drops_cookie(resp, name: str) -> bool:
    return any(
        line.startswith(f"{name}=") and ("Max-Age=0" in line or "1970" in line)
        for line in resp.headers.getall("Set-Cookie", [])
    )


async def main() -> None:
    user = {"id": "42", "username": "u", "name": "U", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}

    # 1. SESSION_SECRET warnings
    with mock.patch.object(auth, "SESSION_SECRET_RAW", ""):
        check(
            auth.secret_status() is not None and "derived from API_TOKEN" in auth.secret_status(),
            "warns when SESSION_SECRET is unset",
        )
    with mock.patch.object(auth, "SESSION_SECRET_RAW", "too-short"):
        check(
            auth.secret_status() is not None and "at least 32" in auth.secret_status(),
            "warns when SESSION_SECRET < 32 chars",
        )
    with mock.patch.object(auth, "SESSION_SECRET_RAW", "s" * 40):
        check(auth.secret_status() is None, "silent when SESSION_SECRET >= 32 chars")

    # 2. Subkey separation + dual-key rotation
    old_secret = "1" * 40
    new_secret = "2" * 40
    with mock.patch.object(auth, "SESSION_SECRET", old_secret), mock.patch.object(auth, "SESSION_SECRET_PREVIOUS", ""):
        s_sig = auth._sign("x", purpose="session-key")
        c_sig = auth._sign("x", purpose="csrf-key")
        o_sig = auth._sign("x", purpose="oauth-state-key")
        check(len({s_sig, c_sig, o_sig}) == 3, "session, csrf, and oauth-state subkeys are domain-separated")
        sid = auth.new_session_id()
        old_cookie = auth.sign_session(user, sid)
        old_csrf = auth.csrf_token({**user, "sid": sid})
        old_sc, old_st = auth.new_state("/dashboard")
    with (
        mock.patch.object(auth, "SESSION_SECRET", new_secret),
        mock.patch.object(auth, "SESSION_SECRET_PREVIOUS", old_secret),
    ):
        check(auth.read_session(old_cookie) is not None, "rotation accepts previous session cookie")
        check(auth.check_csrf({**user, "sid": sid}, old_csrf), "rotation accepts previous CSRF token")
        check(auth.check_state(old_st, old_sc) == "/dashboard", "rotation accepts previous OAuth state")
    with mock.patch.object(auth, "SESSION_SECRET", new_secret), mock.patch.object(auth, "SESSION_SECRET_PREVIOUS", ""):
        check(
            auth.read_session(old_cookie) is None and not auth.check_csrf({**user, "sid": sid}, old_csrf),
            "dropping previous secret invalidates old tokens",
        )

    # 3. Server-side state TTL + tamper rejection + PKCE
    t0 = 1_700_000_000.0
    cval, st = auth.new_state("/dashboard", now=t0)
    check(auth.check_state(st, cval, now=t0 + 599) == "/dashboard", "state valid within 600s")
    check(auth.check_state(st, cval, now=t0 + 601) is None, "state rejected server-side after 600s")
    check(auth.check_state(st.replace("/dashboard", "/commands"), cval, now=t0 + 10) is None, "tampered state rejected")
    check(auth.check_state("raw:/dashboard", "raw") is None, "unsigned legacy state rejected")

    # 4. Live /login & /callback checks
    sessions_db = {}
    revoked = []

    async def create_web_session(th, uid, life):
        sessions_db[th] = uid

    async def revoke_web_session(th):
        revoked.append(th)
        sessions_db.pop(th, None)

    db = types.SimpleNamespace(
        create_web_session=create_web_session,
        revoke_web_session=revoke_web_session,
        web_session_user=mock.AsyncMock(return_value=None),
        remember_web_servers=mock.MagicMock(),
        forget_web_servers=mock.MagicMock(),
    )
    bot = types.SimpleNamespace(
        db=db,
        guilds=[],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        tree=types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: []),
    )
    app = wc_web.create_app(bot)

    with mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "cs"):
        async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:
            resp = await client.get("/login?next=/dashboard", allow_redirects=False)
            loc_q = parse_qs(urlsplit(resp.headers["Location"]).query)
            sc = next(l for l in resp.headers.getall("Set-Cookie", []) if l.startswith(f"{auth.STATE_COOKIE}="))
            sc_val = sc.split("=", 1)[1].split(";")[0].strip('"')
            st_val = loc_q["state"][0]
            verifier = auth.state_verifier(sc_val)
            check(
                loc_q.get("code_challenge") == [auth.pkce_challenge(verifier)]
                and loc_q.get("code_challenge_method") == ["S256"],
                "/login sends PKCE S256 challenge",
            )

            # Consent retry preserves STATE_COOKIE & PKCE
            r = await client.get(
                f"/callback?error=consent_required&state={st_val}",
                headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                allow_redirects=False,
            )
            rq = parse_qs(urlsplit(r.headers["Location"]).query)
            check(
                not drops_cookie(r, auth.STATE_COOKIE) and rq.get("code_challenge") == [auth.pkce_challenge(verifier)],
                "consent retry preserves STATE_COOKIE and PKCE challenge",
            )

            # Every terminal error exit deletes STATE_COOKIE
            for qs, expected_msg in (
                (f"error=access_denied&state={st_val}", "oauth_cancelled"),
                (f"error=server_error&state={st_val}", "oauth_failed"),
                (f"state={st_val}", "oauth_failed"),
                ("code=abc&state=bad", "oauth_expired"),
            ):
                r = await client.get(
                    f"/callback?{qs}", headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"}, allow_redirects=False
                )
                check(
                    expected_msg in r.headers["Location"] and drops_cookie(r, auth.STATE_COOKIE),
                    f"error exit {expected_msg} drops STATE_COOKIE",
                )

            # fetch_login failure drops STATE_COOKIE & receives code_verifier
            seen_v = []

            async def fail_login(code, cid, banned=(), code_verifier=None):
                seen_v.append(code_verifier)
                return None, None

            with mock.patch.object(auth, "fetch_login", fail_login):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
            check(
                seen_v == [verifier] and drops_cookie(r, auth.STATE_COOKIE),
                "fetch_login receives PKCE code_verifier and failure drops STATE_COOKIE",
            )

            # create_web_session error drops STATE_COOKIE
            with (
                mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(user), []))),
                mock.patch.object(db, "create_web_session", mock.AsyncMock(side_effect=RuntimeError("db down"))),
            ):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
            check(
                r.headers["Location"] == "/?msg=oauth_failed" and drops_cookie(r, auth.STATE_COOKIE),
                "create_web_session failure drops STATE_COOKIE",
            )

            # Mid-login blacklist TOCTOU: user banned while create_web_session is in flight -> session revoked, no SESSION_COOKIE, STATE_COOKIE dropped
            sessions_db.clear()
            revoked.clear()

            async def create_then_ban(th, uid, life):
                sessions_db[th] = uid
                bot.blacklisted.add(uid)

            with (
                mock.patch.object(
                    auth,
                    "fetch_login",
                    mock.AsyncMock(return_value=(dict(user), [{"id": 1, "name": "S", "icon_url": None}])),
                ),
                mock.patch.object(db, "create_web_session", create_then_ban),
            ):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
            has_sess = any(l.startswith(f"{auth.SESSION_COOKIE}=") for l in r.headers.getall("Set-Cookie", []))
            check(
                r.headers["Location"] == "/?msg=login_banned"
                and not sessions_db
                and len(revoked) == 1
                and not has_sess
                and drops_cookie(r, auth.STATE_COOKIE),
                "mid-login blacklist revokes session row, sets no SESSION_COOKIE, and drops STATE_COOKIE",
            )
            bot.blacklisted.clear()

            # Account switch in same browser revokes the replaced browser session
            other_sid = auth.new_session_id()
            other_hash = auth.session_hash(other_sid)
            sessions_db[other_hash] = 99
            other_cookie = auth.sign_session({**user, "id": "99"}, other_sid)
            with mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(user), []))):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}; {auth.SESSION_COOKIE}={other_cookie}"},
                    allow_redirects=False,
                )
            check(
                other_hash not in sessions_db and r.headers["Location"] == "/dashboard?msg=login_success",
                "switching accounts revokes previous browser session",
            )

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
