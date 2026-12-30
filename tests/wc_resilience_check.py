"""Checks cogs/utils/resilience.py, the outage helpers WordCounter and Botzilla share by name.

Which errors count as an outage (a lost connection, a timeout, a database that went away, a 5xx) and which are bugs or settings that must fail at once (a wrong token, a refused database login, a database TLS handshake that can't succeed, found under asyncmy's 2003 through __cause__ or __context__, SQL mistakes, disk errors), with real asyncmy handshakes against a loopback fake server (a wrong CA, a host name the certificate wasn't issued for and a server without TLS end the start, a connection cut mid-handshake is waited on); the waits between tries (doubling, capped, jittered, cut short by the stop event, and kept per server by `GuildBackoff`); the tracker's three kinds of log line (one warning when an outage starts, a summary every five minutes, one line when it ends, and the end by itself after a quiet spell); the log filter (which tracebacks it keeps out of the log and which it lets through); `keep_running` on a real discord.py loop; and `start_with_retry` (a login retried while Discord can't be reached, a wrong token raised at once, a stop that ends the waiting).

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_resilience_check.py
"""

import asyncio
import errno
import gc
import logging
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402
import asyncmy  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402
from discord.ext import tasks  # noqa: E402

from cogs.utils import resilience as R  # noqa: E402
from cogs.utils import runtime as RT  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def http_error(status):
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"), {"code": 0, "message": "x"})


def closed(code):
    return discord.ConnectionClosed(SimpleNamespace(close_code=code), shard_id=None, code=code)


def fresh():
    """Forgets every tracker and puts a fake clock in, so each part starts online at a known time."""
    R._trackers.clear()
    R.clock = Clock()
    return R.clock


def classification():
    transient = {
        "MySQL 2003 (can't connect)": mysql_errors.OperationalError(2003, "Can't connect"),
        "MySQL 2013 (lost connection)": mysql_errors.OperationalError(2013, "Lost connection"),
        "MySQL 2006 (gone away)": mysql_errors.OperationalError(2006, "gone away"),
        "MySQL 1040 (too many connections)": mysql_errors.OperationalError(1040, "Too many connections"),
        "MySQL 1203 (all the connections this user is allowed)": mysql_errors.OperationalError(1203, "User already"),
        "MySQL 1077 (shutting down)": mysql_errors.OperationalError(1077, "Normal shutdown"),
        "MySQL 1184 (a new connection was aborted)": mysql_errors.OperationalError(1184, "Aborted connection"),
        "asyncmy InterfaceError (not connected)": mysql_errors.InterfaceError(0, "Not connected"),
        "aiohttp ClientConnectorError": aiohttp.ClientConnectionError("down"),
        "aiohttp ServerDisconnectedError": aiohttp.ServerDisconnectedError(),
        "aiohttp TLS handshake cut short": aiohttp.ClientConnectorSSLError(
            aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None),
            ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
        ),
        "aiohttp 503": aiohttp.ClientResponseError(SimpleNamespace(real_url="x"), (), status=503),
        "ConnectionResetError": ConnectionResetError(errno.ECONNRESET, "reset"),
        "TimeoutError": TimeoutError(),
        "asyncio.TimeoutError": TimeoutError(),
        "socket.gaierror (DNS)": socket.gaierror(-3, "Temporary failure in name resolution"),
        "OSError ENETUNREACH": OSError(errno.ENETUNREACH, "Network is unreachable"),
        "a plain OSError with no errno": OSError("Connect call failed"),
        "Discord 503": http_error(503),
        "Discord 429": http_error(429),
        "gateway close 1006": closed(1006),
        **{f"gateway close {code} (a reconnect fixes it)": closed(code) for code in (4000, 4007, 4008, 4009)},
        "GatewayNotFound": discord.GatewayNotFound(),
    }
    if R.DNSError is not None:
        transient["aiodns DNSError"] = R.DNSError(11, "Could not contact DNS servers")
    fatal = {
        "LoginFailure": discord.LoginFailure("bad token"),
        "PrivilegedIntentsRequired": discord.PrivilegedIntentsRequired(None),
        "MySQL 1045 (access denied)": mysql_errors.OperationalError(1045, "Access denied"),
        "MySQL 1049 (unknown database)": mysql_errors.OperationalError(1049, "Unknown database"),
        "MySQL 1064 (SQL syntax)": mysql_errors.ProgrammingError(1064, "syntax"),
        "MySQL 1146 (missing table)": mysql_errors.ProgrammingError(1146, "Table doesn't exist"),
        "MySQL 1213 (deadlock)": mysql_errors.OperationalError(1213, "Deadlock"),
        "IntegrityError": mysql_errors.IntegrityError(1062, "Duplicate"),
        "Discord 404": http_error(404),
        "Discord 403": http_error(403),
        "aiohttp 404": aiohttp.ClientResponseError(SimpleNamespace(real_url="x"), (), status=404),
        "aiohttp InvalidURL": aiohttp.InvalidURL("not a url"),
        "gateway close 4004 (bad token)": closed(4004),
        **{f"gateway close {code} (sharding, version or intents)": closed(code) for code in range(4010, 4015)},
        "FileNotFoundError": FileNotFoundError(errno.ENOENT, "missing"),
        "PermissionError": PermissionError(errno.EACCES, "denied"),
        "SSL certificate that doesn't check out": ssl.SSLCertVerificationError(1, "certificate verify failed"),
        "aiohttp SSL certificate that doesn't check out": aiohttp.ClientConnectorCertificateError(
            aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None),
            ssl.SSLCertVerificationError(1, "certificate verify failed"),
        ),
        "aiohttp server fingerprint mismatch": aiohttp.ServerFingerprintMismatch(b"a", b"b", "discord.com", 443),
        "aiohttp server that answers without TLS": aiohttp.ClientConnectorSSLError(
            aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None),
            ssl.SSLError(1, "wrong version number"),
        ),
        "aiohttp address that isn't http": aiohttp.NonHttpUrlClientError("ftp://example.com"),
        "aiohttp redirect to an address that can't be used": aiohttp.RedirectClientError("bad redirect"),
        "ValueError": ValueError("bug"),
        "KeyError": KeyError("bug"),
        "RuntimeError": RuntimeError("bug"),
        "CancelledError": asyncio.CancelledError(),
        "KeyboardInterrupt": KeyboardInterrupt(),
        "SystemExit": SystemExit(1),
    }
    wrong = [name for name, error in transient.items() if not R.is_transient_error(error)]
    check(
        not wrong,
        f"{len(transient)} kinds of lost connection, timeout, gone database and 5xx/429 are transient ({wrong or 'all'})",
    )
    wrong = [name for name, error in fatal.items() if R.is_transient_error(error)]
    check(
        not wrong,
        f"{len(fatal)} kinds of wrong setting, refused login, SQL mistake, 4xx, disk error, cancellation and bug are not ({wrong or 'none'})",
    )
    check(
        R.dependency_of(mysql_errors.OperationalError(2013, "x")) == "database"
        and R.dependency_of(mysql_errors.InterfaceError(0, "x")) == "database",
        "a MySQL error belongs to the database",
    )
    not_ready, over = R.DatabaseUnavailable("the database isn't ready yet"), R.DatabaseClosed("database is closed")
    check(
        [R.dependency_of(error) for error in (not_ready, over)] == ["database", "database"]
        and R.is_transient_error(not_ready)
        and not R.is_transient_error(over)
        and isinstance(over, ConnectionError),
        "so do a database that isn't ready yet, which is worth waiting for, and one closed as the bot stops, which isn't",
    )
    check(
        R.dependency_of(aiohttp.ClientConnectionError()) == "network" and R.dependency_of(http_error(503)) == "network",
        "any other error belongs to the network",
    )
    check(
        set(R.DISCORD_REST_ERRORS)
        == {discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError},
        "DISCORD_REST_ERRORS is what a Discord REST call can raise, raw network errors and a refused wait included",
    )
    check(R.is_transient_error(discord.RateLimited(5.0)), "a rate limit discord.py wouldn't wait out passes too")
    check(
        R.FATAL_LOGIN_ERRORS == (discord.LoginFailure, discord.PrivilegedIntentsRequired),
        "FATAL_LOGIN_ERRORS is a wrong token and intents that aren't allowed",
    )


