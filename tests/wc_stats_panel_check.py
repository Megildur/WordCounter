r"""Checks the live stats panel (`cogs/stats_panel.py`) and where it is stored (`cogs/utils/stats_panel_store.py`), on the real database methods over SQLite and a stand-in Discord that keeps each channel's messages.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_stats_panel_check.py
"""

import asyncio
import dataclasses
import logging
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import aiohttp  # noqa: E402
import discord  # noqa: E402

# Imported before the cogs, because it sets the owner servers that /owner needs to register.
from wc_docs_contract_check import load_bot  # noqa: E402, I001

from cogs import stats_panel as P  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from web import pages  # noqa: E402

FAILS = []
G, OTHER = 700000000000000001, 700000000000000002
OLD_MESSAGE = 900000000000000000


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def refusal(status, code=0, headers=None):
    """What discord.py raises for this answer from Discord."""
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    response = SimpleNamespace(status=status, reason="x", headers=headers or {})
    return kind(response, {"code": code, "message": "refused"})


UNKNOWN_CHANNEL, UNKNOWN_MESSAGE = 10003, 10008


class Room:
    """A text channel with the messages in it, by ID. `fails` holds the error the next "edit", "send" or "delete" raises, until it is taken out, and `asked` what Discord was asked to do."""

    def __init__(self, channel_id, guild):
        self.id, self.guild, self.mention = channel_id, guild, f"<#{channel_id}>"
        self.permissions = discord.Permissions.all()
        self.messages, self.fails, self.asked = {}, {}, []

    def permissions_for(self, member):
        if member is None:
            raise AttributeError("'NoneType' object has no attribute 'id'")
        return self.permissions

    def _ask(self, what, options=None):
        self.asked.append((what, options))
        if what in self.fails:
            raise self.fails[what]

    async def send(self, **options):
        self._ask("send", options)
        Room.newest += 1
        self.messages[Room.newest] = options
        return SimpleNamespace(id=Room.newest)

    def get_partial_message(self, message_id):
        async def edit(**options):
            self._ask("edit", options)
            if message_id not in self.messages:
                raise refusal(404, UNKNOWN_MESSAGE)
            self.messages[message_id] = {**self.messages[message_id], **options}

        async def delete():
            self._ask("delete")
            if self.messages.pop(message_id, None) is None:
                raise refusal(404, UNKNOWN_MESSAGE)

        return SimpleNamespace(edit=edit, delete=delete)

    def count(self, what):
        return sum(asked == what for asked, _ in self.asked)


Room.newest = OLD_MESSAGE


class World:
    """A database, servers with two channels each (`rooms`) and the cog that keeps their panels, without its loop."""

    def __init__(self, *guild_ids):
        resilience._trackers.clear()
        self.db, self.conn = make_db()
        self.guilds, self.rooms = {}, {}
        for guild_id in guild_ids or (G,):
            guild = SimpleNamespace(id=guild_id, me=object(), unavailable=False)
            guild.get_channel = self.rooms.get
            self.guilds[guild_id] = guild
            for channel_id in (guild_id * 10 + 1, guild_id * 10 + 2):
                self.rooms[channel_id] = Room(channel_id, guild)
        self.ready = True
        self.bot = SimpleNamespace(
            db=self.db,
            blacklisted=set(),
            guilds=list(self.guilds.values()),
            latency=0.05,
            get_guild=self.guilds.get,
            get_channel=self.rooms.get,
            is_ready=lambda: self.ready,
        )
        with mock.patch.object(P.tasks.Loop, "start"):
            self.cog = P.StatsPanel(self.bot)
        self.figures = P.Figures(1, 2, True, 3, 4, 5, 50, None)
        self.cog._draw = mock.AsyncMock(side_effect=lambda: (self.figures, b"png"))

    def room(self, guild_id=G, number=1):
        return self.rooms[guild_id * 10 + number]

    def panel(self, guild_id=G, number=1):
        """Saves a panel that is posted in one of the server's channels, and returns it."""
        room = self.room(guild_id, number)
        Room.newest += 1
        room.messages[Room.newest] = {}
        self.conn.execute(
            "INSERT INTO stats_panels (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (guild_id, room.id, Room.newest),
        )
        self.conn.commit()
        return (guild_id, room.id, Room.newest)

    def saved(self):
        return self.conn.execute(
            "SELECT guild_id, channel_id, message_id FROM stats_panels ORDER BY guild_id"
        ).fetchall()

    async def refresh(self, panel):
        return await self.cog.refresh(panel, self.figures, b"png")

    async def ask(self, room=None, remove=False, guild_id=G):
        """/owner stats_panel. Returns the text of every private answer it gave."""
        answers = []

        async def answer(*, view, **options):
            answers.append("\n".join(item.content for item in view.walk_children() if hasattr(item, "content")))

        press = SimpleNamespace(
            guild=self.guilds[guild_id],
            guild_id=guild_id,
            response=SimpleNamespace(defer=mock.AsyncMock(), send_message=answer, is_done=lambda: True),
            followup=SimpleNamespace(send=answer),
        )
        await self.cog.owner_panel(press, room, remove)
        return "\n".join(answers)


