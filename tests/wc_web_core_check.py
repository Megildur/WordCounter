r"""Checks what every request to the website goes through (web/core.py), asked of the real app: a Host that can't be one, the security headers on whatever is sent, a form that can't be read, which site a form came from, what is sent compressed, a static file that isn't there, what the dashboard's script is told, and who a page made without the database names.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_core_check.py
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import sys
import time
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from multidict import CIMultiDict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402
from web import core  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Records(logging.Handler):
    """Keeps what is logged at WARNING and above while it is attached to the root logger."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")

    def __enter__(self) -> Records:
        logging.getLogger().addHandler(self)
        return self

    def __exit__(self, *_) -> None:
        logging.getLogger().removeHandler(self)


def has_security_headers(response) -> bool:
    return all(response.headers.get(name) for name in core.SECURITY_HEADERS)


async def malformed_hosts() -> None:
    """A Host whose port can't exist, or that isn't a host at all."""
    bot = web_site.make_bot()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for host in ("wordcounter.dev:99999", "wordcounter.dev:abc", "[::1", "evil.example:99999"):
            with Records() as log:
                response = await client.get("/privacy", headers={"Host": host}, allow_redirects=False)
            check(
                response.status == 400
                and has_security_headers(response)
                and response.headers.get("Cache-Control") == "no-store"
                and not log.lines,
                f"Host {host}: a 400 with the security headers and nothing in the log ({response.status}, {log.lines})",
            )
        response = await client.get("/dashboard", headers={"Host": "wordcounter.dev:abc"}, allow_redirects=False)
        check(
            response.status == 400 and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS,
            f"a private page keeps its X-Robots-Tag on that 400 ({response.status})",
        )
        response = await client.get("/health", headers={"Host": "wordcounter.dev:99999"})
        check(response.status in (200, 503), f"/health answers whatever the Host is ({response.status})")
        for host, status in (("wordcounter.dev:8443", 200), ("other.example:81", 301), ("", 200), ("[::1]:80", 200)):
            response = await client.get("/privacy", headers={"Host": host}, allow_redirects=False)
            check(response.status == status, f"Host {host!r} is still a {status} ({response.status})")

        # The address asked for is what a form's Origin is compared with when SITE_URL can't be read, and it raised there too.
        headers, token = web_site.sign_in(bot)
        with mock.patch.object(core, "SITE_URL", "not an address"), Records() as log:
            response = await client.post(
                "/logout",
                headers={**headers, "Origin": f"http://127.0.0.1:{client.port}"},
                data={"csrf": token},
                allow_redirects=False,
            )
        check(
            response.status == 302 and not log.lines,
            f"without a readable SITE_URL a form's Origin is compared with the address asked for ({response.status}, {log.lines})",
        )


async def unreadable_forms() -> None:
    """A body that can't be read is a form without its token, so it is refused like a forged one."""
    bot = web_site.make_bot()
    headers, _ = web_site.sign_in(bot)
    logging.getLogger("aiohttp.server").disabled = True
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for encoding in ("gzip", "deflate"):
            with Records() as log:
                response = await client.post(
                    f"/dashboard/{web_site.GUILD}/settings",
                    # Without a form's own Content-Type the body is never read, and nothing is tested. The server closes the connection after a body like this, so the client mustn't keep it for the next request.
                    headers={
                        **headers,
                        "Connection": "close",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Content-Encoding": encoding,
                    },
                    data=b"not-compressed-bytes",
                    allow_redirects=False,
                )
            check(
                response.status == 302 and "msg=expired_form" in response.headers.get("Location", "") and not log.lines,
                f"a form sent as {encoding} that isn't is an expired form, not a server error ({response.status}, {log.lines})",
            )
    logging.getLogger("aiohttp.server").disabled = False