def tls_chains():
    """asyncmy reports a failed TLS handshake as OperationalError 2003 (can't connect) with the ssl error under it, as its __cause__ or only its __context__; a handshake that can't succeed must end the start, and a connection cut mid-handshake must still be waited on."""

    def under(error, *chain, link="__cause__"):
        current = error
        for inner in chain:
            setattr(current, link, inner)
            current = inner
        return error

    verify = ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")
    mismatch = ssl.SSLCertVerificationError(1, "certificate verify failed: IP address mismatch")
    wrong_version = ssl.SSLError(1, "wrong version number")
    eof = ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
    zero = ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed")
    gone = lambda: mysql_errors.OperationalError(2003, "Can't connect to MySQL server")  # noqa: E731
    fatal = {
        "2003 caused by a certificate from a CA that isn't trusted": under(gone(), verify),
        "2003 caused by a certificate for another host name": under(gone(), mismatch),
        "2003 caused by a server without TLS (wrong version number)": under(gone(), wrong_version),
        "2003 with the wrong CA only as its context": under(
            gone(), ssl.SSLCertVerificationError(1, "x"), link="__context__"
        ),
        "2003 with a server without TLS only as its context": under(
            gone(), ssl.SSLError(1, "wrong version number"), link="__context__"
        ),
        "2003 caused by an OSError caused by a bad certificate": under(
            gone(), OSError("handshake"), ssl.SSLCertVerificationError(1, "x")
        ),
    }
    transient = {
        "2003 caused by an EOF in the handshake": under(gone(), eof),
        "2003 caused by a TLS close in the handshake": under(gone(), zero),
        "2003 with an EOF only as its context": under(gone(), ssl.SSLEOFError(8, "x"), link="__context__"),
        "2003 caused by a refused connection": under(gone(), ConnectionRefusedError(errno.ECONNREFUSED, "refused")),
        "2013 caused by an EOF": under(mysql_errors.OperationalError(2013, "Lost connection"), ssl.SSLEOFError(8, "x")),
    }
    wrong = [name for name, error in fatal.items() if R.is_transient_error(error)]
    check(
        not wrong,
        f"{len(fatal)} database TLS handshakes that can't succeed end the start, found through __cause__ or __context__ ({wrong or 'none'})",
    )
    wrong = [name for name, error in transient.items() if not R.is_transient_error(error)]
    check(
        not wrong,
        f"{len(transient)} handshakes cut short and connections refused are still waited on ({wrong or 'all'})",
    )
    # A chain that loops back on itself (an error that became its own context) must end, found or not.
    a, b = gone(), OSError("loop")
    a.__context__, b.__context__ = b, a
    check(
        R.is_transient_error(a) and not R.tls_setting_error(a),
        "a chain that loops without a TLS error ends, and the 2003 is still waited on",
    )
    c, d = gone(), ssl.SSLCertVerificationError(1, "x")
    c.__context__, d.__context__ = d, c
    check(
        not R.is_transient_error(c) and R.tls_setting_error(c),
        "a chain that loops through a bad certificate ends, and the 2003 ends the start",
    )
    check(
        R.tls_setting_error(verify)
        and R.tls_setting_error(wrong_version)
        and not R.tls_setting_error(eof)
        and not R.tls_setting_error(zero),
        "tls_setting_error counts a bad certificate and a non-TLS answer, not an EOF or a TLS close",
    )


