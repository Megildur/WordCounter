r"""Checks for WordCounter OAuth/session hardening: STATE_COOKIE cleanup on all exits, mid-login blacklist session revocation, SESSION_SECRET warnings, subkey separation, key rotation, server-side state TTL, PKCE S256 bound to the state, one consent retry, and callback parameters that aren't Discord's.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_oauth_hardening_check.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import types
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import aiohttp.web
import yarl
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from cogs.utils import config, http  # noqa: E402
from web import auth, dashboard, pages  # noqa: E402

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


def path_of(checked: tuple[str, str, bool] | None) -> str | None:
    """The return path from what check_state answered, or None when it refused the state."""
    return checked[0] if checked else None


def given_cookie(resp, name: str) -> str:
    """The value a response sets for the cookie `name`, or "" when it sets none (or only drops it)."""
    for line in resp.headers.getall("Set-Cookie", []):
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].split(";")[0].strip('"')
    return ""


# Cookie halves that are no PKCE verifier (RFC 7636: 43 to 128 of A-Z a-z 0-9 - . _ ~). The same table is in Botzilla's test_web_oauth_hardening.py.
BAD_VERIFIERS = (
    ("a non-ASCII letter", "é" * 43),
    ("a non-ASCII digit", "٣" * 43),
    ("42 characters", "a" * 42),
    ("129 characters", "a" * 129),
    ("a line break at the end", "a" * 43 + "\n"),
    ("a character outside the set", "a" * 42 + "+"),
    ("nothing", ""),
)
# Pages a login may return to, and addresses it answers with the dashboard instead. The same tables are in Botzilla's test_web_oauth_hardening.py.
GOOD_NEXT = (
    "/",
    "/dashboard",
    "/dashboard/12345?days=7&half=%25&plus=a%2Bb#top",
    "/commands?q=%C3%A9",
    "/login-help",
    "/terms?from=/login",
    "/" + "a" * 511,
)
BAD_NEXT = (
    None,
    "",
    "evil",
    "https://evil.example",
    "//evil.example",
    "/\\evil.example",
    "/\t/evil.example",
    "/ /evil.example",
    "/\x00/x",
    "/\x7f",
    "/" + "a" * 512,
    "/é",
    "/\u2028/x",
    "/login",
    "/login?force=1",
    "/login/",
    "/login#top",
    "/%6cogin?force=1",
    "/x/../login",
    "/x/%2e%2e/login",
    "/./login",
    "/callback?code=abc",
    "/logout",
    "/invite",
    "/support",
)
# Where a login that asked for the first address ends up: one msg, the login's own. The same table is in Botzilla's test_web_oauth_hardening.py.
AFTER_LOGIN = (
    ("/dashboard", "/dashboard?msg=login_success"),
    ("/?msg=login_banned", "/?msg=login_success"),
    ("/?msg=", "/?msg=login_success"),
    ("/?msg", "/?msg=login_success"),
    ("/?m%73g=login_banned", "/?msg=login_success"),
    ("/?msg=a&msg=b", "/?msg=login_success"),
    ("/dashboard?days=7&msg=saved&plus=a%2Bb&blank=#top", "/dashboard?days=7&plus=a%2Bb&blank=&msg=login_success#top"),
    ("/dashboard?note=msg", "/dashboard?note=msg&msg=login_success"),
)
# What must not be added to a good callback (RFC 9207 for iss, RFC 6749 section 3.1 for a name sent twice). The same table is in Botzilla's test_web_oauth_hardening.py.
ISSUER = "https://discord.com"
BAD_CALLBACKS = (
    ("another site's iss", [("iss", "https://evil.example")]),
    ("an iss with a slash at the end", [("iss", f"{ISSUER}/")]),
    ("an http iss", [("iss", "http://discord.com")]),
    ("an iss in capitals", [("iss", "https://Discord.com")]),
    ("an iss with a space", [("iss", f"{ISSUER} ")]),
    ("an empty iss", [("iss", "")]),
    ("a second iss from another site", [("iss", ISSUER), ("iss", "https://evil.example")]),
    ("the right iss twice", [("iss", ISSUER), ("iss", ISSUER)]),
    ("a second code", [("iss", ISSUER), ("code", "other-code")]),
    ("a second state", [("iss", ISSUER), ("state", "other")]),
    ("two errors", [("iss", ISSUER), ("error", "consent_required"), ("error", "access_denied")]),
    ("a consent error with another site's iss", [("iss", "https://evil.example"), ("error", "consent_required")]),
    ("a cancelled login with another site's iss", [("iss", "https://evil.example"), ("error", "access_denied")]),
)


class Lines(logging.Handler):
    """Everything logged while it is attached, as text. A check may empty `text` before it looks for one line."""

    def __init__(self) -> None:
        super().__init__()
        self.text = self.everything = ""

    def emit(self, record: logging.LogRecord) -> None:
        self.text += record.getMessage() + "\n"
        self.everything += self.format(record) + "\n"


async def discord_answers() -> None:
    """The three calls a login makes, against a stand-in for Discord's API on this machine, so the real reading of an answer runs. Botzilla's test_web_oauth_hardening.py asks the same."""
    full = "guilds identify"
    server_row = {"id": "10", "name": "A", "owner": True, "permissions": "0"}
    good = {
        "/oauth2/token": (200, {"access_token": "the-token", "scope": full}, None),
        "/users/@me": (200, {"id": "42", "username": "u"}, None),
        "/users/@me/guilds": (200, [server_row], None),
    }
    answers = {}

    async def answer(request):
        status, body, headers = answers[request.path]
        text = body if isinstance(body, str) else json.dumps(body)
        # Compressed, so no size is announced and only what comes out of it can be counted.
        response = aiohttp.web.Response(status=status, text=text, content_type="application/json", headers=headers)
        response.enable_compression()
        return response

    app = aiohttp.web.Application()
    app.router.add_post("/oauth2/token", answer)
    app.router.add_get("/users/@me", answer)
    app.router.add_get("/users/@me/guilds", answer)

    async def login(path, body, status=200, headers=None):
        answers.clear()
        answers.update(good)
        answers[path] = (status, body, headers)
        try:
            return await auth.fetch_login("the-code", 1)
        except Exception as error:
            return repr(error), repr(error)

    async def token(body, status=200, headers=None):
        return (await login("/oauth2/token", body, status, headers))[0]

    async def person(body, status=200, headers=None):
        return (await login("/users/@me", body, status, headers))[0]

    async def servers(body, status=200, headers=None):
        user, found = await login("/users/@me/guilds", body, status, headers)
        if not found:
            check(isinstance(user, dict), "a server list that can't be read doesn't fail the login")
        return found

    lines = Lines()
    auth.log.addHandler(lines)
    try:
        async with TestServer(app) as site:
            with (
                mock.patch.object(auth, "API", str(site.make_url("")).rstrip("/")),
                mock.patch.object(auth, "DISCORD_CLIENT_SECRET", "the-secret"),
            ):
                check(isinstance(await token({"access_token": "tok", "scope": full}), dict), "every scope granted")
                check(isinstance(await token({"access_token": "tok"}), dict), "no scope named means all of them")
                for scope in ("identify", "guilds applications.commands", "", "identify guilds.join", ["identify", 1]):
                    lines.text = ""
                    got = await token({"access_token": "tok", "scope": scope})
                    check(got is None and "scope" in lines.text, f"granted scope {scope!r} refuses the login, logged")

                pad = "x" * (300 * 1024)
                check(
                    await token({"access_token": "tok", "scope": full, "pad": pad}) is None,
                    "a token answer over 256 KB is dropped",
                )
                check(await person({"id": "42", "username": "u", "pad": pad}) is None, "a user over 256 KB is dropped")
                check(
                    len(await servers([{**server_row, "pad": pad}]) or ()) == 1, "a server list of 300 KB is read whole"
                )
                check(
                    await servers([{**server_row, "pad": "x" * (5 * 1024 * 1024)}]) is None,
                    "a server list over 4 MB is dropped",
                )
                for what, ask in (("token", token), ("user", person), ("servers", servers)):
                    check(await ask("[" * 200_000) is None, f"{what}: JSON nested too deep is no answer")
                    check(await ask("<html>") is None, f"{what}: a page that isn't JSON is no answer")
                    lines.text = ""
                    got = await ask({"message": "slow down"}, 429, {"Retry-After": "7", "X-RateLimit-Scope": "global"})
                    check(
                        got is None and "429" in lines.text and "7" in lines.text and "global" in lines.text,
                        f"{what}: a rate limit's wait and scope are logged",
                    )

                    for status in (400, 401, 403, 500, 503):
                        lines.text = ""
                        got = await ask({"message": "no"}, status)
                        check(got is None and str(status) in lines.text, f"{what}: a {status} is no answer, logged")
                for bad in ({}, {"access_token": ""}, {"access_token": 5}, ["tok"], "null", 7):
                    check(await token(bad) is None, f"a token answer of {bad!r} refuses the login")
                for bad in ({}, {"id": "0"}, {"id": "-1"}, {"id": "x"}, {"id": str(2**63)}, {"id": True}, ["42"], 42):
                    check(await person(bad) is None, f"a person of {bad!r} refuses the login")
                for bad in ({}, "null", 7, {"message": "no"}):
                    check(await servers(bad) is None, f"a server list of {bad!r} counts as not loaded")
                check(await servers([]) == [], "and an empty one as managing nothing")
                asked, waits = [], []
                session = http.get_session()

                class Slow:
                    """The website's session, which writes down what is asked for and never hears back about `silent`."""

                    def request(self, method, address, **options):
                        asked.append(address.removeprefix(auth.API))
                        waits.append(getattr(options.get("timeout"), "total", None))
                        if asked[-1] == silent:
                            raise TimeoutError
                        return session.request(method, address, **options)

                answers.clear()
                answers.update(good)
                with mock.patch.object(auth, "get_session", Slow):
                    silent = None
                    user, found = await auth.fetch_login("the-code", 1, {42})
                    check(
                        user["id"] == "42" and found is None and asked == ["/oauth2/token", "/users/@me"],
                        f"a banned person's servers aren't asked for ({asked})",
                    )
                    for silent in good:
                        user, found = await auth.fetch_login("the-code", 1)
                        check(
                            found is None and (user is None) == (silent != "/users/@me/guilds"),
                            f"no answer in time from {silent} ({user}, {found})",
                        )
                    check(set(waits) == {8}, f"each waits 8 seconds for Discord, as Botzilla's login does ({waits})")

                got = await person({"id": "42", "username": " bob ", "global_name": "  "})
                check(
                    isinstance(got, dict) and (got["username"], got["name"]) == ("bob", "bob"),
                    "a display name of spaces falls back to the username, which is stripped",
                )
                long = "\U0001f600" * 500
                got = await person({"id": "42", "username": long, "global_name": f" {long}"})
                check(
                    isinstance(got, dict) and len(got["username"]) == len(got["name"]) == 64,
                    "names are clipped to 64 characters",
                )
                check(
                    len(auth.sign_session(got, auth.new_session_id())) < 3800,
                    "the longest names still fit a login cookie",
                )
                # Half of a character pair is allowed in JSON, but no page or cookie can be written with it.
                half = "\ud83d"
                got = await person({"id": "42", "username": f"b{half}ob", "global_name": f" {half} "})
                check(
                    isinstance(got, dict) and (got["username"], got["name"]) == ("bob", "bob"),
                    "half a character is left out of a person's names",
                )
                found = await servers([{**server_row, "name": f"A{half}B"}, {**server_row, "id": "11", "name": half}])
                check(
                    [row["name"] for row in found or ()] == ["AB", "Unnamed server"],
                    "half a character is left out of a server's name",
                )
        secrets = [secret for secret in ("the-code", "the-token", "the-secret") if secret in lines.everything]
        check(lines.everything and not secrets, f"none of these logins left a secret in the log ({secrets})")
    finally:
        auth.log.removeHandler(lines)
        await http.close_session()


