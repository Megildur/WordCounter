"""GET /health through the real website app and its middleware: 200 only when the bot is ready and the database answers, 503 "draining" without asking the database while the bot shuts down, 503 when the bot is still starting or has lost its connection to Discord, the database raises or the check runs out of time; concurrent requests share one query and an answer is kept CACHE_SECONDS; no-store, never compressed, the zero-JS CSP and the other security headers; no pool yet answers 503 without opening one; exempt from the per-address limit and the alternate-host redirect by its exact path only, with the origin secret still checked; nothing but the three fields; and it isn't in the sitemap.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_health_check.py
"""

import asyncio
import logging
import os
import sys
import types
from unittest import mock

import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import web as wc_web  # noqa: E402
from web import core, health  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Cursor:
    async def fetchone(self):
        return (1,)


class Session:
    def __init__(self, db):
        self.db = db

    async def execute(self, sql, params=()):
        self.db.queries.append(sql)
        if self.db.delay:
            await asyncio.sleep(self.db.delay)
        if self.db.fail:
            raise OSError("database down at 10.0.0.1 with password hunter2")
        return Cursor()


class Block:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        self.db.db = Session(self.db)
        return self.db.db

    async def __aexit__(self, *exc):
        self.db.db = None


class Database:
    def __init__(self):
        self.pool = object()
        self.connect_calls = 0
        self.queries = []
        self.delay = 0.0
        self.fail = False
        self.db = None
        self.db_session = Block(self)

    async def ensure_connected(self):
        self.connect_calls += 1


def make_bot(ready=True):
    database = Database()
    tree = types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: [])
    bot = types.SimpleNamespace(
        db=database,
        guilds=[],
        blacklisted=set(),
        application_id=1,
        user=types.SimpleNamespace(id=1),
        tree=tree,
        get_guild=lambda _: None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
    )
    bot.ready = ready
    bot.is_ready = lambda: bot.ready
    bot.ws = types.SimpleNamespace(open=True)
    bot._connection = types.SimpleNamespace(_ready_task=None)
    return bot


class Lines(logging.Handler):
    """Keeps the health check's own log lines while it is attached."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage(), record.exc_info is not None))

    def __enter__(self):
        health.log.addHandler(self)
        self.level = health.log.level
        health.log.setLevel(logging.INFO)
        return self

    def __exit__(self, *_):
        health.log.removeHandler(self)
        health.log.setLevel(self.level)


async def gateway():
    """Whether the bot counts as connected, asked of discord.py's own client: is_ready() stays True through all of this."""
    client = discord.Client(intents=discord.Intents.none())
    check(not health.connected(client), "a client that never logged in isn't connected")
    client._ready = asyncio.Event()
    client._ready.set()
    check(client.is_ready() and not health.connected(client), "nor is one without a gateway connection")
    socket = types.SimpleNamespace(closed=False, close=mock.AsyncMock())
    client.ws = discord.gateway.DiscordWebSocket(socket, loop=asyncio.get_running_loop())
    check(health.connected(client), "one whose connection is open and whose servers are loaded is")
    socket.closed = True
    check(client.is_ready() and not health.connected(client), "one whose connection closed isn't")
    socket.closed = False
    client._connection._ready_task = object()
    check(client.is_ready() and not health.connected(client), "one that is loading its servers again isn't")
    client._connection._ready_task = None
    await client.close()
    check(not health.connected(client), "nor is a closed one")
    check(not health.connected(None), "nor is no bot at all")


async def one_check():
    """The database check is shared: whoever hangs up, one query is sent, and the log says when the answer changes."""
    bot = make_bot()
    probe = health.HealthCheck()
    bot.db.delay = 0.2
    first = asyncio.create_task(probe.database_ok(bot))
    others = [asyncio.create_task(probe.database_ok(bot)) for _ in range(3)]
    await asyncio.sleep(0.05)
    first.cancel()
    answers = await asyncio.gather(first, *others, return_exceptions=True)
    check(
        isinstance(answers[0], asyncio.CancelledError) and answers[1:] == [True] * 3 and len(bot.db.queries) == 1,
        f"a caller that hangs up doesn't restart the check for the others ({answers}, {len(bot.db.queries)} queries)",
    )
    probe = health.HealthCheck()
    bot.db.queries.clear()
    alone = asyncio.create_task(probe.database_ok(bot))
    await asyncio.sleep(0.05)
    alone.cancel()
    await asyncio.sleep(0.3)
    check(
        await probe.database_ok(bot) and len(bot.db.queries) == 1,
        f"one that hung up alone still leaves its answer for the next ({len(bot.db.queries)} queries)",
    )
    bot.db.delay = 0.0

    probe = health.HealthCheck()
    with Lines() as log, mock.patch.object(health, "CACHE_SECONDS", 0.0):
        bot.db.waiting_at_start = True
        await probe.database_ok(bot)
        bot.db.waiting_at_start = False
        await probe.database_ok(bot)
        quiet = list(log.lines)
        bot.db.fail = True
        await probe.database_ok(bot)
        await probe.database_ok(bot)
        bot.db.fail = False
        await probe.database_ok(bot)
        await probe.database_ok(bot)
    check(quiet == [], f"a database that isn't ready yet at the start isn't logged ({quiet})")
    check(
        [(level, traceback) for level, _, traceback in log.lines] == [("WARNING", True), ("INFO", False)],
        f"an outage is one warning, with the error for the outage filter, and one line when it is over ({log.lines})",
    )

    app = wc_web.create_app(bot)
    bot.db.delay = 5.0
    async with TestClient(TestServer(app)) as client:
        asking = asyncio.create_task(client.get("/health"))
        await asyncio.sleep(0.05)
        asking.cancel()
        running = app[health.HEALTH]._check
    await asyncio.sleep(0)
    check(running is not None and running.cancelled(), "a check still under way ends with the website")