async def turns(count=20):
    for _ in range(count):
        await asyncio.sleep(0)


async def the_store():
    """Every write of the panel's row takes turns with the server's other writes and with its deletion, and saving a reposted panel says whether there still was one."""
    world = World()
    db, room = world.db, world.room()
    guild_id, channel_id, message_id = world.panel()
    writes = (
        ("a new place", lambda: db.save_stats_panel(G, channel_id, 5), [(G, channel_id, 5)]),
        ("a new message", lambda: db.set_stats_panel_message(G, channel_id, 6), [(G, channel_id, 6)]),
        ("a deleted channel", lambda: db.delete_stats_panel_channel(G, channel_id), []),
        ("a panel's end", lambda: db.delete_stats_panel(G), []),
    )
    for name, write, after in writes:
        db_before = [(G, channel_id, message_id)]
        world.conn.execute("DELETE FROM stats_panels")
        world.conn.execute("INSERT INTO stats_panels (guild_id, channel_id, message_id) VALUES (?, ?, ?)", db_before[0])
        world.conn.commit()
        async with db._guild_lock(G):
            task = asyncio.create_task(write())
            await turns()
            waited = not task.done() and world.saved() == db_before
        await asyncio.wait([task])
        error = task.exception()
        check(
            waited and error is None and world.saved() == after,
            f"{name} waits for the server's lock before it is written ({waited}, {error!r}, {world.saved()})",
        )

    panel = world.panel()
    kept = await db.set_stats_panel_message(G, room.id, 7)
    moved = await db.set_stats_panel_message(G, room.id + 1, 8)
    await db.delete_stats_panel_channel(G, room.id + 1)
    check(
        (kept, moved) == (True, False) and world.saved() == [(G, room.id, 7)],
        f"a new message is saved only for the channel the panel is in, and it says so ({kept}, {moved}, {world.saved()})",
    )
    await db.delete_stats_panel(panel[0])
    gone = await db.set_stats_panel_message(G, room.id, 9)
    check(
        gone is False and world.saved() == [], f"one whose panel is gone isn't brought back ({gone}, {world.saved()})"
    )


async def deleted_meanwhile():
    """A panel whose row goes while it is posted leaves no message behind that nobody updates, and no row either."""
    world = World()
    panel, room = world.panel(), world.room()
    room.messages.clear()
    send = room.send

    async def deleted_first(**options):
        await world.db.delete_by_id(G, "server")
        return await send(**options)

    room.send = deleted_first
    went_on = await world.refresh(panel)
    check(
        went_on and room.count("send") == 1 and not room.messages and world.saved() == [],
        f"a panel posted again after its row was deleted is taken down ({room.messages}, {world.saved()})",
    )

    # The server's data is deleted while /owner stats_panel posts there, before and after the row is saved.
    for moment in ("before", "after"):
        world = World()
        room = world.room()
        save = world.db.save_stats_panel

        async def saving(*place, moment=moment, world=world, save=save):
            async def delete():
                await world.cog.forget_target(G, "server")
                await world.db.delete_by_id(G, "server")
                await world.cog.forget_target(G, "server")

            if moment == "before":
                await delete()
            await save(*place)
            if moment == "after":
                await delete()

        world.db.save_stats_panel = saving
        said = await world.ask(room)
        check(
            not room.messages and world.saved() == [] and "is live" not in said,
            f"a panel posted while its server's data is deleted ({moment} the save) goes too ({room.messages}, {world.saved()}, {said!r})",
        )
    world.db.save_stats_panel = save
    said = await world.ask(room)
    check(
        len(room.messages) == 1 and len(world.saved()) == 1 and "is live" in said,
        f"and the next one is posted as usual ({said!r})",
    )


