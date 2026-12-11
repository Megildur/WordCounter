"""Entry point: `python main.py` sets up logging, builds the bot and loads every extension.

The website in `web/` is one of the extensions and serves from the same process; it loads first, so /health answers while the start waits. The database then connects in `setup_hook`, before the bot receives any events, and a start during an internet or database outage waits and tries again until it can go on (cogs/utils/resilience.py). Run it from the repo root, because `cogs/`, `Data/` and the log files are found by relative path.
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
from typing import Any
import discord
from discord.ext import commands
from cogs.utils import blacklist, expired, nettrace, people, resilience, runtime, startup
from cogs.utils.config import API_TOKEN, daily_log_handler
from cogs.utils.database import WordCounterDatabase
from cogs.utils.http import close_session, make_connector

# Print as UTF-8 so non-ASCII text in log lines, like emoji in server names, can't raise on a console with a legacy code page.
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")

formatter = logging.Formatter(fmt="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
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


class MyBot(commands.Bot):
    """The bot. Nobody is pinged by default, so a message that must ping passes its own `allowed_mentions`."""

    def __init__(self) -> None:
        # The only text command WordCounter adds is !wcquicksync. Explicit minimal intents keep gateway traffic down while keeping server messages and their content (nothing reads DMs), members (for stats/dashboard), voice states (who is in which voice channel, for voice time; never audio) and presences (for the home-page developer card).
        intents = discord.Intents(
            guilds=True, members=True, guild_messages=True, message_content=True, voice_states=True, presences=True
        )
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
        # Set by runtime.run_bot when SIGTERM or SIGINT asks the bot to stop, which ends a start-up wait for the database.
        self.stopping: asyncio.Event | None = None
        # Whether setup_hook has wrapped the interaction parser; it runs again when a failed login is retried.
        self._installed = False

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        """Drops an event that involves a banned user or server before any cog sees it. Cogs with `acts_on_blacklisted` still get a banned user's events, see `blacklist.screen`."""
        if not blacklist.screen(self, event_name, args, kwargs):
            super().dispatch(event_name, *args, **kwargs)

    async def login(self, token: str) -> None:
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
        """Connects the database and loads the blacklist, waiting and trying again while the server can't be reached (2 s doubling to 60 s, with jitter) for as long as it takes, so a start during an outage goes on by itself once the database is back. The outage is one warning in the log, a summary every five minutes and one line when it's over. A refused login, a missing database, a TLS handshake that can't succeed (MYSQL_SSL_MODE asking for more than the server offers), a wrong setting or a bug ends the start, and SIGTERM or SIGINT ends the wait."""
        backoff = resilience.Backoff()
        outage = resilience.tracker("database")
        self.db.waiting_at_start = True
        try:
            while True:
                try:
                    await self.db.connect()
                    self.blacklisted.update(await self.db.blacklisted_ids())
                    break
                except Exception as error:
                    if not resilience.is_transient_error(error):
                        raise
                    outage.record_failure(error, "start-up")
                if await resilience.sleep_or_stop(backoff.next_delay(), self.stopping):
                    raise asyncio.CancelledError
        finally:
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

        # The website first, so /health answers (503, "starting") during a start that waits for the database or Discord.
        web_took = await self._load("web")
        began = time.monotonic()
        await self._connect_database()
        connected = time.monotonic()
        log.info("Start-up: the database connected and its tables were checked in %.1f s", connected - began)
        if not self._installed:
            # Each install wraps the interaction parser, so startup, installed last, runs first: nobody gets through before the bot is ready, then banned users are turned away, then a press on a menu nobody listens for any more is answered as expired.
            expired.install(self)
            blacklist.install(self)
            startup.install(self)
            self._installed = True

        # The default for every command is server installs and server use only. A command can override it, like /help does.
        self.tree.allowed_installs = discord.app_commands.AppInstallationType(guild=True, user=False)
        self.tree.allowed_contexts = discord.app_commands.AppCommandContext(
            guild=True, dm_channel=False, private_channel=False
        )
        loading = time.monotonic()
        for extension in CORE_EXTENSIONS:
            await self._load(extension)
        # Every .py file in cogs/ (next to this file, whatever the working directory) is loaded as a cog, so a new cog only needs a `setup` function. Folders such as utils/ are skipped because only names ending in .py are loaded. The folder is listed in a worker thread, as every disk read is.
        for filename in sorted(await asyncio.to_thread(os.listdir, COGS_DIR)):
            if filename.endswith(".py"):
                await self._load(f"cogs.{filename[:-3]}")
        log.info(
            "Start-up: setup finished %.1f s after launch (the database %.1f s, the extensions %.1f s)",
            time.monotonic() - LAUNCHED,
            connected - began,
            web_took + time.monotonic() - loading,
        )

    async def close(self) -> None:
        if self._shutting_down:
            await super().close()
            return
        self._shutting_down = True
        began = time.monotonic()
        # Stop the website first so incoming requests don't race cog unloads, then unload cogs in super().close(), and finally close the HTTP session and database pool together.
        try:
            runner = getattr(self, "web_runner", None)
            if runner is not None:
                self.web_runner = None
                try:
                    await runner.cleanup()
                except Exception:
                    log.exception("Error closing web server")
            await super().close()
        finally:
            await asyncio.gather(close_session(), self.db.close())
            log.info("Shut down cleanly in %.1f s", time.monotonic() - began)


bot = MyBot()

if __name__ == "__main__":
    if not API_TOKEN:
        sys.exit("API_TOKEN is missing. Add it to your .env file.")
    runtime.run_bot(bot, API_TOKEN)