async def other_sites() -> None:
    """Which form posts count as sent from another site, asked with the headers a browser may send."""
    site = "https://wordcounter.dev"
    cases = [
        ([], False, "none of the three headers (the form's token still guards it)"),
        ([("Origin", site)], False, "this site's Origin"),
        ([("Origin", "HTTPS://WordCounter.dev")], False, "this site's Origin in capitals"),
        ([("Sec-Fetch-Site", "Cross-Site")], True, "Sec-Fetch-Site in capitals"),
        ([("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")], True, "a second Sec-Fetch-Site line"),
        ([("Origin", site), ("Origin", "https://evil.example")], True, "two Origin lines"),
        ([("Origin", f"{site}/page")], True, "an Origin with a path"),
        ([("Origin", "https://someone@wordcounter.dev")], True, "an Origin with a name in it"),
        ([("Origin", "null"), ("Referer", "https://evil.example/")], True, "a null Origin with another site's page"),
        ([("Referer", "https://evil.example/form")], True, "no Origin with another site's page"),
        ([("Referer", "not an address")], True, "no Origin with a Referer that can't be read"),
        ([("Origin", "null"), ("Referer", f"{site}/dashboard")], False, "a null Origin with this site's page"),
        ([("Referer", f"{site}/dashboard/1?tab=2")], False, "no Origin with this site's page"),
    ]
    with mock.patch.object(core, "SITE_URL", site):
        for headers, refused, what in cases:
            request = make_mocked_request("POST", "/logout", headers=CIMultiDict(headers))
            check(core.sent_from_other_site(request) == refused, f"{'refused' if refused else 'let through'}: {what}")


async def compressed_answers() -> None:
    """A cache in front of the site is told that an address has a compressed copy, and an answer with no body or part of one is never compressed."""
    app = wc_web.create_app(web_site.make_bot())
    async with TestClient(TestServer(app)) as client:
        for path in ("/static/css/style.css", "/privacy", "/robots.txt"):
            for method, accept in (("GET", "gzip"), ("GET", "identity"), ("HEAD", "gzip")):
                response = await client.request(method, path, headers={"Accept-Encoding": accept})
                check(
                    response.status == 200
                    and response.headers.get("Vary") == "Accept-Encoding"
                    and ("Content-Encoding" in response.headers) == (method == "GET" and accept == "gzip"),
                    f"{method} {path} accepting {accept} names Accept-Encoding in Vary ({response.status}, {response.headers.get('Vary')}, {response.headers.get('Content-Encoding')})",
                )

        script = await client.get("/static/js/dashboard.js", headers={"Accept-Encoding": "gzip"})
        check(
            script.headers.get("Content-Encoding") == "gzip"
            and script.headers.get("Vary") == "Accept-Encoding"
            and "use strict" in (await script.text()),
            f"the dashboard's script is sent compressed ({script.headers.get('Content-Encoding')})",
        )
        response = await client.get(
            "/privacy", headers={"Accept-Encoding": "gzip", "Cookie": f"{core.auth.SESSION_COOKIE}=stale"}
        )
        check(
            response.headers.get("Content-Encoding") == "gzip"
            and response.headers.get("Cache-Control") == "private, no-cache"
            and response.cookies[core.auth.SESSION_COOKIE]["max-age"] == "0",
            f"a login cookie that counts for nothing goes, and doesn't keep the page uncompressed ({dict(response.headers)})",
        )

        style = "/static/css/style.css"
        first = await client.get(style)
        etag, modified = first.headers["ETag"], first.headers["Last-Modified"]
        for line in (f"If-None-Match: {etag}", f"If-Modified-Since: {modified}"):
            # Read as raw bytes: a client that sees a 304 would throw away whatever followed it, or take it for the next answer.
            data = await web_site.raw_request(
                client.port, f"GET {style} HTTP/1.1", "Host: localhost", "Accept-Encoding: gzip", line, times=2
            )
            answers = data.split(b"HTTP/1.1 304 ")[1:]
            check(
                len(answers) == 2
                and all(answer.endswith(b"\r\n\r\n") and answer.count(b"\r\n\r\n") == 1 for answer in answers)
                and all(b"\r\nVary: Accept-Encoding\r\n" in answer for answer in answers)
                and b"Content-Encoding" not in data
                and b"Transfer-Encoding" not in data,
                f"two requests with {line.split(':')[0]} get two bare 304s ({len(data)} bytes, {data[-60:]!r})",
            )
        for line in (("Range", "bytes=0-9"), ("If-Match", '"another"')):
            response = await client.get(style, headers={"Accept-Encoding": "gzip", line[0]: line[1]})
            check(
                response.status in (206, 412) and "Content-Encoding" not in response.headers,
                f"a request with {line[0]} isn't answered compressed ({response.status}, {response.headers.get('Content-Encoding')})",
            )
        for line, status, kept in (
            (("Range", "bytes=0-9"), 206, "public, max-age=604800"),
            (("If-None-Match", etag), 304, "public, max-age=604800"),
            (("Range", "bytes=99999999-"), 416, "no-store"),
            (("If-Match", '"another"'), 412, "no-store"),
        ):
            response = await client.get(style, headers={line[0]: line[1]})
            check(
                response.status == status and response.headers.get("Cache-Control") == kept,
                f"a {status} for a file is kept as {kept!r} ({response.status}, {response.headers.get('Cache-Control')})",
            )