async def deleted_channels():
    """Only a message that is gone is posted again. A channel that is gone takes its panel's row along, unless what the bot knows of the server can't be trusted right now."""
    for moment in ("edit", "send"):
        for label, ready, unavailable, gone in (
            ("while connected", True, False, True),
            ("while reconnecting", False, False, False),
            ("in a server Discord has unavailable", True, True, False),
        ):
            world = World()
            panel, room = world.panel(), world.room()
            world.ready, world.guilds[G].unavailable = ready, unavailable
            if moment == "send":
                room.messages.clear()
            room.fails[moment] = refusal(404, UNKNOWN_CHANNEL)
            went_on = await world.refresh(panel)
            sends, saved, waits = room.count("send"), world.saved(), world.cog._backoff.waits
            check(
                went_on
                and sends == (moment == "send")
                and saved == ([] if gone else [panel])
                and bool(waits) == (not gone),
                f"Unknown Channel to the {moment} {label}: the row {'goes' if gone else 'stays and waits'} ({went_on}, {sends} sent, {saved}, {waits})",
            )

    world = World()
    panel, room = world.panel(), world.room()
    room.fails["edit"] = refusal(404)
    went_on = await world.refresh(panel)
    check(
        went_on and not room.count("send") and world.saved() == [panel] and G in world.cog._backoff.waits,
        f"another 404 posts nothing and deletes nothing, and the panel waits ({room.asked}, {world.saved()})",
    )


async def discord_down():
    """While Discord doesn't answer, one panel is asked for and the pass ends. Its own wait is respected, and the first thing that works ends the outage."""
    third = 700000000000000003
    now = [1000.0]
    with mock.patch.object(resilience, "clock", lambda: now[0]):
        for status in (500, 503):
            for moment in ("edit", "send"):
                world = World(G, OTHER, third)
                for guild_id in (G, OTHER, third):
                    world.panel(guild_id)
                    room = world.room(guild_id)
                    if moment == "send":
                        room.messages.clear()
                    room.fails[moment] = refusal(status)
                await P.StatsPanel.updates.coro(world.cog)
                tried = [guild_id for guild_id in (G, OTHER, third) if world.room(guild_id).asked]
                down = resilience.tracker("network")
                check(
                    tried == [G] and down.offline and down.failures == 1 and list(world.cog._backoff.waits) == [G],
                    f"a {status} to the {moment} ends the pass and counts as one outage ({len(tried)} tried, {down.failures} counted)",
                )
                for guild_id in (G, OTHER, third):
                    world.room(guild_id).fails.clear()
                await P.StatsPanel.updates.coro(world.cog)
                check(
                    not down.offline and len(world.cog._backoff.waits) == 1,
                    f"and the next panel that is updated after a failed {moment} ends it ({down.offline})",
                )

        for asked, waited in (("3600", 3600), ("5", P.RATE_LIMITED_WAIT), (None, P.RATE_LIMITED_WAIT), ("soon", 1800)):
            for moment in ("edit", "send"):
                world = World()
                panel, room = world.panel(), world.room()
                if moment == "send":
                    room.messages.clear()
                room.fails[moment] = refusal(429, headers={"Retry-After": asked} if asked else {})
                went_on = await world.refresh(panel)
                until = world.cog._backoff.waits[G][0] - now[0]
                check(
                    not went_on and until == waited,
                    f"a 429 to the {moment} with Retry-After {asked} ends the pass and waits {waited} s ({went_on}, {until})",
                )

        world = World()
        down = resilience.tracker("database")
        down.record_failure(OSError("gone"))
        with (
            mock.patch.object(P.people, "unique_users", lambda bot: (0, True)),
            mock.patch.object(P, "slash_commands", lambda bot: 0),
        ):
            figures = await world.cog.figures()
        check(figures.words == 0 and not down.offline, f"totals that can be read end the database's outage ({figures})")
    resilience._trackers.clear()


