"""Checks Server_log.py from the event to the file and the webhook: the log file and its thread open when the cog loads and not before, a join and a leave each write one line with the server and its owner and post one card without either ID, a card reads well whatever the server is called, an owner who can't be looked up is "Unknown", and unloading takes everything off again.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_server_log_check.py
"""

import asyncio
import logging
import os
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.getcwd())

import discord  # noqa: E402

import Server_log  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def said(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def server(name="Kaiju Club", owner="dee"):
    member = types.SimpleNamespace(id=1, bot=False)
    who = mock.MagicMock(global_name="Dee", __str__=lambda self: owner) if owner else None
    return types.SimpleNamespace(
        id=424242, name=name, icon=None, members=[member], member_count=1, owner=who, owner_id=777777
    )


def bot(servers=3, fetch_user=None):
    return types.SimpleNamespace(
        guilds=list(range(servers)), blacklisted=set(), get_user=lambda uid: None, fetch_user=fetch_user
    )


async def opened_on_load(folder):
    others = threading.enumerate()
    opened = []

    def handler(name):
        opened.append(name)
        return logging.FileHandler(Path(folder) / name, encoding="utf-8")

    with mock.patch.object(Server_log, "daily_log_handler", handler):
        cog = Server_log.ServerJoinLogger(bot())
        check(not opened and threading.enumerate() == others, "building the cog opens no file and starts no thread")
        await cog.cog_unload()
        check(True, "one that never loaded can be taken down")
        await cog.cog_load()
        writers = [thread for thread in threading.enumerate() if thread not in others]
        check(opened == ["bot_server_joins.log"] and len(writers) == 1, "loading it does")
        logger = logging.getLogger("bot_server_joins")
        check(len(logger.handlers) == 1 and not logger.propagate, "its lines go to its own file only")
        await cog.cog_unload()
        check(not logger.handlers and not writers[0].is_alive(), "unloading takes both off again")


async def events(folder):
    path = Path(folder) / "events.log"
    posted = []

    async def send(**said_with):
        posted.append(said_with)

    with (
        mock.patch.object(Server_log, "daily_log_handler", lambda name: logging.FileHandler(path, encoding="utf-8")),
        mock.patch.object(Server_log, "WEBHOOK_URL", "https://discord.com/api/webhooks/1/made-up"),
        mock.patch.object(Server_log, "get_session", object),
        mock.patch.object(discord.Webhook, "from_url", lambda *a, **k: types.SimpleNamespace(send=send)),
    ):
        cog = Server_log.ServerJoinLogger(bot())
        await cog.cog_load()
        await cog.on_guild_join(server())
        await cog.on_guild_remove(server())
        await cog.cog_unload()
    lines = [line.split(" - ", 1)[1] for line in path.read_text("utf-8").splitlines()]
    check(
        lines
        == [
            "Guild join: Kaiju Club (424242), owner dee (777777)",
            "Guild remove: Kaiju Club (424242), owner dee (777777)",
        ],
        f"a join and a leave each write one line, with the owner in both ({lines})",
    )
    cards = [said(card["view"]) for card in posted]
    check(
        len(cards) == 2 and "Joined server" in cards[0] and "Left server" in cards[1],
        f"and each posts one card ({len(cards)})",
    )
    check(
        all("Kaiju Club" in card and "Dee" in card for card in cards)
        and not any(number in card for card in cards for number in ("424242", "777777")),
        "with the names, and without the IDs, which the Privacy Policy says aren't shown there",
    )


async def owners():
    async def refused(user_id):
        raise TimeoutError

    check(await Server_log.owner_display_name(bot(fetch_user=refused), server(owner=None)) == "Unknown", "no owner")
    nobody = types.SimpleNamespace(owner=None, owner_id=None)
    check(await Server_log.owner_display_name(bot(), nobody) == "Unknown", "and one Discord doesn't name")


def cards():
    text = said(Server_log.guild_log_view(bot(servers=1), server("  My Server "), "Dee", joined=True))
    check("**My Server**" in text, f"spaces around a name don't break the bold ({text!r})")
    check("Now in 1 server" in text and "1 servers" not in text, "one server is one server")
    text = said(Server_log.guild_log_view(bot(servers=1234), server("\u200b "), "Dee", joined=False))
    check("**Unnamed server**" in text and "Now in 1,234 servers" in text, f"a blank name is said to be one ({text!r})")


async def main():
    with tempfile.TemporaryDirectory() as folder:
        for part in (opened_on_load, events):
            try:
                await part(folder)
            except Exception as error:
                check(False, f"{part.__name__} ran to its end ({error!r})")
            for handler in list(logging.getLogger("bot_server_joins").handlers):
                logging.getLogger("bot_server_joins").removeHandler(handler)
    await owners()
    cards()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