def openssl_command():
    """The openssl command, for the fake server's throwaway certificates (the standard library can't make keys): on PATH, as on CI's Ubuntu, or the one Git for Windows ships."""
    found = shutil.which("openssl")
    if found:
        return found
    for base in {os.environ.get("ProgramFiles", ""), os.environ.get("ProgramW6432", ""), r"C:\Program Files"}:
        for sub in (r"Git\usr\bin\openssl.exe", r"Git\mingw64\bin\openssl.exe"):
            path = os.path.join(base, sub)
            if base and os.path.exists(path):
                return path
    return None


def make_certificate(openssl, folder, name, san):
    """A throwaway self-signed P-384 certificate and its key, valid for a day, for one fake server."""
    cert, key = os.path.join(folder, name + ".pem"), os.path.join(folder, name + "-key.pem")
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-384",
            "-nodes",
            "-keyout",
            key,
            "-out",
            cert,
            "-days",
            "1",
            "-subj",
            "/CN=" + name,
            "-addext",
            "subjectAltName=" + san,
            "-addext",
            "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


class FakeTlsServer:
    """A loopback MySQL server with just enough of the protocol for asyncmy's TLS upgrade. It sends its greeting, reads the client's SSL request and the start of its TLS handshake, then does one of three things: `tls` finishes the handshake with `cert` and refuses the login (1045), `plain` answers in plain text as a server without TLS does, and `eof` closes the connection mid-handshake."""

    CAPS = (
        0x00000200 | 0x00008000 | 0x00080000 | 0x00000008
    )  # PROTOCOL_41, SECURE_CONNECTION, PLUGIN_AUTH, CONNECT_WITH_DB

    def __init__(self, behaviour, cert=None, key=None):
        self.behaviour, self.cert, self.key = behaviour, cert, key
        self.handshakes = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    @staticmethod
    def _packet(seq, body):
        return struct.pack("<I", len(body))[:3] + bytes([seq]) + body

    @staticmethod
    def _read_packet(conn):
        head = b""
        while len(head) < 4:
            head += conn.recv(4 - len(head))
        size = head[0] | head[1] << 8 | head[2] << 16
        body = b""
        while len(body) < size:
            body += conn.recv(size - len(body))
        return body

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        conn.settimeout(10)
        try:
            caps = self.CAPS | (
                0 if self.behaviour == "plain" else 0x00000800
            )  # CLIENT_SSL, which a server without TLS leaves out
            salt = b"abcdefghijklmnopqrst"
            greeting = (
                b"\x0a"
                + b"11.1.6-fake\0"
                + struct.pack("<I", 7)
                + salt[:8]
                + b"\0"
                + struct.pack("<H", caps & 0xFFFF)
                + b"\x2d"
                + struct.pack("<H", 2)
                + struct.pack("<H", caps >> 16)
                + bytes([21])
                + b"\0" * 10
                + salt[8:]
                + b"\0"
                + b"mysql_native_password\0"
            )
            conn.sendall(self._packet(0, greeting))
            self._read_packet(conn)  # the client's SSL request
            if self.behaviour == "tls":
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.cert, self.key)
                secure = context.wrap_socket(conn, server_side=True)
                self.handshakes.append(secure.version())
                self._read_packet(secure)  # the login
                secure.sendall(
                    self._packet(3, b"\xff" + struct.pack("<H", 1045) + b"#28000Access denied (fake server)")
                )
                secure.close()
                return
            conn.recv(4096)  # the start of the client's TLS handshake, read as a real server reads it
            if self.behaviour == "plain":
                conn.sendall(self._packet(2, b"\xff" + struct.pack("<H", 1043) + b"#08S01Bad handshake"))
        except OSError, ssl.SSLError:
            pass
        finally:
            conn.close()

    def close(self):
        self.listener.close()


def tls_handshakes():
    """Real asyncmy TLS handshakes, with Runtime.build_ssl_context's contexts, against FakeTlsServer: the errors asyncmy raises for a wrong CA, a host name the certificate wasn't issued for and a server without TLS end the start, a connection cut mid-handshake is waited on, and a good certificate gets through to the login. They run on a selector loop, as on Linux, because Windows' default ProactorEventLoop can't run asyncmy's TLS upgrade at all (WinError 87, see the README)."""
    openssl = openssl_command()
    check(openssl is not None, "the openssl command is there to make the fake server's certificates")
    if openssl is None:
        return

    async def attempt(server, mode, ca, host="127.0.0.1"):
        try:
            conn = await asyncio.wait_for(
                asyncmy.connect(
                    host=host,
                    port=server.port,
                    user="u",
                    password="p",
                    database="d",
                    ssl=RT.build_ssl_context(mode, ca),
                    connect_timeout=5,
                ),
                15,
            )
        except Exception as error:
            return error
        conn.close()
        return None

    def described(error):
        inner = (error.__cause__ or error.__context__) if error is not None else None
        return f"{type(error).__name__}{tuple(error.args)[:1] if error is not None else ''} from {type(inner).__name__}"

    with tempfile.TemporaryDirectory() as folder:
        cert, key = make_certificate(openssl, folder, "fake-db", "IP:127.0.0.1")
        other, _ = make_certificate(openssl, folder, "other-ca", "DNS:other.test")
        named, named_key = make_certificate(openssl, folder, "named-db", "DNS:db.example.test")
        servers = {
            "tls": FakeTlsServer("tls", cert, key),
            "named": FakeTlsServer("tls", named, named_key),
            "plain": FakeTlsServer("plain"),
            "eof": FakeTlsServer("eof"),
        }

        async def run():
            return {
                "good": await attempt(servers["tls"], "verify_identity", cert),
                "wrong CA": await attempt(servers["tls"], "verify_ca", other),
                "host name": await attempt(servers["named"], "verify_identity", named),
                "no TLS": await attempt(servers["plain"], "required", ""),
                "EOF": await attempt(servers["eof"], "required", ""),
            }

        try:
            got = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
        finally:
            for server in servers.values():
                server.close()

    good = got["good"]
    check(
        servers["tls"].handshakes and isinstance(good, mysql_errors.OperationalError) and good.args[0] == 1045,
        f"verify_identity with the right CA and the IP in the certificate gets through TLS ({servers['tls'].handshakes}) to the login ({described(good)})",
    )
    for name, what in (
        ("wrong CA", "a certificate from a CA that isn't trusted"),
        ("host name", "a certificate for another host name"),
        ("no TLS", "a server without TLS"),
    ):
        error = got[name]
        check(
            isinstance(error, mysql_errors.OperationalError)
            and error.args[0] == 2003
            and R.tls_setting_error(error)
            and not R.is_transient_error(error),
            f"{what} fails as asyncmy's 2003 with the ssl error under it, and ends the start ({described(error)})",
        )
    error = got["EOF"]
    check(
        isinstance(error, Exception) and R.is_transient_error(error) and not R.tls_setting_error(error),
        f"a connection cut mid-handshake is still waited on ({described(error)})",
    )