async def quiet_refusals():
    """A refusal that lasts, such as a missing permission, is one line at each try, without a traceback."""
    for moment in ("edit", "send"):
        world = World()
        panel, room = world.panel(), world.room()
        if moment == "send":
            room.messages.clear()
        room.fails[moment] = refusal(403, 50013)
        with mock.patch.object(P.log, "warning") as logged:
            await world.refresh(panel)
        lines = [call.args[0] % call.args[1:] for call in logged.call_args_list]
        check(
            len(lines) == 1
            and "50013" in lines[0]
            and str(room.id) in lines[0]
            and not logged.call_args.kwargs.get("exc_info"),
            f"a refused {moment} is logged on one line ({lines}, {logged.call_args and logged.call_args.kwargs})",
        )


async def the_command_says_why():
    """/owner stats_panel blames what failed: Discord, the channel, or the database, and never raises."""
    world = World()
    world.guilds[G].me = None
    said = await world.ask(world.room())
    check(
        "isn't ready" in said and not world.room().asked and world.saved() == [],
        f"a server whose own member isn't in memory yet is told so ({said!r})",
    )

    for error, words in (
        (TimeoutError(), "Discord didn't answer"),
        (aiohttp.ServerDisconnectedError(), "Discord didn't answer"),
        (refusal(503), "Discord didn't answer"),
        (refusal(429), "Discord didn't answer"),
        (refusal(403, 50013), "Discord didn't accept"),
        (refusal(404, UNKNOWN_CHANNEL), "was deleted"),
    ):
        world = World()
        world.room().fails["send"] = error
        said = await world.ask(world.room())
        check(
            words in said and "atabase" not in said and world.saved() == [],
            f"a post that fails with {resilience.describe(error)} says {words!r} ({said!r})",
        )

    world = World()
    with mock.patch.object(world.db, "stats_panel", mock.AsyncMock(side_effect=OSError("gone"))):
        said = await world.ask(world.room())
    check("database didn't answer" in said, f"a database that doesn't answer is named ({said!r})")

    world, sends = World(), []

    async def lost(**options):
        sends.append(options)
        raise TimeoutError

    press = SimpleNamespace(
        guild=world.guilds[G],
        response=SimpleNamespace(defer=mock.AsyncMock()),
        followup=SimpleNamespace(send=lost),
        type=discord.InteractionType.application_command,
    )
    press.response.is_done = lambda: True
    await world.cog.owner_panel(press, world.room(), False)
    check(
        len(sends) == 1 and len(world.saved()) == 1 and len(world.room().messages) == 1,
        f"an answer Discord doesn't take leaves the posted panel alone and isn't followed by another ({len(sends)} tried)",
    )


async def starts_and_stops():
    """The loop starts with the cog's loading and not before, a removal ends the server's wait, and a post that is cut off leaves no message."""
    cog = P.StatsPanel(SimpleNamespace(wait_until_ready=asyncio.Event().wait))
    before = cog.updates.is_running()
    cog.updates.cancel()
    await turns()
    cog = P.StatsPanel(SimpleNamespace(wait_until_ready=asyncio.Event().wait))
    await cog.cog_load()
    during = cog.updates.is_running()
    await cog.cog_unload()
    check(
        (before, during, cog.updates.is_running()) == (False, True, False),
        f"the loop runs from loading to unloading ({before}, {during}, {cog.updates.is_running()})",
    )

    world = World()
    world.panel()
    world.cog._backoff.fail(G)
    said = await world.ask(remove=True)
    check("removed" in said and not world.cog._backoff.waits, f"a removed panel takes its wait along ({said!r})")

    for how, method in (("a pass", "set_stats_panel_message"), ("the command", "save_stats_panel")):
        world = World()
        panel, room = world.panel(), world.room()
        room.messages.clear()
        saving = asyncio.Event()

        async def never(*_, saving=saving):
            saving.set()
            await asyncio.Event().wait()

        with mock.patch.object(world.db, method, never):
            task = asyncio.create_task(world.refresh(panel) if how == "a pass" else world.ask(room))
            await asyncio.wait_for(saving.wait(), 5)
            posted = len(room.messages)
            task.cancel()
            await asyncio.wait([task])
        check(
            posted == 1 and task.cancelled() and not room.messages,
            f"{how} that is cut off before its post is saved takes the post down ({posted}, {room.messages})",
        )


