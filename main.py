"""Entry point: `python main.py` sets up logging, builds the bot and loads every extension.

The website in `web/` is one of the extensions and serves from the same process; it loads before the login, so /health answers while the start waits for Discord or the database. The database connects while the other extensions load (none of them reads it while loading), and `setup_hook` waits for both before the bot receives any events, so the blacklist is loaded first; a start during an internet or database outage waits and tries again until it can go on (cogs/utils/resilience.py). The log files are kept beside this file, whatever folder it is started from.
"""

import os
import time

# When this process began, so the start-up lines can say how long each phase took and how long the bot took to be ready.
LAUNCHED = time.monotonic()

# aiohttp's sendfile reads the disk on the event loop, which held everything up on the host's slow disk. Without it, the website's files are read in a worker thread. It has to be set before aiohttp's web module is imported.
os.environ.setdefault("AIOHTTP_NOSENDFILE", "1")

import asyncio
import atexit
import logging
import logging.handlers
import queue
import sys
from collections.abc import Coroutine
from typing import Any
import discord
from discord.ext import commands
from cogs.utils import (
    background,
    blacklist,
    components,
    discord_shims,
    expired,
    nettrace,
    people,
    resilience,
    runtime,
    startup,
)
from cogs.utils.config import API_TOKEN, daily_log_handler
from cogs.utils.database import WordCounterDatabase
from cogs.utils.http import close_session, make_connector
from cogs.utils.redact import RedactingFormatter

# Print as UTF-8, so non-ASCII text in log lines, like emoji in server names, can't raise on a console with a legacy code page. UTF-8 can't hold half of an emoji, which prints as a question mark.
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

