"""The faster runtime stack: discord.py doesn't find orjson; make_connector looks addresses up through aiodns by default, through threads with DNS_RESOLVER=threaded or when aiodns can't start; loop_factory picks uvloop only off Windows, with UVLOOP not 0 and uvloop installed; run_bot hands that loop to asyncio.run, ends quietly on Ctrl+C and on the cancel SIGTERM makes, and never calls uvloop.install; build_ssl_context for every MYSQL_SSL_MODE; and a TLS pool whose connection isn't encrypted stops the start and is closed.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_runtime_stack_check.py
"""

import ast
import asyncio
import importlib.util
import inspect
import os
import pathlib
import ssl
import sys
import textwrap
import time
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
import aiohttp  # noqa: E402
import discord.utils  # noqa: E402
from cogs.utils import config, http, mysql as M, runtime  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def connectors():
    with mock.patch.dict(os.environ, {"DNS_RESOLVER": ""}):
        connector = http.make_connector()
        check(
            type(connector._resolver).__name__ == "AsyncResolver" and connector._resolver_owner,
            f"lookups go through aiodns by default, and the connector owns (and closes) its resolver ({type(connector._resolver).__name__})",
        )
        check(
            connector.limit == 30 and connector._cached_hosts._ttl == 300.0,
            "the shared session's connector allows 30 connections and caches lookups for 300 s",
        )
        await connector.close()
        discord_side = http.make_connector(limit=0, ttl_dns_cache=300.0)
        check(discord_side.limit == 0, "discord.py's connector has no cap, as discord.py makes it")
        await discord_side.close()
    with mock.patch.dict(os.environ, {"DNS_RESOLVER": "Threaded "}):
        connector = http.make_connector()
        check(
            isinstance(connector._resolver, aiohttp.ThreadedResolver),
            "DNS_RESOLVER=threaded looks addresses up in threads",
        )
        await connector.close()
    warned = []
    with (
        mock.patch.dict(os.environ, {"DNS_RESOLVER": ""}),
        mock.patch("aiohttp.connector.DefaultResolver", side_effect=RuntimeError("no channel")),
        mock.patch.object(http.log, "warning", lambda *a: warned.append(a)),
    ):
        connector = http.make_connector()
        check(
            isinstance(connector._resolver, aiohttp.ThreadedResolver) and warned,
            "aiodns failing to start falls back to threads, with a warning",
        )
        await connector.close()
    session = http.get_session()
    check(
        session.connector.limit == 30 and type(session.connector._resolver).__name__ == "AsyncResolver",
        "get_session is built on make_connector",
    )
    await http.close_session()