async def waits():
    backoff = R.Backoff(2.0, 2.0, 60.0, rand=lambda: 1.0)
    tops = [backoff.next_delay() for _ in range(8)]
    check(tops == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0], f"the waits double from 2 s and stop at 60 s ({tops})")
    backoff = R.Backoff(2.0, 2.0, 60.0, rand=lambda: 0.0)
    lows = [backoff.next_delay() for _ in range(3)]
    check(lows == [1.0, 2.0, 4.0], f"the jitter never goes below half of the wait ({lows})")
    backoff.reset()
    check(backoff.next_delay() == 1.0, "reset starts the waits over")
    real = R.Backoff()
    spread = {round(real.next_delay(), 6) for _ in range(1)} | {round(R.Backoff().next_delay(), 6) for _ in range(20)}
    check(
        len(spread) > 1 and all(1.0 <= wait <= 2.0 for wait in spread),
        f"real waits are jittered within [base/2, base] ({len(spread)} different first waits)",
    )
    huge = R.Backoff(2.0, 2.0, 60.0, rand=lambda: 1.0)
    huge.tries = 10_000
    check(huge.next_delay() == 60.0, "a very long outage keeps the wait at the cap without overflowing")
    steep = R.Backoff(2.0, 1e6, 60.0, rand=lambda: 1.0)
    steep.tries = 64
    try:
        wait = steep.next_delay()
    except OverflowError as error:
        wait = error
    check(wait == 60.0, f"and so does one whose waits grow a million times each try ({wait!r})")

    now = [100.0]
    with mock.patch.object(R, "clock", lambda: now[0]), mock.patch.object(R.time, "time", lambda: 5e9):
        guilds = R.GuildBackoff(300, 3600)
        check(guilds.due(1), "a server that never failed is due")
        waits_seen = []
        for _ in range(6):
            guilds.fail(1)
            waits_seen.append(guilds.waits[1][0] - now[0])
        check(
            waits_seen == [300, 600, 1200, 2400, 3600, 3600],
            f"a server's waits double up to the cap, on the clock that never jumps ({waits_seen})",
        )
        now[0] += 3599
        early = guilds.due(1)
        now[0] += 1
        check(not early and guilds.due(1) and guilds.due(2), "it is due once its wait is over, and only it waited")
        guilds.waits[1] = (0.0, 100_000)
        guilds.fail(1)
        check(guilds.waits[1][0] == now[0] + 3600, "failing for weeks keeps the wait at the cap without overflowing")
        guilds.fail(2, 1800)
        given = guilds.waits[2][0] - now[0]
        guilds.fail(2)
        check(
            given == 1800 and guilds.waits[2][0] - now[0] == 600,
            f"a wait that was given is kept as it is and still counts as a failure ({given}, {guilds.waits[2]})",
        )
        guilds.clear(2)
        guilds.clear(3)
        guilds.fail(2)
        check(guilds.waits[2][0] - now[0] == 300, "clearing a server starts its waits over")
        guilds.prune(iter((2, 9)))
        check(list(guilds.waits) == [2] and guilds.due(1), f"pruning keeps only the servers named ({guilds.waits})")

    stop = asyncio.Event()
    began = time.monotonic()
    asyncio.get_running_loop().call_later(0.05, stop.set)
    stopped = await R.sleep_or_stop(30.0, stop)
    check(
        stopped and time.monotonic() - began < 1.0,
        f"setting the stop event ends a 30 s wait at once ({time.monotonic() - began:.2f} s)",
    )
    check(await R.sleep_or_stop(30.0, stop) is True, "a wait asked for after the stop doesn't wait at all")
    check(
        await R.sleep_or_stop(0.01, asyncio.Event()) is False and await R.sleep_or_stop(0.01) is False,
        "a wait that runs out says it wasn't stopped",
    )
    task = asyncio.ensure_future(R.sleep_or_stop(30.0, asyncio.Event()))
    await asyncio.sleep(0.01)
    task.cancel()
    began = time.monotonic()
    try:
        await task
        cancelled = False
    except asyncio.CancelledError:
        cancelled = True
    check(cancelled and time.monotonic() - began < 1.0, "cancelling the task ends the wait at once")