formatter = RedactingFormatter(fmt="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
file_handler = daily_log_handler("discord.log")
file_handler.setFormatter(formatter)
file_handler.setLevel(logging.INFO)
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
console_handler.setLevel(logging.INFO)
# Everything, discord.py included, logs through a queue on the root logger so slow disk or console writes never block the event loop. runtime.run_bot, like bot.run with log_handler=None, leaves logging as it is set up here.
root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
root_logger.handlers.clear()
log_queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
root_logger.addHandler(logging.handlers.QueueHandler(log_queue))
log_listener = logging.handlers.QueueListener(log_queue, file_handler, console_handler, respect_handler_level=True)
log_listener.start()
# Writes what's still queued before Python exits.
atexit.register(log_listener.stop)

log = logging.getLogger("main")

# An extension that loads faster than this isn't logged on its own line.
SLOW_EXTENSION_SECONDS = 0.5

# How long discord.py's HTTP session remembers the address it looked up for discord.com. Its default is 10 seconds, so a press after a quiet minute waited for a new lookup before its first answer could leave, and lookups on this host fail or take seconds now and then.
DNS_CACHE_SECONDS = 300.0

COGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cogs")
# The extensions loaded before the cogs: the ones at the repo root, `web` (the website) and the timing log lines in cogs/utils.
CORE_EXTENSIONS = ("Quicksync", "Status", "Errors", "Server_log", "OwnerCommands", "web", "cogs.utils.timing")
# Unloaded after every other extension, so it still counts the commands that finish while the others stop, and its last hand-over joins the waiting counts after theirs (the voice time closed at unload goes in there too), all written as the database closes. discord.py would unload in load order, which puts analytics first.
UNLOAD_LAST = ("cogs.analytics",)
# The first stage of the shutdown: the website closing (twice web.WEB_SHUTDOWN_SECONDS at most), beside the gateway, whose close Discord gets GATEWAY_CLOSE_SECONDS to answer, and the database's own loops (background.STOP_SECONDS).
CONNECTIONS_SECONDS = 1.25
GATEWAY_CLOSE_SECONDS = 0.75
# Every extension but UNLOAD_LAST, side by side. The longest is the swear jar: a loop that ignores its cancel (background.STOP_SECONDS), then its last day counts (swear_jar.UNLOAD_SAVE_SECONDS). Beside them, the notices the interaction gates are still sending get GATE_ANSWERS_SECONDS.
MODULES_SECONDS = 3.25
GATE_ANSWERS_SECONDS = 0.5
# UNLOAD_LAST: the last website answers (background.HAND_OVER_SECONDS).
LAST_MODULES_SECONDS = 1.0
# Closing discord.py's own HTTP session.
DISCORD_CLOSE_SECONDS = 0.5
# The last write of the waiting counts and the pool, beside the shared HTTP session. This is the least it gets: what the stages before it left over goes to it too.
DATABASE_SECONDS = 3.6
# What a stage keeps back from the deadline it gives its steps, so a step whose wait ran out there can still end by itself.
STAGE_END_SECONDS = 0.25
# How long a shutdown may take: the host kills the process about 10 seconds after asking it to stop. The stages above are each cut off after their own limit, and tests/wc_shutdown_check.py keeps the sum of the limits under this; a normal stop takes a second or two.
SHUTDOWN_BUDGET_SECONDS = 10.0


def unload_order(loaded: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """The loaded extensions in the two groups shutdown unloads, each group side by side: every one but UNLOAD_LAST, then UNLOAD_LAST."""
    last = [name for name in UNLOAD_LAST if name in loaded]
    return [name for name in loaded if name not in last], last


class MyBot(commands.Bot):
    """The bot. Nobody is pinged by default, so a message that must ping passes its own `allowed_mentions`."""

    def __init__(self) -> None:
        # The only text command WordCounter adds is !wcquicksync. Explicit minimal intents keep gateway traffic down while keeping server messages and their content (nothing reads DMs), members (for stats/dashboard), voice states (who is in which voice channel, for voice time; never audio) and presences (for the home-page developer card).
        intents = discord.Intents(
            guilds=True, members=True, guild_messages=True, message_content=True, voice_states=True, presences=True
        )
        # WordCounter never joins a voice channel, so the log needs no warning at each start that the voice libraries aren't installed.
        discord.VoiceClient.warn_nacl = discord.VoiceClient.warn_dave = False
        super().__init__(
            command_prefix="!wc",
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            http_trace=nettrace.trace_config(),
        )
        self.db = WordCounterDatabase(self)
        # When this process started, in Unix seconds, for the stats panel's "Online since".
        self.started_at = time.time()
        # Banned user and server IDs. Their events and interactions are stopped before the cogs, so cogs check it only for work they start themselves, or for events when they set acts_on_blacklisted.
        self.blacklisted: set[int] = set()
        self._told_ready = False
        self._shutting_down = False
        # The one task that shuts WordCounter down, once close() has been called.
        self._shutdown: asyncio.Task[None] | None = None
        # Set by runtime.run_bot when SIGTERM or SIGINT asks the bot to stop, which ends a start-up wait for the database.
        self.stopping: asyncio.Event | None = None
        # Whether setup_hook has installed the interaction gates; it runs again when a failed login is retried.
        self._installed = False
        # Whether every extension has loaded, so the website, which is up before them, doesn't show half of the commands as all of them.
        self.all_loaded = False

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        """Drops an event that involves a banned user or server before any cog sees it. Cogs with `acts_on_blacklisted` still get a banned user's events, and every cog hears of WordCounter leaving a banned server, see `blacklist.screen`."""
        if not blacklist.screen(self, event_name, args, kwargs):
            super().dispatch(event_name, *args, **kwargs)

    async def login(self, token: str) -> None:
        # Set before the website can take a request, so none of them connects the database itself or reads it before its tables and the blacklist are ready (`ensure_connected`); `_connect_database` clears it.
        self.db.waiting_at_start = True
        # Before anything is asked of Discord, because setup_hook runs only once Discord has answered: /health answers (503, "starting") for as long as the start waits for Discord or the database.
        await self._load("web")
        # discord.py makes its HTTP session when it logs in, from this connector, so it is set here, where an event loop is running.
        # limit=0 is what discord.py uses when it makes the connector itself: no cap on open connections. Lookups go through aiodns unless DNS_RESOLVER=threaded (http.make_connector).
        self.http.connector = make_connector(limit=0, ttl_dns_cache=DNS_CACHE_SECONDS)
        await super().login(token)

    async def _load(self, extension: str) -> float:
        """Loads one extension and returns how long it took, logging the ones that took a while. One already loaded (setup_hook run again after a retried login) is skipped."""
        if extension in self.extensions:
            return 0.0
        began = time.monotonic()
        await self.load_extension(extension)
        took = time.monotonic() - began
        if took >= SLOW_EXTENSION_SECONDS:
            log.info("Start-up: loading %s took %.1f s", extension, took)
        return took

    async def add_cog(self, cog: commands.Cog, /, **options: Any) -> None:
        # Before cog_load, which may start a loop.
        background.spread_loops(cog)
        await super().add_cog(cog, **options)

    def _reached_discord(self) -> None:
        # A gateway session that starts or resumes means Discord, and so the internet, answers again.
        resilience.tracker("discord").record_recovery()
        resilience.tracker("network").record_recovery()

    async def on_resumed(self) -> None:
        self._reached_discord()

    async def on_ready(self) -> None:
        self._reached_discord()
        # Fires again after a reconnect that starts a new session, so only the first one is a start-up.
        if self._told_ready:
            return
        self._told_ready = True
        log.info(
            "Start-up: ready %.1f s after launch, with %d servers and %s unique users in memory",
            time.monotonic() - LAUNCHED,
            len(self.guilds),
            f"{people.unique_users(self)[0]:,}",
        )

    async def _connect_database(self) -> None:
        """Connects the database and loads the blacklist, waiting and trying again while the server can't be reached (2 s doubling to 60 s, with jitter) for as long as it takes, so a start during an outage goes on by itself once the database is back. The outage is one warning in the log, a summary every five minutes and one line when it's over. A refused login, a missing database, a TLS handshake that can't succeed (MYSQL_SSL_MODE asking for more than the server offers), a wrong setting or a bug ends the start; SIGTERM or SIGINT ends the wait, and so does the database being closed meanwhile. `db.waiting_at_start`, which login sets before the website loads, is cleared only here, once the tables are ready and the banned IDs are loaded, so it stays set when the start ends without them."""
        backoff = resilience.Backoff()
        outage = resilience.tracker("database")
        while True:
            try:
                # The banned IDs come back with the schema check, in the same round trip.
                banned = await self.db.connect()
                # Replaced, not added to: this runs again when a failed login is retried, and a ban may have been lifted since.
                self.blacklisted.clear()
                self.blacklisted.update(banned)
                break
            except resilience.DatabaseClosed:
                # The bot was closed while this was still connecting: the start ends as it does for a stop during the wait.
                raise asyncio.CancelledError from None
            except Exception as error:
                if not resilience.is_transient_error(error):
                    raise
                outage.record_failure(error, "start-up")
            if await resilience.sleep_or_stop(backoff.next_delay(), self.stopping):
                raise asyncio.CancelledError
        self.db.waiting_at_start = False
        outage.record_recovery()

    async def setup_hook(self) -> None:
        # discord.py runs this inside login(), and resilience.start_with_retry runs login() again after one that failed for a network reason, so every step is safe to repeat: loaded extensions are skipped, the database connects once and the installs happen once.
        resilience.install_outage_log_filter()

        def handle_async_exception(loop: asyncio.AbstractEventLoop, context: dict) -> None:
            error = context.get("exception")
            if isinstance(error, OSError) and "shielded future" in (context.get("message") or ""):
                # aiohttp finishes looking up an address even after the request gave up (a timeout), so a host DNS or network blip lands here with nobody waiting for it. The caller already handled the failure; it's not a bug in WordCounter.
                log.warning(
                    "A network request that had already given up failed afterwards: %s: %s", type(error).__name__, error
                )
                return
            task = context.get("task") or context.get("future")
            detail = f" ({task!r})" if task is not None else ""
            log.error("Unhandled background error: %s%s", context.get("message") or error, detail, exc_info=error)

        asyncio.get_running_loop().set_exception_handler(handle_async_exception)

        # The database connects while the extensions load: none of them reads it while loading (a loop that does waits for ready, and tests/wc_shutdown_check.py checks the ones that don't), and Discord sends no event before setup_hook returns, which waits for both.
        connecting = asyncio.create_task(self._timed_connect())
        try:
            loading = time.monotonic()
            await self._load_extensions()
            extensions_took = time.monotonic() - loading
            database_took = await connecting
        except BaseException:
            # A failed load or a stop (SIGTERM) ends the connect as well, and waits for it so its pool isn't left half open.
            connecting.cancel()
            await asyncio.gather(connecting, return_exceptions=True)
            raise
        log.info(
            "Start-up: setup finished %.1f s after launch (the database %.1f s, the extensions %.1f s, at the same time)",
            time.monotonic() - LAUNCHED,
            database_took,
            extensions_took,
        )

    async def _timed_connect(self) -> float:
        """Connects the database (`_connect_database`) and returns how long it took."""
        began = time.monotonic()
        await self._connect_database()
        took = time.monotonic() - began
        log.info("Start-up: the database connected and its tables were checked in %.1f s", took)
        return took

    async def _load_extensions(self) -> None:
        if not self._installed:
            # Before the gateway connects, so every channel it sends remembers whether Discord hides it from the bot.
            discord_shims.install_channel_obfuscation_shim()
            # Before the lookups with a time limit, which cut a request off.
            discord_shims.install_global_limit_release()
            # The interaction gates, in the order discord_shims.INTERACTION_GATE_ORDER runs them: banned users are turned away (the banned IDs are loaded before Discord sends anything), then nobody gets through while the servers are loading, then a press on a menu nobody listens for any more is answered as expired.
            blacklist.install(self)
            startup.install(self)
            expired.install(self)
            self._installed = True

        # The default for every command is server installs and server use only. A command can override it, like /help does.
        self.tree.allowed_installs = discord.app_commands.AppInstallationType(guild=True, user=False)
        self.tree.allowed_contexts = discord.app_commands.AppCommandContext(
            guild=True, dm_channel=False, private_channel=False
        )
        for extension in CORE_EXTENSIONS:
            await self._load(extension)
        # Every .py file in cogs/ (next to this file, whatever the working directory) is loaded as a cog, so a new cog only needs a `setup` function. Folders such as utils/ are skipped because only names ending in .py are loaded. The folder is listed in a worker thread, as every disk read is.
        for filename in sorted(await asyncio.to_thread(os.listdir, COGS_DIR)):
            if filename.endswith(".py"):
                await self._load(f"cogs.{filename[:-3]}")
        self.all_loaded = True

    async def __aexit__(self, *exc: object) -> None:
        # discord.py's own waits only for its part of a close that has already begun, which ends before the database has closed.
        await self.close()

    async def close(self) -> None:
        """Shuts WordCounter down once, on a task of its own. Every caller waits for that one shutdown, so a second close() can't stop Discord's side while the cogs are still saving, and a caller that is cancelled doesn't cut it off. Only the end of the event loop does (Ctrl+C during it on Windows, see runtime.run_bot)."""
        if self._shutdown is None:
            # From here /health answers 503 "draining", so a monitor sees the stop as one and not as a fault.
            self._shutting_down = True
            self._shutdown = asyncio.create_task(self._shut_down())
        await asyncio.shield(self._shutdown)

    async def _shut_down(self) -> None:
        began = time.monotonic()
        others, last = unload_order(tuple(self.extensions))
        try:
            # The website and the gateway stop first, so no request races the unloads and Discord stops sending events and presses nothing would be left to answer. Beside them the database's own tasks end, so none is still writing when the cogs save what they hold.
            await self._stage(
                CONNECTIONS_SECONDS,
                {
                    "closing the website": self._close_website(),
                    "closing the gateway": self._close_gateway(),
                    "stopping the database's loops": self.db.begin_closing(),
                },
            )
            await self._stage(
                MODULES_SECONDS,
                self._unloads(others)
                | {
                    "the last notices": self._end_notices(),
                    "stopping the name lookups": components.cancel_name_lookups(),
                },
            )
            await self._stage(LAST_MODULES_SECONDS, self._unloads(last))
            # Closes discord.py's HTTP client; the extensions are already gone, and a cog added without one is removed here.
            await self._stage(DISCORD_CLOSE_SECONDS, {"closing discord.py": super().close()})
        finally:
            # The database writes what the unloads handed over before its pool closes, so it gets all the time that is left.
            limits = (
                CONNECTIONS_SECONDS + MODULES_SECONDS + LAST_MODULES_SECONDS + DISCORD_CLOSE_SECONDS + DATABASE_SECONDS
            )
            await self._stage(
                max(DATABASE_SECONDS, limits - (time.monotonic() - began)),
                {"closing the database": self.db.close(), "closing the HTTP session": close_session(for_good=True)},
            )
            log.info("Shut down in %.1f s", time.monotonic() - began)

    async def _stage(self, seconds: float, steps: dict[str, Coroutine[Any, Any, Any]]) -> None:
        """Runs one stage of the shutdown: its steps side by side, for `seconds` at most. The waits of cogs/utils/background.py inside them share a deadline a little before that; a step still running at the end is named in the log, cancelled and left behind. A step that fails is logged and never stops the others or the stages after it."""
        if not steps:
            return
        with background.ends_within(max(0.0, seconds - STAGE_END_SECONDS)):
            tasks = {asyncio.create_task(step, name=name): name for name, step in steps.items()}
        try:
            _, late = await asyncio.wait(tasks, timeout=seconds)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            raise
        for task, name in tasks.items():
            if task in late:
                task.cancel()
                log.warning("Shutting down: %s was still running after %.1f s, so it was cut off", name, seconds)
            elif not task.cancelled() and (error := task.exception()) is not None:
                log.error("Shutting down: %s failed", name, exc_info=error)

    def _unloads(self, names: list[str]) -> dict[str, Coroutine[Any, Any, Any]]:
        # discord.py logs a cog_unload that raises by itself; its own close() drops anything else unload_extension raises without a word, so the extensions are unloaded here.
        return {f"unloading {name}": self.unload_extension(name) for name in names}

    async def _close_website(self) -> None:
        runner = getattr(self, "web_runner", None)
        if runner is None:
            return
        self.web_runner = None
        try:
            await runner.cleanup()
        except Exception:
            log.exception("Error closing web server")

    async def _end_notices(self) -> None:
        """Lets the notices the interaction gates are still sending (start-up, banned, expired menu) go out while the HTTP session is open; no press arrives any more, so these are the last. One that takes longer than GATE_ANSWERS_SECONDS is cancelled."""
        gates = (blacklist, startup, expired)
        await asyncio.gather(*(gate._background.let_finish(GATE_ANSWERS_SECONDS) for gate in gates))

    async def _close_gateway(self) -> None:
        """Ends the gateway session with code 1000 before the extensions unload. Safe only because close() runs from runtime.run_bot's `async with bot` once connect() has returned: while connect() runs, discord.py answers a close it didn't start by resuming the session (Botzilla's MyBot._close_gateway is the same)."""
        ws = self.ws
        if ws is None or not ws.open:
            return
        try:
            await asyncio.wait_for(ws.close(code=1000), GATEWAY_CLOSE_SECONDS)
        except Exception:
            log.warning("Could not close the gateway connection cleanly", exc_info=True)


bot = MyBot()

if __name__ == "__main__":
    if not API_TOKEN:
        sys.exit("API_TOKEN is missing. Add it to your .env file.")
    runtime.run_bot(bot, API_TOKEN)
