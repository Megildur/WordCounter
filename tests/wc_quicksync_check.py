r"""Checks Quicksync.py: silence for everybody it isn't for and where WordCounter can't answer (a thread has its own permission), one server's failure not stopping the others, an answer that can't be sent or edited, two runs at once, a run beside an /owner sync or reload, and options it doesn't have.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_quicksync_check.py
"""

import asyncio
import contextlib
import logging
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import aiohttp  # noqa: E402
import discord  # noqa: E402
from discord.ext import commands  # noqa: E402

import OwnerCommands  # noqa: E402
import Quicksync  # noqa: E402
from cogs.utils import config  # noqa: E402

FAILS = []
SERVERS = [100, 200, 300]


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def http_error(kind=discord.NotFound, status=404):
    return kind(types.SimpleNamespace(status=status, reason="no"), {"code": 10008, "message": "SECRET detail"})


def texts(view):
    return " ".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


class Tree:
    """A command tree that notes each server it synced, and raises for the ones in `failing`."""

    def __init__(self, failing=()):
        self.failing, self.synced, self.gate = dict(failing), [], None

    async def sync(self, *, guild):
        if self.gate is not None:
            await self.gate.wait()
        if guild.id in self.failing:
            raise self.failing[guild.id]
        self.synced.append(guild.id)
        return []


def context(*, admin=True, timed_out=False, guild_id=100, thread=False, send=True, in_threads=True, answer=None):
    """A !wcquicksync message, with every card it was answered with, sent or edited, in `cards`."""
    cards = []

    async def edit(*, view, **kw):
        if answer == "edit":
            raise http_error()
        cards.append(texts(view))

    async def reply(*, view, **kw):
        if answer == "send":
            raise aiohttp.ServerDisconnectedError()
        cards.append(texts(view))
        return types.SimpleNamespace(edit=edit)

    channel = mock.MagicMock(spec=discord.Thread if thread else discord.TextChannel)
    channel.permissions_for = lambda me: discord.Permissions(send_messages=send, send_messages_in_threads=in_threads)
    return types.SimpleNamespace(
        author=mock.MagicMock(
            spec=discord.Member,
            guild_permissions=discord.Permissions(administrator=admin),
            is_timed_out=lambda: timed_out,
        ),
        guild=None if guild_id is None else types.SimpleNamespace(id=guild_id, me=object()),
        channel=channel,
        send=reply,
        cards=cards,
    )


@contextlib.contextmanager
def allowed(servers):
    with (
        mock.patch.object(config, "ALLOWED_GUILD_IDS", servers),
        mock.patch.object(Quicksync, "ALLOWED_GUILD_IDS", servers),
    ):
        yield


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


async def run(ctx, tree=None, cog=None, **options):
    """Runs the command. Returns its tree, the lines it logged and what escaped."""
    tree = tree or Tree()
    cog = cog or Quicksync.QuickSync(types.SimpleNamespace(tree=tree))
    lines, escaped = Lines(), None
    Quicksync.log.addHandler(lines)
    try:
        with allowed(SERVERS):
            await Quicksync.QuickSync.quicksync.callback(cog, ctx, **options)
    except Exception as error:
        escaped = error
    finally:
        Quicksync.log.removeHandler(lines)
    return tree, lines.records, escaped


async def silence():
    for who, ctx in (
        ("in a DM", context(guild_id=None)),
        ("in a server that isn't allowed", context(guild_id=999)),
        ("without Administrator", context(admin=False)),
        ("while timed out", context(timed_out=True)),
        ("where WordCounter can't send messages", context(send=False)),
        ("in a thread where it can't send messages in threads", context(thread=True, in_threads=False)),
    ):
        tree, _, escaped = await run(ctx)
        check(escaped is None and not ctx.cards and not tree.synced, f"{who} it stays quiet ({ctx.cards})")
    # A thread asks for Send Messages in Threads and not for Send Messages, a channel the other way round.
    for who, ctx in (
        ("a thread", context(thread=True, send=False)),
        ("a channel", context(in_threads=False)),
    ):
        tree, _, escaped = await run(ctx)
        check(escaped is None and tree.synced == SERVERS and len(ctx.cards) == 2, f"{who} it can write in is answered")


async def servers():
    ctx = context()
    tree, records, _ = await run(ctx)
    check(
        tree.synced == SERVERS and "Synced to 3 allowed servers" in ctx.cards[-1],
        f"every server is synced ({ctx.cards})",
    )
    check(not [r for r in records if r.levelno >= logging.WARNING], "a sync that worked logs no problem")

    ctx = context()
    tree, records, escaped = await run(ctx, Tree({100: http_error(discord.Forbidden, 403)}))
    check(
        escaped is None and tree.synced == [200, 300], f"one server's failure doesn't stop the others ({tree.synced})"
    )
    check(
        "Synced to 2 of 3 allowed servers" in ctx.cards[-1] and "error is in the log" in ctx.cards[-1],
        f"the card counts what worked ({ctx.cards[-1]})",
    )
    check("SECRET" not in " ".join(ctx.cards), "and shows nothing of the error")
    check(any("100" in r.getMessage() and r.exc_info for r in records), "the log names the server that failed")

    ctx = context()
    broken = Tree({server: http_error(discord.Forbidden, 403) for server in SERVERS})
    _, records, escaped = await run(ctx, broken)
    check(
        escaped is None and "Sync failed" in ctx.cards[-1] and "error is in the log" in ctx.cards[-1],
        f"when no server worked it says so ({ctx.cards[-1]})",
    )