def after_a_save() -> None:
    """The redirect every dashboard form ends in (`done`)."""
    plain = make_mocked_request("POST", "/dashboard/1/keywords")
    script = make_mocked_request("POST", "/dashboard/1/keywords", headers={"Accept": "application/json"})
    for request, arguments, more, expected in (
        (plain, ("", "expired_form"), {}, "/dashboard/1?msg=expired_form"),
        (plain, ("swearjar", "jar_on"), {"lang": "pl", "page": None}, "/dashboard/1/swearjar?lang=pl&msg=jar_on"),
        (plain, ("keywords", "keywords_added"), {"anchor": "rule"}, "/dashboard/1/keywords?msg=keywords_added"),
        (script, ("keywords", "keywords_added"), {"anchor": "rule"}, "/dashboard/1/keywords?msg=keywords_added#rule"),
        (plain, ("keywords", "jar_on"), {"keyword": "a&b#c"}, "/dashboard/1/keywords?keyword=a%26b%23c&msg=jar_on"),
    ):
        location = core.done(request, 1, *arguments, **more).headers["Location"]
        check(location == expected, f"done({arguments}, {more}) leads to {location}")
    with Records() as log:
        core.done(plain, 1, "settings", "not_a_message")
    check(any("not_a_message" in line for line in log.lines), f"a code with no message is logged ({log.lines})")


async def error_pages() -> None:
    """What an error page says about itself and where it leads."""
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    core.load_templates()

    async def fails(request: web.Request) -> web.Response:
        if "later" in request.path:
            raise core.TryAgain(text="Not just yet.")
        if "discord" in request.path:
            raise web.HTTPServiceUnavailable()
        if "wait" in request.match_info:
            raise core.slow_down(float(request.match_info["wait"]))
        raise web.HTTPTooManyRequests() if "fast" in request.path else ValueError("broken")

    app = wc_web.create_app(bot)
    for path in ("/broken", "/later", "/fast", "/fast/{wait}", "/discord"):
        app.router.add_route("*", path, fails)
    async with TestClient(TestServer(app)) as client:
        home = await (await client.get("/")).text()
        for path, who, status in (
            ("/nowhere", {}, 404),
            ("/nowhere", headers, 404),
            ("/dashboard/9/settings", headers, 404),
            ("/broken", headers, 500),
            ("/later?a=1", headers, 503),
            ("/fast", {}, 429),
        ):
            with Records():
                response = await client.get(path, headers=who)
            text = await response.text()
            name = f"{path} {'signed in' if who else 'signed out'}"
            description = re.search(r'<meta name="description" content="([^"]*)"', text)[1]
            check(
                response.status == status
                and 'rel="canonical"' not in text
                and "og:url" not in text
                and description not in home
                and re.search(r'property="og:title" content="([^"]*)"', text)[1] not in home,
                f"{name}: names no address of its own and doesn't describe the home page ({response.status}, {description})",
            )
            check(
                ('<a href="/dashboard" class="btn' in text) == bool(who)
                and ('<a href="" class="btn' in text) == (status != 404),
                f"{name}: leads to the dashboard when signed in, and offers another try when one may help",
            )
        for path, words, seconds in (
            ("/fast", "Wait a few seconds and try again", "10"),
            ("/fast/8", "Wait a few seconds and try again", "8"),
            ("/fast/23", "Wait about 30 seconds and try again", "23"),
            ("/fast/60", "Wait about a minute and try again", "60"),
            ("/fast/299.2", "Wait about 5 minutes and try again", "300"),
            ("/discord", "Discord didn&#39;t answer in time", "30"),
        ):
            response = await client.get(path)
            check(
                words in await response.text() and response.headers.get("Retry-After") == seconds,
                f"{path}: the page and Retry-After give the same wait ({response.headers.get('Retry-After')})",
            )
        missing = await (await client.get("/dashboard/9/settings", headers=headers)).text()
        check("or you don&#39;t have access to it" in missing, "a 404 says that the page may be closed to you")
        with Records():
            sent = await client.post("/later", data={"csrf": token}, headers=headers)
        check(
            sent.status == 503 and '<a href="" class="btn' not in await sent.text(),
            f"a form that failed has no such link, as opening its address again wouldn't send it ({sent.status})",
        )
        bot.blacklisted.add(web_site.MANAGER)
        banned = await client.get("/dashboard", headers=headers)
        text = await banned.text()
        check(
            banned.status == 403 and '<a href="/dashboard" class="btn' not in text and "Manager Name" not in text,
            f"a banned person isn't sent back to the dashboard ({banned.status})",
        )


