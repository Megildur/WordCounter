"""What WordCounter does when the host loses its internet or the database stops answering. Botzilla's Source/Utils/Resilience.py does the same jobs under the same names.

- `is_transient_error` says whether waiting can fix an error (a lost connection, a timeout, a database that went away), as opposed to a bug or a wrong setting (`tls_setting_error` finds a database TLS handshake that can't succeed under the 2003 asyncmy wraps it in), and `dependency_of` names what couldn't be reached: "database" for MySQL and for the bot's own `DatabaseUnavailable` (WordCounter only), and "network" for the rest. "discord" is the gateway and the login, which `start_with_retry` and the log filter name themselves.
- `Backoff` is the wait between tries: doubling from `base` up to `cap`, each wait a random point in the top half, so tries from many places don't all land at once. `retry_after` is the wait Discord itself asked for, which it can be given to keep. `sleep_or_stop` waits it out unless the bot is stopping. `GuildBackoff` keeps such a wait per server, for a loop that goes on with the other servers meanwhile.
- `OutageTracker`, one per dependency from `tracker(name)`, turns a run of failures into a few log lines: one warning when the outage starts, a summary every SUMMARY_SECONDS while failures go on, and one line when it is over.
- `OutageLogFilter` sits on the root log handler and hands a transient error's traceback to its tracker instead of the log: a database error from anywhere, anything discord.py logs (its gateway reconnects, its loop retries and an event listener that raised), and a network error from anywhere while Discord is known to be unreachable. Every other error, and every bug, is logged as before.
- `keep_running` goes under every `@tasks.loop`, so a failed run never ends the loop, and `start_with_retry` logs in and connects, waiting and trying again while Discord can't be reached.
- `kept_while_down` answers from an older kept copy while the database can't be reached, for the settings every message reads (WordCounter only: Botzilla keeps those in memory without expiry, so it never has to read them during an outage).
"""

from __future__ import annotations
import asyncio
import errno
import functools
import logging
import random
import socket
import ssl
import time
import weakref
from typing import Any, TypeVar
from collections.abc import Awaitable, Callable, Coroutine, Iterable

import aiohttp
import discord
from asyncmy import errors as mysql_errors
from discord.ext import tasks
from cogs.utils.redact import redact_secrets

try:
    from aiodns.error import DNSError
except ImportError:
    DNSError = None

log = logging.getLogger(__name__)
T = TypeVar("T")

# A wrong token or privileged intents the Developer Portal hasn't turned on: waiting never fixes these, so the run ends at once.
FATAL_LOGIN_ERRORS = (discord.LoginFailure, discord.PrivilegedIntentsRequired)
# What a call to Discord's REST API can raise. discord.py re-raises a dropped connection or a timeout as it is, without wrapping it in HTTPException, so code that only caught HTTPException let those escape. RateLimited is no HTTPException either: it is raised for a wait longer than the client's `max_ratelimit_timeout`, when that is set.
DISCORD_REST_ERRORS = (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError)
# The same without HTTPException, for a handler that reads an HTTPException's status in its own clause.
NETWORK_ERRORS = (discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError)
# What discord.py's tasks.loop already runs again by itself, after a wait that grows. Its own log line for the retry goes through OutageLogFilter.
RETRIED_BY_DISCORD_PY = (
    OSError,
    discord.GatewayNotFound,
    discord.ConnectionClosed,
    aiohttp.ClientError,
    TimeoutError,
)
# MySQL's codes for a server that can't be reached, is shutting down, has too many connections (1040 for everyone's, 1203 for this user's) or dropped this one. A refused login (1044, 1045), an unknown database (1049), a host that isn't allowed (1130), a deadlock or a mistake in a statement isn't among them, so those are never retried as an outage.
DATABASE_GONE_CODES = frozenset(
    {1040, 1053, 1077, 1152, 1158, 1159, 1160, 1161, 1184, 1203, 1927, 2002, 2003, 2005, 2006, 2013, 2055, 4031}
)
# Close codes of a gateway connection that a new connection fixes: a normal close, going away, an abnormal end, a server error, a restart, try again later, and Discord's own for an error it can't name (4000), a session it can't resume (4007), events sent too fast (4008) and a session that timed out (4009). Its codes for a bad token (4004) and for sharding, a version or intents that aren't allowed (4010 to 4014) are never among them.
GATEWAY_RETRY_CODES = frozenset({1000, 1001, 1006, 1011, 1012, 1013, 4000, 4007, 4008, 4009})
# errno values of a network that is down or a host that can't be reached. Disk errors such as FileNotFoundError are OSErrors too, and stay bugs.
NETWORK_ERRNOS = frozenset(
    getattr(errno, name)
    for name in (
        "ENETDOWN",
        "ENETUNREACH",
        "ENETRESET",
        "ECONNABORTED",
        "ECONNRESET",
        "ECONNREFUSED",
        "ETIMEDOUT",
        "EHOSTDOWN",
        "EHOSTUNREACH",
        "EPIPE",
        "ENOTCONN",
        "ESHUTDOWN",
        "EAGAIN",
    )
    if hasattr(errno, name)
)
# How often an outage that goes on is summed up in the log, and how long without a failure ends one that nothing reported over (longer than discord.py's longest wait between gateway reconnects, about 17 minutes).
SUMMARY_SECONDS = 300.0
QUIET_SECONDS = 1200.0
# A loop whose next turn is further away than this runs its failed turn again after the wait, instead of leaving it for that next turn (keep_running).
SLOW_TURN_SECONDS = 600.0
# How the log names each dependency.
LABELS = {"database": "the database", "discord": "Discord", "network": "the network"}
# discord.py's log line before each gateway reconnect.
GATEWAY_RECONNECT = "Attempting a reconnect in"

