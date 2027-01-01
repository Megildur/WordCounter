"""Checks how /analyze_chat searches, crawls and answers its commands, with the real cog on the real database methods (over SQLite), as wc_analysis_state_check does. Only Discord's answers are made up.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_analyze_chat_check.py
"""

import asyncio
import itertools
import json
import logging
import os
import sys
import time
import traceback
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from asyncmy.errors import OperationalError  # noqa: E402
from hidden_channels import GUILD, member_payload, role_payload  # noqa: E402
from wc_analysis_state_check import ANN, BOB, CAT, GENERAL, MEMES, World, ago, jar_on, refused, said  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs.utils import resilience, stored_data  # noqa: E402
from cogs.utils.database import CommitOutcomeUnknown  # noqa: E402
from cogs.utils.mysql import LostCommit  # noqa: E402
from cogs.utils.rules import KeywordRule  # noqa: E402

FAILS = []
SCENARIOS = []
MUTED, STAFF = 555, 777


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def scenario(method):
    SCENARIOS.append(method)
    return method


def hit(message_id, channel_id, text, user_id=ANN, **marks):
    """A message as Discord's search sends it. `marks` is what it says of the message being a hit, which it can leave out."""
    return {
        "id": str(message_id),
        "channel_id": str(channel_id),
        "author": {"id": str(user_id)},
        "content": text,
        "type": 0,
        "attachments": [],
        **marks,
    }


def searchable(world, groups):
    """Has Discord's search answer with these groups of messages, each found by its hit, newest first. Returns the `max_id` of every request."""
    asked = []

    async def request(_route, *, params):
        asked.append(params["max_id"])
        found = [group for group in groups if int(group[-1]["id"]) < params["max_id"]]
        found.sort(key=lambda group: -int(group[-1]["id"]))
        return {"messages": found[: params["limit"]], "total_results": len(groups)}

    world.bot.http.request = request
    return asked


async def analyze(world, target):
    """Counts one member, given as the command gives them: read from the interaction, whether or not the cache has them."""
    interaction = world.interaction()
    with world.discord():
        await world.cog.run_member(interaction, target)
    return interaction


# WC-C07-01


def not_cached(world, *role_ids):
    """ANN as the interaction brings them, with roles, in a server whose cache doesn't have them."""
    for role_id in (MUTED, STAFF):
        role = discord.Role(guild=world.guild, state=world.state, data=role_payload(role_id, 2))
        world.guild._roles[role_id] = role
    world.guild._members.pop(ANN, None)
    return discord.Member(data=member_payload(ANN, *role_ids), guild=world.guild, state=world.state)


@scenario
async def the_picked_member_keeps_their_roles():
    """The command brings the member with their roles, so the role rules hold for them also when the cache doesn't have them and Discord doesn't send them either."""

    async def no_answer(*_args, **_options):
        raise TimeoutError

    for path in ("search", "history"):
        for role_id, words, keywords in ((MUTED, {}, {}), (STAFF, {ANN: 3}, {"secret": 1})):
            world = World()
            await world.db.enable_whole_server(GUILD)
            await world.db.save_settings(GUILD, {}, ignored_roles=[MUTED])
            await world.db.add_keywords(GUILD, ["secret"])
            await world.db.save_keyword_rule(GUILD, KeywordRule("secret", people_mode="only", roles=frozenset({STAFF})))
            target = not_cached(world, role_id)
            message_id = world.say(GENERAL, ANN, "a secret word", days=2)
            if path == "search":
                searchable(world, [[hit(message_id, GENERAL, "a secret word", hit=True)]])
            with mock.patch.object(discord.Guild, "query_members", no_answer), mock.patch.object(A.log, "warning"):
                interaction = await analyze(world, target)
            found = dict(world.rows("SELECT keyword, count FROM keyword_user WHERE guild_id = ?", GUILD))
            check(
                world.words == words and found == keywords,
                f"{path}: a member with role {role_id} counts by the rules for it ({world.words}, {found})",
            )
            if role_id == MUTED:
                check(
                    "has a role" in interaction.card.last, f"{path}: and the card says why ({interaction.card.last!r})"
                )
                continue
            shown = interaction.card.views[-1].walk_children()
            pictures = [item for item in shown if isinstance(item, discord.ui.Thumbnail)]
            check(len(pictures) == 1, f"{path}: and the summary shows their avatar")


@scenario
async def only_the_hits_of_a_search_count():
    """Discord sends a hit with messages from around it. One by the same member that isn't marked would move the search past everything sent between the two."""
    ids = {name: ago(days=days) for name, days in (("around", 9), ("other", 5), ("hit", 2))}
    groups = [
        [hit(ids["around"], GENERAL, "around it"), hit(ids["hit"], GENERAL, "one", hit=True)],
        [hit(ids["other"], 2000, "one two", hit=True)],
    ]
    world = World()
    await world.db.enable_whole_server(GUILD)
    asked = searchable(world, groups)
    await analyze(world, world.guild.get_member(ANN))
    check(world.words == {ANN: 3}, f"what was sent between a hit and the message around it is counted ({world.words})")
    check(ids["around"] not in asked, "and the search never goes on from a message that isn't a hit")

    unmarked = {"messages": [[hit(5, GENERAL, "x")], [hit(4, GENERAL, "y", hit=False), hit(3, GENERAL, "z", hit=True)]]}
    found = A.AnalyzeChat._author_hits(unmarked, ANN, 10)
    check(sorted(found) == [3, 5], f"a group in which nothing is marked is taken whole ({sorted(found)})")


