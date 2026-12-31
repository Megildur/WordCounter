"""Checks that a dropped connection or a timeout from Discord's REST API is handled where a refusal is (C-WC-3).

discord.py raises a raw OSError, aiohttp error or timeout as it is, without wrapping it in HTTPException, so a catch of HTTPException alone lets those escape. These handle them as a refusal: the error reporter itself (no nested traceback on top of the one it reports), the replies that turn away a banned user, an expired menu or a press during start-up, the stats panel (which stops its pass, as for a 429), the join and leave notices, the dashboard's member lookup (which answers the same "try again" 503), and the /owner commands' look-ups and results (tests/wc_owner_data_check.py and tests/wc_owner_parity_check.py run those). Every widened catch uses resilience.DISCORD_REST_ERRORS or NETWORK_ERRORS.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_rest_errors_check.py
"""

import ast
import asyncio
import errno
import logging
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp import web  # noqa: E402

import Errors  # noqa: E402
import Server_log  # noqa: E402
from cogs import stats_panel as P  # noqa: E402
from cogs.utils import blacklist, expired, member_lookup, resilience, startup  # noqa: E402
from web import dashboard  # noqa: E402

FAILS = []
NETWORK = (aiohttp.ServerDisconnectedError(), ConnectionResetError(errno.ECONNRESET, "reset"), TimeoutError())


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def interaction(error, done=False):
    async def fail(*a, **k):
        raise error

    async def is_owner(user):
        return False

    return SimpleNamespace(
        command=None,
        data={"name": "stats"},
        guild=None,
        guild_id=None,
        channel=None,
        channel_id=5,
        type=discord.InteractionType.application_command,
        user=SimpleNamespace(id=7, timed_out_until=None, is_timed_out=lambda: False),
        permissions=SimpleNamespace(administrator=False),
        client=SimpleNamespace(is_owner=is_owner),
        response=SimpleNamespace(is_done=lambda: done, send_message=fail, autocomplete=fail),
        followup=SimpleNamespace(send=fail),
        delete_original_response=fail,
    )


async def reporter():
    for error in NETWORK:
        for done in (False, True):
            try:
                with mock.patch.object(Errors.log, "error"), mock.patch.object(Errors.log, "warning") as warned:
                    await Errors.handle_interaction_error(interaction(error, done), KeyError("the command's own bug"))
                escaped = None
            except BaseException as caught:
                escaped = caught
            check(
                escaped is None and warned.called,
                f"the error reporter survives {type(error).__name__} while showing the error ({'follow-up' if done else 'first reply'}) and logs one warning",
            )


async def gates():
    for name, call in (
        ("a banned user's reply", lambda i: blacklist._refuse(i, "user")),
        ("an expired menu's reply", expired._answer),
        ("a press during start-up", startup._answer),
    ):
        for error in NETWORK:
            try:
                await call(interaction(error))
                escaped = None
            except BaseException as caught:
                escaped = caught
            check(escaped is None, f"{name} survives {type(error).__name__}")


async def stats_panel():
    resilience._trackers.clear()
    cog = P.StatsPanel(None)

    async def edit(**kwargs):
        raise aiohttp.ServerDisconnectedError()

    channel = SimpleNamespace(id=2, get_partial_message=lambda message_id: SimpleNamespace(edit=edit))
    cog.bot = SimpleNamespace(
        blacklisted=set(),
        get_guild=lambda gid: SimpleNamespace(id=1, unavailable=False),
        get_channel=lambda cid: channel,
        is_ready=lambda: True,
    )
    figures = (
        P.Figures(*([0] * len(P.Figures.__dataclass_fields__)))
        if hasattr(P.Figures, "__dataclass_fields__")
        else SimpleNamespace()
    )
    with (
        mock.patch.object(P, "panel_view", lambda *a: None),
        mock.patch.object(P.cards, "picture_file", lambda *a: None),
    ):
        try:
            outcome = await cog.refresh((1, 2, 3), figures, b"")
        except BaseException as caught:
            outcome = caught
    check(
        outcome is False and resilience.tracker("network").offline,
        f"a panel update that can't reach Discord stops the pass instead of raising, counted on the network's outage ({outcome!r})",
    )