async def side_by_side():
    """A pass leaves a panel alone that was posted since it began, because that one's numbers are newer. A slow post holds up its own server and no other."""
    world = World()
    world.panel()
    old, new = world.room(), world.room(number=2)
    older, newer = P.Figures(10, 2, True, 3, 4, 5, 50, None), P.Figures(11, 2, True, 3, 4, 5, 50, None)
    drawing, go_on = asyncio.Event(), asyncio.Event()

    async def draw():
        if drawing.is_set():
            return newer, b"newer"
        drawing.set()
        await go_on.wait()
        return older, b"older"

    world.cog._draw = draw
    updating = asyncio.create_task(P.StatsPanel.updates.coro(world.cog))
    await asyncio.wait_for(drawing.wait(), 5)
    said = await world.ask(new)
    go_on.set()
    await asyncio.wait_for(updating, 5)
    check(
        "Moved to" in said and new.count("send") == 1 and not new.count("edit") and not old.count("edit"),
        f"a panel moved while a pass draws keeps its newer numbers ({[what for what, _ in new.asked]}, {[what for what, _ in old.asked]})",
    )

    # The move comes between the read of the panels and its answer.
    world = World()
    world.panel()
    read, moved = world.db.stats_panels, []

    async def slow_read():
        rows = await read()
        if not moved:
            moved.append(asyncio.create_task(world.ask(world.room(number=2))))
            await turns(200)
        return rows

    world.db.stats_panels = slow_read
    await asyncio.wait_for(P.StatsPanel.updates.coro(world.cog), 5)
    await moved[0]
    check(
        not world.room().messages and len(world.room(number=2).messages) == 1 and len(world.saved()) == 1,
        f"and one moved while the panels are read isn't posted in its old channel again ({world.room().messages}, {world.saved()})",
    )

    world = World(G, OTHER)
    slow, other = world.room(), world.room(OTHER)
    world.panel(OTHER)
    send, sending, go_on = slow.send, asyncio.Event(), asyncio.Event()

    async def slow_send(**options):
        sending.set()
        await go_on.wait()
        return await send(**options)

    slow.send = slow_send
    posting = asyncio.create_task(world.ask(slow))
    await asyncio.wait_for(sending.wait(), 5)

    async def meanwhile():
        await P.StatsPanel.updates.coro(world.cog)
        said = await world.ask(guild_id=OTHER)
        await world.cog.on_guild_channel_delete(other)
        return said

    try:
        said = await asyncio.wait_for(meanwhile(), 1)
    except TimeoutError:
        said = "still waiting"
    check(
        "It's in" in said and other.count("edit") == 1 and world.saved() == [],
        f"while a post in one server waits for Discord, another's panel is updated, looked up and forgotten ({said!r}, {world.saved()})",
    )
    deleting = asyncio.create_task(world.cog.on_guild_channel_delete(slow))
    await turns()
    waited = not deleting.done()
    go_on.set()
    await asyncio.gather(posting, deleting)
    check(
        waited and world.saved() == [],
        f"a channel deleted while its own panel is posted there leaves no row behind ({waited}, {world.saved()})",
    )


