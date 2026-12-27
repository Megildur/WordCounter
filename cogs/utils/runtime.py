"""How the bot's process runs: the event loop it runs on, the run itself, and the TLS settings for the MySQL connections. Botzilla's Source/Utils/Runtime.py does the same jobs under the same names.

`run_bot` is what `discord.Client.run` does with `log_handler=None` (logging stays as main.py set it up), except that it runs on uvloop's event loop where uvloop is installed (Linux, unless UVLOOP=0), that a login that can't reach Discord is tried again (resilience.start_with_retry), and that SIGTERM and SIGINT stop the bot cleanly, even in the middle of a wait for the internet or the database. It never calls `uvloop.install()`, which Python 3.14 deprecates along with event loop policies; the loop is passed to `asyncio.run` as its `loop_factory`.
"""

from __future__ import annotations
import asyncio
import logging
import os
import signal
import ssl
import sys
from typing import Any
from collections.abc import Callable

from cogs.utils import resilience

log = logging.getLogger(__name__)

# The values MYSQL_SSL_MODE takes, as MySQL's own clients name them.
SSL_MODES = ("disabled", "required", "verify_ca", "verify_identity")


def loop_factory(platform: str | None = None) -> Callable[[], asyncio.AbstractEventLoop] | None:
    """uvloop's `new_event_loop` when it can be used, otherwise None, which leaves asyncio's own loop. It is never used on Windows (uvloop has no Windows build), nor when UVLOOP is 0, nor when uvloop isn't installed."""
    if (platform or sys.platform) == "win32" or os.getenv("UVLOOP", "1").strip() == "0":
        return None
    try:
        import uvloop
    except ImportError:
        return None
    return uvloop.new_event_loop


def run_bot(bot: Any, token: str) -> None:
    """Starts the bot and runs it until it is closed, on the loop `loop_factory` picks. The login is tried again while Discord can't be reached, and a wrong token ends the run (resilience.start_with_retry). Off Windows, SIGTERM (what a host sends to stop a process) and SIGINT (Ctrl+C, or a panel's stop) set `bot.stopping` and cancel the run, so a start that is waiting for the internet or the database stops at once and `async with bot` closes the bot, saving what it holds in memory instead of dying mid-write. A signal that arrives while the bot is closing already leaves that close alone, and a run that failed still raises its error. On Windows, which only development uses, Ctrl+C ends the run through KeyboardInterrupt: `async with bot` closes the bot then too, but one pressed while the bot is closing already cuts that close off, last write included, and hides the error of a run that failed."""
    factory = loop_factory()
    stop = bot.stopping = asyncio.Event()

    async def runner() -> None:
        if sys.platform != "win32":
            main = asyncio.current_task()

            def _stop() -> None:
                # Only the first signal acts, and none cancels a close that has begun (a bot that failed closes by itself), because that would cut off the final flush and the pool drain.
                if not stop.is_set():
                    stop.set()
                    if not getattr(bot, "_shutting_down", False):
                        main.cancel()

            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, _stop)
            loop.add_signal_handler(signal.SIGINT, _stop)
        async with bot:
            await resilience.start_with_retry(bot, token, stop)

    log.info("Start-up: running on %s", "uvloop" if factory is not None else "asyncio's own event loop")
    try:
        asyncio.run(runner(), loop_factory=factory)
    except KeyboardInterrupt:
        # asyncio.run has cancelled what was left, a close that was still under way included, and closed the loop.
        return
    except asyncio.CancelledError:
        # The signal's own cancel is a clean stop too; any other is a fault, and has to reach the host as one.
        if not stop.is_set():
            raise


def build_ssl_context(mode: str, ca_path: str = "") -> ssl.SSLContext | None:
    """The TLS settings for MySQL connections, from MYSQL_SSL_MODE and MYSQL_SSL_CA: None for `disabled` (or empty), so connections stay unencrypted; `required` encrypts without checking the certificate (for a self-signed one); `verify_ca` also checks it was signed by the CA (MYSQL_SSL_CA, or the system's); `verify_identity` also checks it was issued for the host name. Any other mode raises ValueError, so a typo stops the start instead of quietly connecting without TLS."""
    mode = (mode or "").strip().lower()
    if mode in ("", "disabled"):
        return None
    if mode not in SSL_MODES:
        raise ValueError(f"MYSQL_SSL_MODE must be one of {', '.join(SSL_MODES)}, not {mode!r}")
    if mode == "required":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    context = ssl.create_default_context(cafile=ca_path or None)
    context.check_hostname = mode == "verify_identity"
    context.verify_mode = ssl.CERT_REQUIRED
    return context


async def require_tls(connection: Any) -> None:
    """Raises when a connection that was meant to be encrypted isn't (its Ssl_cipher is empty). asyncmy already fails the handshake with a server that has no TLS; this checks it once at start, so a driver change that quietly fell back to plain text would stop the bot instead."""
    cursor = connection.cursor()
    try:
        await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
        row = await cursor.fetchone()
    finally:
        await cursor.close()
    cipher = row[1] if row else ""
    if isinstance(cipher, (bytes, bytearray)):
        cipher = cipher.decode()
    if not cipher:
        # RuntimeError, not ConnectionError, which would read as a network that is down and be tried again forever.
        raise RuntimeError("MYSQL_SSL_MODE asks for TLS, but the MySQL connection isn't encrypted")
    log.info("Start-up: the database connection is encrypted (%s)", cipher)
