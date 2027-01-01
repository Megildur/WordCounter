"""Checks what /analyze_chat starts, saves, pauses and resumes, with the real cog on the real database methods (over SQLite) and a server read by discord.py itself. Only Discord's answers are made up: each channel's history, the thread listings and the interaction.

A run never replaces an interrupted one, never starts or goes on with tracking or the swear jar off, and never marks anyone analyzed for a server it couldn't read. Data deleted while a run is being started or read doesn't come back, and a deletion in one server's run says and changes nothing in another's.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_analysis_state_check.py
"""

import asyncio
import contextlib
import itertools
import json
import os
import random
import sys
import time
import traceback
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from fake_mysql import translate  # noqa: E402
from hidden_channels import GUILD, ME, channel_payload, member_payload, role_payload, server  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs.counter import Counter  # noqa: E402
from cogs.utils import database, jar, list_history, resets, stored_data, swear_store  # noqa: E402
from cogs.utils.counting import MessageStats  # noqa: E402
from cogs.utils.rules import KeywordRule  # noqa: E402

FAILS = []
GENERAL, MEMES = 1000, 2000
ANN, BOB, CAT = 11, 12, 13


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def ago(**time):
    """The snowflake of a moment this long ago."""
    return discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(**time))


def text_of(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def refused(status, code=0):
    response = SimpleNamespace(status=status, reason="refused")
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(response, {"code": code, "message": "refused"})


class Card:
    """A message in a channel that keeps every view it was edited to show."""

    def __init__(self, card_id=5000, channel_id=GENERAL):
        self.id, self.channel, self.shown, self.views = card_id, SimpleNamespace(id=channel_id), [], []

    async def edit(self, *, view):
        self.shown.append(text_of(view))
        self.views.append(view)

    @property
    def last(self):
        return self.shown[-1] if self.shown else ""


class World:
    """One server with the channels GENERAL and MEMES, the members ANN, BOB and CAT, and the cog on a real database layer."""

    def __init__(self, members=(ANN, BOB, CAT), channels=(GENERAL, MEMES)):
        self.db, self.conn = make_db()
        _, self.state, self.guild = server(
            [channel_payload("text", channel_id, name=f"c{channel_id}") for channel_id in channels],
            members=[member_payload(user_id) for user_id in members],
        )
        self.guilds = {GUILD: self.guild}
        # {channel id: [(message id, author id, text)]}, and what a channel's history raises instead.
        self.history = {}
        self.refuses = {}
        # {message id: its type}, for the ones that aren't ordinary messages.
        self.kinds = {}
        # {channel id: how many of its messages are given before it closes}
        self.closes_after = {}
        # The channels whose history was asked for, and how many messages were given.
        self.read = []
        self.given = 0
        self.on_read = None
        # The members the next chunk() brings, and what the saved status message was edited to after a restart.
        self.guild._member_count = len(self.guild.members)
        self.status = Card()

        async def no_search(_route, *, params):
            raise refused(403)

        async def fetch_guild(guild_id, *, with_counts=True):
            if self.removed:
                raise refused(403, 50001)
            return self.guild

        # Whether Discord says WordCounter was removed from the server.
        self.removed = False
        self.bot = SimpleNamespace(
            fetch_guild=fetch_guild,
            db=self.db,
            blacklisted=set(),
            guilds=self.guilds.values(),
            get_guild=self.guilds.get,
            get_cog=lambda name: self.cog if name == "AnalyzeChat" else None,
            is_ready=lambda: False,
            http=SimpleNamespace(request=no_search),
        )
        self.cog = A.AnalyzeChat(self.bot)

    def new_cog(self):
        """What a restart leaves: the database and nothing in memory."""
        self.cog = A.AnalyzeChat(self.bot)
        return self.cog

    def say(self, channel_id, user_id, text, **when):
        # No two messages have the same id, also when they are sent in the same millisecond.
        message_id = ago(**when) + sum(map(len, self.history.values()))
        self.history.setdefault(channel_id, []).append((message_id, user_id, text))
        return message_id

    def interaction(self, card=None):
        sent = []

        async def send(**kwargs):
            message = Card(5000 + len(sent) + 1)
            message.shown.append(text_of(kwargs["view"]))
            sent.append(message)
            return message

        async def reply(**kwargs):
            await send(**kwargs)

        async def nothing(*_args, **_kwargs):
            return None

        async def edit_original(*, view):
            card.shown.append(text_of(view))

        card = card or Card()
        return SimpleNamespace(
            guild=self.guild,
            guild_id=GUILD,
            user=self.guild.get_member(ANN),
            permissions=discord.Permissions.all(),
            app_permissions=discord.Permissions.all(),
            channel=SimpleNamespace(id=GENERAL, get_partial_message=lambda _id: card),
            message=card,
            created_at=discord.utils.utcnow(),
            extras={},
            client=self.bot,
            sent=sent,
            card=card,
            response=SimpleNamespace(
                is_done=lambda: True, defer=nothing, edit_message=edit_original, send_message=reply
            ),
            followup=SimpleNamespace(send=send),
            delete_original_response=nothing,
            edit_original_response=edit_original,
        )

    @contextlib.contextmanager
    def discord(self):
        """Discord's side: each channel's history newest first, and no threads."""
        world = self

        async def history(channel, *, limit=None, before=None, **_options):
            world.read.append(channel.id)
            if world.on_read is not None:
                await world.on_read(channel)
            if channel.id in world.refuses:
                raise world.refuses[channel.id]
            for given, (message_id, user_id, text) in enumerate(
                sorted(world.history.get(channel.id, ()), reverse=True)
            ):
                if given == world.closes_after.get(channel.id):
                    raise refused(403)
                if before is not None and message_id >= before.id:
                    continue
                if limit is not None:
                    if not limit:
                        return
                    limit -= 1
                world.given += 1
                author = world.guild.get_member(user_id) or SimpleNamespace(id=user_id, bot=False)
                yield SimpleNamespace(
                    id=message_id,
                    author=author,
                    content=text,
                    attachments=[],
                    stickers=[],
                    webhook_id=None,
                    created_at=discord.utils.snowflake_time(message_id),
                    is_system=lambda: False,
                    type=world.kinds.get(message_id, discord.MessageType.default),
                )

        async def no_threads(*_args, **_options):
            return
            yield

        async def none_active(_guild):
            return []

        async def edit_status(_message, *, view):
            world.status.shown.append(text_of(view))

        with (
            mock.patch.object(discord.PartialMessage, "edit", edit_status),
            mock.patch.object(discord.abc.Messageable, "history", history),
            mock.patch.object(discord.TextChannel, "archived_threads", no_threads),
            mock.patch.object(discord.Guild, "active_threads", none_active),
        ):
            yield

    def rows(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    @contextlib.contextmanager
    def at(self, **when):
        """Has the database take this long ago for now, so a setting can have been changed then."""
        moment = ago(**when)
        with (
            mock.patch.object(database, "now_snowflake", lambda: moment),
            mock.patch.object(swear_store, "now_snowflake", lambda: moment),
        ):
            yield

    @property
    def words(self):
        return dict(self.rows("SELECT user_id, count FROM server WHERE guild_id = ?", GUILD))

    @property
    def analyzed(self):
        return {user_id for (user_id,) in self.rows("SELECT user_id FROM analyzed_users WHERE guild_id = ?", GUILD)}

    @property
    def runs(self):
        return self.rows("SELECT guild_id, kind FROM analysis_runs")

    @property
    def swears(self):
        return dict(self.rows("SELECT user_id, count FROM swears_users WHERE guild_id = ?", GUILD))

    async def save_run(self, kind="server", members=(ANN, BOB), cutoff=None):
        cutoff = cutoff or ago(seconds=1)
        await self.db.start_analysis_run(GUILD, kind, cutoff, GENERAL, 5000, list(members))

    async def start(self, kind="server", card=None, target=ANN):
        """Presses Start on a confirm card of this kind, as the bot does."""
        interaction = self.interaction(card)
        with self.discord():
            coverage = A.LiveCoverage([], {}, ago(seconds=1))
            view = A.AnalyzeConfirmView(
                self.cog,
                ANN,
                [],
                coverage,
                target=self.guild.get_member(target) if kind == "member" else None,
                swears=kind == "swears",
            )
            await view._confirm(interaction)
        return interaction

    async def command(self, name, *args, **changes):
        """Runs one of the slash commands, with `changes` made to its interaction."""
        interaction = self.interaction()
        interaction.user = SimpleNamespace(
            id=ANN, guild_permissions=discord.Permissions.all(), is_timed_out=lambda: False, timed_out_until=None
        )
        vars(interaction).update(changes)
        with self.discord():
            await getattr(type(self.cog), name).callback(self.cog, interaction, *args)
        return interaction


def said(interaction):
    """Everything the bot showed for a command."""
    return "\n".join(text for card in (*interaction.sent, interaction.card) for text in card.shown)


SCENARIOS = []


def scenario(method):
    SCENARIOS.append(method)
    return method


# WC-C06-01


@scenario
async def start_keeps_an_interrupted_run():
    """A second confirm card that was already open doesn't throw the interrupted run's checkpoint away, which would count its channels twice."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two three", days=2)
    await world.save_run()
    saved = await world.db.checkpoint_analysis_run(
        GUILD, {ANN: ({(GENERAL, 2026, 1): [3, 1, 0, 0]}, {})}, {GENERAL: (None, "done")}, 1, lambda: "{}"
    )
    interaction = await world.start()
    check(saved and world.words == {ANN: 3}, f"the interrupted run's channel isn't counted twice ({world.words})")
    record = await world.db.get_analysis_run(GUILD)
    check(
        record is not None and record["channels"] == {GENERAL: (None, "done")},
        "the interrupted run and its channels are still saved",
    )
    check("interrupted analysis" in interaction.card.last, f"the card says why ({interaction.card.last!r})")
    check(not world.cog.running_guilds, "the server is free again")
    started = await world.db.start_analysis_run(GUILD, "swears", ago(seconds=1), None, None, [])
    check(started is False and world.runs == [(GUILD, "server")], "the database refuses to replace a saved run")


@scenario
async def start_asks_about_tracking_again():
    """Tracking that was turned off while the card was open leaves nothing to read, so nobody may be marked analyzed."""
    for kind in ("server", "member"):
        world = World()
        await world.db.enable_whole_server(GUILD)
        world.say(GENERAL, ANN, "one two three", days=2)
        await world.db.disable_server_tracking(GUILD)
        interaction = await world.start(kind)
        check(not world.analyzed, f"{kind}: nobody is marked analyzed with tracking off ({world.analyzed})")
        check(A.TRACKING_OFF_MESSAGE[:20] in interaction.card.last, f"{kind}: the card says tracking is off")
        check(not world.runs and not world.cog.running_guilds, f"{kind}: no run is saved or left running")


@scenario
async def start_asks_about_the_jar_again():
    world = World()
    await world.db.enable_whole_server(GUILD)
    interaction = await world.start("swears")
    covered = world.rows("SELECT started, ended FROM jar_coverage WHERE guild_id = ?", GUILD)
    check(not covered, f"a jar that is off covers no history ({covered})")
    check(A.JAR_OFF_MESSAGE[:20] in interaction.card.last, "the card says the jar is off")
    check(not world.runs and not world.cog.running_guilds, "no run is saved or left running")


# WC-C06-02


async def paused_run(world, card, *, kind="server", members=(ANN, BOB)):
    await world.save_run(kind, members)
    with world.discord():
        await world.cog._run_crawl(world.guild, A.StatusMessage(card))


@scenario
async def a_server_discord_cant_reach_pauses():
    def unavailable(world):
        world.guild.unavailable = True

    def no_member(world):
        world.guild._members.pop(ME)

    def gone(world):
        world.guilds.clear()

    for name, change in {"unavailable": unavailable, "without the bot's member": no_member, "left": gone}.items():
        world, card = World(), Card()
        await world.db.enable_whole_server(GUILD)
        change(world)
        await paused_run(world, card)
        check(not world.analyzed, f"a server that is {name} marks nobody analyzed ({world.analyzed})")
        check(world.runs == [(GUILD, "server")], f"a server that is {name} keeps its run")
        check("Analysis paused" in card.last, f"a server that is {name}: the card says it is paused")


@scenario
async def a_run_waits_for_its_setting():
    world, card = World(), Card()
    await world.db.enable_whole_server(GUILD)
    await world.db.disable_server_tracking(GUILD)
    await paused_run(world, card)
    check(not world.analyzed and world.runs == [(GUILD, "server")], "a run resumed with tracking off stays saved")
    check("racking" in card.last and "Analysis paused" in card.last, f"and says what to do ({card.last!r})")

    world, card = World(), Card()
    await world.db.enable_whole_server(GUILD)
    await paused_run(world, card, kind="swears", members=())
    covered = world.rows("SELECT started FROM jar_coverage WHERE guild_id = ?", GUILD)
    check(not covered and world.runs == [(GUILD, "swears")], "a swear run resumed with the jar off stays saved")


@scenario
async def leaving_a_server_pauses_its_run():
    """Kicked in the middle, every channel left to read answers 403, which must not finish the run."""
    world, card = World(), Card()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run()
    reading, go_on = asyncio.Event(), asyncio.Event()

    async def on_read(_channel):
        reading.set()
        await go_on.wait()

    world.on_read = on_read
    world.refuses = {GENERAL: refused(403), MEMES: refused(403)}
    with world.discord():
        task = asyncio.create_task(world.cog._run_crawl(world.guild, A.StatusMessage(card)))
        await reading.wait()
        world.guilds.clear()
        listener = getattr(world.cog, "on_guild_remove", None)
        check(listener is not None, "the cog hears that the bot left a server")
        if listener is not None:
            await listener(world.guild)
        go_on.set()
        await asyncio.wait({task}, timeout=2)
    check(task.done(), "the run ends when the bot is removed")
    check(not world.analyzed and world.runs == [(GUILD, "server")], "nobody is marked analyzed and the run is kept")
    check(not world.cog.running_guilds, "the server isn't left running")

    # Invited back, it goes on from the checkpoint without anyone asking.
    world.guilds[GUILD] = world.guild
    world.on_read, world.refuses = None, {}
    with world.discord():
        joined = getattr(world.cog, "on_guild_join", None)
        if joined is not None:
            await joined(world.guild)
            await asyncio.gather(*world.cog._tasks)
    check(world.words == {ANN: 2} and world.analyzed == {ANN, BOB}, f"invited back, the run finishes ({world.words})")


@scenario
async def removed_before_the_gateway_says_so():
    """The refusals of a removal can arrive before the event does, and then every channel only looks closed."""
    world, card = World(), Card()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    world.refuses, world.removed = {GENERAL: refused(403), MEMES: refused(403)}, True
    await paused_run(world, card)
    check(not world.analyzed and world.runs == [(GUILD, "server")], "nobody is marked analyzed after a removal")
    check(not world.rows("SELECT * FROM analysis_run_channels"), "and no channel is saved as unreadable")
    world.refuses, world.removed = {}, False
    with world.discord():
        await world.cog.on_guild_join(world.guild)
        await asyncio.gather(*world.cog._tasks)
    check(world.words == {ANN: 2}, f"invited back, it goes on ({world.words})")


@scenario
async def a_server_back_while_its_card_is_edited():
    """The one event that says the server is back can come before the paused run has ended."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    world.guild.unavailable = True

    class SlowCard(Card):
        async def edit(self, *, view):
            await super().edit(view=view)
            world.guild.unavailable = False
            await world.cog.on_guild_available(world.guild)

    await world.save_run()
    with world.discord():
        await world.cog._run_crawl(world.guild, A.StatusMessage(SlowCard()))
        await asyncio.gather(*world.cog._tasks)
    check(world.words == {ANN: 2} and not world.runs, f"the run still goes on ({world.words})")


@scenario
async def a_swear_run_stopped_partway_counts_the_rest_later():
    """A channel closed in the middle is covered down to where it was read."""
    world, card = World(), Card()
    await jar_on(world, "blorp")
    for days in (2, 3, 4):
        world.say(MEMES, BOB, "blorp", days=days)
    world.closes_after = {MEMES: 2}
    await world.start("swears", card)
    check(world.swears == {BOB: 2}, f"what was read before it closed is counted ({world.swears})")
    check("run this again" in card.last, "the card says a later run adds the rest")
    world.closes_after = {}
    await world.start("swears", card)
    check(world.swears == {BOB: 3}, f"a later run adds the rest, once ({world.swears})")


@scenario
async def a_server_that_comes_back_goes_on():
    """A run skipped at start-up because Discord had no data for its server is resumed when the server is there."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run()
    world.guild.unavailable = True
    with world.discord():
        await world.cog._start_up_once()
        await asyncio.gather(*world.cog._tasks)
        check(world.runs == [(GUILD, "server")] and not world.analyzed, "start-up leaves an unavailable server's run")
        world.guild.unavailable = False
        back = getattr(world.cog, "on_guild_available", None)
        if back is not None:
            await back(world.guild)
            await asyncio.gather(*world.cog._tasks)
    check(world.words == {ANN: 2} and not world.runs, f"the run finishes when the server is back ({world.words})")


async def jar_on(world, *words):
    await world.db.enable_whole_server(GUILD)
    await world.db.jar_set_enabled(GUILD, True, 20260101, 202601)
    await world.db.jar_edit_words(GUILD, lambda rows, _: jar.word_changes("add", words, 1, rows))


@scenario
async def swears_in_unread_channels_can_be_counted_later():
    """A channel the bot couldn't read isn't covered, so a later run counts it, and only it."""
    world, card = World(), Card()
    await jar_on(world, "blorp")
    world.say(GENERAL, ANN, "blorp", days=2)
    world.say(MEMES, BOB, "blorp blorp", days=3)
    world.refuses = {MEMES: refused(403)}
    await world.start("swears", card)
    check(world.swears == {ANN: 1}, f"the readable channel is counted ({world.swears})")
    world.refuses = {}
    await world.start("swears", card)
    check(world.swears == {ANN: 1, BOB: 2}, f"the other one is counted once it can be read ({world.swears})")
    world.read.clear()
    await world.start("swears", card)
    check(world.swears == {ANN: 1, BOB: 2}, f"and neither is counted again ({world.swears})")


# WC-C06-03


@scenario
async def deleted_while_the_run_starts():
    """Someone's data, or the server's, deleted while the run reads its coverage doesn't come back with the run's rows."""
    for target, kind in ((BOB, "user"), (GUILD, "server")):
        world = World()
        await world.db.enable_whole_server(GUILD)
        world.say(GENERAL, BOB, "one two", days=2)
        real = world.cog._coverage

        async def coverage(*args, world=world, target=target, kind=kind, real=real, **kwargs):
            found = await real(*args, **kwargs)
            await stored_data.delete(world.bot, target, kind)
            return found

        world.bot.cogs = {"AnalyzeChat": world.cog}
        with mock.patch.object(world.cog, "_coverage", coverage):
            await world.start()
        members = world.rows("SELECT user_id FROM analysis_run_members")
        check(BOB not in world.words and (BOB,) not in members, f"{kind}: the deleted data stays deleted")
        check(BOB not in world.analyzed, f"{kind}: and they aren't marked analyzed")
        check(not world.runs, f"{kind}: no run is left behind ({world.runs})")


@scenario
async def a_banned_member_in_a_saved_run():
    world, card = World(), Card()
    await world.db.enable_whole_server(GUILD)
    await world.save_run()
    world.bot.blacklisted.add(BOB)
    with world.discord():
        await world.cog._run_crawl(world.guild, A.StatusMessage(card))
    check(world.analyzed == {ANN}, f"a member banned before the restart isn't marked analyzed ({world.analyzed})")


@scenario
async def a_banned_servers_run_isnt_resumed():
    world = World()
    await world.db.enable_whole_server(GUILD)
    await world.save_run()
    world.bot.blacklisted.add(GUILD)
    with world.discord():
        await world.cog._start_up_once()
        await asyncio.gather(*world.cog._tasks)
    check(not world.runs and not world.read, f"a banned server's run is removed at start-up, unread ({world.runs})")


@scenario
async def starting_waits_for_a_deletion():
    """`start_analysis_run` takes the flush lock a deletion holds, and reads its members once it has it."""
    world = World()
    left_out = set()
    async with world.db._flush_lock:
        task = asyncio.create_task(
            world.db.start_analysis_run(
                GUILD, "server", 1, None, None, (user_id for user_id in (ANN, BOB) if user_id not in left_out)
            )
        )
        await asyncio.sleep(0.01)
        check(not task.done(), "a run isn't saved while a deletion holds the flush lock")
        left_out.add(BOB)
    await task
    members = world.rows("SELECT user_id FROM analysis_run_members")
    check(members == [(ANN,)], f"a member forgotten while it waited isn't saved with the run ({members})")


# WC-C06-04


@scenario
async def a_deletion_stays_in_its_own_run():
    """With another server's analysis running, a deletion there says nothing here and stops nothing here."""
    world, elsewhere = World(), 501
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    world.cog._reserve(elsewhere)
    await world.cog.forget_target(ANN, "user")
    await world.cog.forget_target(GUILD, "server")
    check(not world.cog._guild_blocked(GUILD), "a server deleted before its run started can run one")
    interaction = await world.start()
    check(world.words == {ANN: 2}, f"a member whose data was deleted before the run is counted ({world.words})")
    check("deleted" not in "".join(interaction.card.shown), "and nothing tells this server about the deletion")
    world.cog._finished(elsewhere)

    world = World()
    world.cog._reserve(GUILD)
    await world.cog.forget_target(ANN, "user")
    world.cog._finished(GUILD)
    world.cog._reserve(GUILD)
    check(not world.cog.running_guilds[GUILD], "the next run of the same server starts with nobody left out")


# The tracker's note from W029: an analysis that starts during a reset.


@scenario
async def an_analysis_reads_its_coverage_after_a_reset():
    """A reset that passed its own check before the analysis was claimed holds the server's lock, so the analysis reads the markers after it."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    # Tracking has been on for a week, and ANN's messages of it were counted live.
    world.conn.execute("UPDATE tracking_periods SET started = ?", (ago(days=7),))
    world.conn.commit()
    world.db.forget_kept()
    world.say(GENERAL, ANN, "one two", days=2)
    async with world.db._flush_lock:
        reset = asyncio.create_task(resets.allow_reanalysis(world.bot, GUILD))
        await asyncio.sleep(0.02)
        analysis = asyncio.create_task(world.start())
        await asyncio.sleep(0.02)
        check(not reset.done(), "the analysis starts while the reset waits for the flush lock")
    answer = await reset
    await analysis
    check(answer is None, f"the reset goes ahead ({answer})")
    check(world.words == {ANN: 2}, f"the analysis counts what the reset cleared ({world.words})")


# WC-C06-06


@scenario
async def another_members_run_isnt_resumed():
    """`single_user` for one member says whose interrupted run is in the way, and goes on with it only for that member."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run("member", [ANN])
    asked = await world.command("single_user", world.guild.get_member(BOB))
    check(not world.analyzed and world.runs, f"asking for BOB doesn't go on with ANN's run ({world.analyzed})")
    check(f"<@{ANN}>" in said(asked), f"and the answer names ANN ({said(asked)!r})")
    check(not world.cog.running_guilds, "the server is free again")
    asked = await world.command("single_user", world.guild.get_member(ANN))
    check(world.analyzed == {ANN} and world.words == {ANN: 2}, f"asking for ANN goes on with it ({world.words})")
    check(f"<@{ANN}>" in asked.sent[0].shown[0], f"and says whose run it is ({asked.sent[0].shown[0]!r})")


@scenario
async def a_run_of_someone_who_left_can_still_end():
    """Nobody who left can be picked in the command, so their run goes on whoever is asked for."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, 99, "one two", days=2)
    await world.save_run("member", [99])
    asked = await world.command("single_user", world.guild.get_member(BOB))
    check(world.analyzed == {99} and not world.runs, f"the run is finished ({world.analyzed}, {world.runs})")
    check("<@99>" in said(asked), "and the card names them")


@scenario
async def a_run_with_nobody_left_is_dropped():
    """A run whose members were all deleted or banned stands in nobody's way."""
    for kind, command in (("member", "whole_server"), ("member", "single_user"), ("server", "whole_server")):
        world = World()
        await world.db.enable_whole_server(GUILD)
        await world.save_run(kind, [CAT])
        world.bot.blacklisted.add(CAT)
        asked = await world.command(command, *([world.guild.get_member(BOB)] if command == "single_user" else []))
        check(not world.runs and not world.read, f"{kind}, {command}: the run is gone, with nothing read")
        check("Count past messages" in said(asked), f"{kind}, {command}: and the command asks its question")
        check(not world.cog.running_guilds, f"{kind}, {command}: the server is free")


@scenario
async def a_resume_leaves_the_server_free():
    """The cog being unloaded, or the database failing, while the resumed run's message is saved."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    await world.save_run()

    async def unloaded(*_args):
        world.cog._closed = True

    with mock.patch.object(world.db, "set_analysis_run_message", unloaded):
        with contextlib.suppress(asyncio.CancelledError):
            await world.command("whole_server")
    check(not world.cog.running_guilds, "a cog unloaded meanwhile doesn't keep the server")

    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run()

    async def down(*_args):
        raise OSError("the database is down")

    with (
        mock.patch.object(world.db, "set_analysis_run_message", down),
        mock.patch.object(A.log, "warning") as warned,
    ):
        asked = await world.command("whole_server")
    lines = [call for call in warned.call_args_list if "status message" in call.args[0]]
    check(
        len(lines) == 1 and lines[0].kwargs.get("exc_info"),
        f"the log gets the error itself, so an outage is counted ({lines})",
    )
    check(world.words == {ANN: 2}, f"a message that couldn't be saved doesn't stop the run ({world.words})")
    check(asked.card.shown and "2" in asked.card.last, f"and its card doesn't stay on Resuming ({asked.card.last!r})")


@scenario
async def a_resume_without_a_channel():
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run()
    await world.command("whole_server", channel=None)
    check(world.words == {ANN: 2}, f"a run goes on when Discord didn't say which channel it is ({world.words})")


@scenario
async def a_server_replaced_while_its_members_load():
    """A reconnect gives the server a new object, and only that one is kept up to date and read."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    _, _, new = server(
        [channel_payload("text", GENERAL, name="new")], members=[member_payload(ANN), member_payload(CAT)]
    )
    new._member_count = len(new.members)
    crawled = []
    real = world.cog._crawl

    async def crawl(guild, *args):
        crawled.append(guild)
        await real(guild, *args)

    async def chunk(_guild, **_options):
        world.guilds[GUILD] = new

    world.guild._member_count = 99
    with mock.patch.object(world.cog, "_crawl", crawl), mock.patch.object(discord.Guild, "chunk", chunk):
        await world.start()
    check(crawled == [new] and world.analyzed == {ANN, CAT}, f"the new object is read ({world.analyzed})")


# WC-C06-07


@scenario
async def a_repeated_swear_run_reads_nothing_again():
    world = World()
    await jar_on(world, "blorp")
    for days in range(2, 8):
        world.say(GENERAL, ANN, "blorp", days=days)
    await world.start("swears")
    check(world.swears == {ANN: 6}, f"the first run counts everything ({world.swears})")
    world.read.clear()
    again = await world.start("swears")
    check(not world.read, f"the second one asks for no channel's history ({world.read})")
    check("already" in again.card.last, f"and says that everything is counted already ({again.card.last!r})")
    check(not world.runs and world.swears == {ANN: 6}, "with no run left and nothing counted again")


@scenario
async def a_swear_run_after_a_gap_reads_only_the_gap():
    """The jar was off from 3 days ago to 2 days ago. Everything else is counted, so reading stops at the gap's start."""
    world = World()
    await jar_on(world, "blorp")
    for days in (9, 8, 7, 6, 5, 4, 2.5, 1):
        world.say(GENERAL, ANN, "blorp", days=days)
    world.conn.execute("DELETE FROM jar_coverage")
    world.conn.executemany(
        "INSERT INTO jar_coverage (guild_id, started, ended) VALUES (?, ?, ?)",
        [(GUILD, 0, ago(days=3)), (GUILD, ago(days=2), None)],
    )
    world.conn.commit()
    asked = await world.start("swears")
    check(world.swears == {ANN: 1}, f"the gap's swear is counted ({world.swears})")
    check(world.given <= 2, f"and reading stops at the first message from before the gap ({world.given} messages)")
    check("already" not in asked.card.last, "and the card is the usual one")


@scenario
async def someone_elses_reset_doesnt_move_the_start():
    started, reset, now = ago(days=700), ago(days=1), ago(seconds=1)
    coverage = A.LiveCoverage([(started, None)], {(CAT, 0): reset}, now, authors={ANN})
    check(coverage.scan_before == started, "a reset of someone else doesn't have a member's live messages read again")
    coverage = A.LiveCoverage([(started, None)], {(CAT, 0): reset}, now, authors={ANN, CAT})
    check(coverage.scan_before == reset, "a reset of someone in the run does")
    coverage = A.LiveCoverage([(started, None)], {(0, MEMES): reset}, now, authors={ANN})
    check(coverage.scan_before == reset, "and so does a channel's")
    check(
        (coverage.reads(MEMES), coverage.reads(GENERAL)) == ((0, reset), (0, started)),
        "but only that channel is read from there",
    )

    world = World()
    await world.db.enable_whole_server(GUILD)
    world.conn.execute("UPDATE tracking_periods SET started = ?", (ago(days=10),))
    world.conn.execute("INSERT INTO count_resets VALUES (?, ?, 0, ?)", (GUILD, CAT, ago(hours=1)))
    world.conn.commit()
    for days in (1, 2, 3, 20):
        world.say(GENERAL, ANN, "one two", days=days)
    await world.start("member")
    check(world.words == {ANN: 2}, f"only what is older than tracking is counted ({world.words})")
    check(world.given == 1, f"and only that is read ({world.given} messages)")


@scenario
async def reads_is_what_counts_says():
    """For random periods, resets and stretches, the span to read holds every message that counts, and its two ends count."""
    chance = random.Random(31)
    for _ in range(400):
        points = sorted(chance.sample(range(1, 40), 6))
        periods = [(points[0], points[1]), (points[2], points[3]), (points[4], chance.choice([None, points[5]]))]
        resets = {(chance.choice([0, 7, 8]), chance.choice([0, 1, 2])): chance.randrange(1, 40)}
        history = {1: [(chance.randrange(0, 10), chance.randrange(10, 45))]} if chance.random() < 0.5 else {}
        coverage = A.LiveCoverage(periods, resets, 42, history=history, authors={7})
        # No message is older than the channel it is in, 1 here.
        wanted = [at for at in range(1, 42) if coverage.counts(7, 1, at, sent_in=1)]
        span = coverage.reads(1, sent_in=1)
        expected = (wanted[0], wanted[-1] + 1) if wanted else None
        if span != expected:
            check(False, f"{periods}, {resets}, {history}: {span} is read, {expected} counts")
            return
    check(True, "the span to read is exactly from the first to the last message that counts")


# WC-C06-08


@scenario
async def a_checkpoint_writes_only_the_channels_that_moved():
    """GENERAL is done at the first checkpoint, so the later ones leave its row alone, and one that failed is written with the next."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    world.say(MEMES, ANN, "one", days=2)
    writes = []

    def note(sql):
        if "analysis_run_channels" in sql and "VALUES" in sql:
            writes.append(sql)

    async def slow(channel):
        if channel.id == MEMES:
            await asyncio.sleep(0.12)

    world.on_read = slow
    world.conn.set_trace_callback(note)
    with mock.patch.object(A, "CHECKPOINT_INTERVAL", 0.02):
        await world.start()
    world.conn.set_trace_callback(None)
    times = sum(str(GENERAL) in sql for sql in writes)
    check(times == 1, f"a channel that is done is written once, not at every checkpoint ({times})")
    check(world.words == {ANN: 3} and not world.runs, f"and the run ends with everything counted ({world.words})")


@scenario
async def a_channel_whose_checkpoint_failed_is_written_later():
    world = World()
    await world.db.enable_whole_server(GUILD)
    await world.save_run()
    record = await world.db.get_analysis_run(GUILD)
    world.cog._reserve(GUILD)
    run = A.CrawlRun(GUILD, record, A.LiveCoverage([], {}, record["cutoff"]), world.cog._forgotten(GUILD))
    run.finished[GENERAL] = "done"
    run.cursors[MEMES] = 77
    real = world.db.checkpoint_analysis_run
    down = mock.AsyncMock(side_effect=OSError("the database is down"))
    with mock.patch.object(world.db, "checkpoint_analysis_run", down):
        await world.cog._checkpoint(run, A.Progress())
    await world.cog._checkpoint(run, A.Progress())
    check(world.db.checkpoint_analysis_run == real, "the database is back")
    saved = (await world.db.get_analysis_run(GUILD))["channels"]
    check(saved == {GENERAL: (None, "done"), MEMES: (77, "reading")}, f"nothing is left out ({saved})")
    run.finished[MEMES] = "failed"
    await world.cog._checkpoint(run, A.Progress())
    saved = (await world.db.get_analysis_run(GUILD))["channels"]
    check(saved[MEMES] == (77, "failed"), f"a channel given up partway keeps its cursor ({saved})")


@scenario
async def a_resume_reads_the_saved_run_once():
    for restart in (True, False):
        world = World()
        await world.db.enable_whole_server(GUILD)
        world.say(GENERAL, ANN, "one two", days=2)
        await world.save_run()
        real = world.db.get_analysis_run
        reads = mock.AsyncMock(side_effect=real)
        with mock.patch.object(world.db, "get_analysis_run", reads):
            if restart:
                with world.discord():
                    await world.cog._resume(world.guild)
            else:
                await world.command("whole_server")
        check(
            reads.await_count == 1 and world.words == {ANN: 2},
            f"{'a restart' if restart else 'the command'} reads the saved run once ({reads.await_count})",
        )


# WC-C06-05


@scenario
async def a_channel_added_later_is_counted_up_to_then():
    """GENERAL was tracked from 10 days ago and MEMES from 4: what was sent in MEMES between the two was never counted."""
    for kind in ("server", "member"):
        world = World()
        with world.at(days=10):
            await world.db.add_watched_channels(GUILD, [GENERAL])
        with world.at(days=4):
            await world.db.add_watched_channels(GUILD, [MEMES])
        for days in (12, 6, 2):
            world.say(GENERAL, ANN, "one", days=days)
            world.say(MEMES, ANN, "one two three", days=days)
        name, target = ("whole_server", ()) if kind == "server" else ("single_user", [world.guild.get_member(ANN)])
        asked = await world.command(name, *target)
        check("counted up to when they did" in said(asked), f"{kind}: the question says so ({said(asked)!r})")
        await world.start(kind)
        check(world.words == {ANN: 7}, f"{kind}: MEMES is counted up to when it was added ({world.words})")


@scenario
async def a_search_starts_where_the_last_channel_was_added():
    """Discord's search is read from when the newest counted channel was added, also when that is an archived thread the cache doesn't hold, and counts what a crawl would."""
    old_thread = 7000
    for added, words in ((MEMES, 7), (old_thread, 7)):
        world = World()
        with world.at(days=10):
            await world.db.add_watched_channels(GUILD, [GENERAL])
        with world.at(days=4):
            await world.db.add_watched_channels(GUILD, [added])
        for days in (12, 6, 2):
            world.say(GENERAL, ANN, "one", days=days)
            world.say(added, ANN, "one two three", days=days)
        asked = []

        async def search(_route, *, params, world=world, asked=asked):
            asked.append(params["max_id"])
            hits = [
                {"id": str(at), "channel_id": str(channel_id), "content": text, "type": 0, "author": {"id": str(ANN)}}
                for channel_id, said_there in world.history.items()
                for at, _user, text in said_there
                if at < params["max_id"]
            ]
            hits.sort(key=lambda hit: -int(hit["id"]))
            return {
                "messages": [[hit | {"hit": True}] for hit in hits[: params["limit"]]],
                "total_results": len(hits),
                "threads": [{"id": str(old_thread), "parent_id": str(MEMES)}],
            }

        world.bot.http.request = search
        with mock.patch.object(A, "SEARCH_INTERVAL", 0):
            await world.start("member")
        check(world.words == {ANN: words}, f"a search counts {added} up to when it was added ({world.words})")
        check(
            asked and ago(days=4, minutes=1) < asked[0] < ago(days=4, minutes=-1),
            "and starts there, not at the command",
        )


@scenario
async def a_channel_no_longer_ignored_is_counted_too():
    world = World()
    with world.at(days=10):
        await world.db.enable_whole_server(GUILD)
        await world.db.add_ignored_channels(GUILD, [MEMES])
    with world.at(days=4):
        await world.db.remove_ignored_channels(GUILD, [MEMES])
    for days in (12, 6, 2):
        world.say(GENERAL, ANN, "one", days=days)
        world.say(MEMES, ANN, "one two three", days=days)
    await world.start()
    check(world.words == {ANN: 7}, f"what was sent while MEMES was ignored is counted ({world.words})")


@scenario
async def a_channel_taken_off_and_put_back():
    world = World()
    with world.at(days=10):
        await world.db.add_watched_channels(GUILD, [GENERAL, MEMES])
    with world.at(days=6):
        await world.db.remove_watched_channels(GUILD, [MEMES])
    with world.at(days=4):
        await world.db.add_watched_channels(GUILD, [MEMES])
    for days in (8, 5, 2):
        world.say(MEMES, ANN, "one two three", days=days)
    await world.start()
    check(world.words == {ANN: 3}, f"only the days it was off the list are counted ({world.words})")


@scenario
async def the_swear_jars_channels_over_time():
    """What the jar didn't listen to is counted by a swear run, whichever rule kept it out, and only once."""

    async def excluded(world, on):
        await world.db.jar_set_channel_rule(GUILD, [MEMES], "exclude" if on else None)

    async def ignored(world, on):
        await (world.db.add_ignored_channels if on else world.db.remove_ignored_channels)(GUILD, [MEMES])

    async def aged(world, on):
        world.guild.get_channel(MEMES).nsfw = True
        await world.db.jar_update(GUILD, skip_age_restricted=int(on))

    for name, rule in (("a jar rule", excluded), ("the ignore list", ignored), ("its age restriction", aged)):
        world = World()
        with world.at(days=10):
            await jar_on(world, "blorp")
            await rule(world, True)
        with world.at(days=4):
            await rule(world, False)
        for days in (12, 6, 2):
            world.say(GENERAL, ANN, "blorp", days=days)
            world.say(MEMES, BOB, "blorp", days=days)
        await world.start("swears")
        check(world.swears == {ANN: 1, BOB: 2}, f"a channel {name} kept out is counted ({world.swears})")
        world.read.clear()
        await world.start("swears")
        check(world.swears == {ANN: 1, BOB: 2}, f"{name}: and not again ({world.swears})")
        check(not world.read, f"{name}: nothing is read again ({world.read})")

    world = World()
    with world.at(days=10):
        await jar_on(world, "blorp")
    world.say(GENERAL, ANN, "blorp", days=12)
    world.kinds[world.say(GENERAL, BOB, "blorp", days=12)] = discord.MessageType.poll_result
    await world.start("swears")
    check(world.swears == {ANN: 1}, f"what Discord posts in a member's name isn't their swearing ({world.swears})")

    # Tracking that is reset while the jar stays on leaves it with no channel until tracking is set up again.
    world = World()
    with world.at(days=10):
        await jar_on(world, "blorp")
    with world.at(days=6):
        await world.db.reset_entire_server(GUILD, counts=True, jar=False)
    with world.at(days=4):
        await world.db.enable_whole_server(GUILD)
    for days in (8, 5, 2):
        world.say(GENERAL, ANN, "blorp", days=days)
    await world.start("swears")
    check(world.swears == {ANN: 1}, f"after a reset of tracking only the days without channels count ({world.swears})")
    await world.db.reset_entire_server(GUILD)
    left = world.rows("SELECT * FROM list_history")
    check(not left, f"a reset of everything leaves no list history ({left})")


@scenario
async def a_keyword_counted_everywhere_isnt_counted_twice():
    """A keyword set to every channel was counted live in MEMES before the server counted MEMES, so an analysis adds the rest of those messages only."""
    world = World()
    with world.at(days=10):
        await world.db.add_watched_channels(GUILD, [GENERAL])
        await world.db.add_keywords(GUILD, ["bruh"], "everywhere")
        await world.db.add_keywords(GUILD, ["yeet"], "server")
    with world.at(days=4):
        await world.db.add_watched_channels(GUILD, [MEMES])
    world.say(MEMES, ANN, "bruh yeet", days=6)
    world.say(MEMES, ANN, "bruh bruh yeet", days=12)
    await world.start()
    found = dict(world.rows("SELECT keyword, count FROM keyword_user WHERE guild_id = ?", GUILD))
    check(found == {"bruh": 2, "yeet": 2}, f"the hits it was heard with aren't added again ({found})")
    check(world.words == {ANN: 5}, f"and the words are ({world.words})")


@scenario
async def an_older_database_keeps_its_counts():
    """The lists of a server from before they were recorded are taken as what they always were, and a channel that holds counts as counted until the update, so nothing is counted twice."""
    world = World(channels=(GENERAL, MEMES, 3000))
    with world.at(days=10):
        await world.db.add_watched_channels(GUILD, [GENERAL])
    world.conn.execute("DELETE FROM list_history")
    # MEMES was tracked once and taken off again.
    world.conn.execute(
        "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis) VALUES (?, ?, ?, 2026, 1, 3, 1, 0, 0)",
        (GUILD, ANN, MEMES),
    )
    for sql, params in list_history.first_statements(ago(days=5)):
        world.conn.execute(translate(sql), params)
    world.conn.commit()
    world.db.forget_kept(GUILD)
    with world.at(days=3):
        await world.db.add_watched_channels(GUILD, [MEMES, 3000])
    for days in (8, 4, 1):
        world.say(GENERAL, ANN, "one", days=days)
        world.say(MEMES, BOB, "one two", days=days)
        world.say(3000, CAT, "one two three", days=days)
    await world.start()
    check(ANN not in world.words, f"a channel that was listed all along isn't counted again ({world.words})")
    check(world.words.get(BOB) == 2, f"one that held counts is counted from the update on ({world.words})")
    check(world.words.get(CAT) == 6, f"and one that held none is counted whole ({world.words})")


@scenario
async def a_long_list_history():
    """The stretches of a list history are what each row says of each moment, and reading thousands of changes takes one pass over them, because it holds everybody up."""

    def plainly(rows):
        """Each stretch worked out from every row."""
        since = min((started for name, _, started, _ in rows if name == list_history.KNOWN), default=None)
        if since is None:
            return []
        rows = [row for row in rows if row[0] in list_history.LISTS]
        moments = sorted({since, *(at for row in rows for at in row[2:] if at and at > since)})
        stretches = []
        for start, end in itertools.zip_longest(moments, moments[1:]):
            on = {
                (name, channel) for name, channel, began, ended in rows if began <= start and ended_after(ended, start)
            }
            listed = {name: {channel for held, channel in on if held == name} for name in list_history.LISTS}
            rules = dict.fromkeys(listed["jar_include"], "include") | dict.fromkeys(listed["jar_exclude"], "exclude")
            lists = list_history.Lists(listed["watched"], listed["ignored"], rules, not listed["jar_age"])
            stretches.append((start, end, lists))
        return stretches

    def ended_after(ended, moment):
        return ended is None or ended > moment

    picks, wrong = random.Random(11), []
    for _ in range(400):
        rows = [(list_history.KNOWN, 0, picks.randrange(6), None)] * (picks.random() < 0.95)
        for _ in range(picks.randrange(12)):
            began = picks.randrange(12)
            ended = picks.choice([None, began, began + picks.randrange(1, 8)])
            rows.append((picks.choice(list(list_history.LISTS)), picks.randrange(3), began, ended))
        if list_history.ListHistory(rows).stretches != plainly(rows):
            wrong.append(rows)
    check(not wrong, f"random histories give the stretches their rows say ({len(wrong)} wrong: {wrong[:1]})")

    rows = [(list_history.KNOWN, 0, 1, None)]
    rows += [("ignored", number % 5, 10 * number, 10 * number + 45) for number in range(1, 10_001)]
    began = time.perf_counter()
    stretches = list_history.ListHistory(rows).stretches
    took = time.perf_counter() - began
    check(len(stretches) > 10_000 and took < 2, f"20,000 changes are read in {took:.2f} s ({len(stretches)} stretches)")


@scenario
async def lists_changed_at_random():
    """Whatever was done to the lists, live counting and an analysis together count each message of a counted channel once."""
    picks = random.Random(5)
    channels = (GENERAL, MEMES, 3000)
    wrong = []
    for round_number in range(40):
        world = World(channels=channels)
        by_live, by_analysis, sent = 0, 0, []
        for hours in range(60, 0, -4):
            changes = [
                lambda world=world: world.db.enable_whole_server(GUILD),
                lambda world=world: world.db.switch_to_specific_mode(GUILD),
                lambda world=world: world.db.disable_server_tracking(GUILD),
                lambda world=world: world.db.clear_ignored_channels(GUILD),
                lambda world=world: world.db.clear_watched_channels(GUILD),
                *(
                    lambda world=world, change=change, channel_id=channel_id: change(GUILD, [channel_id])
                    for change in (world.db.add_watched_channels, world.db.add_ignored_channels) * 2
                    + (world.db.remove_watched_channels, world.db.remove_ignored_channels)
                    for channel_id in channels
                ),
            ]
            if picks.random() < 0.6:
                with world.at(hours=hours):
                    await picks.choice(changes)()
            lists = await world.db.get_guild_tracking_config(GUILD)
            for channel_id in channels:
                world.say(channel_id, ANN, "one", hours=hours - 2)
                live = A.check_channel_with_config(world.guild, channel_id, *lists)[0]
                sent.append((channel_id, live))
        if not lists[0]:
            await world.db.enable_whole_server(GUILD)
            lists = await world.db.get_guild_tracking_config(GUILD)
        for channel_id, live in sent:
            if A.check_channel_with_config(world.guild, channel_id, *lists)[0]:
                by_live += live
                by_analysis += not live
        await world.start(picks.choice(("server", "member")))
        if world.words.get(ANN, 0) != by_analysis:
            wrong.append((round_number, world.words.get(ANN, 0), by_analysis, by_live))
    check(not wrong, f"40 random histories are counted once each ({wrong[:4]})")


@scenario
async def members_are_loaded_for_rules_that_go_by_roles():
    """A member the cache doesn't hold when a run starts or goes on is asked for when a rule goes by roles, or they would be counted as having none."""
    muted = 77
    for how in ("a resumed run", "a search"):
        for rule in ("an ignored role", "a keyword's role", "no role"):
            world = World()
            world.guild._add_role(discord.Role(guild=world.guild, state=world.state, data=role_payload(muted, 2)))
            await world.db.enable_whole_server(GUILD)
            if rule == "an ignored role":
                await world.db.save_settings(GUILD, {}, ignored_roles=[muted])
            elif rule == "a keyword's role":
                await world.db.add_keywords(GUILD, ["bruh"])
                kept = (await world.db.get_rules(GUILD)).keyword("bruh")
                changed = replace(kept, people_mode="ignore", roles=frozenset({muted}))
                check(await world.db.save_keyword_rule(GUILD, changed) is None, "the keyword's rule is saved")
            world.say(GENERAL, BOB, "bruh one", days=2)
            del world.guild._members[BOB]
            asked = []

            async def query_members(guild, *, user_ids, limit, cache, asked=asked):
                asked.append((user_ids, limit, cache))
                guild._add_member(discord.Member(data=member_payload(BOB, muted), guild=guild, state=guild._state))

            with mock.patch.object(discord.Guild, "query_members", query_members), world.discord():
                if how == "a resumed run":
                    await world.save_run("server", [BOB])
                    await world.cog._resume(world.guild)
                else:
                    gone = SimpleNamespace(id=BOB, mention=f"<@{BOB}>")

                    async def search(*_args, world=world):
                        ((at, user, text),) = world.history[GENERAL]
                        hit = {"id": str(at), "channel_id": str(GENERAL), "content": text, "author": {"id": str(user)}}
                        return {"messages": [[hit]] if _args[2] > at else [], "total_results": 1}

                    with mock.patch.object(world.cog, "_search", search):
                        await world.cog.run_member(world.interaction(), gone)
            hits = world.rows("SELECT SUM(count) FROM keyword_user")[0][0]
            check(asked == ([] if rule == "no role" else [([BOB], 1, True)]), f"{how}, {rule}: asked for {asked}")
            words = {} if rule == "an ignored role" else {BOB: 2}
            check((world.words, hits) == (words, None), f"{how}, {rule}: counts {world.words}, {hits} hits")


@scenario
async def settings_changed_while_a_run_was_interrupted():
    """Its two parts are counted by different settings, and the result says so."""

    async def ignore_a_channel(world):
        await world.db.add_ignored_channels(GUILD, [3000])

    async def add_a_keyword(world):
        await world.db.add_keywords(GUILD, ["bruh"])

    async def count_no_links(world):
        await world.db.save_settings(GUILD, {"track_links": False})

    async def nothing(_world):
        return None

    for change, told in ((ignore_a_channel, True), (add_a_keyword, True), (count_no_links, True), (nothing, False)):
        for begun in (True, False):
            world = World()
            with world.at(days=5):
                await world.db.enable_whole_server(GUILD)
            await world.save_run("server", cutoff=ago(days=1))
            if begun:
                world.conn.execute("INSERT INTO analysis_run_channels VALUES (?, ?, 1, 'reading')", (GUILD, GENERAL))
                world.conn.commit()
            await change(world)
            with world.discord():
                await world.cog._resume(world.guild)
            check(
                ("Settings changed" in world.status.last) == (told and begun) and world.analyzed,
                f"{change.__name__}, {'partway' if begun else 'nothing read yet'}: the result {'says so' if told and begun else 'has no note'}",
            )


# WC-C06-09


@scenario
async def nothing_is_analyzed_while_nothing_is_counted():
    """With every kind of count off, or only keywords counted and none set, a run would mark everyone analyzed with nothing counted for them."""
    kinds = ("words", "messages", "files", "stickers", "links", "unicode_emojis", "custom_emojis")
    only_keywords = {f"track_{kind}": False for kind in kinds}
    for name, changes, keywords, refuses in (
        ("everything off", {**only_keywords, "track_keywords": False}, ["gg"], True),
        ("only keywords, and none", only_keywords, [], True),
        ("only keywords, with one", only_keywords, ["gg"], False),
        ("a new server", {}, [], False),
    ):
        for how in ("whole_server", "single_user", "start", "resume"):
            world = World()
            with world.at(days=5):
                await world.db.enable_whole_server(GUILD)
                await world.db.add_keywords(GUILD, keywords)
            if how == "resume":
                await world.save_run("server", cutoff=ago(seconds=1))
            await world.db.save_settings(GUILD, changes)
            if how == "resume":
                with world.discord():
                    await world.cog._resume(world.guild)
                shown = world.status.last
            elif how == "start":
                shown = (await world.start("server")).card.last
            else:
                shown = said(await world.command(how, *([world.guild.get_member(BOB)] if how == "single_user" else [])))
            check(
                ("Every kind of count for messages is off" in shown) == refuses and not (refuses and world.analyzed),
                f"{name}, {how}: {'refused' if refuses else 'goes on'} ({shown[:80]!r})",
            )
            if how == "resume" and refuses:
                check(world.runs == [(GUILD, "server")], f"{name}: the interrupted run is kept for later")


# WC-C06-10


@scenario
async def progress_stops_when_discord_refuses_it():
    """Edits of a message that is gone, or of a channel closed to the bot, aren't asked for again every few seconds. The result is tried once more, and an error that passes stops nothing."""
    gone, closed, ran_out, broken = refused(404, 10008), refused(403, 50001), refused(401, 50027), refused(503)
    for name, message_errors, interaction_errors, edits in (
        # `edits` are the ones asked for by five refreshes and the result: (of the message, of the interaction)
        ("deleted message", [gone] * 9, [ran_out] * 9, (1, 1)),
        ("deleted message, interaction still good", [gone] * 9, [], (1, 6)),
        ("closed channel", [closed] * 9, [ran_out] * 9, (2, 1)),
        ("closed channel, open again for the result", [closed], [ran_out] * 9, (2, 1)),
        ("Discord failing twice", [broken] * 2, [broken] * 2, (6, 2)),
        ("nothing wrong", [], [], (6, 0)),
    ):
        asked, shown = [0, 0], []

        def edit(index, errors, asked=asked, shown=shown):
            left = list(errors)

            async def run(*, view):
                asked[index] += 1
                if left:
                    raise left.pop(0)
                shown.append(text_of(view))

            return run

        message = SimpleNamespace(id=1, channel=SimpleNamespace(id=2), edit=edit(0, message_errors))
        interaction = SimpleNamespace(edit_original_response=edit(1, interaction_errors))
        status = A.StatusMessage(message, interaction)
        cog = World().cog
        with mock.patch.object(A, "PROGRESS_INTERVAL", 0), mock.patch.object(A.log, "warning") as warned:
            enough, rendered = asyncio.Event(), []

            def render(enough=enough, rendered=rendered):
                if len(rendered) == 5:
                    enough.set()
                    raise asyncio.CancelledError
                rendered.append(1)
                return A.create_v2_view("Progress", "x")

            async with cog._live_status(status, render):
                await enough.wait()
            await status.show(A.create_v2_view("Result", "x"))
        check(tuple(asked) == edits, f"{name}: the edits asked for {tuple(asked)}")
        lost = name in ("deleted message", "closed channel")
        check(("Result" in "".join(shown)) != lost, f"{name}: the result {'has nowhere to go' if lost else 'shows'}")
        check(warned.call_count <= 2, f"{name}: {warned.call_count} warnings")


@scenario
async def the_question_has_one_answer():
    """Cancel pressed while Start is being answered changes nothing, a question that runs out stays quiet when Discord fails, and one left from before the cog closed starts nothing."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    view = A.AnalyzeConfirmView(world.cog, ANN, [], A.LiveCoverage([], {}, ago(seconds=1)))
    start, cancel = world.interaction(), world.interaction()
    with world.discord():
        await asyncio.gather(view._confirm(start), view._cancel(cancel))
    check(not any("cancelled" in text for text in cancel.card.shown), f"no card says cancelled ({cancel.card.shown})")
    check(world.analyzed == {ANN, BOB, CAT}, "and the analysis ran")

    async def fails(*, view):
        raise TimeoutError

    view = A.AnalyzeConfirmView(world.cog, ANN, [], A.LiveCoverage([], {}, ago(seconds=1)))
    await view.grey_out(SimpleNamespace(edit=fails), None)

    world.cog._closed = True
    told = world.interaction()
    await view._confirm(told)
    check("restarting" in said(told) and "Starting" not in said(told), f"a closed cog starts nothing ({said(told)!r})")
    check(not world.cog.running_guilds, "and keeps no server busy")


# WC-C06-11


@scenario
async def a_final_write_whose_commit_was_lost():
    """The write may have reached the database, so what was kept from before it is read again."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    reset_at = ago(days=1)
    noted = int(discord.utils.snowflake_time(reset_at).timestamp() * 1000)
    world.conn.execute("DELETE FROM guild_settings WHERE name = 'update_notice'")
    world.conn.execute(
        "INSERT INTO guild_settings (guild_id, name, value) VALUES (?, 'update_notice', ?)", (GUILD, str(noted))
    )
    world.conn.commit()
    await world.db.mark_update_notice_seen(GUILD, ANN)
    await world.save_run()
    added = world.db.counts_added(GUILD)
    committed = world.conn.commit

    async def lost(session):
        committed()
        raise OSError("the connection was lost")

    async with world.db.db_session:
        session_type = type(world.db.db)
    results = {ANN: ({(GENERAL, 2026, 1): [1, 1, 0, 0]}, {(GENERAL, "gg", 2026, 1): 1})}
    with mock.patch.object(session_type, "commit", lost):
        try:
            await world.db.finish_analysis_run(
                GUILD, results, [ANN], reanalysis_since=discord.utils.utcnow().timestamp()
            )
            raised = None
        except Exception as error:
            raised = error
    check(isinstance(raised, database.CommitOutcomeUnknown), f"nobody can say whether it was saved ({raised!r})")
    check(world.words == {ANN: 1}, "and it was")
    check(not await world.db.update_notice_seen(GUILD, ANN), "who has seen the update note is read again")
    check(world.db.counts_added(GUILD) != added, "and so are the keyword totals kept")


@scenario
async def counts_added_in_more_servers_than_are_kept():
    """A server dropped from the list never reads as if nothing was added to it, which a keyword total kept from before would match."""
    db = World().db
    results = {ANN: ({(GENERAL, 2026, 1): [1, 1, 0, 0]}, {(GENERAL, "gg", 2026, 1): 1})}
    with mock.patch.object(database, "MAX_KEPT_GUILDS", 1):
        seen = [db.counts_added(GUILD)]
        for guild_id in (GUILD, GUILD + 1, GUILD, GUILD + 1):
            db._note_counts_added(guild_id, results)
            if guild_id == GUILD:
                seen.append(db.counts_added(GUILD))
        seen.append(db.counts_added(GUILD))
    check(len(set(seen[:3])) == 3, f"each time counts were added has its own number ({seen})")
    check(seen[-1] not in seen[:2], f"and a dropped server's isn't one from before ({seen})")


@scenario
async def deleted_members_are_not_in_the_numbers():
    """Someone whose data was deleted during the run isn't among the members its cards speak of."""
    world = World()
    await world.save_run("swears")
    record = await world.db.get_analysis_run(GUILD)
    record["totals"] = '{"credited": [11, 12], "swears": 4, "swear_members": [11, 12]}'
    run = A.CrawlRun(GUILD, record, A.LiveCoverage([], {}, record["cutoff"]), {ANN})
    before = run.credited_count(), run.live_swears()
    run.tally(CAT).monthly[(GENERAL, 2026, 1)] = [1, 1, 0, 0]
    run.swears[ANN][GENERAL] = 1
    check(before == (1, (4, 1)), f"the saved ones are left out ({before})")
    check(run.live_swears()[1] == 1, f"and the ones since ({run.live_swears()})")


# WC-C06-12


@scenario
async def the_card_says_what_is_read():
    """A reset or a re-analysis that came after tracking started is where the skipped messages begin, not the day tracking started."""
    started, wiped = ago(days=300), ago(days=20)

    def day(moment):
        return f"<t:{int(discord.utils.snowflake_time(moment).timestamp())}:D>"

    for name, markers, how, since, later in (
        ("no reset", [], "whole_server", "Tracking started", False),
        ("everyone reset", [(0, 0)], "whole_server", "Counts were reset", False),
        ("everyone reset", [(0, 0)], "single_user", "Counts were reset", False),
        ("this member reset", [(BOB, 0)], "single_user", "Counts were reset", False),
        ("one of the members reset", [(BOB, 0)], "whole_server", "Tracking started", True),
        ("another member reset", [(CAT, 0)], "single_user", "Tracking started", False),
        ("one channel reset", [(0, MEMES)], "single_user", "Tracking started", True),
    ):
        world = World()
        with mock.patch.object(database, "now_snowflake", lambda: started):
            await world.db.enable_whole_server(GUILD)
        for user_id, channel_id in markers:
            world.conn.execute("INSERT INTO count_resets VALUES (?, ?, ?, ?)", (GUILD, user_id, channel_id, wiped))
        world.conn.commit()
        text = said(await world.command(how, *([world.guild.get_member(BOB)] if how == "single_user" else [])))
        date = day(started if since == "Tracking started" else wiped)
        check(
            f"{since} {date}" in text and ("later reset" in text) == later,
            f"{name}, {how}: {since}{', and what a later reset deleted' if later else ''} ({text[60:330]!r})",
        )


@scenario
async def the_card_names_only_keywords_that_count():
    async def shown(keywords, *, ignored=(), how="whole_server", **changes):
        world = World()
        await world.db.enable_whole_server(GUILD)
        await world.db.add_keywords(GUILD, [name for name in keywords])
        for name, mode in keywords.items():
            if mode != "server":
                rule = replace((await world.db.get_rules(GUILD)).keyword(name), channel_mode=mode)
                await world.db.save_keyword_rule(GUILD, rule)
        if ignored:
            await world.db.add_ignored_channels(GUILD, ignored)
        await world.db.save_settings(GUILD, changes)
        text = said(await world.command(how, *([world.guild.get_member(BOB)] if how == "single_user" else [])))
        interaction = await world.start("server")
        return text, interaction.card.last

    for how in ("whole_server", "single_user"):
        text, result = await shown({"gg": "server"}, how=how, track_keywords=False)
        check("turned off" in text and "gg" not in text, f"{how}: keywords that are turned off aren't listed")
        check("Keywords" not in result, f"{how}: nor in the result")
        text, _ = await shown({"gg": "everywhere"}, how=how, ignored=[MEMES])
        check("only read in tracked channels" in text, f"{how}: a keyword that counts everywhere has a note")
    for name, keywords, ignored in (
        ("nothing is ignored", {"gg": "everywhere"}, []),
        ("no keyword reaches it", {"gg": "server"}, [MEMES]),
    ):
        text, _ = await shown(keywords, ignored=ignored)
        check("`gg`" in text and "only read in tracked" not in text, f"no such note when {name}")
    long = {f"kw{index:02}" + "x" * 246: "server" for index in range(18)}
    text, _ = await shown(long)
    check(
        text.count("`kw") >= 8 and len(text) <= 4000,
        f"a list of very long keywords is cut and not left out ({text.count('`kw')} of 18, {len(text)} characters)",
    )


# WC-C06-13


@scenario
async def odd_rows_and_a_bot_without_bans():
    """A digit that int() refuses in the update note's row stops neither the server's rules nor the end of a run, and nobody banned yet is no error."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.conn.execute("DELETE FROM guild_settings WHERE name = 'update_notice'")
    world.conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, 'update_notice', '²')", (GUILD,))
    world.conn.commit()
    del world.bot.blacklisted
    world.say(GENERAL, ANN, "one two", days=2)
    interaction = await world.start("server")
    check(world.words == {ANN: 2} and not world.runs, f"the run ends ({interaction.card.last[:80]!r})")
    check(world.analyzed == {ANN, BOB, CAT}, f"and everyone is analyzed ({world.analyzed})")


# WC-C06-14


@scenario
async def a_search_in_a_server_that_is_wiped():
    """The card speaks of the server's data and not of the member's, whichever step the deletion falls in."""
    for when in ("searching", "search refused", "saving"):
        world = World()
        await world.db.enable_whole_server(GUILD)

        async def wiped(*_args, when=when, world=world, **_options):
            await world.cog.forget_target(GUILD, "server")
            if when == "search refused":
                raise A.SearchUnavailable("search is off")

        real = world.db.save_retroactive_results

        async def save(*args, wiped=wiped, real=real, **options):
            await wiped()
            return await real(*args, **options)

        found = mock.AsyncMock()
        with (
            mock.patch.object(world.cog, "_search_member", found if when == "saving" else wiped),
            mock.patch.object(world.db, "save_retroactive_results", save if when == "saving" else real),
        ):
            interaction = await world.start("member")
        shown = interaction.card.last
        check(
            "This server's data was reset or deleted" in shown and not world.analyzed and not world.runs,
            f"{when}: the card says so ({shown!r})",
        )


# WC-C06-15


@scenario
async def a_restart_in_the_middle():
    """A run of each kind, stopped by a restart between two channels, ends by itself with the numbers of one that was never stopped, and reads no channel twice."""
    for kind in ("server", "member", "swears"):
        found = []
        for stopped in (False, True):
            world = World()
            await world.db.enable_whole_server(GUILD)
            await jar_on(world, "drat")
            for user_id in (ANN, BOB):
                for channel_id in (GENERAL, MEMES):
                    world.say(channel_id, user_id, "oh drat it", days=3)
                    world.say(channel_id, user_id, "one two", days=2)
            waiting = asyncio.Event()

            async def hold(channel, waiting=waiting):
                if channel.id == MEMES:
                    waiting.set()
                    await asyncio.Event().wait()

            world.on_read = hold if stopped else None
            with mock.patch.object(A, "CHECKPOINT_INTERVAL", 0.01):
                running = asyncio.create_task(world.start(kind))
                if stopped:
                    await waiting.wait()
                    while not world.rows("SELECT 1 FROM analysis_run_channels WHERE status = 'done'"):
                        await asyncio.sleep(0.005)
                    await world.cog.cog_unload()
                    check(not world.analyzed, f"{kind}: nobody is analyzed when the bot stops")
                await asyncio.wait({running})
            if stopped:
                world.on_read = None
                world.new_cog()
                with world.discord():
                    await world.cog._start_up_once()
                    await asyncio.gather(*world.cog._tasks)
                check(world.read.count(GENERAL) == 1, f"{kind}: the channel that was done isn't read again")
            check(not world.runs and not world.cog.running_guilds, f"{kind}: nothing is left {stopped=}")
            found.append((world.words, world.swears, world.analyzed))
        expected = {
            "server": ({ANN: 10, BOB: 10}, {}, {ANN, BOB, CAT}),
            "member": ({ANN: 10}, {}, {ANN}),
            "swears": ({}, {ANN: 2, BOB: 2}, set()),
        }[kind]
        check(found == [expected, expected], f"{kind}: the same numbers with and without the restart ({found})")


# What a deletion, a list change or a new keyword around an analysis does to its numbers


@scenario
async def a_deleted_members_share_isnt_in_the_totals():
    """The card and the saved run leave out what was counted for someone whose data was deleted during the run, whether a checkpoint had saved it or not."""
    for kind in ("server", "swears"):
        for when in ("before a checkpoint", "after a checkpoint"):
            world = World()
            await world.db.enable_whole_server(GUILD)
            await jar_on(world, "drat")
            for user_id in (ANN, BOB):
                for _ in range(5):
                    world.say(GENERAL, user_id, "oh drat it", days=3)
                    world.say(MEMES, user_id, "oh drat it", days=2)
            saved = []

            async def delete(channel, world=world, when=when, saved=saved):
                if channel.id != MEMES or saved:
                    return
                saved.append(None)
                while when == "after a checkpoint" and not world.rows(
                    "SELECT 1 FROM analysis_run_channels WHERE status = 'done'"
                ):
                    await asyncio.sleep(0.005)
                await stored_data.delete(world.bot, ANN, "user")
                if when == "after a checkpoint":
                    before = world.rows("SELECT totals FROM analysis_runs")
                    while world.rows("SELECT totals FROM analysis_runs") == before:
                        await asyncio.sleep(0.005)
                saved[:] = [json.loads(totals) for (totals,) in world.rows("SELECT totals FROM analysis_runs")]

            world.on_read = delete
            world.bot.cogs = {"AnalyzeChat": world.cog}
            interval = 0.01 if when == "after a checkpoint" else 60
            with mock.patch.object(A, "CHECKPOINT_INTERVAL", interval):
                interaction = await world.start(kind)
            shown = interaction.card.shown[-1]
            if kind == "server":
                check(
                    world.words == {BOB: 30} and "**30** words" in shown and "**10** messages" in shown,
                    f"{kind}, {when}: only what is in the tables is added up ({world.words}, {shown!r})",
                )
            else:
                check(
                    world.swears == {BOB: 10} and "**10** past swears from 1 member(s)" in shown,
                    f"{kind}, {when}: only what is in the tables is added up ({world.swears}, {shown!r})",
                )
            if when == "after a checkpoint":
                name = "words" if kind == "server" else "swears"
                check(
                    [totals[name] for totals in saved] == [15 if kind == "server" else 5],
                    f"{kind}: and the saved run has the others' ({saved})",
                )


@scenario
async def a_failed_checkpoint_keeps_the_shares_right():
    """Counts that are put back after a write that failed are in a member's share once, not twice."""
    world = World()
    await world.save_run()
    run = A.CrawlRun(GUILD, await world.db.get_analysis_run(GUILD), A.LiveCoverage([], {}, ago()), set())
    moment = discord.utils.utcnow()
    for user_id in (ANN, BOB):
        run.tally(user_id).add(GENERAL, moment, MessageStats(3, 0, 0, {"bruh": 2}), None)
        run.swears[user_id][GENERAL] = 4
    for _ in range(2):
        run.flush()
        run.flush_swears()
        run.restore()
    run.flush()
    run.flush_swears()
    run.confirm_saved({})
    run.tally(ANN).add(GENERAL, moment, MessageStats(5, 0, 0, {"yeet": 1}), None)
    run.swears[ANN][GENERAL] = 1
    run.forgotten.add(ANN)
    totals = run.live_totals()
    found = totals.words, totals.messages, {k: n for k, n in totals.keywords.items() if n}, run.live_swears()
    check(found == (3, 1, {"bruh": 2}, (4, 1)), f"what is left is the other member's ({found})")


@scenario
async def a_crawl_with_nobody_left_stops():
    """A crawl for one member ends as soon as their data is deleted, and doesn't read the rest of the server for nobody."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    for minute in range(300):
        world.say(GENERAL, ANN, "one two", days=3, minutes=minute)

    async def delete(_channel):
        await stored_data.delete(world.bot, ANN, "user")

    world.on_read = delete
    world.bot.cogs = {"AnalyzeChat": world.cog}
    interaction = await world.start("member")
    check(world.given <= 2, f"nothing more is read ({world.given} messages)")
    check(not world.words and not world.analyzed and not world.runs, "and nothing is saved or left")
    check("deleted" in interaction.card.shown[-1], f"the card says so ({interaction.card.shown[-1]!r})")


@scenario
async def a_delete_after_an_analysis_that_didnt_read_the_channel():
    """Deleting an old message takes out nothing when the analysis of its author passed its channel over: while it was ignored, or because it was added only during the run."""

    async def deleted_later(world, message_id, text):
        for name, value in (("user", SimpleNamespace(id=999)), ("cached_messages", [])):
            setattr(world.bot, name, value)
        world.bot.tree = SimpleNamespace(add_command=lambda _: None)
        await world.db.flush_activity()
        before = world.words
        await Counter(world.bot).on_message_delete(
            SimpleNamespace(
                id=message_id,
                created_at=discord.utils.snowflake_time(message_id),
                guild=world.guild,
                channel=world.guild.get_channel(MEMES),
                content=text,
                attachments=[],
                stickers=[],
                webhook_id=None,
                is_system=lambda: False,
                author=world.guild.get_member(ANN),
            )
        )
        await world.db.flush_activity()
        return before, world.words

    for read in (False, True):
        world = World()
        with world.at(days=10):
            await world.db.enable_whole_server(GUILD)
        world.say(GENERAL, ANN, "a b c d e f g h", days=6)
        old = world.say(MEMES, ANN, "one two", days=6)
        with world.at(days=5):
            await world.db.reset_counts(GUILD)
        if not read:
            with world.at(days=4):
                await world.db.add_ignored_channels(GUILD, [MEMES])
        await world.start("member")
        await asyncio.sleep(0.005)
        await world.db.remove_ignored_channels(GUILD, [MEMES])
        before, after = await deleted_later(world, old, "one two")
        want = ({ANN: 10}, {ANN: 8}) if read else ({ANN: 8}, {ANN: 8})
        check((before, after) == want, f"ignored during the analysis, {not read}: {before}, then {after}")

    world = World()
    with world.at(days=10):
        await world.db.add_watched_channels(GUILD, [GENERAL])
    world.say(GENERAL, ANN, "one two three four", days=12)
    old = world.say(MEMES, ANN, "one two", days=6)

    async def add(_channel):
        world.on_read = None
        await asyncio.sleep(0.005)
        await world.db.add_watched_channels(GUILD, [MEMES])
        await asyncio.sleep(0.005)

    world.on_read = add
    await world.start("member")
    before, after = await deleted_later(world, old, "one two")
    check((before, after) == ({ANN: 4}, {ANN: 4}), f"added during the analysis: {before}, then {after}")


@scenario
async def a_far_reaching_keyword_added_after_the_message():
    """A keyword set to every channel is counted in the older messages of a channel added later when it is newer than they are, and not when they were counted with it: also after its rule was changed, or after it was taken off the list and put back."""
    for name, change, want in (
        ("added after the message", None, {"bruh": 1, "yeet": 1}),
        ("there before it", "before", {"bruh": 1, "yeet": 1}),
        ("there before it, its rule changed since", "changed", {"bruh": 1, "yeet": 1}),
        ("there before it, taken off and put back", "again", {"bruh": 1, "yeet": 1}),
    ):
        world = World()
        with world.at(days=10):
            await world.db.add_watched_channels(GUILD, [GENERAL])
            if change:
                await world.db.add_keywords(GUILD, ["bruh"], "everywhere")
        sent = world.say(MEMES, ANN, "bruh yeet", days=6)
        if change:
            # As the live counter kept it: MEMES wasn't counted then, so only the keyword that reaches it was.
            at = discord.utils.snowflake_time(sent)
            await world.db.queue_activity(GUILD, ANN, MEMES, at.year, at.month, keywords={"bruh": 1})
            await world.db.flush_activity()
        with world.at(days=3):
            if change == "changed":
                await world.db.save_keyword_rule(
                    GUILD, KeywordRule("bruh", channel_mode="everywhere", once_per_message=True)
                )
            if change == "again":
                await world.db.remove_keywords(GUILD, ["bruh"])
        with world.at(days=2):
            await world.db.add_keywords(GUILD, ["bruh"], "everywhere")
            await world.db.add_keywords(GUILD, ["yeet"], "server")
            await world.db.add_watched_channels(GUILD, [MEMES])
        await world.start()
        found = dict(world.rows("SELECT keyword, count FROM keyword_user WHERE guild_id = ?", GUILD))
        check(found == want, f"{name}: every hit is counted once ({found})")

    world = World()
    with world.at(days=5):
        await world.db.add_keywords(GUILD, ["bruh"], "everywhere")
        (added,) = (await world.db.get_rules(GUILD)).keywords
    opened = replace(added, added_at=0)
    await world.db.save_keyword_rule(GUILD, replace(opened, alert_mode="milestone"), base=opened)
    await world.db.save_keyword_rule(GUILD, replace(opened, once_per_message=True))
    (kept,) = (await world.db.get_rules(GUILD)).keywords
    check(kept.added_at == added.added_at > 0, "saving a rule never changes when its keyword was added")


async def main():
    for method in SCENARIOS:
        try:
            await asyncio.wait_for(method(), 10)
        except Exception as error:
            traceback.print_exc()
            check(False, f"{method.__name__} ran to its end ({type(error).__name__}: {error})")
    print(f"\n{len(FAILS)} failed" if FAILS else "\nAll checks passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    # Set before the cog is used, so no check waits for a retry or a progress edit.
    A.CRAWL_RETRY_SECONDS = 0.01
    sys.exit(asyncio.run(main()))