async def other_servers_cost_nothing():
    """Channels deleted and servers left where no panel is don't reach the database, once the panels have been read."""
    world = World(G, OTHER)
    cog, writes = world.cog, []
    real_write = world.db._write

    async def counted(batches, **options):
        writes.append(options.get("guild"))
        return await real_write(batches, **options)

    world.db._write = counted
    await cog.on_guild_channel_delete(world.room(OTHER))
    await cog.on_guild_remove(world.guilds[OTHER])
    check(writes == [OTHER, OTHER], f"before the panels are known, the database is asked to be sure ({writes})")

    world.panel(G)
    await P.StatsPanel.updates.coro(cog)
    writes.clear()
    await cog.on_guild_channel_delete(world.room(OTHER))
    await cog.on_guild_channel_delete(world.room(G, 2))
    await cog.on_guild_remove(world.guilds[OTHER])
    check(writes == [] and len(world.saved()) == 1, f"after that, only where a panel is ({writes}, {world.saved()})")
    await cog.on_guild_channel_delete(world.room(G))
    check(
        writes == [G] and world.saved() == [], f"a panel's own channel still takes it along ({writes}, {world.saved()})"
    )

    for name, event in (
        ("channel's deletion", lambda: cog.on_guild_channel_delete(world.room(OTHER, 2))),
        ("server's removal", lambda: cog.on_guild_remove(world.guilds[OTHER])),
    ):
        await world.ask(world.room(OTHER), guild_id=OTHER)
        await world.ask(world.room(OTHER, 2), guild_id=OTHER)
        posted = [panel[:2] for panel in world.saved()]
        await event()
        check(
            posted == [(OTHER, world.room(OTHER, 2).id)] and world.saved() == [],
            f"a panel posted or moved by the command goes with its {name} ({posted}, {world.saved()})",
        )

    # Posted while a pass is reading the panels, which then doesn't have it.
    world = World(G, OTHER)
    world.panel(G)
    read = world.db.stats_panels

    async def posted_meanwhile():
        panels = await read()
        await world.ask(world.room(OTHER), guild_id=OTHER)
        return panels

    world.db.stats_panels = posted_meanwhile
    await P.StatsPanel.updates.coro(world.cog)
    await world.cog.on_guild_channel_delete(world.room(OTHER))
    check(
        [panel[0] for panel in world.saved()] == [G],
        f"so does one posted while the panels were being read ({world.saved()})",
    )


async def same_card_once():
    """The card is drawn, and uploaded to a message, only when a number on it changed. The text is new every time."""
    world = World()
    cog, drawn = world.cog, []
    del cog._draw

    def draw(tiles):
        drawn.append(tiles)
        return f"card {len(drawn)}".encode()

    cog.figures = mock.AsyncMock(side_effect=lambda: world.figures)
    world.panel()
    room = world.room()

    async def passes():
        """Runs a pass and returns whether it sent a card with the edit."""
        room.asked.clear()
        await P.StatsPanel.updates.coro(cog)
        return ["attachments" in options for what, options in room.asked if what == "edit"]

    with mock.patch.object(P.cards, "bot_stats_card", draw):
        first, second = await passes(), await passes()
        view = room.asked[0][1]["view"]
        check(
            (first, second, len(drawn)) == ([True], [False], 1) and view is not None,
            f"the same numbers are drawn and uploaded once ({first}, {second}, {len(drawn)} drawn)",
        )
        world.figures = dataclasses.replace(world.figures, words=99)
        changed, after = await passes(), await passes()
        check(
            (changed, after, len(drawn)) == ([True], [False], 2),
            f"a changed number gets a new card ({changed}, {after}, {len(drawn)} drawn)",
        )
        world.figures = dataclasses.replace(world.figures, words=100)
        room.fails["edit"] = TimeoutError()
        lost = await passes()
        room.fails.clear()
        cog._backoff.clear(G)
        retried = await passes()
        check((lost, retried) == ([True], [True]), f"one whose upload failed is uploaded again ({lost}, {retried})")
        room.messages.clear()
        cog._backoff.clear(G)
        posting = await passes()
        reposted = len(room.messages)
        again = await passes()
        check(
            (reposted, again) == (1, [False]),
            f"a reposted panel comes with its card, and keeps it ({posting}, {reposted}, {again})",
        )
        await world.ask(world.room(G, 2))
        room = world.room(G, 2)
        moved = await passes()
        check(moved == [False] and len(drawn) == 3, f"and so does a moved one ({moved}, {len(drawn)} drawn)")


async def counts_the_commands():
    """The panel's slash commands are the ones the home page counts."""
    bot = await load_bot()
    count, listed = P.slash_commands(bot), len(pages.command_reference(bot)["slash"])
    check(count == listed > 10, f"the panel counts the slash commands the website lists ({count}, {listed})")