# The clock the trackers, GuildBackoff and keep_running read; the checks replace it.
clock: Callable[[], float] = time.monotonic


class DatabaseUnavailable(ConnectionError):
    """The bot's own database layer can't give a connection yet: it is still being opened and set up. Waiting fixes it, like a database that can't be reached."""


class DatabaseClosed(DatabaseUnavailable):
    """The database layer was closed because the bot is stopping. Nothing opens it again, so there is nothing to wait for."""


def tls_setting_error(error: BaseException) -> bool:
    """Whether a TLS handshake that no wait can fix is anywhere in `error`'s chain: a certificate that doesn't check out (ssl.SSLCertVerificationError, for a wrong CA or a host name it wasn't issued for) or any other ssl.SSLError, such as a server that answers without TLS. ssl.SSLEOFError and ssl.SSLZeroReturnError are a connection cut in the middle of the handshake, which a later try can get past, so they don't count. Both `__cause__` and `__context__` are followed, each error once, so a chain that loops back on itself ends."""
    seen = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        if isinstance(current, ssl.SSLError) and not isinstance(current, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):
            return True
        pending.append(current.__cause__)
        pending.append(current.__context__)
    return False


def is_transient_error(error: BaseException) -> bool:
    """Whether `error` means something couldn't be reached right now, so trying again later can work: a lost or refused connection, a timeout, a failed address lookup, a database that went away, a gateway that closed for a reason a reconnect fixes, or a 5xx or 429 answer. A cancellation, a wrong token or intents, a refused database login, a database closed because the bot is stopping, a TLS handshake that can't succeed (a certificate that doesn't check out or a server without TLS; asyncmy reports the database's as 2003, can't connect), an address that can't be used, a mistake in SQL and every other bug are not."""
    if not isinstance(error, Exception) or isinstance(error, (*FATAL_LOGIN_ERRORS, DatabaseClosed)):
        return False
    if isinstance(error, mysql_errors.InterfaceError):
        # asyncmy's "Not connected": the connection was closed under the statement.
        return True
    if isinstance(error, mysql_errors.MySQLError):
        code = error.args[0] if error.args and isinstance(error.args[0], int) else None
        # asyncmy wraps every failed TLS handshake in 2003 with the ssl error underneath, so without this a MYSQL_SSL_MODE the server can't meet would be waited on forever as an outage.
        return code in DATABASE_GONE_CODES and not tls_setting_error(error)
    if isinstance(error, discord.ConnectionClosed):
        return error.code in GATEWAY_RETRY_CODES
    if isinstance(error, discord.HTTPException):
        return error.status >= 500 or error.status == 429
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status >= 500 or error.status == 429
    if isinstance(
        error,
        (
            aiohttp.InvalidURL,
            aiohttp.NonHttpUrlClientError,
            aiohttp.RedirectClientError,
            aiohttp.ServerFingerprintMismatch,
            ssl.SSLCertVerificationError,
        ),
    ):
        # An address that can't be used, a mismatched fingerprint or a certificate that doesn't check out is a setting to fix, not a network that is down (each is a ClientError too, so this check comes first).
        return False
    if isinstance(error, aiohttp.ClientSSLError) and tls_setting_error(error.os_error):
        # `os_error` is the ssl error under it. aiohttp's own ClientConnectorSSLError is an ssl.SSLError whatever that was, so asking about it would call a handshake cut short a wrong setting too.
        return False
    if isinstance(error, (discord.GatewayNotFound, discord.RateLimited, aiohttp.ClientError)):
        return True
    if DNSError is not None and isinstance(error, DNSError):
        return True
    if isinstance(
        error,
        (
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            socket.herror,
            ssl.SSLEOFError,
            ssl.SSLZeroReturnError,
            EOFError,
        ),
    ):
        return True
    if isinstance(error, OSError):
        return error.errno in NETWORK_ERRNOS or (type(error) is OSError and error.errno is None)
    return False


