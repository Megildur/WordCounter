"""The website, served by aiohttp from the bot's own process.

`setup` (this package loads as a bot extension) starts it on WEB_HOST and WEB_PORT beside the bot, and `teardown` stops it. `web/pages.py` holds the public pages and the login, `web/dashboard.py` the signed-in dashboard, `web/swearjar.py` the swear jar settings, `web/analytics.py` the analytics pages, `web/rules_pages.py` the counting-rule pages, keyword rules, quick setups, count lookup and settings JSON, `web/health.py` the /health answer for an uptime monitor, and `web/core.py` the templates and middleware. Pages are Jinja templates. A server's dashboard pages (all but its analytics, which have nothing to save) also load one script of the site's own (web/static/js/dashboard.js) that saves forms without reloading the page; every form still works without it.
"""

from __future__ import annotations
import asyncio
import ipaddress
import logging
import re
from collections.abc import AsyncIterator
from aiohttp import web
from aiohttp.abc import AbstractAccessLogger
from cogs.utils import member_lookup
from cogs.utils.config import SITE_URL, WEB_HOST, WEB_PORT
from web import analytics, auth, banner, dashboard, health, pages, rules_pages, swearjar
from web.core import add_security_headers, load_templates, origin_status, site_middleware, static_file

log = logging.getLogger("web")
# How long shutdown waits for the requests being answered before it cancels them, and then again for the cancelled ones to end before it closes their connections (aiohttp gives each step this long). Twice this fits in the first stage of main.py's shutdown (CONNECTIONS_SECONDS).
WEB_SHUTDOWN_SECONDS = 0.5


class ErrorAccessLogger(AbstractAccessLogger):
    """Logs only responses with a 5xx status, so the log isn't filled by every page view. The address is written as it was sent, percent signs and all, so a line break in it can't start a line of its own."""

    def log(self, request, response, time) -> None:
        if response.status >= 500:
            self.logger.warning(
                "%s %s returned %s in %.0f ms",
                request.method,
                request.rel_url.raw_path,
                response.status,
                time * 1000,
            )


# Anything in a log line that could be an IPv4 or IPv6 address, for ipaddress to decide. The dots inside belong to it and one after it doesn't, and nothing is read twice (possessive `++`), however long the line.
MAYBE_ADDRESS = re.compile(r"[0-9A-Fa-f:]++(?:\.++[0-9A-Fa-f:]++)*+")


def _without_address(text: str) -> str:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return text
    return "[address]"


class ProbeFilter(logging.Filter):
    """Cleans up aiohttp's own server log. It drops the "Pause on PRI/Upgrade" error, so scanner requests that trigger it aren't logged as errors, and it takes every address out of its lines, whatever they say (such as "Error handling request from <address>"), because the Privacy Policy says the log doesn't record who visited."""

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        if "Pause on PRI/Upgrade" in str(error):
            return False
        # The values first, while each stands alone: an IPv6 address with a port written after it can't be told apart.
        if isinstance(record.args, tuple):
            record.args = tuple(_without_address(arg) if isinstance(arg, str) else arg for arg in record.args)
        said = record.getMessage()
        clean = MAYBE_ADDRESS.sub(lambda found: _without_address(found[0]), said)
        if clean != said:
            record.msg, record.args = clean, ()
        return True


def create_app(bot) -> web.Application:
    # count_answers is outermost, so it sees every answer as it goes out. site_middleware comes next, so the errors the guard raises become themed pages. The security headers are added as an answer is sent, whoever made it.
    app = web.Application(middlewares=[analytics.count_answers, site_middleware, dashboard.dashboard_guard])
    app.on_response_prepare.append(add_security_headers)
    app["bot"] = bot
    app.router.add_get(r"/static/{filename:.+}", static_file, name="static")
    app.router.add_routes(pages.routes)
    app.router.add_routes(dashboard.routes)
    app.router.add_routes(swearjar.routes)
    app.router.add_routes(rules_pages.routes)
    app.router.add_routes(banner.routes)
    app.router.add_routes(analytics.routes)
    health.install(app)
    app.cleanup_ctx.append(_watch_members)
    return app


async def _watch_members(app: web.Application) -> AsyncIterator[None]:
    """While the website runs, what it keeps about who is in a server is dropped as soon as Discord says it changed."""
    member_lookup.watch(app["bot"])
    yield
    member_lookup.unwatch(app["bot"])


async def setup(bot) -> None:
    # Templates are compiled up front, in a thread, so the first page isn't slow and a broken template fails at startup.
    await asyncio.to_thread(load_templates)
    server_log = logging.getLogger("aiohttp.server")
    # Matched by class name, because reloading this extension makes a new ProbeFilter class and isinstance would no longer see the filter the first load added.
    if not any(type(existing).__name__ == "ProbeFilter" for existing in server_log.filters):
        server_log.addFilter(ProbeFilter())
    # A website already running holds the port, and nothing would stop it once another took its place on the bot.
    await teardown(bot)
    runner = web.AppRunner(create_app(bot), access_log_class=ErrorAccessLogger, shutdown_timeout=WEB_SHUTDOWN_SECONDS)
    try:
        await runner.setup()
        await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    except OSError as error:
        # If the port is taken the bot keeps running without its website.
        log.error("Website couldn't start on %s:%s: %s", WEB_HOST, WEB_PORT, error)
        await runner.cleanup()
        return
    except BaseException:
        await runner.cleanup()
        raise
    bot.web_runner = runner
    log.info("Website running on %s:%s for %s", WEB_HOST, WEB_PORT, SITE_URL)
    log.info("%s", origin_status())
    for warning in (auth.client_secret_status(), auth.secret_status()):
        if warning:
            log.warning("%s", warning)


async def teardown(bot) -> None:
    runner = getattr(bot, "web_runner", None)
    if runner is not None:
        bot.web_runner = None
        await runner.cleanup()