async def dashboard_lookup():
    # A RuntimeError is discord.py's HTTP session while it is closed: before the login, between two tries of it, and as the bot stops.
    for error in (*NETWORK, RuntimeError("Session is closed")):

        async def fetch_member(user_id, error=error):
            raise error

        guild = SimpleNamespace(id=1, chunked=False, get_member=lambda uid: None, fetch_member=fetch_member)
        member_lookup.forget()
        try:
            with mock.patch.object(member_lookup.log, "warning"):
                await dashboard.find_member(guild, 9)
            raised = None
        except BaseException as caught:
            raised = caught
        check(
            isinstance(raised, web.HTTPServiceUnavailable),
            f"the dashboard's member lookup answers 503 for {type(error).__name__} ({type(raised).__name__})",
        )


async def join_notice():
    """A notice that can't be posted: an outage is counted, anything else is one warning in the main log, and no line holds the webhook's address."""
    address = "https://discord.com/api/webhooks/1551875701748277299/" + "made-up-token_" * 5
    refused = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10015, "message": "Unknown"})
    timed_out = aiohttp.ConnectionTimeoutError(f"Connection timeout to host {address}")
    cases = [(error, True) for error in (*NETWORK, timed_out)]
    cases += [(refused, False), (aiohttp.InvalidURL(address), False), (None, False)]
    for error, outage in cases:
        lines = []
        keep = SimpleNamespace(level=0, handle=lambda record, lines=lines: lines.append(record.getMessage()))
        cog = SimpleNamespace(logger=mock.Mock())
        post = mock.AsyncMock(side_effect=error)
        # Without an error of its own, the case is a setting that isn't a webhook's address, which from_url refuses.
        webhook = mock.Mock(return_value=SimpleNamespace(send=post)) if error else discord.Webhook.from_url
        with (
            mock.patch.object(Server_log, "WEBHOOK_URL", address if error else "https://example.com/made-up-token_"),
            mock.patch.object(Server_log, "get_session", object),
            mock.patch.object(discord.Webhook, "from_url", webhook),
            mock.patch.dict(resilience._trackers, clear=True),
            mock.patch.object(logging.getLogger(), "handlers", [keep]),
        ):
            logging.getLogger().setLevel(logging.INFO)
            try:
                await Server_log.ServerJoinLogger.send_webhook_message(cog, None)
                await Server_log.ServerJoinLogger.send_webhook_message(cog, None)
                escaped = None
            except Exception as caught:
                escaped = caught
            counted = resilience.tracker("network").failures
            logging.getLogger().setLevel(logging.CRITICAL)
        name = type(error).__name__ if error else "an address that isn't a webhook's"
        check(escaped is None and not cog.logger.error.called, f"a notice survives {name} ({escaped!r})")
        check(
            (counted, len(lines)) == ((2, 1) if outage else (0, 2)),
            f"which is {'counted on the outage' if outage else 'a warning each time'} ({counted}, {len(lines)})",
        )
        check("made-up-token_" not in str(lines), "and no line holds the webhook's address")


def widened():
    expected = {
        "Errors.py": 2,
        "OwnerCommands.py": 5,
        "Server_log.py": 2,
        "cogs/utils/components.py": 2,
        "cogs/utils/blacklist.py": 1,
        "cogs/utils/expired.py": 1,
        "cogs/utils/startup.py": 1,
        "cogs/swear_jar.py": 4,
        "cogs/help.py": 2,
        "cogs/stats_panel.py": 4,
        "cogs/analyze_chat.py": 4,
    }
    wrong = {}
    for name, count in expected.items():
        with open(name, encoding="utf-8") as file:
            nodes = list(ast.walk(ast.parse(file.read())))
        caught = [ast.unparse(node.type) for node in nodes if isinstance(node, ast.ExceptHandler) and node.type]
        caught += [
            ast.unparse(node) for node in nodes if isinstance(node, ast.Call) and "suppress" in ast.dump(node.func)
        ]
        found = sum("DISCORD_REST_ERRORS" in types for types in caught)
        if found < count:
            wrong[name] = found
        if name == "cogs/swear_jar.py":
            narrow = [types for types in caught if "HTTPException" in types]
            check(
                not narrow,
                f"the swear jar never catches HTTPException alone, which lets a lost connection escape ({narrow})",
            )
    check(not wrong, f"each of those Discord calls catches DISCORD_REST_ERRORS ({wrong or 'all'})")


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    await reporter()
    await gates()
    await stats_panel()
    await dashboard_lookup()
    await join_notice()
    widened()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