def what_discord_lists() -> None:
    """The server list and the avatar Discord sends, cut down to what the website keeps."""
    icon = "a" * 32
    cdn = "https://cdn.discordapp.com"
    for what, change, kept in (
        ("its owner's", {"owner": True, "permissions": "0"}, True),
        ("one with Manage Server", {"permissions": "32"}, True),
        ("one with Administrator", {"permissions": "8"}, True),
        ("one with both and more", {"permissions": str(2**50 + 40)}, True),
        ("one with every permission but those", {"permissions": str(2**50 - 1 - 40)}, False),
        ("one with no permissions given", {"permissions": None}, False),
        ("an owner that isn't true but looks it", {"owner": "yes", "permissions": "0"}, False),
        ("permissions that aren't a number", {"owner": True, "permissions": "all"}, False),
        ("permissions over 64 bits", {"permissions": str(2**64 + 32)}, False),
        ("negative permissions", {"permissions": "-1"}, False),
        ("an id of 0", {"id": "0", "owner": True}, False),
        ("an id over 63 bits", {"id": str(2**63), "owner": True}, False),
        ("an id that isn't a number", {"id": "10/../x", "owner": True}, False),
    ):
        found = auth.managed_servers([{"id": "10", "name": "A", **change}])
        check([row["id"] for row in found] == ([10] if kept else []), f"{what} is {'kept' if kept else 'left out'}")
    rows = auth.managed_servers(
        [
            None,
            "text",
            {"id": "3", "name": "beta", "owner": True, "icon": icon},
            {"id": "2", "name": "Alpha", "owner": True, "icon": "../../evil"},
            {"id": "1", "name": 5, "owner": True, "icon": 5},
        ]
    )
    check(
        [(row["name"], row["icon_url"]) for row in rows]
        == [("Alpha", None), ("beta", f"{cdn}/icons/3/{icon}.png?size=128"), ("Unnamed server", None)],
        f"sorted by name, with an icon only for a hash that is one ({rows})",
    )
    for raw, expected in (
        ({"id": "42", "avatar": icon}, f"{cdn}/avatars/42/{icon}.png?size=128"),
        ({"id": "42", "avatar": f"a_{icon}"}, f"{cdn}/avatars/42/a_{icon}.gif?size=128"),
        ({"id": "42", "avatar": "x/../../y"}, f"{cdn}/embed/avatars/0.png"),
        ({"id": str(7 << 22), "avatar": None}, f"{cdn}/embed/avatars/1.png"),
        ({}, f"{cdn}/embed/avatars/0.png"),
    ):
        got = auth.avatar_url(raw)
        check(got == expected, f"the avatar of {raw} is {got}")