async def answers():
    for answer, what in (("send", "the first card can't be sent"), ("edit", "the card was deleted meanwhile")):
        for failing in ({}, {200: RuntimeError("SECRET")}):
            tree, records, escaped = await run(context(answer=answer), Tree(failing))
            check(
                escaped is None and tree.synced == [s for s in SERVERS if s not in failing],
                f"when {what} the sync still runs{' past a failure' if failing else ''} ({escaped!r}, {tree.synced})",
            )
            check(
                any(r.levelno == logging.WARNING and "Quicksync" in r.getMessage() for r in records),
                "and the log says the answer didn't go out",
            )


async def twice():
    tree = Tree()
    tree.gate = asyncio.Event()
    cog = Quicksync.QuickSync(types.SimpleNamespace(tree=tree))
    first, second = context(), context()
    with allowed(SERVERS):
        running = asyncio.create_task(Quicksync.QuickSync.quicksync.callback(cog, first))
        while not first.cards:
            await asyncio.sleep(0)
        waiting = asyncio.create_task(Quicksync.QuickSync.quicksync.callback(cog, second))
        while not second.cards:
            await asyncio.sleep(0)
        tree.gate.set()
        await asyncio.gather(running, waiting)
    check(tree.synced == SERVERS, f"a second run while one is going syncs nothing ({tree.synced})")
    check(len(second.cards) == 1 and "still running" in second.cards[0], f"and is told so ({second.cards})")

    tree, _, _ = await run(context(), tree, cog)
    check(tree.synced == SERVERS * 2, "the next one runs again")
    tree.failing = {server: RuntimeError("no") for server in SERVERS}
    await run(context(), tree, cog)
    tree.failing = {}
    await run(context(), tree, cog)
    check(tree.synced == SERVERS * 3, "also after one that failed")


async def beside_owner_commands():
    """Quicksync and the /owner commands that sync or reload never run together, also once a reload has replaced the cog that is at work."""
    bot, gate, done = types.SimpleNamespace(tree=Tree()), asyncio.Event(), []

    async def owner(what):
        """An /owner command that works until the gate opens. Returns what it was told."""
        sent = mock.AsyncMock()
        press = types.SimpleNamespace(response=mock.AsyncMock(), followup=types.SimpleNamespace(send=sent))

        async def work(_interaction):
            done.append(what)
            await gate.wait()

        await OwnerCommands.OwnerCog(bot)._one_at_a_time(press, work)
        return texts(sent.call_args.kwargs["view"]) if sent.called else ""

    async def settle():
        for _ in range(20):
            await asyncio.sleep(0)

    reload = asyncio.create_task(owner("reload"))
    await settle()
    ctx = context()
    await run(ctx, bot.tree)
    check(
        not bot.tree.synced and "still running" in ctx.cards[-1],
        f"during an /owner reload quicksync publishes nothing and says why ({bot.tree.synced}, {ctx.cards})",
    )
    second = asyncio.create_task(owner("second"))
    await settle()
    check(done == ["reload"] and second.done(), f"nor does /owner from a cog loaded since ({done})")
    gate.set()
    told = (await asyncio.gather(reload, second))[1]
    check("still running" in told, f"which says so too ({told!r})")

    bot.tree.gate = asyncio.Event()
    syncing = asyncio.create_task(run(context(), bot.tree))
    await settle()
    told = await owner("during quicksync")
    check("still running" in told and done == ["reload"], f"during quicksync /owner changes nothing ({told!r}, {done})")
    bot.tree.gate.set()
    await syncing
    await owner("after")
    check(done == ["reload", "after"] and bot.tree.synced == SERVERS, f"and afterwards it works again ({done})")


async def options():
    ctx = context()
    tree, _, escaped = await run(ctx, extra="global")
    check(
        escaped is None and not tree.synced and len(ctx.cards) == 1 and "/owner sync" in ctx.cards[0],
        f"an option it doesn't have is answered instead of ignored ({escaped!r}, {ctx.cards})",
    )
    ctx = context(admin=False)
    await run(ctx, extra="global")
    check(not ctx.cards, "but not for somebody it isn't for")
    params = Quicksync.QuickSync.quicksync.clean_params
    check(
        list(params) == ["extra"]
        and params["extra"].kind is params["extra"].KEYWORD_ONLY
        and not params["extra"].required,
        "everything after the command's name arrives as one text, and none is needed",
    )
    check(
        isinstance(Quicksync.QuickSync.quicksync, commands.Command) and Quicksync.QuickSync.quicksync.hidden,
        "the command is hidden",
    )


async def main():
    await silence()
    await servers()
    await answers()
    await twice()
    await beside_owner_commands()
    await options()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
