"""Checks that a dropped connection or a timeout from Discord's REST API is handled where a refusal is (C-WC-3).

discord.py raises a raw OSError, aiohttp error or timeout as it is, without wrapping it in HTTPException, so a catch of HTTPException alone lets those escape. These handle them as a refusal: the error reporter itself (no nested traceback on top of the one it reports), the replies that turn away a banned user, an expired menu or a press during start-up, the stats panel (which stops its pass, as for a 429), and the dashboard's member lookup (which answers the same "try again" 503). Every widened catch uses resilience.DISCORD_REST_ERRORS or NETWORK_ERRORS.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_rest_errors_check.py
"""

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
from cogs import stats_panel as P  # noqa: E402
from cogs.utils import blacklist, expired, resilience, startup  # noqa: E402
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
    cog = P.StatsPanel.__new__(P.StatsPanel)
    cog._backoff = {}

    async def edit(**kwargs):
        raise aiohttp.ServerDisconnectedError()

    channel = SimpleNamespace(id=2, get_partial_message=lambda message_id: SimpleNamespace(edit=edit))
    cog.bot = SimpleNamespace(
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
    for error in NETWORK:

        async def fetch_member(user_id, error=error):
            raise error

        guild = SimpleNamespace(id=1, chunked=False, get_member=lambda uid: None, fetch_member=fetch_member)
        dashboard._asked.clear()
        try:
            with mock.patch.object(dashboard.log, "warning"):
                await dashboard.find_member(guild, 9)
            raised = None
        except BaseException as caught:
            raised = caught
        check(
            isinstance(raised, web.HTTPServiceUnavailable),
            f"the dashboard's member lookup answers 503 for {type(error).__name__} ({type(raised).__name__})",
        )


def widened():
    expected = {
        "Errors.py": 1,
        "Server_log.py": 1,
        "cogs/utils/components.py": 2,
        "cogs/utils/blacklist.py": 1,
        "cogs/utils/expired.py": 1,
        "cogs/utils/startup.py": 1,
        "cogs/swear_jar.py": 4,
        "cogs/stats_panel.py": 1,
        "cogs/analyze_chat.py": 4,
    }
    wrong = {}
    for name, count in expected.items():
        text = open(name, encoding="utf-8").read()
        found = text.count("DISCORD_REST_ERRORS)") + text.count("except DISCORD_REST_ERRORS")
        if found < count:
            wrong[name] = found
    check(not wrong, f"each of those Discord calls catches DISCORD_REST_ERRORS ({wrong or 'all'})")


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    await reporter()
    await gates()
    await stats_panel()
    await dashboard_lookup()
    widened()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