def dependency_of(error: BaseException) -> str:
    """Returns "database" for a MySQL error or DatabaseUnavailable, and "network" for anything else."""
    return "database" if isinstance(error, (mysql_errors.MySQLError, DatabaseUnavailable)) else "network"


def retry_after(error: BaseException) -> float:
    """How many seconds Discord asked to be left alone for in this error, or 0 when it said nothing. discord.py waits out an ordinary rate limit by itself, so a 429 that reaches the code is Discord blocking this machine's address for a while, with the wait in its Retry-After header."""
    if isinstance(error, discord.RateLimited):
        return max(0.0, error.retry_after)
    if not isinstance(error, discord.HTTPException) or error.status != 429:
        return 0.0
    headers = getattr(error.response, "headers", None) or {}
    try:
        seconds = float(headers.get("Retry-After", 0))
    except TypeError, ValueError:
        return 0.0
    return seconds if 0 < seconds < float("inf") else 0.0


def describe(error: BaseException) -> str:
    """The error's type and text on one line, short enough for a log line and with any secret in it hidden (before it is cut, or half of one could be left)."""
    text = " ".join(redact_secrets(str(error)).split())
    summary = f"{type(error).__name__}: {text}" if text else type(error).__name__
    return summary if len(summary) <= 200 else summary[:197] + "..."