async def what_may_run() -> None:
    """The Content-Security-Policy: the script only where a page loads one, and Discord's login as the one other place a form may end up."""
    bot = web_site.make_bot()
    headers, _ = web_site.sign_in(bot)

    async def script_page(request: web.Request) -> web.Response:
        return web.Response(text="<p>server</p>", content_type="text/html")

    app = wc_web.create_app(bot)
    app.router.add_get("/dashboard/{guild_id}/anything", script_page)
    async with TestClient(TestServer(app)) as client:
        for path, script in (("/privacy", "'none'"), ("/dashboard", "'none'"), ("/dashboard/1/anything", "'self'")):
            response = await client.get(path, headers=headers)
            text, policy = await response.text(), response.headers.get("Content-Security-Policy", "")
            check(
                response.status == 200
                and f"script-src {script};" in policy
                and "form-action 'self' https://discord.com;" in policy
                and (script == "'self'" or "<script" not in text),
                f"{path}: scripts {script}, and a form may be sent on to Discord's login ({response.status}, {policy})",
            )


@contextlib.contextmanager
def counted_by_address(**limits: int):
    """Counts each request by the address in its X-Real-IP, as behind a trusted proxy, with new limits so nothing counted before matters."""
    fresh = {name: core.RateLimit(limit, 60.0) for name, limit in limits.items()}
    proxy = {
        "CLIENT_IP_HEADER": "X-Real-IP",
        "TRUSTED_PROXY_RANGES": (ipaddress.ip_network("127.0.0.0/8"),),
    }
    with mock.patch.multiple(core, **proxy, **fresh):
        yield