async def the_command_answers():
    """Every use of /owner stats_panel that works, or that has nothing to do."""
    world = World()
    room, second = world.room(), world.room(G, 2)
    both = await world.ask(room, remove=True)
    check("not both" in both and not room.asked, f"a channel with remove is refused before anything is done ({both!r})")
    nowhere, nothing = await world.ask(), await world.ask(remove=True)
    check(
        "No stats panel here" in nowhere and "Nothing to remove" in nothing,
        f"a server without a panel is told so ({nowhere!r}, {nothing!r})",
    )
    posted = await world.ask(room)
    (panel,) = world.saved()
    where = await world.ask()
    link = f"/channels/{G}/{room.id}/{panel[2]}"
    check(
        f"Posted in {room.mention}" in posted and panel[1] == room.id and list(room.messages) == [panel[2]],
        f"a new panel is posted and saved ({posted!r}, {panel})",
    )
    check(room.mention in where and link in where, f"without options it says where it is ({where!r})")
    moved = await world.ask(second)
    check(
        f"Moved to {second.mention}" in moved and world.saved()[0][1] == second.id and not room.messages,
        f"a moved one leaves nothing behind ({moved!r}, {world.saved()}, {room.messages})",
    )
    second.permissions = discord.Permissions(view_channel=True, send_messages=True)
    refused = await world.ask(second)
    check(
        "**Attach Files**" in refused and len(second.messages) == 1,
        f"a channel it can't post in is refused with what's missing ({refused!r})",
    )
    removed = await world.ask(remove=True)
    check(
        "Stats panel removed" in removed and world.saved() == [] and not second.messages,
        f"and remove takes the message and the row ({removed!r}, {world.saved()}, {second.messages})",
    )


async def numbers_in_words():
    for seconds, text in (
        (0, "1 minute"),
        (89, "1 minute"),
        (90, "2 minutes"),
        (3 * 3600 + 4 * 60, "3 hours 4 minutes"),
        (86400, "1 day"),
        (8 * 86400 + 5 * 3600, "1 week 1 day"),
        (86400 + 120, "1 day 2 minutes"),
    ):
        check(P.up_for(seconds) == text, f"{seconds} s is {text} ({P.up_for(seconds)})")
    for number, text in ((None, "–"), (0, "0"), (999_999_999, "999,999,999"), (10**9, "1.0B"), (25 * 10**11, "2.5T")):
        check(P.short(number) == text, f"{number} is written {text} ({P.short(number)})")

    figures = P.Figures(1234, 567890, False, 16, None, 10**10, None, 1000)
    tiles = P.tiles_of(figures)
    check(
        [value for _, value, _ in tiles] == ["1,234", "567,890", "16", "–", "10.0B", "offline"]
        and tiles[1][2] == "each person, at least",
        f"the card's plaques show the numbers there are, and a dash for one that can't be read ({tiles})",
    )
    view = P.panel_view(figures, 1000 + 3600)
    text = "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))
    check(
        all(
            part in text
            for part in ("at least 567,890", "**Latency:** offline", "1 hour, since <t:1000:F>", "<t:4600:R>")
        ),
        f"and so does the text under it ({text!r})",
    )
    for number, text in (
        (999_949_999_999, "999.9B"),
        (999_950_000_000, "1.0T"),
        (999_999_999_999, "1.0T"),
        (10**12, "1.0T"),
    ):
        check(P.short(number) == text, f"{number:,} is written {text} ({P.short(number)})")
    alt = next(item for item in view.walk_children() if isinstance(item, discord.ui.MediaGallery)).items[0].description
    check(
        "1,234 servers, at least 567,890 unique users, – words counted." in alt,
        f"the card's alt text says a floor is one ({alt!r})",
    )

    world = World()
    world.panel()
    room = world.room()
    await P.StatsPanel.updates.coro(world.cog)
    room.messages.clear()
    await P.StatsPanel.updates.coro(world.cog)
    pings = [options["allowed_mentions"].to_dict() for what, options in room.asked if what in ("edit", "send")]
    check(
        [what for what, _ in room.asked] == ["edit", "edit", "send"] and pings == [{"parse": []}] * 3,
        f"neither an edit nor a post of the panel can ping anyone ({pings})",
    )

    late = P.panel_view(dataclasses.replace(figures, started_at=None), 4600)
    text = "\n".join(item.content for item in late.walk_children() if isinstance(item, discord.ui.TextDisplay))
    check("Online for" not in text, "without a start time the line about it is left out")


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    for part in (
        the_command_answers,
        numbers_in_words,
        other_servers_cost_nothing,
        same_card_once,
        counts_the_commands,
        the_store,
        deleted_meanwhile,
        deleted_channels,
        discord_down,
        quiet_refusals,
        the_command_says_why,
        starts_and_stops,
        side_by_side,
    ):
        try:
            await part()
        except Exception as error:
            check(False, f"{part.__name__} broke off: {error!r}")
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