def settings() -> None:
    """The website's address as people write it in .env."""
    for raw, expected in (
        (" HTTPS://Example.test/ ", "https://Example.test"),
        ("example.test", "https://example.test"),
        ("HTTP://localhost:9000", "http://localhost:9000"),
        ("https://b.test", "https://b.test"),
        ("   ", "https://wordcounter.dev"),
    ):
        with mock.patch.dict(os.environ, {"BASE_URL": raw}):
            got = config.site_url()
        check(got == expected, f"BASE_URL {raw!r} gives {expected} (got {got})")


def signed_in_as(user: dict, sid: str, *, age: float = 0, secret: str | None = None) -> str:
    """The session cookie a login made `age` seconds ago, with the signing secret of that time."""
    with (
        mock.patch.object(auth, "time", types.SimpleNamespace(time=lambda: time.time() - age)),
        mock.patch.object(auth, "SESSION_SECRET", secret or auth.SESSION_SECRET),
    ):
        return auth.sign_session(user, sid)


async def dead_and_banned() -> None:
    """Cookies that count for nothing, and people who are banned while signed in."""
    person = {"id": "42", "username": "u", "name": "Visible Name", "avatar_url": "/a.png"}
    sid = auth.new_session_id()
    month = auth.SESSION_MAX_AGE + 60
    good = signed_in_as(person, sid)
    old = signed_in_as(person, sid, age=month)
    rotated = signed_in_as(person, sid, secret="r" * 40)

    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(return_value=42),
        revoke_web_session=mock.AsyncMock(),
        revoke_web_sessions=mock.AsyncMock(),
        create_web_session=mock.AsyncMock(),
        remember_web_servers=mock.MagicMock(),
        forget_web_servers=mock.MagicMock(),
        get_global_totals=mock.AsyncMock(return_value=(0, 0)),
    )

    def fresh() -> None:
        for kept in vars(db).values():
            if isinstance(kept, mock.Mock):
                kept.reset_mock()

    # What check_session says of each
    for what, token, ends_row in (
        ("too old", old, True),
        ("signed with a dropped key", rotated, False),
        ("garbage", "garbage.zz", False),
        ("without a signature", "nonsense", False),
    ):
        fresh()
        got = await auth.check_session(db, token)
        check(got == (None, True, False), f"a cookie {what} counts as ended {got}")
        check(
            [tuple(call.args) for call in db.revoke_web_session.await_args_list]
            == ([(auth.session_hash(sid),)] if ends_row else []),
            f"a cookie {what} {'ends its row' if ends_row else 'asks the database nothing'}",
        )
    fresh()
    check(await auth.check_session(db, None) == (None, False, False), "without a cookie there is nothing to end")
    check(await auth.check_session(db, "") == (None, False, False), "nor with an empty one")
    with mock.patch.object(auth, "SESSION_SECRET", ""), mock.patch.object(auth, "SESSION_SECRET_PREVIOUS", ""):
        check(await auth.check_session(db, good) == (None, False, False), "without a key no cookie is thrown away")
    with mock.patch.object(db, "revoke_web_session", mock.AsyncMock(side_effect=RuntimeError("db down"))):
        check(await auth.check_session(db, old) == (None, True, False), "an outage still drops a cookie that is over")

    bot = types.SimpleNamespace(
        db=db,
        guilds=[],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        tree=types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: []),
        get_guild=lambda _: None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
    )
    async with TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def get(path, token, **cookies):
            fresh()
            jar = {auth.SESSION_COOKIE: token, **cookies}
            line = "; ".join(f"{name}={value}" for name, value in jar.items())
            answer = await client.get(path, headers={"Cookie": line}, allow_redirects=False)
            return answer, await answer.text()

        for path in ("/dashboard", "/login", "/terms", "/"):
            for what, token in (("an old", old), ("a rotated-out", rotated), ("a garbage", "garbage.zz")):
                answer, _ = await get(path, token)
                check(drops_cookie(answer, auth.SESSION_COOKIE), f"{path} drops {what} cookie")
        answer, html = await get("/terms", good)
        check(
            not drops_cookie(answer, auth.SESSION_COOKIE)
            and "Visible Name" in html
            and not db.web_session_user.await_count,
            "a public page keeps a good cookie and asks the database nothing",
        )
        answer, _ = await get("/static/css/style.css", "garbage.zz")
        check(
            "Set-Cookie" not in answer.headers and "public" in answer.headers["Cache-Control"],
            "a static file that caches may share never sets a cookie",
        )

        bot.blacklisted.add(42)
        answer, html = await get("/dashboard", good)
        check(answer.status == 403 and "banned" in html, f"a banned person is told so ({answer.status})")
        check(
            drops_cookie(answer, auth.SESSION_COOKIE)
            and db.revoke_web_sessions.await_args_list == [mock.call(42)]
            and mock.call(42) in db.forget_web_servers.call_args_list,
            "their logins end, their server list goes and the cookie is dropped",
        )
        check("Visible Name" not in html, "and the page doesn't show them signed in")
        with mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "cs"):
            answer, _ = await get("/login", good)
        check(
            answer.headers.get("Location", "").startswith("https://discord.com/")
            and drops_cookie(answer, auth.SESSION_COOKIE),
            "/login lets that browser sign in with another account",
        )
        answer, html = await get("/terms", good)
        check(
            answer.status == 200 and "Visible Name" not in html and drops_cookie(answer, auth.SESSION_COOKIE),
            "a public page doesn't show a banned person signed in, and drops the cookie",
        )
        with mock.patch.object(db, "revoke_web_sessions", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            answer, _ = await get("/dashboard", good)
        check(
            answer.status == 403 and drops_cookie(answer, auth.SESSION_COOKIE),
            "a ban holds when the rows can't be deleted",
        )

        # A banned account that logs in, and one banned while its login is on the way
        async def bans_them(*_args, **_kwargs):
            bot.blacklisted.add(42)

        for when in ("before", "during"):
            bot.blacklisted.clear()
            if when == "before":
                bot.blacklisted.add(42)
            given, state = auth.new_state("/dashboard")
            other = signed_in_as({**person, "id": "7"}, auth.new_session_id())
            with (
                mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "cs"),
                mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(person), []))),
                mock.patch.object(db, "create_web_session", mock.AsyncMock(side_effect=bans_them)),
                mock.patch.object(db, "web_session_user", mock.AsyncMock(return_value=7)),
            ):
                answer, _ = await get(f"/callback?code=abc&state={state}", other, **{auth.STATE_COOKIE: given})
            check(
                answer.headers.get("Location") == "/?msg=login_banned"
                and db.revoke_web_sessions.await_args_list == [mock.call(42)],
                f"an account banned {when} its login has every session ended",
            )
            check(
                not drops_cookie(answer, auth.SESSION_COOKIE),
                "and somebody else signed in on that browser stays signed in",
            )
        bot.blacklisted.clear()
        given, state = auth.new_state("/dashboard")
        with (
            mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "cs"),
            mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(person), []))),
            mock.patch.object(db, "create_web_session", mock.AsyncMock(side_effect=bans_them)),
        ):
            answer, _ = await get(f"/callback?code=abc&state={state}", good, **{auth.STATE_COOKIE: given})
        check(
            answer.headers.get("Location") == "/?msg=login_banned" and drops_cookie(answer, auth.SESSION_COOKIE),
            "someone banned while signing in again loses the cookie they came with",
        )