async def static_misses() -> None:
    """An address under /static/ with no file behind it."""
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    core.load_templates()
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for method, path, status in (
            ("GET", "/static/css/gone.css", 404),
            ("GET", "/static/css", 404),
            ("GET", "/static/css/style.css/", 404),
            ("GET", "/static//css/style.css", 404),
            ("GET", "/static/css//style.css", 404),
            ("GET", "/static/.hidden", 404),
            ("POST", "/static/css/style.css", 405),
        ):
            response = await client.request(method, path, headers=headers)
            body = await response.text()
            check(
                response.status == status
                and response.content_type == "text/plain"
                and response.headers.get("Cache-Control") == "no-store"
                and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS
                and "Content-Encoding" not in response.headers
                and "Manager Name" not in body
                and token not in body
                and (status != 405 or "GET" in response.headers.get("Allow", "")),
                f"{method} {path} is a plain, unstored {status} that names nobody ({response.status}, {response.content_type}, {response.headers.get('Cache-Control')}, {len(body)} characters)",
            )
        # Sent as written, because an HTTP client would tidy these up first. The last one is a file that exists, so the request itself is right.
        for path, status in (
            ("/static/../core.py", 404),
            ("/static/css/../../core.py", 404),
            ("/static/%2e%2e/core.py", 404),
            ("/static/..%2fcore.py", 404),
            ("/static/css/%2e%2e%2f%2e%2e%2fcore.py", 404),
            ("/static/..\\core.py", 404),
            ("/static/..%5ccore.py", 404),
            ("/static/css/style.css%00.png", 404),
            ("/static/%2ehidden", 404),
            ("/static//C:/Windows/win.ini", 404),
            ("/static/css/style.css", 200),
        ):
            answer = await web_site.raw_request(
                client.port, f"GET {path} HTTP/1.1", "Host: localhost", "Connection: close"
            )
            check(
                answer.startswith(f"HTTP/1.1 {status} ".encode()) and b"site_middleware" not in answer,
                f"GET {path} gives {status} and nothing from outside the folder ({answer[:20]})",
            )
        with counted_by_address(PAGE_LIMIT=3):
            visitor = {"X-Real-IP": "198.51.100.7"}
            files = [(await client.get("/static/css/style.css", headers=visitor)).status for _ in range(8)]
            misses = [(await client.get("/static/css/gone.css", headers=visitor)).status for _ in range(5)]
            posts = (await client.post("/static/css/style.css", headers=visitor)).status
        check(files == [200] * 8, f"a file that exists is never counted against a visitor ({files})")
        counted = misses == [404] * 3 + [429] * 2 and posts == 429
        check(counted, f"misses and other methods are counted ({misses}, {posts})")


async def answers_for_the_script() -> None:
    """What the dashboard's script gets back for a save that didn't work, and that it can carry on from there."""
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    script = {**headers, "Accept": "application/json"}
    address = f"/dashboard/{web_site.GUILD}/settings"
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:

        async def post(path: str, sent: dict, form: dict | None = None):
            return await client.post(path, headers=sent, data=form or {}, allow_redirects=False)

        response = await post(address, script, {"csrf": "from another login"})
        body = await response.json()
        check(
            response.status == 403
            and body["ok"] is False
            and body["message"] == core.MESSAGES["expired_form"][1]
            and body.get("csrf") == token
            and body["navigate"] is True
            and body["location"] == f"{address}?msg=expired_form",
            f"an expired form is a 403 with the token that works now ({response.status}, {body})",
        )
        response = await post(address, script, {"csrf": body.get("csrf", ""), "action": "nothing"})
        body = await response.json()
        check(
            response.status == 422 and body["ok"] is False and "csrf" not in body and body["navigate"] is False,
            f"saving again with it gets past the token, and a refused setting is a 422 ({response.status}, {body})",
        )
        response = await post(address, {"Accept": "application/json"})
        body = await response.json()
        check(
            response.status == 401 and body["navigate"] is True and body["location"].startswith("/login?next="),
            f"a save after signing out is a 401 that leads to the login ({response.status}, {body})",
        )
        response = await post(f"/dashboard/{web_site.GUILD}", script)
        check(
            response.status == 405
            and response.content_type == "application/json"
            and "GET" in response.headers.get("Allow", ""),
            f"a 405 keeps its Allow header ({response.status}, {response.headers.get('Allow')})",
        )
        check("Accept" in response.headers.get("Vary", ""), f"Vary names Accept ({response.headers.get('Vary')})")

        for accept, wanted in (
            ("text/html, application/json;q=0", False),
            ("application/json-patch+json", False),
            ("Application/JSON; q=0.5, */*;q=0.1", True),
        ):
            response = await post(address, {**headers, "Accept": accept})
            check(
                (response.status == 403) == wanted and response.status in (302, 403),
                f"Accept: {accept} is answered {'as JSON' if wanted else 'as a browser is'} ({response.status})",
            )

        visitor = {"X-Real-IP": "198.51.100.7"}
        with counted_by_address(PAGE_LIMIT=1):
            await client.get("/privacy", headers=visitor)
            response = await post(address, {**script, **visitor})
            body = await response.json() if response.content_type == "application/json" else {}
            check(
                response.status == 429
                and "Wait about a minute" in body.get("message", "")
                and "Retry-After" in response.headers,
                f"too many requests from one address is JSON too ({response.status}, {response.content_type}, {body})",
            )
            with mock.patch.object(core, "render", side_effect=RuntimeError("a template failed")), Records():
                response = await client.get("/privacy", headers=visitor)
            check(
                response.status == 429
                and "Wait about a minute" in await response.text()
                and "Retry-After" in response.headers,
                f"a 429 whose page can't be made is still a 429, as a line of text ({response.status})",
            )

    made = web.Response(status=302, headers={"Location": address})
    made.set_cookie("kept", "1")
    answer = core.json_answer(make_mocked_request("POST", address), made)
    kept = answer.cookies.get("kept")
    check(kept is not None and kept.value == "1", "a cookie set on the answer stays on it")