def code_of(obj):
    """Every expression in an object's code, written back out by `ast.unparse`, so a check reads what the code does whatever line breaks the formatter chose. Comments and docstrings are not code and are left out."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(obj)))
    return {
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.expr) and not isinstance(node, ast.Constant)
    }


def loops():
    fake = types.ModuleType("uvloop")
    fake.new_event_loop = lambda: "uvloop's loop"
    with mock.patch.dict(sys.modules, {"uvloop": fake}), mock.patch.dict(os.environ, {"UVLOOP": ""}):
        check(runtime.loop_factory("linux") is fake.new_event_loop, "Linux with uvloop installed runs on uvloop")
        check(runtime.loop_factory("win32") is None, "Windows always uses asyncio's own loop")
        with mock.patch.dict(os.environ, {"UVLOOP": "0"}):
            check(runtime.loop_factory("linux") is None, "UVLOOP=0 keeps asyncio's own loop")
    with mock.patch.dict(sys.modules, {"uvloop": None}):
        check(runtime.loop_factory("linux") is None, "without uvloop installed, asyncio's own loop")
    code = code_of(runtime)
    check(
        not any(part.startswith("uvloop.install(") for part in code)
        and "asyncio.run(runner(), loop_factory=factory)" in code,
        "the loop goes to asyncio.run as loop_factory, never through uvloop.install",
    )


def runs():
    calls = {}

    class Bot:
        async def __aenter__(self):
            calls["entered"] = True
            return self

        async def __aexit__(self, *exc):
            calls["closed"] = True

        def is_closed(self):
            return False

        async def login(self, token):
            calls["token"] = token

        async def connect(self, *, reconnect):
            calls["connected"] = reconnect

    def fake_run(coro, loop_factory=None):
        calls["factory"] = loop_factory
        coro.close()

    marker = object()
    with (
        mock.patch.object(runtime, "loop_factory", lambda: marker),
        mock.patch.object(runtime.asyncio, "run", fake_run),
    ):
        runtime.run_bot(Bot(), "t")
    check(calls.get("factory") is marker, "run_bot passes loop_factory's choice to asyncio.run")

    calls.clear()
    with mock.patch.object(runtime, "loop_factory", lambda: None):
        runtime.run_bot(Bot(), "token")
    check(
        calls == {"entered": True, "token": "token", "connected": True, "closed": True},
        f"run_bot logs in and connects (reconnect on) inside `async with bot`, which closes it ({calls})",
    )
    cancelled = asyncio.CancelledError
    for error, signalled in ((KeyboardInterrupt, False), (cancelled, True), (cancelled, False)):
        stopped = Bot()

        def raising(coro, loop_factory=None, bot=stopped, error=error, signalled=signalled):
            coro.close()
            if signalled:
                bot.stopping.set()
            raise error()

        with mock.patch.object(runtime.asyncio, "run", raising):
            try:
                runtime.run_bot(stopped, "t")
                quiet = True
            except BaseException:
                quiet = False
        check(
            quiet == (signalled or error is KeyboardInterrupt),
            f"{error.__name__} out of the run {'ends it quietly' if quiet else 'is raised'} ({'a' if signalled else 'no'} signal asked for it)",
        )
    code = code_of(runtime.run_bot)
    check(
        "sys.platform != 'win32'" in code
        and "loop.add_signal_handler(signal.SIGTERM, _stop)" in code
        and "loop.add_signal_handler(signal.SIGINT, _stop)" in code,
        "off Windows, SIGTERM and SIGINT cancel the run once, which closes the bot through `async with bot`",
    )
    check(
        "resilience.start_with_retry(bot, token, stop)" in code,
        "the run logs in through start_with_retry, with the stop event the signals set",
    )

    # Simulate Linux SIGTERM firing twice: once during start() and again while close() is awaiting cleanup.
    handlers = {}
    state = {"closing": False, "closed": False, "cancelled_in_close": False}

    class GracefulBot:
        async def __aenter__(self):
            return self

        def is_closed(self):
            return False

        async def login(self, token):
            await asyncio.sleep(0)
            handlers[runtime.signal.SIGTERM]()
            await asyncio.sleep(10)

        async def __aexit__(self, *exc):
            state["closing"] = True
            try:
                handlers[runtime.signal.SIGTERM]()
                await asyncio.sleep(0.01)
                state["closed"] = True
            except asyncio.CancelledError:
                state["cancelled_in_close"] = True
                raise

    def linux_run(coro, loop_factory=None):
        loop = asyncio.new_event_loop()
        loop.add_signal_handler = lambda sig, cb, *a: handlers.__setitem__(sig, lambda: cb(*a))
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    with (
        mock.patch.object(runtime, "loop_factory", lambda: None),
        mock.patch.object(runtime.sys, "platform", "linux"),
        mock.patch.object(runtime.asyncio, "run", linux_run),
    ):
        runtime.run_bot(GracefulBot(), "token")
    check(
        state["closed"] and not state["cancelled_in_close"],
        f"a second SIGTERM during shutdown does not cancel bot.close() ({state})",
    )

    # A start that can't reach Discord waits between logins; SIGTERM or SIGINT in that wait ends the run at once and closes the bot.
    for signame in ("SIGTERM", "SIGINT"):
        handlers.clear()
        offline = {"logins": 0, "closed": False, "stopping": None}

        class OfflineBot:
            stopping = None

            async def __aenter__(self):
                return self

            def is_closed(self):
                return False

            async def login(self, token):
                offline["logins"] += 1
                if offline["logins"] == 1:
                    asyncio.get_running_loop().call_later(0.05, handlers[getattr(runtime.signal, signame)])
                raise aiohttp.ClientConnectionError("Cannot connect to host discord.com")

            @property
            def http(self):
                class Http:
                    async def close(self):
                        pass

                return Http()

            async def __aexit__(self, *exc):
                offline["closed"] = True
                offline["stopping"] = self.stopping.is_set()

        began = time.monotonic()
        with (
            mock.patch.object(runtime, "loop_factory", lambda: None),
            mock.patch.object(runtime.sys, "platform", "linux"),
            mock.patch.object(runtime.asyncio, "run", linux_run),
            mock.patch.object(runtime.resilience.Backoff, "next_delay", lambda self: 30.0),
        ):
            runtime.run_bot(OfflineBot(), "token")
        took = time.monotonic() - began
        check(
            offline["closed"] and offline["stopping"] and offline["logins"] == 1 and took < 5.0,
            f"{signame} during a 30 s wait between logins ends the run at once and closes the bot ({took:.2f} s, {offline})",
        )
    check(
        config._parse_pool_max("") == 4
        and config._parse_pool_max("--5") == 4
        and config._parse_pool_max("²") == 4
        and config._parse_pool_max("0") == 1
        and config._parse_pool_max("99") == 15
        and config._parse_pool_max("6") == 6,
        "MYSQL_POOL_MAX clamps 1..15 and ignores malformed values safely",
    )
    flush = {raw: config._parse_flush_seconds(raw) for raw in ("2", "0", "0.5", "-3", "inf", "-inf", "nan", "soon", "")}
    main_source = pathlib.Path("main.py").read_text(encoding="utf-8")
    handler = main_source[
        main_source.index("def handle_async_exception") : main_source.index(
            "set_exception_handler(handle_async_exception)"
        )
    ]
    check(
        '"shielded future"' in handler and handler.index("log.warning") < handler.index("log.error"),
        "a lookup that fails after its request gave up is logged as a warning, before the error branch",
    )
    check(
        flush == {"2": 2.0, "0": 0.0, "0.5": 0.5, "-3": 0.0, "inf": 2.0, "-inf": 2.0, "nan": 2.0, "soon": 2.0, "": 2.0},
        f"ACTIVITY_FLUSH_SECONDS falls back to 2 for inf, nan and text, and clamps negatives to 0 ({flush})",
    )


def contexts():
    check(
        runtime.build_ssl_context("disabled") is None
        and runtime.build_ssl_context("") is None
        and runtime.build_ssl_context(" Disabled ") is None,
        "disabled or empty: no TLS",
    )
    required = runtime.build_ssl_context("required")
    check(
        isinstance(required, ssl.SSLContext) and not required.check_hostname and required.verify_mode == ssl.CERT_NONE,
        "required: encrypted, the certificate isn't checked",
    )
    verify_ca = runtime.build_ssl_context("verify_ca")
    check(
        not verify_ca.check_hostname and verify_ca.verify_mode == ssl.CERT_REQUIRED,
        "verify_ca: the certificate must be signed by a trusted CA, any host name",
    )
    identity = runtime.build_ssl_context("VERIFY_IDENTITY")
    check(
        identity.check_hostname and identity.verify_mode == ssl.CERT_REQUIRED,
        "verify_identity: the CA and the host name are checked",
    )
    seen = []
    real = ssl.create_default_context

    def spy(*args, **kwargs):
        seen.append(kwargs.get("cafile"))
        return real()

    with mock.patch.object(runtime.ssl, "create_default_context", spy):
        runtime.build_ssl_context("verify_ca", "/etc/mysql/ca.pem")
        runtime.build_ssl_context("verify_identity", "")
    check(seen == ["/etc/mysql/ca.pem", None], f"MYSQL_SSL_CA is the CA file, and empty means the system's ({seen})")
    for bad in ("require", "on", "true"):
        try:
            runtime.build_ssl_context(bad)
            raised = False
        except ValueError:
            raised = True
        check(raised, f"{bad!r} isn't a mode and raises ValueError")


class Cursor:
    def __init__(self, cipher):
        self.cipher = cipher
        self.closed = False

    async def execute(self, sql):
        self.sql = sql

    async def fetchone(self):
        return ("Ssl_cipher", self.cipher)

    async def close(self):
        self.closed = True


class Connection:
    def __init__(self, cipher):
        self.cursors = []
        self.cipher = cipher

    def cursor(self):
        self.cursors.append(Cursor(self.cipher))
        return self.cursors[-1]


class Acquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *exc):
        return False


class Pool:
    def __init__(self, cipher):
        self.connection = Connection(cipher)
        self.closed = False
        self.cond = asyncio.Condition()
        self._free = []

    def acquire(self):
        return Acquire(self.connection)

    async def fill_free_pool(self, override_min):
        pass

    def terminate(self):
        self.closed = True


async def tls_pools():
    given = {}

    for cipher, label in (
        ("", "a TLS mode on a connection that isn't encrypted stops the start and closes the pool"),
        (b"TLS_AES_256_GCM_SHA384", "an encrypted connection passes the check and the pool is used"),
    ):
        pool = Pool(cipher)

        def make_pool(**kwargs):
            given.update(kwargs)
            return pool

        with (
            mock.patch.object(M.asyncmy, "Pool", make_pool),
            mock.patch.object(config, "MYSQL_HOST", "db"),
            mock.patch.object(config, "MYSQL_USER", "u"),
            mock.patch.object(config, "MYSQL_SSL_MODE", "required"),
        ):
            try:
                got = await M.create_pool()
                error = None
            except RuntimeError as raised:
                got, error = None, raised
        check(
            isinstance(given.get("ssl"), ssl.SSLContext),
            "a TLS mode passes its context to every connection the pool opens",
        )
        if cipher:
            check(got is pool and error is None and not pool.closed, label)
        else:
            check(error is not None and pool.closed and pool.connection.cursors[0].closed, label)

    given.clear()

    def plain_pool(**kwargs):
        given.update(kwargs)
        return Pool("")

    with (
        mock.patch.object(M.asyncmy, "Pool", plain_pool),
        mock.patch.object(config, "MYSQL_HOST", "db"),
        mock.patch.object(config, "MYSQL_USER", "u"),
        mock.patch.object(config, "MYSQL_SSL_MODE", "disabled"),
    ):
        pool = await M.create_pool()
    check(
        "ssl" in given and given["ssl"] is None and not pool.connection.cursors, "disabled: no TLS context and no check"
    )

    with (
        mock.patch.object(config, "MYSQL_HOST", "db"),
        mock.patch.object(config, "MYSQL_USER", "u"),
        mock.patch.object(config, "MYSQL_SSL_MODE", "requird"),
        mock.patch.object(M.asyncmy, "Pool", plain_pool),
    ):
        try:
            await M.create_pool()
            stopped = False
        except ValueError:
            stopped = True
    check(stopped, "a misspelt MYSQL_SSL_MODE stops the start before any connection")


def settings_with(**env):
    """The settings module read again under these variables, as a copy of its own, so the shared one keeps its values. Returns the error when it can't be read."""
    spec = importlib.util.spec_from_file_location("config_copy", config.__file__)
    copy = importlib.util.module_from_spec(spec)
    blank = dict.fromkeys(("WEB_PORT", "SERVER_PORT", "MYSQL_PORT", "ALLOWED_GUILDS"), "")
    with mock.patch.dict(os.environ, blank | env):
        try:
            spec.loader.exec_module(copy)
        except ValueError as error:
            return types.SimpleNamespace(WEB_PORT=error, MYSQL_PORT=error, ALLOWED_GUILD_IDS=error)
    return copy