def _took(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def _failures(count: int) -> str:
    return "1 failure" if count == 1 else f"{count:,} failures"


class Backoff:
    """The waits between tries: the first is up to `base` seconds, each one after up to `factor` times longer, never more than `cap`. Each wait is a random point between half of that and all of it (jitter), so many tries that failed together don't all try again together. `tries` is how many waits there were since the last `reset()`, which starts over after a try worked."""

    def __init__(
        self, base: float = 2.0, factor: float = 2.0, cap: float = 60.0, *, rand: Callable[[], float] = random.random
    ) -> None:
        self.base, self.factor, self.cap = base, factor, cap
        self._rand = rand
        self.tries = 0

    def next_delay(self, at_least: float = 0.0) -> float:
        """The next wait. `at_least` is one that was asked for (retry_after), which it is never shorter than, with up to `base` seconds on top for the jitter."""
        try:
            top = min(self.cap, self.base * self.factor ** min(self.tries, 64))
        except OverflowError:
            top = self.cap
        self.tries += 1
        point = self._rand()
        delay = top * (0.5 + 0.5 * point)
        return max(delay, at_least + self.base * point) if at_least > 0 else delay

    def reset(self) -> None:
        self.tries = 0


class GuildBackoff:
    """Which servers' own jobs (a banner, a panel) wait after they failed, in memory only. Each failure in a row waits twice as long as the one before, from `first` seconds up to `cap`, and a server's wait never holds up the others. `waits` holds, by server ID, until when it waits on `clock` and how many failures there were in a row."""

    def __init__(self, first: float, cap: float) -> None:
        self.first, self.cap = first, cap
        self.waits: dict[int, tuple[float, int]] = {}

    def fail(self, guild_id: int, wait: float | None = None) -> None:
        """Notes a failure: the server waits `wait` seconds if given (such as after a 429), otherwise the doubled wait."""
        _, failures = self.waits.get(guild_id, (0.0, 0))
        if wait is None:
            wait = min(self.cap, self.first * 2 ** min(failures, 64))
        self.waits[guild_id] = (clock() + wait, failures + 1)

    def due(self, guild_id: int) -> bool:
        """Whether the server may be tried now: it isn't waiting, or its wait is over."""
        waiting = self.waits.get(guild_id)
        return waiting is None or clock() >= waiting[0]

    def clear(self, guild_id: int) -> None:
        """Ends the server's wait and starts its waits over, after a try worked or when its settings changed."""
        self.waits.pop(guild_id, None)

    def prune(self, active_ids: Iterable[int]) -> None:
        """Forgets every server that isn't in `active_ids`."""
        active = set(active_ids)
        self.waits = {guild_id: waiting for guild_id, waiting in self.waits.items() if guild_id in active}


async def sleep_or_stop(delay: float, stop: asyncio.Event | None = None) -> bool:
    """Waits `delay` seconds, or until `stop` is set if that comes first, and returns whether it was `stop`. Cancelling the task ends the wait at once too."""
    if stop is None:
        await asyncio.sleep(delay)
        return False
    if stop.is_set():
        return True
    try:
        await asyncio.wait_for(stop.wait(), delay)
    except TimeoutError:
        return False
    return True


class OutageTracker:
    """The state of one dependency ("database", "discord" or "network"): online, or offline since a failure. `record_failure` logs one warning when an outage starts and then only counts, with a summary every `summary_every` seconds while failures go on; `record_recovery` logs one line when it is over. Without a recovery, an outage with no failure for `quiet_after` seconds is over by itself, so one that nothing reports the end of never hides later errors for good."""

    def __init__(
        self,
        name: str,
        *,
        summary_every: float = SUMMARY_SECONDS,
        quiet_after: float = QUIET_SECONDS,
        logger: logging.Logger | None = None,
    ) -> None:
        self.name = name
        self.summary_every = summary_every
        self.quiet_after = quiet_after
        self._log = logger or log
        self._offline = False
        self.started_at = self.last_failure_at = self._summary_at = 0.0
        self.failures = 0
        self.last_error = ""

    @property
    def label(self) -> str:
        return LABELS.get(self.name, self.name)

    @property
    def offline(self) -> bool:
        if self._offline and clock() - self.last_failure_at >= self.quiet_after:
            self._end(self.last_failure_at, f"no failure for {_took(self.quiet_after)}")
        return self._offline

    def record_failure(self, error: BaseException, where: str = "") -> bool:
        """Counts one failure. Returns True when it started the outage (the one failure that is logged)."""
        now = clock()
        if self._offline and now - self.last_failure_at >= self.quiet_after:
            self._end(self.last_failure_at, f"no failure for {_took(self.quiet_after)}")
        self.last_error = describe(error)
        self.last_failure_at = now
        if not self._offline:
            self._offline = True
            self.started_at = self._summary_at = now
            self.failures = 1
            self._log.warning(
                "Outage: %s can't be reached (%s%s); trying again, and its errors are counted instead of logged until it's back",
                self.label,
                self.last_error,
                f", in {where}" if where else "",
            )
            return True
        self.failures += 1
        if now - self._summary_at >= self.summary_every:
            self._summary_at = now
            self._log.warning(
                "Outage: %s still can't be reached after %s (%s; the latest: %s)",
                self.label,
                _took(now - self.started_at),
                _failures(self.failures),
                self.last_error,
            )
        return False

    def record_recovery(self) -> bool:
        """Ends the outage, if there is one, with one log line. Returns whether there was one: False also for one that had gone quiet for `quiet_after` and so was over before this. Costs one check while online, so a success anywhere can call it."""
        if not self.offline:
            return False
        self._end(clock(), "it answered again")
        return True

    def _end(self, until: float, how: str) -> None:
        """Logs the end of an outage that is known to have lasted until `until`: now for one that a success ended, its last failure for one that went quiet."""
        self._log.info(
            "Outage over: %s is back after %s, %s (%s counted)",
            self.label,
            _took(until - self.started_at),
            how,
            _failures(self.failures),
        )
        self._offline = False
        self.failures = 0


_trackers: dict[str, OutageTracker] = {}


def tracker(name: str) -> OutageTracker:
    """The one tracker for `name`, made the first time it is asked for."""
    found = _trackers.get(name)
    if found is None:
        found = _trackers[name] = OutageTracker(name)
    return found


def offline() -> list[str]:
    """The names of the dependencies in an outage now."""
    return [name for name, found in _trackers.items() if found.offline]


class OutageLogFilter(logging.Filter):
    """Keeps a transient error's traceback out of the log and counts it on its tracker instead: a database error from any logger, a network error that discord.py logged, and any network error while Discord is known to be unreachable. discord.py logs a full traceback for every gateway reconnect, every loop retry and every event listener that raised, so an outage of a few hours would otherwise fill the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_outage_suppressed", False):
            return False
        error = record.exc_info[1] if record.exc_info else None
        if error is None or not is_transient_error(error):
            return True
        dependency = dependency_of(error)
        if dependency != "database":
            from_discord_py = record.name == "discord" or record.name.startswith("discord.")
            if not from_discord_py and not tracker("discord").offline:
                return True
            if (
                record.name == "discord.client"
                and isinstance(record.msg, str)
                and record.msg.startswith(GATEWAY_RECONNECT)
            ):
                dependency = "discord"
        try:
            where = record.getMessage()
        except Exception:
            where = str(record.msg)
        # Mark the record before counting so a second handler carrying OutageLogFilter suppresses it without counting the same error twice.
        record._outage_suppressed = True
        tracker(dependency).record_failure(error, f"{record.name}: {where}"[:200])
        return False


def install_outage_log_filter(handlers: Iterable[logging.Handler] | None = None) -> None:
    """Adds OutageLogFilter to the root logger's handlers (or to `handlers`), once each. A filter on a handler sees the records of every logger that reaches it, while a filter on a logger sees only that logger's own. Found by class name, so a reloaded module doesn't add a second one."""
    for handler in logging.getLogger().handlers if handlers is None else handlers:
        if not any(type(existing).__name__ == "OutageLogFilter" for existing in handler.filters):
            handler.addFilter(OutageLogFilter())


async def kept_while_down(
    read: Callable[[], Awaitable[T]], kept: T | None, where: str, dependency: str = "database"
) -> T:
    """Returns `await read()`, or `kept` (an older copy of the same thing) when the read can't reach `dependency`: at once while that is known to be in an outage, and when the read fails with a transient error, which is counted on the outage. Without a kept copy the read's error is raised as before. For settings every message reads, so an outage doesn't stop every message from being counted: the copy is at most as old as the outage, and the first read after it reads afresh."""
    outage = tracker(dependency)
    if kept is not None and outage.offline:
        return kept
    try:
        return await read()
    except Exception as error:
        if kept is None or not is_transient_error(error):
            raise
        outage.record_failure(error, where)
        return kept


class _LoopState:
    __slots__ = ("failed", "backoff", "resume_at")

    def __init__(self) -> None:
        self.failed: set[str] = set()
        self.backoff = Backoff()
        self.resume_at = 0.0


def _turn_is_far(args: tuple[Any, ...], name: str) -> bool:
    """Whether this run belongs to a `tasks.Loop` whose next turn is over SLOW_TURN_SECONDS away. discord.py keeps each cog's own copy of a loop on the cog, under the function's name. False for a run called by hand, and for a loop that was told to stop."""
    loop = getattr(args[0], name, None) if args else None
    if not isinstance(loop, tasks.Loop) or loop.get_task() is not asyncio.current_task():
        return False
    turn = loop.next_iteration
    return turn is not None and (turn - discord.utils.utcnow()).total_seconds() > SLOW_TURN_SECONDS


def keep_running(body: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., Coroutine[Any, Any, Any]]:
    """Wraps the body of a `tasks.loop` so a failed run never ends the loop: discord.py ends one for good on any exception that isn't a connection error, a database error among them.

    - A bug is logged with its traceback, and the loop runs again at its next turn.
    - A transient database error, or a 5xx from Discord, is counted on its tracker without a traceback, and nothing runs for a wait that grows from 2 s to 60 s (Backoff). Turns that come within it are skipped, so a loop that runs every few seconds doesn't hammer a server that is down; a loop whose turns are a minute or more apart just runs at its next one. When the next turn is over SLOW_TURN_SECONDS away, the body is run again after the wait instead, so a loop that runs every few hours doesn't lose its turn to one lost connection.
    - A lost connection or a timeout is left to discord.py, which runs the body again after its own growing wait (its log line goes through OutageLogFilter).
    - The first run that works again ends every outage the failed runs before it found.

    The waiting is kept for each object the loop belongs to, because cogs that share a base class share its decorated loop too, and one cog's outage says nothing about another's. A loop that is a plain function, or whose object can't be weakly referenced, has one wait for all of its runs.
    """
    states: weakref.WeakKeyDictionary[Any, _LoopState] = weakref.WeakKeyDictionary()
    shared = _LoopState()
    logger = logging.getLogger(body.__module__)

    def state_of(args: tuple[Any, ...]) -> _LoopState:
        if not args:
            return shared
        try:
            state = states.get(args[0])
            if state is None:
                state = states[args[0]] = _LoopState()
            return state
        except TypeError:
            return shared

    @functools.wraps(body)
    async def run(*args: Any, **kwargs: Any) -> Any:
        state = state_of(args)
        # The object's own class, so a line about a loop from a shared base class says whose it is.
        name = f"{type(args[0]).__name__}.{body.__name__}" if args else body.__qualname__
        while True:
            wait = state.resume_at - clock()
            if wait > 0:
                if not _turn_is_far(args, body.__name__):
                    return None
                await asyncio.sleep(wait)
            try:
                result = await body(*args, **kwargs)
                break
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if not is_transient_error(error):
                    logger.exception("%s failed and will run again at its next turn", name)
                    return None
                dependency = dependency_of(error)
                state.failed.add(dependency)
                # DatabaseUnavailable is a ConnectionError too, but it belongs on the database's tracker and its wait.
                if dependency != "database" and isinstance(error, RETRIED_BY_DISCORD_PY):
                    raise
                tracker(dependency).record_failure(error, name)
                state.resume_at = clock() + state.backoff.next_delay()
        if state.failed:
            for dependency in state.failed:
                tracker(dependency).record_recovery()
            state.failed.clear()
            state.backoff.reset()
            state.resume_at = 0.0
        return result

    return run


async def start_with_retry(
    bot: Any, token: str, stop: asyncio.Event | None = None, *, backoff: Backoff | None = None
) -> None:
    """What `bot.start(token)` does, except that a login that fails because Discord or the internet can't be reached is tried again after a growing wait (Backoff, 2 s up to 60 s), until it works or `stop` is set. A wrong token or intents that aren't allowed (FATAL_LOGIN_ERRORS), and every other error, are raised at once and end the run. Once logged in, `bot.connect` reconnects by itself for as long as the bot runs."""
    backoff = backoff or Backoff()
    while True:
        if (stop is not None and stop.is_set()) or bot.is_closed():
            return
        try:
            await bot.login(token)
            break
        except FATAL_LOGIN_ERRORS:
            log.critical(
                "Discord refused the login: check API_TOKEN and the privileged intents in the Developer Portal"
            )
            raise
        except Exception as error:
            if not is_transient_error(error):
                raise
            tracker("discord" if dependency_of(error) == "network" else "database").record_failure(error, "logging in")
        # The failed login's HTTP session; closing it also closes any connector it owns, so reset a closed connector to MISSING so static_login opens a fresh one on the next try.
        await bot.http.close()
        if getattr(getattr(bot.http, "connector", None), "closed", False):
            bot.http.connector = discord.utils.MISSING
        if await sleep_or_stop(backoff.next_delay(), stop):
            return
    tracker("discord").record_recovery()
    await bot.connect(reconnect=True)