def tracker_lines():
    now = fresh()
    collect = Collect()
    logger = logging.getLogger("test.tracker")
    logger.addHandler(collect)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    outage = R.OutageTracker("database", logger=logger)
    started = outage.record_failure(mysql_errors.OperationalError(2003, "Can't connect"), "a loop")
    check(
        started and outage.offline and len(collect.records) == 1 and collect.records[0].levelno == logging.WARNING,
        "the first failure starts the outage with one warning",
    )
    check(
        "the database can't be reached" in collect.records[0].getMessage()
        and "2003" in collect.records[0].getMessage()
        and "a loop" in collect.records[0].getMessage(),
        f"the warning names what, the error and where ({collect.records[0].getMessage()[:120]})",
    )
    check(collect.records[0].exc_info is None, "the warning carries no traceback")
    for _ in range(100):
        now.now += 1.0
        outage.record_failure(mysql_errors.OperationalError(2013, "Lost"), "a listener")
    check(
        len(collect.records) == 1 and outage.failures == 101,
        f"100 more failures within five minutes add nothing to the log ({len(collect.records)} lines, {outage.failures} counted)",
    )
    now.now += 200.0
    outage.record_failure(mysql_errors.OperationalError(2013, "Lost"))
    check(
        len(collect.records) == 2
        and "still can't be reached after 5 min" in collect.records[1].getMessage()
        and "102 failures" in collect.records[1].getMessage(),
        f"a failure five minutes in adds one summary ({collect.records[-1].getMessage()[:100]})",
    )
    now.now += 10.0
    outage.record_failure(mysql_errors.OperationalError(2013, "Lost"))
    check(len(collect.records) == 2, "the next summary waits another five minutes")
    now.now += 30.0
    ended = outage.record_recovery()
    check(
        ended
        and not outage.offline
        and len(collect.records) == 3
        and collect.records[2].levelno == logging.INFO
        and "is back after 6 min" in collect.records[2].getMessage()
        and "103 failures" in collect.records[2].getMessage(),
        f"recovery ends it with one line ({collect.records[2].getMessage()[:100]})",
    )
    check(outage.record_recovery() is False and len(collect.records) == 3, "a recovery while online logs nothing")
    outage.record_failure(TimeoutError())
    check(
        len(collect.records) == 4 and outage.failures == 1,
        "a failure after recovery starts a new outage with its own warning",
    )
    now.now += R.QUIET_SECONDS + 1
    check(
        outage.offline is False
        and len(collect.records) == 5
        and "no failure for 20 min" in collect.records[4].getMessage(),
        "an outage with no failure for QUIET_SECONDS ends by itself, with one line",
    )
    outage.record_failure(TimeoutError())
    now.now += 300.0
    outage.record_failure(TimeoutError())
    now.now += 3 * 3600.0
    collect.records.clear()
    ended = outage.record_recovery()
    lines = [record.getMessage() for record in collect.records]
    check(
        ended is False
        and not outage.offline
        and len(lines) == 1
        and "is back after 5 min, no failure for 20 min" in lines[0],
        f"an outage nobody looked at for hours ended when it went quiet: the next success doesn't say it lasted until now ({lines})",
    )
    check(
        R.tracker("database") is R.tracker("database") and R.tracker("database") is not R.tracker("discord"),
        "tracker(name) gives one shared tracker per dependency",
    )
    R.tracker("network").record_failure(TimeoutError())
    check(R.offline() == ["network"], f"offline() lists the dependencies in an outage ({R.offline()})")


def make_record(name, msg, error, args=()):
    try:
        raise error
    except BaseException:
        return logging.getLogger(name).makeRecord(name, logging.ERROR, __file__, 1, msg, args, sys.exc_info())


def log_filter():
    fresh()
    keep = R.OutageLogFilter()
    reconnect = make_record(
        "discord.client", "Attempting a reconnect in %.2fs", aiohttp.ClientConnectionError("down"), (3.2,)
    )
    check(
        keep.filter(reconnect) is False and R.tracker("discord").offline and R.tracker("discord").failures == 1,
        "discord.py's gateway reconnect traceback is kept out and counted as Discord being down",
    )
    listener = make_record(
        "discord.client", "Ignoring exception in %s", mysql_errors.OperationalError(2013, "Lost"), ("on_message",)
    )
    check(
        keep.filter(listener) is False and R.tracker("database").failures == 1,
        "an event listener that raised a database error is kept out and counted on the database",
    )
    retry = make_record(
        "discord.ext.tasks",
        "Handling exception in internal background task %s. Retrying in %.2fs",
        OSError(errno.ECONNRESET, "reset"),
        ("loop", 1.0),
    )
    check(
        keep.filter(retry) is False and R.tracker("network").failures == 1,
        "discord.py's loop retry traceback is kept out and counted on the network",
    )
    anywhere = make_record(
        "cogs.stats_panel", "The stats panel failed", mysql_errors.OperationalError(2006, "gone away")
    )
    check(
        keep.filter(anywhere) is False and R.tracker("database").failures == 2,
        "a database outage error from any module is kept out",
    )
    bug = make_record("discord.client", "Ignoring exception in %s", KeyError("bug"), ("on_message",))
    check(keep.filter(bug) is True, "a bug in a listener is logged as before")
    refused = make_record("cogs.counter", "x", mysql_errors.OperationalError(1045, "Access denied"))
    check(keep.filter(refused) is True, "a refused database login is logged as before")
    plain = logging.getLogger("x").makeRecord("x", logging.WARNING, __file__, 1, "no error", (), None)
    check(keep.filter(plain) is True, "a line without an error passes")

    fresh()
    site = make_record("cogs.feeds", "A feed failed", aiohttp.ClientConnectionError("site down"))
    check(
        keep.filter(site) is True,
        "a module's own network error is logged while Discord is reachable (a site that is down is news)",
    )
    R.tracker("discord").record_failure(TimeoutError(), "logging in")
    check(
        keep.filter(site) is False and R.tracker("network").failures == 1,
        "the same error is kept out while Discord is known to be unreachable",
    )

    collect = Collect()
    handler = logging.Handler()
    R.install_outage_log_filter([handler])
    R.install_outage_log_filter([handler])
    check(sum(type(f).__name__ == "OutageLogFilter" for f in handler.filters) == 1, "installing twice adds one filter")

    # End to end through a real handler: a burst of reconnect tracebacks reaches it as one warning.
    fresh()
    root = logging.getLogger("discord.client.test_end_to_end")
    root.propagate = False
    collect.addFilter(R.OutageLogFilter())
    root.addHandler(collect)
    lines = Collect()
    R.log.addHandler(lines)
    try:
        for attempt in range(50):
            try:
                raise aiohttp.ClientConnectionError("Cannot connect to host discord.com")
            except aiohttp.ClientError:
                root.exception("Attempting a reconnect in %.2fs", attempt)
    finally:
        R.log.removeHandler(lines)
    check(
        not collect.records and len(lines.records) == 1,
        f"50 discord.py reconnect tracebacks become 1 warning ({len(collect.records)} tracebacks, {len(lines.records)} lines)",
    )

    # Multiple handlers on one logger (for example a file handler and a console handler) each get the filter, and a suppressed record must still be counted once.
    fresh()
    two = logging.getLogger("discord.client.test_two_handlers")
    two.propagate = False
    first_h, second_h = Collect(), Collect()
    two.addHandler(first_h)
    two.addHandler(second_h)
    R.install_outage_log_filter([first_h, second_h])
    try:
        raise aiohttp.ClientConnectionError("down")
    except aiohttp.ClientError:
        two.exception("Attempting a reconnect in %.2fs", 1.0)
    check(
        not first_h.records and not second_h.records and R.tracker("network").failures == 1,
        f"one suppressed log record across two handlers is counted once ({R.tracker('network').failures})",
    )