async def cookie_flags() -> None:
    """Every place that sets or drops a sign-in cookie gives it the same flags, because a browser ignores a `__Host-` cookie, or its deletion, that lacks one of them. `Secure` follows auth.SECURE alone."""
    person = {"id": "42", "username": "u", "name": "U", "avatar_url": "/a.png"}
    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(return_value=42),
        create_web_session=mock.AsyncMock(),
        revoke_web_session=mock.AsyncMock(),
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
    signed_in = auth.sign_session(person, auth.new_session_id())
    csrf = auth.csrf_token(auth.read_session(signed_in))
    login = mock.AsyncMock(return_value=(dict(person), []))
    async with TestClient(TestServer(wc_web.create_app(bot)), cookie_jar=aiohttp.DummyCookieJar()) as client:
        for secure in (True, False):
            with (
                mock.patch.object(auth, "SECURE", secure),
                mock.patch.object(pages, "DISCORD_CLIENT_SECRET", "cs"),
                mock.patch.object(auth, "fetch_login", login),
            ):
                cookie, state = auth.new_state("/dashboard")
                as_person = {"Cookie": f"{auth.SESSION_COOKIE}={signed_in}"}
                for what, name, asked in (
                    ("starting a login", auth.STATE_COOKIE, client.get("/login", allow_redirects=False)),
                    (
                        "finishing one",
                        auth.SESSION_COOKIE,
                        client.get(
                            f"/callback?code=abc&state={state}",
                            headers={"Cookie": f"{auth.STATE_COOKIE}={cookie}"},
                            allow_redirects=False,
                        ),
                    ),
                    ("a failed one", auth.STATE_COOKIE, client.get("/callback", allow_redirects=False)),
                    (
                        "logging out",
                        auth.SESSION_COOKIE,
                        client.post("/logout", data={"csrf": csrf}, headers=as_person, allow_redirects=False),
                    ),
                    (
                        "a cookie that counts for nothing",
                        auth.SESSION_COOKIE,
                        client.get("/terms", headers={"Cookie": f"{auth.SESSION_COOKIE}=garbage"}),
                    ),
                ):
                    answer = await asked
                    lines = [line for line in answer.headers.getall("Set-Cookie", []) if line.startswith(f"{name}=")]
                    flags = {part.strip().lower() for line in lines for part in line.split(";")[1:]}
                    check(
                        len(lines) == 1
                        and {"httponly", "samesite=lax", "path=/"} <= flags
                        and ("secure" in flags) == secure,
                        f"{what} {'with' if secure else 'without'} https gives its cookie the right flags ({flags})",
                    )