def numbers():
    """A port or a server ID that isn't a plain number in range counts as not set, instead of stopping the start or being handed to the system."""
    for wrong in ("abc", "²", "٣٣٠٦", "0", "65536", "99999", "-1", "80.5", "9" * 5000):
        read = settings_with(WEB_PORT=wrong, MYSQL_PORT=wrong)
        check(
            (read.WEB_PORT, read.MYSQL_PORT) == (8080, 3306),
            f"WEB_PORT and MYSQL_PORT set to {wrong[:8]} are 8080 and 3306 ({str(read.WEB_PORT)[:60]}, {str(read.MYSQL_PORT)[:60]})",
        )
    read = settings_with(WEB_PORT="99999", SERVER_PORT="9000", MYSQL_PORT=" 65535 ")
    check(
        (read.WEB_PORT, read.MYSQL_PORT) == (9000, 65535),
        f"a WEB_PORT that can't be one leaves the host's SERVER_PORT, and a real port is used as it is ({read.WEB_PORT}, {read.MYSQL_PORT})",
    )
    read = settings_with(WEB_PORT="1", SERVER_PORT="9000")
    check(read.WEB_PORT == 1, "WEB_PORT comes before SERVER_PORT")
    ids = settings_with(ALLOWED_GUILDS=f"123,\t456\n, ², {'9' * 5000}, x,,789").ALLOWED_GUILD_IDS
    check(
        ids == [123, 456, 789],
        f"ALLOWED_GUILDS skips what isn't a server ID, tabs and line ends trimmed ({str(ids)[:80]})",
    )


async def main():
    check(
        discord.utils.HAS_ORJSON is False,
        "discord.py doesn't find orjson, so Discord's JSON goes through Python's own json (if this fails, run pip uninstall -y orjson: pip install -U leaves it behind)",
    )
    await connectors()
    contexts()
    numbers()
    await tls_pools()


if __name__ == "__main__":
    asyncio.run(main())
    # run_bot calls asyncio.run itself, so these run outside any loop.
    loops()
    runs()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    sys.exit(1 if FAILS else 0)