# WC-C08-10


@scenario
async def what_discord_posts_for_a_member():
    """Discord posts a poll's results, and the message a thread was started from, under a member's name. Neither is a message they sent."""
    TOTALS = "SELECT metric, SUM(count) FROM daily_counts GROUP BY metric"
    for path in ("search", "history"):
        world = World()
        await world.db.enable_whole_server(GUILD)
        sent = {world.say(GENERAL, ANN, "one two", days=5): discord.MessageType.default}
        for days, kind in ((3, discord.MessageType.poll_result), (2, discord.MessageType.thread_starter_message)):
            message_id = world.say(GENERAL, ANN, "", days=days)
            sent[message_id] = world.kinds[message_id] = kind
        if path == "search":
            texts = {message_id: text for message_id, _, text in world.history[GENERAL]}
            searchable(world, [[hit(one, GENERAL, texts[one], hit=True, type=sent[one].value)] for one in sent])
        await analyze(world, world.guild.get_member(ANN))
        found = {metric: count for metric, count in world.rows(TOTALS) if count}
        check(found == {"words": 2, "messages": 1}, f"{path}: only what the member sent is counted ({found})")


# WC-C07-02


class Fake:
    """A channel with `count` messages in it, whose requests are noted in `log` and raise `errors` first, in order."""

    def __init__(self, channel_id, log, count=1, errors=()):
        self.id, self.log, self.count, self.errors = channel_id, log, count, list(errors)

    async def history(self, *, limit=None, before=None):
        # As discord.py reads it: a request brings up to 100 messages.
        start = min(self.count, before.id - 1)
        given = 0
        while True:
            self.log.append(self.id)
            await asyncio.sleep(0)
            if self.errors:
                raise self.errors.pop(0)
            page = range(start, max(0, start - (100 if limit is None else min(100, limit - given))), -1)
            for message_id in page:
                given += 1
                yield SimpleNamespace(id=message_id, author=SimpleNamespace(id=BOB))
            start -= len(page)
            if len(page) < 100 or given == limit:
                return


def crawl(cog, guild_id, channels):
    """Crawls these channels as one server's run. Returns the task and the run."""
    record = {"totals": None, "kind": "server", "members": {ANN}, "cutoff": 10**18, "channels": {}}
    run = A.CrawlRun(guild_id, record, A.LiveCoverage([], {}, 10**18), set())
    # The made-up messages have small ids, older than their channel by them.
    run.coverage.reads = lambda *_args, **_options: (0, 10**18)
    scope = SimpleNamespace(check=lambda channel: (True, channel.id), left_out=lambda _channel: ())

    async def targets(*_args):
        return channels

    async def go():
        with mock.patch.object(cog, "_crawl_targets", targets):
            await cog._crawl(SimpleNamespace(id=guild_id), run, scope, A.Progress())

    return asyncio.create_task(go()), run