def loop_cog():
    """A cog class whose loop raises the errors its cog is given, one a run, and works once they are used up."""

    class LoopCog:
        def __init__(self, errors):
            self.errors = list(errors)
            self.runs = 0

        @tasks.loop(seconds=0.01)
        @R.keep_running
        async def tick(self):
            self.runs += 1
            if self.errors:
                raise self.errors.pop(0)

    return LoopCog


async def loops():
    now = fresh()
    logged = Collect()
    module_log = logging.getLogger(__name__)
    module_log.addHandler(logged)
    tracked = Collect()
    R.log.addHandler(tracked)
    try:
        LoopCog = loop_cog()
        cog = LoopCog([KeyError("bug")])
        await LoopCog.tick.coro(cog)
        check(
            len(logged.records) == 1
            and logged.records[0].exc_info is not None
            and "LoopCog.tick failed" in logged.records[0].getMessage(),
            "a bug is logged with its traceback",
        )
        await LoopCog.tick.coro(cog)
        check(cog.runs == 2, "and the next turn runs")

        LoopCog = loop_cog()
        cog = LoopCog([mysql_errors.OperationalError(2013, "Lost")] * 3)
        logged.records.clear()
        await LoopCog.tick.coro(cog)
        check(
            not logged.records and R.tracker("database").offline and len(tracked.records) == 1,
            "a database outage error is counted without a traceback",
        )
        await LoopCog.tick.coro(cog)
        check(
            cog.runs == 1,
            "the turns right after are skipped while the wait runs (no hammering a database that is down)",
        )
        now.now += 2.1
        await LoopCog.tick.coro(cog)
        now.now += 4.1
        await LoopCog.tick.coro(cog)
        check(
            cog.runs == 3 and R.tracker("database").failures == 3 and len(tracked.records) == 1,
            f"after each wait the loop tries again, quietly ({cog.runs} runs, {R.tracker('database').failures} counted)",
        )
        now.now += 8.1
        await LoopCog.tick.coro(cog)
        check(
            cog.runs == 4 and not R.tracker("database").offline and "is back" in tracked.records[-1].getMessage(),
            "the first run that works ends the outage with one line",
        )
        await LoopCog.tick.coro(cog)
        check(cog.runs == 5, "and the loop runs at every turn again")

        LoopCog = loop_cog()
        cog = LoopCog([aiohttp.ClientConnectionError("down")])
        try:
            await LoopCog.tick.coro(cog)
            raised = False
        except aiohttp.ClientError:
            raised = True
        check(raised, "a lost connection is handed to discord.py, which runs the body again after its own wait")
        await LoopCog.tick.coro(cog)
        check(
            R.tracker("network").offline is False,
            "its next run that works ends a network outage the log filter counted",
        )

        LoopCog = loop_cog()
        cog = LoopCog([http_error(503)])
        await LoopCog.tick.coro(cog)
        check(R.tracker("network").failures == 1 and not logged.records, "a 5xx from Discord is counted, not logged")

        LoopCog = loop_cog()
        task = asyncio.ensure_future(LoopCog.tick.coro(LoopCog([asyncio.CancelledError()])))
        try:
            await task
            cancelled = False
        except asyncio.CancelledError:
            cancelled = True
        check(cancelled, "a cancellation still ends the run")
    finally:
        module_log.removeHandler(logged)
        R.log.removeHandler(tracked)

    # On a real discord.py loop, with the real clock: a run of database errors never ends it and never reaches its own error log.
    R._trackers.clear()
    R.clock = time.monotonic
    tasks_log = Collect()
    logging.getLogger("discord.ext.tasks").addHandler(tasks_log)
    LoopCog = loop_cog()
    cog = LoopCog(
        [mysql_errors.OperationalError(2003, "Can't connect")] * 3 + [aiohttp.ClientConnectionError("down")] * 2
    )
    real = LoopCog.tick.__get__(cog, LoopCog)
    with_filter = R.OutageLogFilter()
    tasks_log.addFilter(with_filter)
    try:
        real.start()
        for _ in range(400):
            await asyncio.sleep(0.02)
            if cog.runs >= 3:
                break
        check(
            real.is_running() and cog.runs >= 1, f"a real tasks.loop survives database errors ({cog.runs} runs so far)"
        )
    finally:
        real.cancel()
        logging.getLogger("discord.ext.tasks").removeHandler(tasks_log)
    check(not tasks_log.records, f"discord.py's own loop log shows no traceback ({len(tasks_log.records)} lines)")