async def nobody_banned_is_named() -> None:
    """The pages made without asking the database who is signed in: a banned person's name and form token stay out of them."""
    bot = web_site.make_bot()
    headers, token = web_site.sign_in(bot)
    visitor = {**headers, "X-Real-IP": "198.51.100.7"}
    bot.db.web_session_user = mock.AsyncMock(side_effect=OSError("down"))
    async with TestClient(TestServer(wc_web.create_app(bot))) as client:
        for banned in (False, True):
            bot.blacklisted = {web_site.MANAGER} if banned else set()
            with counted_by_address(PAGE_LIMIT=1), Records():
                down = await client.get("/dashboard", headers=visitor)
                slow = await client.get("/privacy", headers=visitor)
            for response, status in ((down, 503), (slow, 429)):
                body = await response.text()
                named = "Manager Name" in body or token in body
                check(
                    response.status == status and named != banned,
                    f"the {status} page {'names nobody' if banned else 'shows who is signed in'} when they are{'' if banned else ' not'} banned ({response.status}, {named})",
                )


async def starting_and_stopping() -> None:
    """A start that fails, is cut off or runs twice leaves no half-made website behind."""
    made = []

    class Runner(web.AppRunner):
        def __init__(self, *args, **options):
            super().__init__(*args, **options)
            self.cleaned = False
            made.append(self)

        async def cleanup(self):
            self.cleaned = True
            await super().cleanup()

    class Refuses:
        error: BaseException = OSError("the port is taken")

        def __init__(self, *_):
            pass

        async def start(self):
            raise self.error

    bot = web_site.make_bot()
    with mock.patch.object(web, "AppRunner", Runner), mock.patch.object(wc_web, "WEB_PORT", 0), Records():
        for error, passed_on in (
            (OSError("the port is taken"), False),
            (OverflowError("port must be 0-65535"), True),
            (asyncio.CancelledError(), True),
        ):
            Refuses.error = error
            raised = None
            with mock.patch.object(web, "TCPSite", Refuses):
                try:
                    await wc_web.setup(bot)
                except BaseException as problem:
                    raised = problem
            check(
                made[-1].cleaned and (raised is error) == passed_on and getattr(bot, "web_runner", None) is None,
                f"a start that ends in {type(error).__name__} is cleaned up{' and passes it on' if passed_on else ', and the bot goes on without a website'} ({raised!r})",
            )
        with mock.patch.object(wc_web, "WEB_HOST", "127.0.0.1"):
            await wc_web.setup(bot)
            first = bot.web_runner
            await wc_web.setup(bot)
            check(
                first.cleaned and bot.web_runner is not first and not bot.web_runner.cleaned,
                "a second start ends the website of the first",
            )
            await wc_web.teardown(bot)
            check(made[-1].cleaned and bot.web_runner is None, "and stopping ends the second")