async def main() -> None:
    await discord_answers()
    what_discord_lists()
    settings()
    await dead_and_banned()
    await cookie_flags()
    # What a query or a form may hold where a number belongs.
    for typed, number in (
        ("7", 7),
        ("0", 0),
        (str(2**63 - 1), 2**63 - 1),
        (str(2**63), None),
        ("9" * 5000, None),
        ("²", None),
        ("٣", None),
        ("-1", None),
        ("1.5", None),
        ("", None),
        (None, None),
    ):
        got = dashboard.whole_number(typed)
        check(got == number, f"{str(typed)[:22]!r} is read as {number} ({got})")
    user = {"id": "42", "username": "u", "name": "U", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}

    # 1. Where the signing secret comes from, and the SESSION_SECRET warnings
    chosen = "s" * 40
    on_https = config.signing_secret("", "test-bot-token", "https://wordcounter.dev")
    on_http = config.signing_secret("", "test-bot-token", "http://localhost:8080")
    check(on_https == "", "https has no signing secret until SESSION_SECRET is set, whatever the bot token is")
    check(
        len(on_http) == 64 and "test-bot-token" not in on_http, "a local http copy signs with a hash of the bot token"
    )
    check(config.signing_secret("", "", "http://localhost:8080") == "", "a local copy with no bot token has no secret")
    check(
        {config.signing_secret(chosen, "t", site) for site in ("https://a.dev", "http://localhost")} == {chosen},
        "a SESSION_SECRET that is set is used on https and http alike",
    )
    # The settings as a start reads them. SESSION_SECRET is set to nothing, not left out, so no .env file fills it in.
    for site, signs in (
        ("https://wordcounter.dev", False),
        ("HTTPS://wordcounter.dev", False),
        ("http://localhost", True),
    ):
        started = subprocess.run(
            [sys.executable, "-c", "from web import auth; print(len(auth.secret_keys()))"],
            env={**os.environ, "BASE_URL": site, "SESSION_SECRET": "", "SESSION_SECRET_PREVIOUS": chosen},
            capture_output=True,
            text=True,
        )
        check(
            started.stdout.strip() == ("2" if signs else "0"),
            f"started for {site} with only a bot token, logins are {'open' if signs else 'closed'} {started.stderr[-200:]}",
        )
    with mock.patch.object(auth, "SESSION_SECRET_RAW", ""):
        with mock.patch.object(auth, "SECURE", True):
            check(
                "logins are closed" in (auth.secret_status() or ""),
                "https without SESSION_SECRET says logins are closed",
            )
        with mock.patch.object(auth, "SECURE", False):
            check("hash of API_TOKEN" in (auth.secret_status() or ""), "http without SESSION_SECRET names the fallback")
    with mock.patch.object(auth, "SESSION_SECRET_RAW", "too-short"):
        check(
            auth.secret_status() is not None and "at least 32" in auth.secret_status(),
            "warns when SESSION_SECRET < 32 chars",
        )
    with mock.patch.object(auth, "SESSION_SECRET_RAW", "s" * 40):
        check(auth.secret_status() is None, "silent when SESSION_SECRET >= 32 chars")
    for value, says in (("", True), ("cs", False)):
        with mock.patch.object(auth, "DISCORD_CLIENT_SECRET", value):
            check(
                ("DISCORD_CLIENT_SECRET isn't set" in (auth.client_secret_status() or "")) is says,
                f"the start-up log {'names' if says else 'has no line about'} a client secret that is {'missing' if says else 'set'}",
            )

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
        check(path_of(auth.check_state(old_st, old_sc)) == "/dashboard", "rotation accepts previous OAuth state")
    with mock.patch.object(auth, "SESSION_SECRET", new_secret), mock.patch.object(auth, "SESSION_SECRET_PREVIOUS", ""):
        check(
            auth.read_session(old_cookie) is None and not auth.check_csrf({**user, "sid": sid}, old_csrf),
            "dropping previous secret invalidates old tokens",
        )

    # 3. Server-side state TTL + tamper rejection + PKCE
    t0 = 1_700_000_000.0
    cval, st = auth.new_state("/dashboard", now=t0)
    check(path_of(auth.check_state(st, cval, now=t0 + 599)) == "/dashboard", "state valid within 600s")
    check(auth.check_state(st, cval, now=t0 + 601) is None, "state rejected server-side after 600s")
    check(
        path_of(auth.check_state(st, cval, now=t0 - 29)) == "/dashboard"
        and auth.check_state(st, cval, now=t0 - 31) is None,
        "a state from the future is accepted for a clock set back by up to 30 seconds, and refused beyond it",
    )
    check(auth.check_state(st.replace("/dashboard", "/commands"), cval, now=t0 + 10) is None, "tampered state rejected")
    check(auth.check_state("raw:/dashboard", "raw") is None, "unsigned legacy state rejected")
    nonce, _, verifier = cval.partition(".")
    for what, bad in BAD_VERIFIERS:
        try:
            refused = (
                auth.state_verifier(f"{nonce}.{bad}") is None
                and auth.check_state(st, f"{nonce}.{bad}", now=t0 + 10) is None
            )
        except ValueError as error:
            refused = False
            print("  raised", type(error).__name__)
        check(refused, f"a state cookie whose verifier has {what} is refused")
    other = auth.new_state("/dashboard", now=t0)[0].partition(".")[2]
    check(
        auth.check_state(st, f"{nonce}.{other}", now=t0 + 10) is None,
        "another login's verifier beside this login's nonce is refused",
    )
    check(auth.check_state(st, nonce, now=t0 + 10) is None, "a state cookie with no verifier is refused")
    check(
        auth.check_state(st, cval, now=t0 + 10) == ("/dashboard", verifier, False),
        "a state from /login hasn't used its consent retry",
    )
    header, _, path = st.partition(":")
    parts = header.split(".")
    for flipped in ("1", "2", ""):
        forged = ".".join([*parts[:2], flipped, parts[-1]]) + f":{path}"
        check(auth.check_state(forged, cval, now=t0 + 10) is None, f"a retry bit changed to {flipped!r} is refused")
    for asked in GOOD_NEXT:
        check(auth.safe_next(asked) == asked, f"a login may return to {asked[:60]!r}")
    for asked in BAD_NEXT:
        got = auth.safe_next(asked)
        check(got == "/dashboard", f"a login that asks for {str(asked)[:60]!r} returns to the dashboard ({got[:40]!r})")
    for asked, lands in AFTER_LOGIN:
        got = auth.after_login(asked)
        check(got == lands, f"a login that asked for {asked!r} ends at {lands!r} ({got!r})")

    # 4. Live /login & /callback checks
    sessions_db = {}
    revoked = []

    async def create_web_session(th, uid, life, replace_hash=None):
        sessions_db.pop(replace_hash, None)
        sessions_db[th] = uid

    async def revoke_web_session(th):
        revoked.append(th)
        sessions_db.pop(th, None)

    async def revoke_web_sessions(uid):
        for th in [th for th, owner in sessions_db.items() if owner == uid]:
            await revoke_web_session(th)

    db = types.SimpleNamespace(
        create_web_session=create_web_session,
        revoke_web_session=revoke_web_session,
        revoke_web_sessions=revoke_web_sessions,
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
            # Sent to log in from an address with a query: /login gets the whole address back as ?next= and nothing else, so the address can't add a ?force= or ?refresh= of its own.
            for address in (
                "/dashboard/12345/analytics?days=7&refresh=1",
                "/dashboard/12345?a=1&force=1&prompt=consent",
                "/dashboard/12345/leaderboard?q=a%26b%20c&next=//evil.example",
                "/dashboard/12345?half=%25&plus=a%2Bb",
                "/dashboard/12345",
            ):
                resp = await client.get(yarl.URL(address, encoded=True), allow_redirects=False)
                sent = urlsplit(resp.headers.get("Location", ""))
                check(
                    sent.path == "/login" and parse_qs(sent.query, keep_blank_values=True) == {"next": [address]},
                    f"{address} comes back whole after the login ({sent.query})",
                )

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

            async def callback(state, cookie, **query):
                return await client.get(
                    "/callback",
                    params={"state": state, **query},
                    headers={"Cookie": f"{auth.STATE_COOKIE}={cookie}"},
                    allow_redirects=False,
                )

            # The consent screen is asked for once, with a nonce and verifier of its own.
            r = await callback(st_val, sc_val, error="consent_required")
            retry_q = parse_qs(urlsplit(r.headers["Location"]).query)
            retry_cookie = given_cookie(r, auth.STATE_COOKIE)
            retry_verifier = auth.state_verifier(retry_cookie)
            check(
                retry_q.get("prompt") == ["consent"]
                and retry_verifier not in (None, verifier)
                and retry_cookie.split(".")[0] != sc_val.split(".")[0]
                and retry_q.get("code_challenge") == [auth.pkce_challenge(retry_verifier)],
                "the consent retry gets a fresh STATE_COOKIE and the challenge that matches it",
            )
            retry_state = retry_q["state"][0]
            check(
                auth.check_state(retry_state, retry_cookie or sc_val) == ("/dashboard", retry_verifier, True),
                "the retry's state says the retry is used and keeps the return path",
            )
            r = await callback(st_val, retry_cookie, error="consent_required")
            check(
                "msg=oauth_expired" in r.headers["Location"] and not given_cookie(r, auth.STATE_COOKIE),
                "the first state sent again after the retry is refused",
            )
            check(
                not drops_cookie(r, auth.STATE_COOKIE),
                "an answer to another login leaves the cookie of the one under way, so a second tab can finish",
            )
            for consent_error in ("consent_required", "interaction_required", "login_required"):
                r = await callback(retry_state, retry_cookie, error=consent_error)
                check(
                    r.headers["Location"] == "/?msg=oauth_failed" and drops_cookie(r, auth.STATE_COOKIE),
                    f"a second {consent_error} ends the login instead of going round again",
                )
            for what, bad in (("non-ASCII", "é" * 43), ("too short", "a" * 42)):
                for query in ({"code": "abc"}, {"error": "consent_required"}):
                    with mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(None, None))):
                        r = await callback(st_val, f"{sc_val.split('.')[0]}.{bad}", **query)
                    check(
                        r.status == 302
                        and "msg=oauth_expired" in r.headers.get("Location", "")
                        and drops_cookie(r, auth.STATE_COOKIE),
                        f"a callback ({next(iter(query))}) whose cookie holds a {what} verifier starts over, with no error page",
                    )

            # An answer that isn't Discord's (RFC 9207), or that says something twice, ends the login before its code is spent.
            exchange = mock.AsyncMock(return_value=(None, None))
            sent = [("code", "the-code"), ("state", st_val)]
            with mock.patch.object(auth, "fetch_login", exchange):
                for what, extra in BAD_CALLBACKS:
                    lines = Lines()
                    pages.log.addHandler(lines)
                    r = await client.get(
                        "/callback",
                        params=sent + extra,
                        headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                        allow_redirects=False,
                    )
                    pages.log.removeHandler(lines)
                    check(
                        r.headers.get("Location") == "/?msg=oauth_failed"
                        and drops_cookie(r, auth.STATE_COOKIE)
                        and not exchange.await_count,
                        f"a callback with {what} is refused and its code isn't used",
                    )
                    check(
                        lines.text.count("\n") == 1
                        and not any(part in lines.text for part in ("the-code", "other-code", "evil", st_val)),
                        f"a callback with {what} leaves one line in the log, with nothing the address held",
                    )
                    exchange.reset_mock()
                for what, extra in (("Discord's iss", [("iss", ISSUER)]), ("no iss", [])):
                    await client.get(
                        "/callback",
                        params=sent + extra,
                        headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                        allow_redirects=False,
                    )
                    check(exchange.await_count == 1, f"a callback with {what} goes on to the code")
                    exchange.reset_mock()
                r = await client.head(
                    "/callback",
                    params=sent,
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
                check(
                    r.status == 405 and not exchange.await_count,
                    "a request for the headers alone doesn't use the code up",
                )

            # Every error answer to the login the cookie belongs to drops STATE_COOKIE, and one to another login leaves it
            for qs, expected_msg, dropped in (
                (f"error=access_denied&state={st_val}", "oauth_cancelled", True),
                (f"error=server_error&state={st_val}", "oauth_failed", True),
                (f"state={st_val}", "oauth_failed", True),
                ("code=abc&state=bad", "oauth_expired", False),
                ("code=abc", "oauth_expired", False),
            ):
                r = await client.get(
                    f"/callback?{qs}", headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"}, allow_redirects=False
                )
                check(
                    expected_msg in r.headers["Location"] and drops_cookie(r, auth.STATE_COOKIE) == dropped,
                    f"error exit {expected_msg} {'drops' if dropped else 'leaves'} STATE_COOKIE",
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

            async def create_then_ban(th, uid, life, replace_hash=None):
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
            revoked.clear()
            db.forget_web_servers.reset_mock()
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
            check(not revoked, "the session a login replaces is ended as the new one is saved, not after it")
            check(
                mock.call(99) in db.forget_web_servers.call_args_list,
                "switching accounts drops the server list of the person who was signed in",
            )

            # The same person signing in again replaces their session and keeps the list that login just loaded.
            again_sid = auth.new_session_id()
            sessions_db[auth.session_hash(again_sid)] = 42
            db.forget_web_servers.reset_mock()
            with mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(user), []))):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={
                        "Cookie": f"{auth.STATE_COOKIE}={sc_val}; {auth.SESSION_COOKIE}={auth.sign_session(user, again_sid)}"
                    },
                    allow_redirects=False,
                )
            check(
                auth.session_hash(again_sid) not in sessions_db
                and r.headers["Location"] == "/dashboard?msg=login_success"
                and mock.call(42) not in db.forget_web_servers.call_args_list,
                "signing in again replaces the session and keeps the server list",
            )

            # A login whose server list Discord didn't send drops the list from an earlier one, so the page offers to load it again.
            db.forget_web_servers.reset_mock()
            with mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(user), None))):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
            check(
                r.headers["Location"] == "/dashboard?msg=login_success"
                and db.forget_web_servers.call_args_list == [mock.call(42)],
                f"a login without a server list drops the old one ({db.forget_web_servers.call_args_list})",
            )

            # A notice in the address the login was asked for isn't the one shown after it.
            told_cookie, told_state = auth.new_state("/?msg=login_banned")
            with mock.patch.object(auth, "fetch_login", mock.AsyncMock(return_value=(dict(user), []))):
                r = await client.get(
                    "/callback",
                    params={"code": "abc", "state": told_state},
                    headers={"Cookie": f"{auth.STATE_COOKIE}={told_cookie}"},
                    allow_redirects=False,
                )
            check(
                r.headers.get("Location") == "/?msg=login_success",
                f"a finished login shows its own notice ({r.headers.get('Location')})",
            )

            # Before the blacklist has loaded nobody can be let in, so the one-time code isn't spent and the cookie stays: a refresh finishes the login.
            db.waiting_at_start = True
            asked = mock.AsyncMock(return_value=(dict(user), []))
            with mock.patch.object(auth, "fetch_login", asked):
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
                check(
                    r.status == 503 and "still starting up" in await r.text() and not asked.await_count,
                    f"a callback during the start-up is a 503 that leaves the code unspent ({r.status}, {asked.await_count})",
                )
                check(not drops_cookie(r, auth.STATE_COOKIE), "that 503 keeps STATE_COOKIE for the refresh")
                r = await client.get("/login", allow_redirects=False)
                check(
                    r.status == 503 and not r.headers.getall("Set-Cookie", []),
                    f"/login during the start-up is a 503 ({r.status})",
                )
                db.waiting_at_start = False
                r = await client.get(
                    f"/callback?code=abc&state={st_val}",
                    headers={"Cookie": f"{auth.STATE_COOKIE}={sc_val}"},
                    allow_redirects=False,
                )
            check(r.headers.get("Location") == "/dashboard?msg=login_success", "the refresh after it signs in")

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