async def separate_cogs():
    """A loop written once and run by two cogs of one base class: each waits out, and ends, only the outage its own runs found."""
    now = fresh()
    LoopCog = loop_cog()

    class Sister(LoopCog):
        pass

    down, fine = LoopCog([mysql_errors.OperationalError(2013, "Lost"), http_error(503)]), Sister([])
    await LoopCog.tick.coro(down)
    await LoopCog.tick.coro(fine)
    check(fine.runs == 1, "a cog isn't held back by the wait of another cog that runs the same loop")
    check(R.tracker("database").offline, "and its own run that works doesn't end the outage the other one found")
    await LoopCog.tick.coro(down)
    check(down.runs == 1, "which goes on waiting")
    now.now += 2.1
    await LoopCog.tick.coro(down)
    both = sorted(R.offline())
    now.now += 4.1
    await LoopCog.tick.coro(down)
    check(
        both == ["database", "network"] and down.runs == 3 and R.offline() == [],
        f"a run that works ends every outage the runs before it found, not only the last ({both}, then {R.offline()})",
    )

    logged = Collect()
    logging.getLogger(__name__).addHandler(logged)
    try:
        await LoopCog.tick.coro(Sister([KeyError("bug")]))
    finally:
        logging.getLogger(__name__).removeHandler(logged)
    check(
        [r.getMessage().split(" failed")[0] for r in logged.records] == ["Sister.tick"],
        f"a bug's line names the cog it happened in ({[r.getMessage() for r in logged.records]})",
    )
    stand_in = SimpleNamespace(errors=[], runs=0)
    await LoopCog.tick.coro(stand_in)
    check(stand_in.runs == 1, "an object that can't be a key of the waiting states runs all the same")
    gone = weakref.ref(down)
    del down
    gc.collect()
    check(gone() is None, "an unloaded cog isn't kept alive by its loop's waiting state")


async def slow_loops():
    """On real discord.py loops: one that runs every few hours tries again soon after a database error instead of losing its turn, while one that runs every minute goes by its turns."""
    fresh()
    R.clock = time.monotonic
    real = R.Backoff

    def cog_of(seconds, errors):
        class Cog:
            def __init__(self):
                self.errors, self.runs = list(errors), 0

            @tasks.loop(seconds=seconds)
            @R.keep_running
            async def tick(self):
                self.runs += 1
                if self.errors:
                    raise self.errors.pop(0)

        return Cog()

    down = [mysql_errors.OperationalError(2013, "Lost")] * 3
    slow, quick, stuck, bare = cog_of(6 * 3600, down), cog_of(60, down), cog_of(6 * 3600, down), cog_of(6 * 3600, down)
    try:
        R.Backoff = lambda: real(0.02, 2.0, 0.05)
        slow.tick.start()
        quick.tick.start()
        until = time.monotonic() + 5
        while (slow.runs < 4 or R.offline()) and time.monotonic() < until:
            await asyncio.sleep(0.01)
        failures = R.tracker("database").failures
        ahead = (slow.tick.next_iteration - discord.utils.utcnow()).total_seconds() if slow.tick.is_running() else 0
        check(
            slow.runs == 4 and ahead > 5 * 3600 and failures == 0,
            f"a loop that runs every 6 hours tries again after each wait until it works, then waits for its next turn ({slow.runs} runs, {ahead / 3600:.1f} h ahead)",
        )
        check(
            quick.runs == 1 and quick.tick.is_running(),
            f"one that runs every minute just waits for its next turn ({quick.runs} run)",
        )
        R.Backoff = lambda: real(3600.0, 2.0, 3600.0)
        task = stuck.tick.start()
        await asyncio.sleep(0.05)
        stuck.tick.cancel()
        began = time.monotonic()
        await asyncio.wait({task}, timeout=2)
        check(
            stuck.runs == 1 and task.cancelled() and time.monotonic() - began < 1,
            "cancelling the loop during such a wait ends it at once",
        )
        await asyncio.wait_for(type(bare).tick.coro(bare), 1)
        check(bare.runs == 1, "a run called by hand, outside its loop, doesn't wait and try again")
    finally:
        R.Backoff = real
        for cog in (slow, quick, stuck):
            cog.tick.cancel()


class FakeHttp:
    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1


class FakeBot:
    def __init__(self, failures):
        self.failures = list(failures)
        self.logins = 0
        self.connected = False
        self.http = FakeHttp()
        self._closed = False

    def is_closed(self):
        return self._closed

    async def login(self, token):
        self.logins += 1
        if self.failures:
            raise self.failures.pop(0)

    async def connect(self, *, reconnect):
        self.connected = reconnect