def no_address_in_the_log() -> None:
    """aiohttp's own server log never says who visited, whatever its lines look like."""
    quiet = wc_web.ProbeFilter()
    for text, args, wanted in (
        ("Error handling request from %s", ("203.0.113.5",), "Error handling request from [address]"),
        ("Error handling request from %s: %s", ("203.0.113.5", "bad"), "Error handling request from [address]: bad"),
        ("Unhandled error from %s:%d", ("2001:db8::7", 443), "Unhandled error from [address]:443"),
        ("Lost 203.0.113.5 early", (), "Lost [address] early"),
        ("Peer [2001:db8::7]:5123 and ::ffff:203.0.113.5", (), "Peer [[address]]:5123 and [address]"),
        ("Took %.2f s at 12:30:45 on %s", (1.5, "aiohttp 3.14.5"), "Took 1.50 s at 12:30:45 on aiohttp 3.14.5"),
        ("Unhandled exception", (), "Unhandled exception"),
    ):
        record = logging.LogRecord("aiohttp.server", logging.ERROR, "", 0, text, args, None)
        kept = quiet.filter(record)
        check(kept and record.getMessage() == wanted, f"{text!r} is logged as {record.getMessage()!r}")
    scan = logging.LogRecord(
        "aiohttp.server", logging.ERROR, "", 0, "Error", (), (ValueError, ValueError("Pause on PRI/Upgrade"), None)
    )
    check(not quiet.filter(scan), "a scanner's PRI/Upgrade request isn't logged")
    # Read once this takes a few milliseconds, and tried again from every dot well over a second.
    began = time.process_time()
    quiet.filter(logging.LogRecord("aiohttp.server", logging.ERROR, "", 0, "." * 30_000, (), None))
    took = time.process_time() - began
    check(took < 0.5, f"a long run of dots is read once ({took:.3f} s)")


async def one_line_each() -> None:
    """What a visitor writes in an address can't start a line of its own in the log."""
    bot = web_site.make_bot()

    async def fails(request: web.Request) -> web.Response:
        raise ValueError("broken")

    app = wc_web.create_app(bot)
    app.router.add_get("/broken/{rest:[^/]*}", fails)
    path = "/broken/x%0a2026-12-28%20ERROR%20made%20up"
    async with TestClient(TestServer(app)) as client:
        with Records() as records:
            answer = await web_site.raw_request(
                client.port, f"GET {path} HTTP/1.1", "Host: localhost", "Connection: close"
            )
            wc_web.ErrorAccessLogger(logging.getLogger("web"), "").log(
                make_mocked_request("GET", path), web.Response(status=503), 0.01
            )
    lines = [line for line in records.lines if "/broken/" in line]
    check(
        answer.startswith(b"HTTP/1.1 500 ")
        and len(lines) == 2
        and all("\n" not in line and "%0a" in line.lower() for line in lines),
        f"a line break in an address stays written as it was sent ({lines})",
    )


async def headers_on_anything() -> None:
    """An answer nothing in the website made still carries the security headers."""
    app = wc_web.create_app(web_site.make_bot())

    @web.middleware
    async def broken(request, handler):
        raise RuntimeError("a middleware failed")

    app.middlewares.insert(0, broken)
    async with TestClient(TestServer(app)) as client:
        logging.getLogger("aiohttp.server").disabled = True
        response = await client.get("/privacy")
        logging.getLogger("aiohttp.server").disabled = False
        check(
            response.status == 500
            and has_security_headers(response)
            and response.headers.get("Cache-Control") == "no-store"
            and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS,
            f"aiohttp's own 500 has the security headers, no-store and noindex ({response.status}, {dict(response.headers)})",
        )


async def main() -> None:
    await malformed_hosts()
    await headers_on_anything()
    await unreadable_forms()
    await other_sites()
    await compressed_answers()
    await what_may_run()
    after_a_save()
    await error_pages()
    await static_misses()
    await answers_for_the_script()
    await nobody_banned_is_named()
    await starting_and_stopping()
    no_address_in_the_log()
    await one_line_each()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