@scenario
async def one_server_doesnt_hold_up_another():
    cog, log = World().cog, []
    failing = [Fake(n, log, errors=[refused(503)] * 3) for n in range(1, 5)]
    # The wait before a second try is long enough for a busy computer to start the other server's read in it.
    with mock.patch.object(A, "CRAWL_RETRY_SECONDS", 0.5):
        first, run = crawl(cog, 1, failing)
        async with asyncio.timeout(20):
            while len(log) < len(failing):
                await asyncio.sleep(0)
            other, _ = crawl(cog, 2, [Fake(99, log)])
            await asyncio.gather(first, other)
    check(log.index(99) == 4, f"a channel is read while another server's four wait to be tried again ({log})")
    check(set(run.finished.values()) == {"done"} and len(run.finished) == 4, "and those are read in the end")

    for name, channels, messages in (("many channels", 40, 1), ("big channels", 4, 1500)):
        log.clear()
        first, run = crawl(cog, 1, [Fake(n, log, count=messages) for n in range(1, channels + 1)])
        await asyncio.sleep(0)
        tasks = 0
        other, _ = crawl(cog, 2, [Fake(99, log)])
        for _ in range(5):
            await asyncio.sleep(0)
            tasks = max(tasks, len(asyncio.all_tasks()))
        await asyncio.wait_for(asyncio.gather(first, other), 5)
        check(log.index(99) <= 2 * A.CRAWL_CONCURRENCY, f"{name}: another server gets its turn ({log.index(99)})")
        check(tasks < 20, f"{name}: a server reads with a few tasks, not one for each channel ({tasks})")
        check(len(run.finished) == channels, f"{name}: every channel is read ({len(run.finished)})")
        wanted = channels * (messages // 100 + 1)
        check(len(log) == wanted + 1, f"{name}: with no request more than it takes ({len(log) - 1} of {wanted})")


@scenario
async def a_slow_search_holds_up_only_its_own_server():
    world = World()
    answer, sent = asyncio.Event(), []

    async def request(route, *, params):
        sent.append((time.monotonic(), route.guild_id))
        if route.guild_id == 1:
            await answer.wait()
        return {"messages": []}

    world.bot.http.request = request
    with mock.patch.object(A, "SEARCH_INTERVAL", 0.05):
        slow = asyncio.create_task(world.cog._search(1, ANN, 9, A.Progress()))
        await asyncio.sleep(0)
        others = [asyncio.create_task(world.cog._search(n, ANN, 9, A.Progress())) for n in (2, 3)]
        done, _ = await asyncio.wait(others, timeout=1)
        check(len(done) == 2, "two servers search while a third one's request goes on")
        answer.set()
        await asyncio.gather(slow, *others)
    gaps = [after - before for (before, _), (after, _) in itertools.pairwise(sent)]
    # A sleep can end a little early by the clock that is read here.
    check(min(gaps) >= 0.03, f"and the requests stay SEARCH_INTERVAL apart ({[round(gap, 3) for gap in gaps]})")


# WC-C07-03


class Slow(Fake):
    """A channel whose read takes until it is stopped, and then a moment more, which can `end_with` an error."""

    stopped, end_with = False, None

    async def history(self, **_options):
        try:
            await asyncio.sleep(30)
            yield
        finally:
            await asyncio.sleep(0.02)
            self.stopped = True
            if self.end_with is not None:
                raise self.end_with


@scenario
async def a_crawl_that_stops_leaves_nothing_reading():
    cog, log = World().cog, []
    slow = Slow(2, log)
    task, _ = crawl(cog, 1, [Fake(1, log, errors=[RuntimeError("boom")]), slow])
    (error,) = await asyncio.gather(task, return_exceptions=True)
    check(str(error) == "boom", f"an error in one channel ends the crawl ({error!r})")
    check(slow.stopped, "after the other channels' reads have stopped too")

    slow = Slow(2, log)
    slow.end_with = RuntimeError("late")
    stop = mock.AsyncMock(side_effect=A.AnalysisCancelled)
    with mock.patch.object(cog, "_checkpoint", stop), mock.patch.object(A, "CHECKPOINT_INTERVAL", 0.01):
        task, _ = crawl(cog, 1, [slow])
        (error,) = await asyncio.gather(task, return_exceptions=True)
    check(isinstance(error, A.AnalysisCancelled), f"what stopped a crawl is what it ends with ({error!r})")
    check(slow.stopped, "also after the reads have stopped")


@scenario
async def a_card_that_cant_be_drawn_stops_nothing():
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    draws, draw = [], world.cog._progress_view

    def broken_once(*args, **kwargs):
        draws.append(1)
        if len(draws) == 1:
            raise RuntimeError("render boom")
        return draw(*args, **kwargs)

    async def on_read(_channel):
        await asyncio.sleep(0.03)

    world.cog._progress_view, world.on_read = broken_once, on_read
    with mock.patch.object(A, "PROGRESS_INTERVAL", 0.01), mock.patch.object(A.log, "exception") as logged:
        interaction = await world.start()
    check(world.words == {ANN: 2} and not world.runs, f"the run is counted and over ({world.words}, {world.runs})")
    check("Past messages added" in interaction.card.last, f"the card says so ({interaction.card.last[:60]!r})")
    check(logged.call_count == 1 and len(draws) > 1, f"the error is logged and the card is drawn again ({len(draws)})")


# WC-C07-04


async def searched_world():
    """A server where search finds one message of two words by ANN."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    searchable(world, [[hit(ago(days=2), GENERAL, "one two", hit=True)]])
    return world


@scenario
async def a_search_isnt_lost_to_a_lost_connection():
    for error, tries, words, says in (
        (OperationalError(2013, "Lost connection to MySQL server during query"), 3, {ANN: 2}, "Past messages added"),
        (CommitOutcomeUnknown(), 1, {}, "may or may not have been saved"),
    ):
        world, asked = await searched_world(), []
        save = world.db.save_retroactive_results

        async def failing(*args, error=error, save=save, asked=asked, **options):
            asked.append(1)
            if len(asked) < 3:
                raise error
            return await save(*args, **options)

        world.db.save_retroactive_results = failing
        with mock.patch.object(A.log, "exception"):
            interaction = await analyze(world, world.guild.get_member(ANN))
        name = type(error).__name__
        check(len(asked) == tries, f"{name}: the write is tried {tries} time(s) ({len(asked)})")
        check(world.words == words, f"{name}: the member's counts ({world.words})")
        check(says in interaction.card.last, f"{name}: the card says how it ended ({interaction.card.last!r})")


@scenario
async def a_restart_ends_a_search_on_its_card():
    """A search saves no run, so nothing would ever edit its card again."""
    for path in ("search", "history", "removed"):
        world, asked = await searched_world(), asyncio.Event()

        async def waits(*_args, asked=asked, **_options):
            asked.set()
            await asyncio.Event().wait()

        if path == "history":
            world.bot.http.request = mock.AsyncMock(side_effect=refused(403))
            world.on_read = waits
        else:
            world.bot.http.request = waits
        interaction = world.interaction()
        with world.discord():
            task = asyncio.create_task(world.cog.run_member(interaction, world.guild.get_member(ANN)))
            await asyncio.wait_for(asked.wait(), 5)
            await (world.cog.on_guild_remove(world.guild) if path == "removed" else world.cog.cog_unload())
            await asyncio.wait({task}, timeout=2)
        last = interaction.card.last
        check(task.cancelled(), f"{path}: the analysis stops")
        if path == "search":
            check("restarted" in last and "single_user" in last, f"and the card says to run it again ({last!r})")
        else:
            check("restarted" not in last, f"{path}: the card says nothing of a restart ({last[:80]!r})")
            check(bool(world.runs) == (path == "history"), f"{path}: a saved run is there to resume ({world.runs})")


@scenario
async def a_deletion_ends_the_waits_of_a_search():
    """A search that keeps failing waits for minutes in all, and one that is no longer wanted asks Discord nothing more."""
    sleep = asyncio.sleep
    for where, answer in (
        ("a failed search", refused(503)),
        ("a lost connection", ConnectionResetError()),
        ("an index that isn't ready", {"retry_after": 5}),
        ("a failed lookup", {"messages": [[hit(ago(days=2), 4242, "one", hit=True)]], "total_results": 1}),
    ):
        world = await searched_world()
        asked = []

        async def request(*_args, answer=answer, asked=asked, **_options):
            asked.append("search")
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def fetch_channel(*_args, asked=asked):
            asked.append("channel")
            raise refused(503)

        async def no_wait(seconds, world=world, asked=asked):
            if seconds >= 5 and asked:
                await world.cog.forget_target(ANN, "user")
            await sleep(0)

        world.bot.http.request = request
        with (
            mock.patch.object(discord.Guild, "fetch_channel", fetch_channel),
            mock.patch.object(A.asyncio, "sleep", no_wait),
        ):
            interaction = await analyze(world, world.guild.get_member(ANN))
        check(len(asked) == 1 + (where == "a failed lookup"), f"{where}: nothing more is asked ({asked})")
        check("data was deleted" in interaction.card.last, f"{where}: the card says why ({interaction.card.last!r})")


@scenario
async def counting_a_page_lets_the_bot_answer():
    cog, counted, gaps = World().cog, [], []

    def slow_count(_channel, _effective_id, message, *_args):
        until = time.perf_counter() + 0.003
        while time.perf_counter() < until:
            pass
        counted.append(message.id)

    with mock.patch.object(cog, "_count_message", slow_count):
        task, run = crawl(cog, GUILD, [Fake(1, [], count=99)])
        in_step = True
        last = time.perf_counter()
        while not task.done():
            await asyncio.sleep(0)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now
            if counted and 1 in run.cursors:
                in_step = in_step and run.cursors[1] == counted[-1]
        await task
    check(len(counted) == 99, f"every message is counted ({len(counted)})")
    check(max(gaps) < 0.15, f"a page of slow messages never holds the bot up for long ({max(gaps) * 1000:.0f} ms)")
    check(in_step, "whenever something else runs, the cursor is at the last counted message")


def shown(view):
    """The text of a card, its parts one below the other."""
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def tally(words=0, messages=0, **keywords):
    totals = A.Tally()
    totals.words, totals.messages = words, messages
    totals.keywords.update(keywords)
    return totals


@scenario
async def the_summary_keeps_its_warnings():
    world = World()
    totals = tally(5, 2, keyword_249=7)
    keywords = [f"keyword_{n:03}" for n in range(250)]
    progress = A.Progress(used_history=True, channels_total=9, unreadable=[1000], failed=[1001])
    text = shown(world.cog._summary_view(world.guild, "server", {ANN}, totals, 1, keywords, progress))
    check("`keyword_249` 7" in text and "more" in text, "250 keywords: the used one is named, the rest are a number")
    check(
        all(part in text for part in ("**Read**", "Couldn't read", "<#1000>", "Stopped early", "<#1001>")),
        f"and no warning is pushed off the card ({len(text)} characters)",
    )
    check(text.count("Allow re-analysis") == 2, f"both warnings say how to count those channels later ({text!r})")
    text = shown(world.cog._summary_view(world.guild, "swears", {ANN}, A.Tally(), 0, [], progress, swears=(3, 1)))
    check(
        "Allow re-analysis" not in text and text.count("run this again") == 2,
        f"past swears only need another run for that ({text!r})",
    )


@scenario
async def the_summary_leaves_out_what_isnt_counted():
    world, done = World(), A.Progress(used_history=True, channels_total=1)

    def summary(totals, keywords=()):
        return shown(world.cog._summary_view(world.guild, "server", {ANN}, totals, 1, list(keywords), done))

    text = summary(tally(hello=3), ["hello"])
    check("`hello` 3" in text and "**0**" not in text, f"a server that only counts keywords sees no zeros ({text!r})")
    text = summary(tally(4, 1))
    check("**4** words · **1** messages" in text and "**0**" not in text, f"only what was added is listed ({text!r})")
    text = summary(A.Tally())
    check("Added" in text and "**0**" not in text and "othing" in text, f"nothing added is said in words ({text!r})")


@scenario
async def the_progress_card_makes_sense():
    world = World()

    def card(progress):
        kind = "server" if progress.used_history else "member"
        return shown(world.cog._progress_view(world.guild, kind, {ANN}, A.Tally(), 0, progress))

    text = card(A.Progress(found=120, total=100, pages=5))
    check("**120**" in text and "%" not in text and "**100**" not in text, f"more than Discord estimated ({text!r})")
    text = card(A.Progress(found=50, total=200, pages=2))
    check("**50** of **200** messages (25%)" in text, f"a usual search shows its share ({text!r})")
    text = card(A.Progress(used_history=True, note="Listing channels and threads."))
    check(
        "of **0**" not in text and text.count("Listing") == 1, f"nothing is 0 of 0 while channels are listed ({text!r})"
    )
    text = card(A.Progress(used_history=True, channels_total=9, active={40, 30, 20, 10}))
    check("<#10>, <#20>, <#30>, <#40>" in text, f"all four channels being read are named, in order ({text!r})")


@scenario
async def waiting_for_the_index_isnt_in_the_time_left():
    world, clock = World(), [1000.0]
    answers = [
        {"retry_after": 60},
        refused(503),
        {"messages": [], "total_results": 0},
        {"messages": [], "total_results": 0},
    ]

    async def request(*_args, **_options):
        clock[0] += 6
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(seconds):
        clock[0] += seconds

    world.bot.http.request = request
    with (
        mock.patch.object(A.time, "monotonic", lambda: clock[0]),
        mock.patch.object(A.asyncio, "sleep", sleep),
    ):
        progress = A.Progress(started=clock[0])
        for _page in range(2):
            await world.cog._search(world.guild.id, ANN, 10**18, progress)
        progress.pages, progress.found, progress.total = 2, 50, 250
        text = shown(world.cog._progress_view(world.guild, "member", {ANN}, A.Tally(), 0, progress))
    # Eight pages of 25 are left, at 6 seconds each.
    check("about 48s left" in text, f"8 pages at 6 s each are 48 s, whatever was waited before ({text!r})")


# WC-C07-08


@scenario
async def a_card_nobody_could_edit_isnt_posted():
    world = World()
    await world.db.enable_whole_server(GUILD)
    in_thread = mock.MagicMock(spec=discord.Thread, id=GENERAL)
    for name, args in (("swears", ()), ("single_user", (world.guild.get_member(BOB),)), ("whole_server", ())):
        for where, lacking, label in (
            (None, "view_channel", "View Channel"),
            (None, "send_messages", "Send Messages"),
            (in_thread, "send_messages_in_threads", "Send Messages in Threads"),
        ):
            permissions = discord.Permissions.all()
            permissions.update(**{lacking: False})
            changes = {"app_permissions": permissions} | ({"channel": where} if where else {})
            answer = said(await world.command(name, *args, **changes))
            check(
                f"**{label}**" in answer and "Start" not in answer and "Count past" not in answer,
                f"{name} without {label} says so and asks nothing ({answer!r})",
            )
    answer = said(await world.command("whole_server", channel=in_thread))
    check("thread closes" in answer, f"in a thread the question warns that it may close ({answer!r})")


@scenario
async def a_second_command_isnt_refused_for_nothing():
    world = World()
    await world.db.enable_whole_server(GUILD)
    claimed = []
    for name in ("saved_analysis", "get_analysis_run"):
        read = getattr(world.db, name)

        async def noted(guild_id, read=read):
            claimed.append(bool(world.cog.running_guilds))
            return await read(guild_id)

        setattr(world.db, name, noted)
    answer = said(await world.command("whole_server"))
    check("Count past messages" in answer, f"the command asks its question ({answer!r})")
    check(
        claimed and not any(claimed),
        f"looking for an interrupted run doesn't claim the server when none is ({claimed})",
    )


@scenario
async def ignored_members_arent_analyzed():
    world = World()
    await world.db.enable_whole_server(GUILD)
    not_cached(world)
    world.guild._add_member(discord.Member(data=member_payload(ANN, MUTED), guild=world.guild, state=world.state))
    await world.db.save_settings(GUILD, {}, ignored_users=[BOB], ignored_roles=[MUTED])
    for user_id, why in ((BOB, "member's messages"), (ANN, "has a role")):
        answer = said(await world.command("single_user", world.guild.get_member(user_id)))
        check(
            why in answer and "Count past" not in answer, f"someone the server ignores isn't asked about ({answer!r})"
        )
        interaction = await analyze(world, world.guild.get_member(user_id))
        check(why in interaction.card.last, f"nor counted if they were ignored meanwhile ({interaction.card.last!r})")
    world.say(GENERAL, CAT, "one two", days=2)
    await world.start("server")
    check(world.analyzed == {CAT}, f"and the whole server's run marks only who is counted ({world.analyzed})")
    answer = said(await world.command("whole_server"))
    check("Nothing to do" in answer, f"after it nobody is left ({answer!r})")


@scenario
async def a_jar_turned_off_doesnt_hold_up_the_rest():
    world = World()
    await jar_on(world, "blorp")
    for days in (2, 3, 4):
        world.say(MEMES, BOB, "blorp", days=days)
    await world.save_run("swears", ())
    second = sorted(world.history[MEMES], reverse=True)[1][0]
    await world.db.checkpoint_analysis_run(
        GUILD, {}, {MEMES: (second, "reading")}, 2, lambda: '{"swears": 2}', {BOB: {MEMES: 2}}
    )
    await world.db.jar_set_enabled(GUILD, False, 20260101, 202601)
    answer = said(await world.command("whole_server"))
    check(
        "Count past messages" in answer and not world.runs, f"the other analyses can start ({answer!r}, {world.runs})"
    )
    await world.db.jar_set_enabled(GUILD, True, 20260101, 202601)
    await world.start("swears")
    check(world.swears == {BOB: 3}, f"and a later swear run reads only what was left ({world.swears})")


@scenario
async def a_run_that_cant_go_on_says_why():
    world = World()
    await jar_on(world, "blorp")
    await world.save_run()
    await world.db.jar_set_enabled(GUILD, True, 20260101, 202601)
    with mock.patch.object(world.db, "has_tracking_enabled", mock.AsyncMock(return_value=False)):
        answer = said(await world.command("swears"))
    check(
        A.TRACKING_OFF_MESSAGE in answer and "whole_server" in answer and world.runs,
        f"counting is off, so the command that goes on would be refused too ({answer!r})",
    )


# WC-C07-09


@scenario
async def a_swear_run_reads_its_settings_together():
    world, asked = World(), []
    await jar_on(world, "blorp")
    world.say(GENERAL, ANN, "blorp", days=2)
    for name in (
        "get_guild_tracking_config",
        "jar_settings",
        "jar_bundle",
        "jar_counted",
    ):
        read = getattr(world.db, name)

        async def noted(*args, name=name, read=read, **options):
            asked.append(name)
            return await read(*args, **options)

        setattr(world.db, name, noted)
    await world.save_run("swears", ())
    with world.discord():
        await world.cog._run_crawl(world.guild, A.StatusMessage(None))
    check(world.swears == {ANN: 1}, f"the run counts as before ({world.swears})")
    check(asked == ["jar_bundle", "jar_counted"], f"with two reads before it starts ({asked})")
    asked.clear()
    await world.cog._load_jar_matcher(GUILD)
    check(asked == ["jar_bundle"], f"and one for the words after a checkpoint ({asked})")


@scenario
async def a_server_without_resets_remembers_none():
    coverage = A.LiveCoverage([], {}, 10**18)
    for user_id in range(100):
        coverage.reset_marker(user_id, GENERAL)
    check(not coverage._reset_before, f"nothing is kept for each member ({len(coverage._reset_before)})")
    coverage = A.LiveCoverage([], {(ANN, 0): 77}, 10**18)
    check((coverage.reset_marker(ANN, GENERAL), coverage.reset_marker(BOB, GENERAL)) == (77, 0), "resets still count")


@scenario
async def a_long_database_outage_stops_the_reading():
    cog, log, tried = World().cog, [], []
    down = [True]

    async def save(*_args, **_options):
        tried.append(len(log))
        if down[0]:
            raise OperationalError(2013, "Lost connection to MySQL server during query")
        return True

    cog.bot.db.checkpoint_analysis_run = save
    with (
        mock.patch.object(A, "CHECKPOINT_INTERVAL", 0.02),
        mock.patch.object(cog, "_count_message", lambda *_args: time.sleep(0.0002)),
    ):
        task, _run = crawl(cog, GUILD, [Fake(1, log, count=100_000)])
        while len(tried) < 8:
            await asyncio.sleep(0.005)
        first, last = tried[A.CHECKPOINTS_MISSED], tried[-1]
        check(last <= first + 1, f"after {A.CHECKPOINTS_MISSED} failed checkpoints nothing more is read ({tried})")
        down[0] = False
        while len(log) < last + 5 and not task.done():
            await asyncio.sleep(0.005)
        check(len(log) >= last + 5, f"and the reading goes on once one is saved ({last}, {len(log)})")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# WC-C07-10


def limited(seconds):
    """A 429 that discord.py doesn't wait out itself, with how long Discord says to stay away."""
    error = refused(429)
    error.response.headers = {"Retry-After": str(seconds)}
    return error


async def waits_of(what, *errors):
    """Has each of these errors answer one try of `what` ("channel", "listing", "search" or "lookup"). Returns the waits before the next tries."""
    world, left, waits, sleep = World(), list(errors), [], asyncio.sleep

    async def answer(*_args, **_options):
        if left:
            raise left.pop(0)
        return {"messages": []} if what == "search" else []

    async def no_wait(seconds):
        if seconds:
            waits.append(seconds)
        await sleep(0)

    world.bot.http.request = answer
    with (
        world.discord(),
        mock.patch.object(discord.Guild, "active_threads", answer),
        mock.patch.object(discord.Guild, "fetch_channel", answer),
        mock.patch.object(A.asyncio, "sleep", no_wait),
        mock.patch.object(A, "CRAWL_RETRY_SECONDS", 5.0),
    ):
        if what == "channel":
            await crawl(world.cog, GUILD, [Fake(1, [], errors=errors)])[0]
        elif what == "search":
            await world.cog._search(GUILD, ANN, 10**18, A.Progress())
        else:
            scope = A.ChannelScope(world.guild, {1}, set())
            if what == "listing":
                await world.cog._crawl_targets(world.guild, scope, A.Progress())
            else:
                await scope._look_up(4242)
    return waits


@scenario
async def a_try_waits_as_long_as_discord_says():
    for what in ("channel", "listing", "search", "lookup"):
        for error in (limited(130), discord.RateLimited(130.0)):
            name = f"{what}, {type(error).__name__}"
            try:
                waits = await waits_of(what, error)
            except Exception as raised:
                check(False, f"{name}: it is waited out ({raised!r})")
                continue
            check(len(waits) == 1 and 130 <= waits[0] < 150, f"{name}: the wait is what Discord asked for ({waits})")
        waits = await waits_of(what, limited(10**6))
        check(len(waits) == 1 and waits[0] < 1000, f"{what}: but never days ({waits})")
        waits = await waits_of(what, limited("soon"), refused(503))
        check(len(waits) == 2 and max(waits) <= 60, f"{what}: without a number the usual waits apply ({waits})")
        first = {(await waits_of(what, refused(503)))[0] for _ in range(4)}
        check(len(first) == 4, f"{what}: tries that failed together don't come back together ({first})")


@scenario
async def an_outage_is_told_once_in_the_log():
    lines = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: lines.append(record.getMessage())
    network = resilience.tracker("network")
    network.record_recovery()
    logging.getLogger("cogs").addHandler(handler)
    try:
        for what in ("channel", "listing", "search", "lookup"):
            lines.clear()
            await waits_of(what, *[refused(503)] * 4)
            check(len(lines) == 1 and "Outage" in lines[0], f"{what}: an outage is one line, not one per try ({lines})")
            check(not network.offline, f"{what}: and it is over once Discord answers")
        lines.clear()
        failing = [Fake(n, [], errors=[refused(503)] * 8) for n in range(1, 5)]
        with mock.patch.object(A, "CRAWL_RETRY_MAX_SECONDS", 0.02):
            await crawl(World().cog, GUILD, failing)[0]
        check(len(lines) <= 4, f"four channels that fail 8 times each don't fill the log ({len(lines)} lines)")
        lines.clear()
        await waits_of("channel", *[refused(400)] * 2)
        check(len(lines) == 2 and "Outage" not in "".join(lines), f"a refusal is no outage ({lines})")
    finally:
        logging.getLogger("cogs").removeHandler(handler)


# WC-C07-12


@scenario
async def a_server_banned_during_a_search_saves_nothing():
    world = await searched_world()
    search = world.bot.http.request

    async def request(*args, **options):
        answer = await search(*args, **options)
        world.bot.blacklisted.add(GUILD)
        return answer

    world.bot.http.request = request
    interaction = await analyze(world, world.guild.get_member(ANN))
    check("Analysis stopped" in interaction.card.last, f"the card says it stopped ({interaction.card.last!r})")
    check(not world.words and not world.analyzed, f"and nothing is saved ({world.words}, {world.analyzed})")
    check(GUILD not in world.cog.running_guilds, "the server's place is free again")


# What is saved of an interrupted run, and going on with it


async def interrupted_world():
    """A server whose run was cut off by a restart before it read ANN's two words."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    world.say(GENERAL, ANN, "one two", days=2)
    await world.save_run("server", {ANN})
    world.new_cog()
    return world


def failing_first(db, name, *errors, saves=False):
    """Has the first calls of this database method raise `errors`, in order, after doing their work when it `saves`."""
    method, left = getattr(db, name), list(errors)

    async def call(*args, **options):
        if left:
            if saves:
                await method(*args, **options)
            raise left.pop(0)
        return await method(*args, **options)

    setattr(db, name, call)


async def until(world, done):
    """Waits up to 2 seconds for what the cog does by itself."""
    for _ in range(200):
        if done():
            return True
        await asyncio.sleep(0.01)
    return False


LOST = (2013, "Lost connection to MySQL server during query")


@scenario
async def totals_nobody_can_read_stop_no_run():
    for raw in ("null", "[]", '"text"', "{broken", ""):
        world = await interrupted_world()
        await world.db.checkpoint_analysis_run(GUILD, {}, {}, 5, lambda raw=raw: raw)
        with mock.patch.object(A.log, "exception"):
            answer = said(await world.command("whole_server"))
        check(
            world.words == {ANN: 2} and world.analyzed == {ANN} and not world.runs,
            f"a run saved with the totals {raw!r} is finished ({world.words}, {world.runs}, {answer[-90:]!r})",
        )


@scenario
async def a_lost_connection_at_the_start_isnt_the_end():
    for name, errors in (
        ("get_analysis_run", 1),
        ("get_analysis_run", 3),
        ("get_rules", 1),
        ("get_settled_history", 1),
    ):
        world = await interrupted_world()
        check(hasattr(world.db, name), f"{name} is there")
        failing_first(world.db, name, *[OperationalError(*LOST)] * errors)
        with (
            world.discord(),
            mock.patch.object(A, "CRAWL_RETRY_MAX_SECONDS", 0.02),
            mock.patch.object(A.log, "exception") as crashed,
        ):
            world.cog._resume_when_there(GUILD)
            finished = await until(world, lambda world=world: not world.runs and not world.cog.running_guilds)
        check(finished and world.words == {ANN: 2}, f"{name}, {errors} failures: the run goes on ({world.words})")
        check(not crashed.called, f"{name}: a lost connection is no unexpected error")
        if name != "get_analysis_run":
            first = world.status.shown[0] if world.status.shown else ""
            check("by itself" in first, f"{name}: the card says that it goes on by itself ({first!r})")


@scenario
async def a_commit_without_an_answer_is_looked_up():
    for saves in (True, False):
        world = await interrupted_world()
        unknown = CommitOutcomeUnknown("the end of an /analyze_chat run")
        unknown.__cause__ = LostCommit(*LOST)
        failing_first(world.db, "finish_analysis_run", unknown, saves=saves)
        failing_first(world.db, "saved_analysis", OperationalError(*LOST))
        with (
            world.discord(),
            mock.patch.object(A, "CRAWL_RETRY_MAX_SECONDS", 0.02),
            mock.patch.object(A.log, "exception"),
        ):
            world.cog._resume_when_there(GUILD)
            await until(
                world,
                lambda world=world: (
                    not world.runs and not world.cog.running_guilds and "Past messages added" in world.status.last
                ),
            )
        name = "saved" if saves else "not saved"
        check(world.words == {ANN: 2}, f"{name}: everything is counted once ({world.words})")
        check("Past messages added" in world.status.last, f"{name}: the card tells the result ({world.status.last!r})")


def noted(world):
    """The members each saved run leaves out because their data was deleted."""
    return [json.loads(totals).get("left_out") for (totals,) in world.rows("SELECT totals FROM analysis_runs")]


async def cut_off_swears_run(deleting):
    """A past swears run stopped by a restart after it read GENERAL and before it read MEMES, with ANN's and BOB's swears in both. `deleting(world)` runs while MEMES is waited for, and the saved run has been written again since."""
    world = World()
    await world.db.enable_whole_server(GUILD)
    await jar_on(world, "drat")
    for user_id in (ANN, BOB):
        world.say(GENERAL, user_id, "oh drat it", days=3)
        world.say(MEMES, user_id, "oh drat it", days=2)
    waiting = asyncio.Event()

    async def hold(channel):
        if channel.id == MEMES:
            waiting.set()
            await asyncio.Event().wait()

    world.on_read = hold
    world.bot.cogs = {"AnalyzeChat": world.cog}
    with mock.patch.object(A, "CHECKPOINT_INTERVAL", 0.01):
        running = asyncio.create_task(world.start("swears"))
        await waiting.wait()
        await until(world, lambda: world.rows("SELECT 1 FROM analysis_run_channels WHERE status = 'done'"))
        await deleting(world)
        # A few checkpoints, so what the running run saves by itself is what the restart finds.
        await asyncio.sleep(0.1)
        await world.cog.cog_unload()
        await asyncio.wait({running})
    world.on_read = None
    world.new_cog()
    world.bot.cogs = {"AnalyzeChat": world.cog}
    return world


async def go_on(world):
    with world.discord():
        await world.cog._start_up_once()
        await asyncio.gather(*world.cog._tasks)


async def nothing(_world):
    pass


@scenario
async def a_deleted_member_stays_left_out_of_past_swears():
    """Someone whose data is deleted during a past swears run isn't counted again when a restart cuts it off, and the note that remembers them goes with the run."""

    async def delete(world, target_id=ANN, kind="user"):
        return await stored_data.delete(world.bot, target_id, kind)

    for when in ("while it runs", "while it is cut off", "both"):
        world = await cut_off_swears_run(nothing if when == "while it is cut off" else delete)
        if when != "while it runs":
            deleted = await delete(world)
            check(
                deleted.kept == {"analysis_runs": 1} and not deleted.unfinished,
                f"{when}: the deletion says that the run keeps the ID until it ends ({deleted})",
            )
        check(noted(world) == [[ANN]], f"{when}: the saved run notes whom it leaves out ({noted(world)})")
        found = await world.db.find_by_id(ANN, "user")
        check(
            not found.left_to_delete and found.kept() == {"analysis_runs": 1},
            f"{when}: nothing else is stored, and nothing is left to delete ({found})",
        )
        await go_on(world)
        check(world.swears == {BOB: 2}, f"{when}: the run goes on without them ({world.swears})")
        check(
            not world.runs and (await world.db.find_by_id(ANN, "user")).empty,
            f"{when}: the ID is gone when the run is ({world.runs})",
        )


@scenario
async def a_run_that_ends_early_takes_its_note_along():
    async def reset(world):
        await world.db.reset_entire_server(GUILD, counts=False)

    async def jar_off(world):
        await world.db.jar_set_enabled(GUILD, False, 20260101, 202601)
        await world.command("whole_server")

    async def deleted_server(world):
        await stored_data.delete(world.bot, GUILD, "server")

    for name, end in (("a jar reset", reset), ("a jar turned off", jar_off), ("a deleted server", deleted_server)):
        world = await cut_off_swears_run(nothing)
        await stored_data.delete(world.bot, ANN, "user")
        check(noted(world) == [[ANN]], f"{name}: the note is there ({noted(world)})")
        await end(world)
        rows = world.rows("SELECT totals FROM analysis_runs WHERE totals LIKE ?", f"%{ANN}%")
        check(not rows, f"{name}: and goes with the run ({rows})")


@scenario
async def only_past_swears_runs_note_a_member():
    """A run of counts has its members in a table, which a deletion empties, and another server's ID is no member's."""

    async def delete_server(world):
        await stored_data.delete(world.bot, GUILD + 1, "server")

    world = await cut_off_swears_run(delete_server)
    check(noted(world) == [[]], f"a deleted server's ID isn't noted in another server's run ({noted(world)})")
    await go_on(world)
    check(world.swears == {ANN: 2, BOB: 2}, f"and everyone is counted ({world.swears})")

    world = await interrupted_world()
    world.bot.cogs = {"AnalyzeChat": world.cog}
    deleted = await stored_data.delete(world.bot, ANN, "user")
    check(not deleted.kept and noted(world) == [None], f"a run of counts keeps no note ({deleted.kept})")


@scenario
async def a_note_replaces_totals_nobody_can_read():
    world = await cut_off_swears_run(nothing)
    await world.db.checkpoint_analysis_run(GUILD, {}, {}, 5, lambda: "{broken")
    await stored_data.delete(world.bot, ANN, "user")
    check(noted(world) == [[ANN]], f"the note is saved all the same ({noted(world)})")
    await go_on(world)
    check(world.swears == {BOB: 2}, f"and the run goes on without them ({world.swears})")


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
    # Set before the cog is used, so no check waits for a retry or for the next search.
    A.CRAWL_RETRY_SECONDS = 0.01
    A.SEARCH_INTERVAL = 0.0
    sys.exit(asyncio.run(main()))