async def starting():
    fresh()
    tracked = Collect()
    R.log.addHandler(tracked)
    waits = []

    async def no_wait(delay, stop=None):
        waits.append(delay)
        return False

    real_sleep = R.sleep_or_stop
    R.sleep_or_stop = no_wait
    try:
        bot = FakeBot([aiohttp.ClientConnectionError("no route")] * 4 + [OSError(errno.ENETUNREACH, "unreachable")])
        await R.start_with_retry(bot, "token", asyncio.Event(), backoff=R.Backoff(rand=lambda: 1.0))
        check(
            bot.logins == 6 and bot.connected is True,
            f"a login that can't reach Discord is tried again until it works, then the bot connects with reconnect on ({bot.logins} logins)",
        )
        check(waits == [2.0, 4.0, 8.0, 16.0, 32.0], f"with waits that double ({waits})")
        check(bot.http.closed == 5, "each failed login's HTTP session is closed before the next")
        warnings = [r for r in tracked.records if r.levelno == logging.WARNING]
        check(
            len(warnings) == 1
            and "Discord can't be reached" in warnings[0].getMessage()
            and any("is back" in r.getMessage() for r in tracked.records),
            "the whole wait is one warning and one line when it's over",
        )

        for error in (discord.LoginFailure("bad"), discord.PrivilegedIntentsRequired(None), ValueError("bug")):
            bot = FakeBot([error])
            waits.clear()
            try:
                await R.start_with_retry(bot, "token")
                raised = None
            except Exception as caught:
                raised = caught
            check(
                raised is error and bot.logins == 1 and not waits and not bot.connected,
                f"{type(error).__name__} ends the start at once, without waiting",
            )
    finally:
        R.sleep_or_stop = real_sleep
        R.log.removeHandler(tracked)

    stop = asyncio.Event()
    bot = FakeBot([aiohttp.ClientConnectionError("no route")] * 100)
    task = asyncio.ensure_future(R.start_with_retry(bot, "token", stop))
    await asyncio.sleep(0.05)
    began = time.monotonic()
    stop.set()
    await asyncio.wait_for(task, 2.0)
    check(
        task.done() and not bot.connected and time.monotonic() - began < 1.0,
        f"setting the stop event mid-outage ends the start at once ({time.monotonic() - began:.2f} s, {bot.logins} logins)",
    )
    stop = asyncio.Event()
    stop.set()
    bot = FakeBot([])
    await R.start_with_retry(bot, "token", stop)
    check(bot.logins == 0, "a stop that came first means no login at all")

    # Against a real discord.Client whose HTTPClient owns its connector: closing http after a failed login closes that connector, so the next try must reset it to MISSING instead of crashing with RuntimeError('Session is closed').
    fresh()
    real_sleep = R.sleep_or_stop

    async def instant(delay, stop=None):
        return False

    R.sleep_or_stop = instant
    client = discord.Client(intents=discord.Intents.none())
    try:
        orig_request = client.http.request
        calls = 0

        async def flaky_request(route, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(errno.ENETUNREACH, "Network is unreachable")
            # Confirm aiohttp didn't build a session on a closed connector (which would raise RuntimeError('Session is closed')).
            if client.http._HTTPClient__session.closed:
                raise RuntimeError("Session is closed")
            if route.path == "/users/@me":
                return {"id": "1", "username": "bot", "discriminator": "0", "avatar": None, "bot": True}
            if route.path == "/oauth2/applications/@me":
                return {
                    "id": "1",
                    "name": "bot",
                    "icon": None,
                    "description": "",
                    "bot_public": True,
                    "bot_require_code_grant": False,
                    "verify_key": "0",
                    "owner": {"id": "2", "username": "owner", "discriminator": "0", "avatar": None},
                    "flags": 0,
                }
            return await orig_request(route, **kwargs)

        client.http.request = flaky_request
        connected = []

        async def fake_connect(*, reconnect=True):
            connected.append(reconnect)

        client.connect = fake_connect
        try:
            await R.start_with_retry(client, "fake-token", asyncio.Event(), backoff=R.Backoff(rand=lambda: 1.0))
            real_retry_ok = connected == [True] and calls >= 2
            real_retry_err = None
        except Exception as err:
            real_retry_ok = False
            real_retry_err = err
        check(
            real_retry_ok,
            f"a real discord.Client retries login after http.close() without reusing a closed connector ({real_retry_err})",
        )
    finally:
        R.sleep_or_stop = real_sleep
        await client.close()

    # The bot sets its own aiodns connector in login() (main.py), so every try gets a fresh one: three failed tries in a row still end in a login, each failed try's connector is closed with its session (no leak), and every one resolves through aiodns.
    from cogs.utils.http import make_connector

    made = []

    class OwnConnector(discord.Client):
        async def login(self, token):
            self.http.connector = make_connector(limit=0, ttl_dns_cache=300.0)
            made.append(self.http.connector)
            await super().login(token)

    own = OwnConnector(intents=discord.Intents.none())
    tries = 0

    async def failing_thrice(route, **kwargs):
        nonlocal tries
        tries += 1
        if own.http._HTTPClient__session.closed or own.http.connector.closed:
            raise RuntimeError("Session is closed")
        if tries <= 3:
            raise OSError(errno.ENETUNREACH, "Network is unreachable")
        if route.path == "/users/@me":
            return {"id": "1", "username": "bot", "discriminator": "0", "avatar": None, "bot": True}
        return {
            "id": "1",
            "name": "bot",
            "icon": None,
            "description": "",
            "bot_public": True,
            "bot_require_code_grant": False,
            "verify_key": "0",
            "owner": {"id": "2", "username": "owner", "discriminator": "0", "avatar": None},
            "flags": 0,
        }

    own.http.request = failing_thrice
    own_connected = []

    async def own_connect(*, reconnect=True):
        own_connected.append(reconnect)

    own.connect = own_connect
    R.sleep_or_stop = instant
    own_err = None
    try:
        await R.start_with_retry(own, "fake-token", asyncio.Event(), backoff=R.Backoff(rand=lambda: 1.0))
    except Exception as err:
        own_err = err
    finally:
        R.sleep_or_stop = real_sleep
    resolvers = {type(getattr(c, "_resolver", None)).__name__ for c in made}
    check(
        own_err is None
        and own_connected == [True]
        and len(made) == 4
        and all(c.closed for c in made[:3])
        and not made[3].closed
        and resolvers == {"AsyncResolver"},
        f"the bot's own aiodns connector survives three failed logins: one per try, the failed ones closed ({own_err}, {len(made)} made, {resolvers})",
    )
    await own.close()
    check(made[-1].closed, "closing the bot closes its live aiodns connector")


async def main():
    # Production logs at INFO (main.py); the outage-over lines are INFO.
    R.log.setLevel(logging.INFO)
    logging.getLogger(__name__).setLevel(logging.INFO)
    classification()
    tls_chains()
    await asyncio.to_thread(tls_handshakes)
    await waits()
    tracker_lines()
    log_filter()
    await loops()
    await separate_cogs()
    await slow_loops()
    await starting()
    R.clock = time.monotonic
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