async def get(client, path="/health"):
    response = await client.get(path, headers={"Accept-Encoding": "gzip, br"})
    return response, await response.json(content_type=None) if path == "/health" else await response.text()


async def main():
    bot = make_bot()
    app = wc_web.create_app(bot)
    async with TestClient(TestServer(app)) as client:
        response, body = await get(client)
        check(
            response.status == 200 and body == {"status": "ok", "discord": "ready", "database": "ok"},
            f"ready and the database answers: 200 ok ({response.status} {body})",
        )
        csp = response.headers.get("Content-Security-Policy", "")
        check(
            "script-src 'none'" in csp and "object-src 'none'" in csp and "default-src 'self'" in csp,
            "the zero-JS CSP is on /health too",
        )
        check(
            all(
                response.headers.get(name)
                for name in (
                    "X-Content-Type-Options",
                    "Referrer-Policy",
                    "X-Frame-Options",
                    "Permissions-Policy",
                    "Cross-Origin-Opener-Policy",
                )
            ),
            "every other security header is there",
        )
        check(
            response.headers.get("Cache-Control") == "no-store",
            f"never stored ({response.headers.get('Cache-Control')})",
        )
        check(response.headers.get("Content-Encoding") is None, "never compressed")
        check(response.content_type == "application/json", "it is JSON")
        check(set(body) == {"status", "discord", "database"}, "it names nothing but the three fields")

        # Kept for CACHE_SECONDS: a second request asks nothing.
        bot.db.queries.clear()
        await get(client)
        check(bot.db.queries == [], "a request within CACHE_SECONDS uses the kept answer")

        # Concurrent requests after the answer has aged share one query.
        app[health.HEALTH]._checked_at = None
        bot.db.delay = 0.2
        results = await asyncio.gather(*(get(client) for _ in range(12)))
        bot.db.delay = 0.0
        check(
            len(bot.db.queries) == 1 and all(r.status == 200 for r, _ in results),
            f"12 requests at once send one query ({len(bot.db.queries)})",
        )

        # Still starting: 503, database still checked.
        bot.ready = False
        response, body = await get(client)
        check(
            response.status == 503 and body == {"status": "degraded", "discord": "starting", "database": "ok"},
            f"not ready yet: 503 ({response.status} {body})",
        )
        check(
            response.headers.get("Cache-Control") == "no-store"
            and "script-src 'none'" in response.headers.get("Content-Security-Policy", ""),
            "a 503 has no-store and the CSP too",
        )
        bot.ready = True

        # The database raises: 503, and nothing of the error is shown.
        app[health.HEALTH]._checked_at = None
        bot.db.fail = True
        response, body = await get(client)
        text = str(body)
        check(
            response.status == 503 and body == {"status": "degraded", "discord": "ready", "database": "error"},
            f"the database raises: 503 ({response.status} {body})",
        )
        check(
            "hunter2" not in text and "10.0.0.1" not in text and "OSError" not in text,
            "the error's text never reaches the answer",
        )
        bot.db.fail = False

        # The start is still waiting for the database, with a pool already there: 503, and nothing is sent.
        app[health.HEALTH]._checked_at = None
        bot.db.waiting_at_start = True
        bot.db.queries.clear()
        response, body = await get(client)
        check(
            response.status == 503 and body["database"] == "error" and bot.db.queries == [],
            f"the start is still waiting for the database: 503 without a query ({response.status} {body} {bot.db.queries})",
        )
        bot.db.waiting_at_start = False

        # The check runs out of time: 503 after DATABASE_SECONDS, not the whole wait.
        app[health.HEALTH]._checked_at = None
        bot.db.delay = 2.0
        with mock.patch.object(health, "DATABASE_SECONDS", 0.1):
            started = asyncio.get_running_loop().time()
            response, body = await get(client)
            took = asyncio.get_running_loop().time() - started
        bot.db.delay = 0.0
        check(
            response.status == 503 and body["database"] == "error" and took < 1.0,
            f"a database that doesn't answer in time: 503 after {took:.2f} s",
        )

        # The kept answer ages out, and the next request asks again.
        with mock.patch.object(health, "CACHE_SECONDS", 0.0):
            bot.db.queries.clear()
            response, body = await get(client)
        check(
            response.status == 200 and len(bot.db.queries) == 1,
            "once the kept answer is older than CACHE_SECONDS the next request asks again",
        )

        # Shutting down: 503 "draining" at once, without asking the database, and still never stored.
        app[health.HEALTH]._checked_at = None
        bot.db.queries.clear()
        bot._shutting_down = True
        response, body = await get(client)
        bot._shutting_down = False
        check(
            response.status == 503
            and body == {"status": "draining"}
            and bot.db.queries == []
            and response.headers.get("Cache-Control") == "no-store"
            and "script-src 'none'" in response.headers.get("Content-Security-Policy", ""),
            f"while shutting down: 503 draining, no query, no-store and the CSP ({response.status} {body}, {len(bot.db.queries)} queries)",
        )

        # No database pool yet: 503 without triggering ensure_connected/connect.
        saved_pool = bot.db.pool
        bot.db.pool = None
        app[health.HEALTH]._checked_at = None
        response, body = await get(client)
        check(
            response.status == 503 and body["database"] == "error" and bot.db.connect_calls == 0,
            f"no pool yet: 503 without opening a pool ({response.status} {body}, connects={bot.db.connect_calls})",
        )
        bot.db.pool = saved_pool
        app[health.HEALTH]._checked_at = None

        # /health is never blocked by rate-limit or alternate-host redirect middleware, while keeping the zero-JS CSP.
        with mock.patch.object(core, "CLIENT_IP_HEADER", "peer"):
            core.PAGE_LIMIT.hits.clear()
            for _ in range(core.PAGE_LIMIT.limit + 5):
                core.PAGE_LIMIT.wait("8.8.8.8")
            limited_req = types.SimpleNamespace(method="GET", path="/health", remote="8.8.8.8", headers={})
            try:
                core.limit_by_address(limited_req)
                bypassed_limit = True
            except Exception:
                bypassed_limit = False
            # Only the exact path is exempt: a look-alike path stays counted.
            near_misses_limited = []
            for near in ("/healthz", "/health/x", "/Health"):
                try:
                    core.limit_by_address(types.SimpleNamespace(method="GET", path=near, remote="8.8.8.8", headers={}))
                    near_misses_limited.append(False)
                except core.web.HTTPTooManyRequests:
                    near_misses_limited.append(True)
            core.PAGE_LIMIT.hits.clear()
        check(bypassed_limit, "/health is exempt from PAGE_LIMIT rate limiting")
        check(
            all(near_misses_limited),
            f"only the exact /health path skips the limit; /healthz, /health/x and /Health stay counted ({near_misses_limited})",
        )

        # The origin secret still guards /health: without it, enforce mode answers a bare 403.
        with (
            mock.patch.object(core, "ORIGIN_SECRET", "s3cret"),
            mock.patch.object(core, "ORIGIN_SECRET_MODE", "enforce"),
        ):
            refused = await client.get("/health")
            allowed = await client.get("/health", headers={core.ORIGIN_HEADER: "s3cret"})
        check(
            refused.status == 403 and allowed.status == 200,
            f"/health keeps the origin-secret check ({refused.status} without it, {allowed.status} with it)",
        )

        alt_resp = await client.get(
            "/health", headers={"Host": "other.example.com", "Accept-Encoding": "gzip, br"}, allow_redirects=False
        )
        alt_body = await alt_resp.json(content_type=None)
        check(
            alt_resp.status == 200
            and alt_body["status"] == "ok"
            and "script-src 'none'" in alt_resp.headers.get("Content-Security-Policy", ""),
            f"/health is not 301-redirected on alternate hosts and keeps the zero-JS CSP ({alt_resp.status})",
        )

        response, text = await get(client, "/sitemap.xml")
        check("/health" not in text, "it isn't in the sitemap")
        head = await client.head("/health")
        check(head.status == 200, "HEAD /health answers too")
        response, _ = await get(client)
        check(
            response.status == 200 and response.headers.get("X-Robots-Tag") == core.NO_ROBOTS,
            f"a search engine is told not to list it ({response.headers.get('X-Robots-Tag')})",
        )
        bot.ws.open = False
        response, body = await get(client)
        check(
            response.status == 503 and body == {"status": "degraded", "discord": "starting", "database": "ok"},
            f"Discord's connection lost after the bot was ready: 503 ({response.status} {body})",
        )
    await gateway()
    await one_check()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
