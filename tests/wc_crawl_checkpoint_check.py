"""Checks that /analyze_chat keeps every count when the database fails while it saves (C-WC-2).

`CrawlRun.flush` folds the unsaved counts into the totals before the write, so a write that fails would lose them or stop the run without `restore`, which puts them back (the monthly breakdown and swears included, added to what was counted since), so the next write saves exactly what a write that never failed would have. A checkpoint that can't reach the database restores and lets the crawl read on; the final write restores and tries again after a growing wait. A COMMIT that failed may have saved the checkpoint, so the database raises CommitOutcomeUnknown, which isn't an outage error: the run stops and resumes from the database, and nothing is written twice. An error before the COMMIT is raised as it is.

It also checks that a crawl counts an archived thread, which the server's cache doesn't hold, by the thread settings and the keywords' channel lists, and that a search never counts a thread Discord won't tell about as an ordinary channel: it is left out and listed, a look-up that fails for a moment is tried again, and one that keeps failing hands over to the channel history. The summary counts the channels Discord hides from the bot and doesn't name them.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_crawl_checkpoint_check.py
"""

import asyncio
import contextlib
import json
import os
import sys
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402
from hidden_channels import GUILD, channel_payload, server, thread_in  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import discord_shims, resilience  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils.counting import MessageStats  # noqa: E402

FAILS = []
DOWN = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")
NOV = datetime(2026, 11, 3, tzinfo=UTC)
OCT = datetime(2026, 10, 3, tzinfo=UTC)
HIDDEN_KINDS = {511: "text", 512: "voice", 513: "stage", 514: "forum"}
NO_HISTORY = {"id": str(GUILD), "type": 0, "allow": "0", "deny": str(1 << 16)}
# The member a manager picks in /analyze_chat single_user.
PICKED = SimpleNamespace(id=1, mention="<@1>", roles=(), display_avatar=SimpleNamespace(url="https://x.test/a.png"))


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def stats(words, keywords=None):
    return MessageStats(words, 1, 2, keywords or {})


def new_run(kind="members"):
    record = {
        "totals": json.dumps({"messages": 5, "words": 50, "credited": [9]}),
        "kind": kind,
        "members": {1, 2},
        "cutoff": 10**18,
        "channels": {},
    }
    run = A.CrawlRun(77, record, A.LiveCoverage([], {}, 10**18), set())
    return run


def count(run, plan):
    for user_id, channel_id, when, words, keywords in plan:
        run.tally(user_id).add(channel_id, when, stats(words, keywords))
        run.swears[user_id][channel_id] += 1


def snapshot(results):
    # Every part of each member's activity: the months, keywords by month, and the daily breakdowns.
    return {
        user_id: tuple(
            {key: list(value) if isinstance(value, list) else value for key, value in part.items()} for part in activity
        )
        for user_id, activity in results.items()
    }


FIRST = [(1, 100, NOV, 3, {"hi": 1}), (1, 100, NOV, 4, {}), (2, 200, OCT, 7, {"hi": 2})]
SECOND = [(1, 100, NOV, 5, {"hi": 1}), (2, 201, NOV, 1, {})]


def restore_unit():
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    expected_swears = reference.flush_swears()

    run = new_run()
    count(run, FIRST)
    run.flush()
    run.flush_swears()
    count(run, SECOND)
    run.restore()
    check(
        run.totals.messages == 5 and run.totals.words == 50 and run.credited == {9} and run.swear_total == 0,
        f"restore puts the totals back as they were before the failed flush ({run.totals.messages} messages, credited {run.credited})",
    )
    got = snapshot(run.flush())
    got_swears = run.flush_swears()
    check(
        got == expected,
        f"the next flush hands over the failed counts and the ones read since, the monthly breakdown included, exactly once ({got == expected})",
    )
    check(
        got_swears == expected_swears and run.swear_total == reference.swear_total == 5,
        f"swears too ({got_swears}, total {run.swear_total})",
    )
    check(
        run.totals.totals() == reference.totals.totals() and run.credited == reference.credited,
        "and the totals end up what a write that never failed would have saved",
    )
    run.restore()
    run.restore()
    again = snapshot(run.flush())
    check(
        again == expected and run.totals.totals() == reference.totals.totals(),
        "restoring twice never adds the counts twice",
    )


class CheckpointDb:
    def __init__(self, plan):
        self.plan = list(plan)
        self.saved = []

    async def checkpoint_analysis_run(self, guild_id, results, channels, read, state, swears, should_skip=None):
        error = self.plan.pop(0) if self.plan else None
        if error is not None:
            raise error
        self.saved.append(
            (
                snapshot({user_id: results[user_id] for user_id in results}),
                {user_id: swears[user_id] for user_id in swears},
                json.loads(state()),
            )
        )
        return True


def cog_with(db):
    """The cog without its start-up, over a stand-in database. What the stand-in doesn't answer itself says that tracking is on, no other run is saved and the server has the default counting rules."""
    answers = {
        "has_tracking_enabled": True,
        "saved_analysis": None,
        "get_rules": R.ServerRules(R.GuildRules(), ()),
    }
    for name, answer in answers.items():
        if db is not None and not hasattr(db, name):
            setattr(db, name, mock.AsyncMock(return_value=answer))
    cog = A.AnalyzeChat.__new__(A.AnalyzeChat)
    # A server WordCounter is in, that Discord has the data of.
    here = SimpleNamespace(unavailable=False, me=object(), get_member=lambda _id: None)
    cog.bot = SimpleNamespace(
        db=db,
        blacklisted=set(),
        get_guild=lambda guild_id: SimpleNamespace(**vars(here), id=guild_id),
        fetch_guild=mock.AsyncMock(return_value=here),
    )
    cog.running_guilds = {}
    cog._tasks, cog._reading, cog._away, cog._closed = set(), {}, set(), False
    return cog


async def checkpoints():
    resilience._trackers.clear()
    db = CheckpointDb([DOWN, DOWN, None])
    cog = cog_with(db)
    run = new_run()
    progress = A.Progress()
    count(run, FIRST)
    await cog._checkpoint(run, progress)
    count(run, SECOND[:1])
    await cog._checkpoint(run, progress)
    count(run, SECOND[1:])
    check(
        not db.saved and resilience.tracker("database").offline and resilience.tracker("database").failures == 2,
        "two checkpoints that can't reach the database don't stop the crawl and are counted on the outage",
    )
    await cog._checkpoint(run, progress)
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    check(
        len(db.saved) == 1 and db.saved[0][0] == expected,
        "the next checkpoint saves every count read since the last one that worked, once",
    )
    check(
        db.saved[0][2]["messages"] == 5 + 5 and db.saved[0][2]["swears"] == 5,
        f"and the totals saved with it match ({db.saved[0][2]['messages']} messages, {db.saved[0][2]['swears']} swears)",
    )

    for error, what in (
        (D.CommitOutcomeUnknown("x"), "a COMMIT whose outcome isn't known"),
        (mysql_errors.ProgrammingError(1146, "missing table"), "an error that isn't an outage"),
    ):
        cog = cog_with(CheckpointDb([error]))
        run = new_run()
        count(run, FIRST)
        try:
            await cog._checkpoint(run, A.Progress())
            raised = None
        except Exception as caught:
            raised = caught
        check(raised is error, f"{what} still stops the run, which resumes from the database")


class FakeSession:
    def __init__(self, fail_on):
        self.fail_on = fail_on

    async def execute(self, sql, args=()):
        if self.fail_on == "execute":
            raise DOWN
        return SimpleNamespace(rowcount=1)

    async def executemany(self, sql, rows):
        return None

    async def run_many(self, statements):
        if self.fail_on == "execute":
            raise DOWN
        return [SimpleNamespace(rowcount=1, rows=[]) for _ in statements]

    async def commit(self):
        if self.fail_on == "commit":
            raise DOWN


class NoBlock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


async def commit_outcome():
    for fail_on, expect in (("execute", mysql_errors.OperationalError), ("commit", D.CommitOutcomeUnknown)):
        db = D.WordCounterDatabase(bot=None)
        db.pool = object()
        session = FakeSession(fail_on)

        async def nothing(*a, **k):
            return None

        with (
            mock.patch.object(D.WordCounterDatabase, "db", new=property(lambda self: session)),
            mock.patch.object(db, "db_session", NoBlock()),
            mock.patch.object(db, "_flush_held", nothing),
            mock.patch.object(db, "_write_results", nothing),
            mock.patch.object(db, "_mark_analyzed", nothing),
        ):
            for name, call in (
                ("checkpoint", lambda: db.checkpoint_analysis_run(1, {}, {}, 0, lambda: "{}")),
                ("final write", lambda: db.finish_analysis_run(1, {}, [])),
                ("member's search write", lambda: db.save_retroactive_results(1, {}, [])),
            ):
                try:
                    await call()
                    raised = None
                except Exception as error:
                    raised = error
                check(
                    type(raised) is expect
                    and (expect is not D.CommitOutcomeUnknown or not resilience.is_transient_error(raised)),
                    f"a {name} that fails at its {fail_on} raises {expect.__name__}{' (not an outage error, so it is never written again)' if fail_on == 'commit' else ' as it is'}",
                )


async def final_write_retries():
    resilience._trackers.clear()
    guild = SimpleNamespace(id=77)
    finals = []
    plan = [DOWN, DOWN, None]

    class Db:
        async def get_analysis_run(self, guild_id):
            return {
                "totals": json.dumps({"messages": 5, "words": 50, "credited": [9]}),
                "kind": "members",
                "members": {1, 2},
                "cutoff": 10**18,
                "channels": {},
                "started_at": 0,
                "messages_read": 0,
            }

        async def finish_analysis_run(
            self, guild_id, results, user_ids, swears, before, should_skip=None, reanalysis_since=None, read_at=None
        ):
            finals.append(snapshot({user_id: results[user_id] for user_id in results}))
            error = plan.pop(0) if plan else None
            if error is not None:
                raise error
            return True

    cog = cog_with(Db())
    cog._closed, cog._tasks = False, set()
    shown, waits, ran = [], [], []

    async def crawl(guild, run, scope, progress):
        ran.append(run)
        count(run, FIRST + SECOND)

    async def load_scope(guild):
        return SimpleNamespace(read_at=1), []

    async def coverage(guild_id, cutoff, authors):
        return A.LiveCoverage([], {}, cutoff)

    @contextlib.asynccontextmanager
    async def live_status(status, render):
        yield

    async def sleep(seconds):
        waits.append(seconds)

    async def show(view):
        shown.append(view)

    status = SimpleNamespace(show=show)
    with (
        mock.patch.object(cog, "_crawl", crawl),
        mock.patch.object(cog, "_load_scope", load_scope),
        mock.patch.object(cog, "_coverage", coverage),
        mock.patch.object(cog, "_live_status", live_status),
        mock.patch.object(cog, "_summary_view", lambda *a: "summary"),
        mock.patch.object(A.asyncio, "sleep", sleep),
        mock.patch.object(A.resilience.Backoff, "next_delay", lambda self: 5.0),
    ):
        await cog._run_crawl(guild, status)
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    check(
        len(finals) == 3 and finals[0] == finals[1] == finals[2] == expected,
        f"a final write that can't reach the database is tried again with every count, until it works ({len(finals)} tries)",
    )
    check(
        waits == [5.0, 5.0] and shown == ["summary"],
        f"with a wait between tries, and the summary shows once it is saved ({waits}, {shown})",
    )
    check(
        ran and ran[0].totals.messages == 10,
        f"the totals shown are counted once ({ran[0].totals.messages if ran else None} messages)",
    )


def server_with_threads():
    """A server as discord.py builds it: a text channel, a forum and a media channel in a category, none of their threads in the cache."""
    state = mock.MagicMock(self_id=999)
    places = [
        {"id": 50, "type": 4, "name": "rooms", "position": 0},
        {"id": 100, "type": 0, "name": "chat", "position": 1, "parent_id": 50},
        {"id": 200, "type": 15, "name": "forum", "position": 2, "parent_id": 50, "available_tags": []},
        {"id": 300, "type": 16, "name": "media", "position": 3, "parent_id": 50, "available_tags": []},
    ]
    data = {"id": 77, "name": "Server", "owner_id": 1, "channels": places, "roles": [], "members": [], "threads": []}
    guild = discord.Guild(data=data, state=state)
    threads = {}
    for thread_id, parent_id in ((101, 100), (201, 200), (301, 300)):
        threads[parent_id] = discord.Thread(
            guild=guild,
            state=state,
            data={
                "id": thread_id,
                "parent_id": parent_id,
                "owner_id": 1,
                "name": "old",
                "type": 11,
                "message_count": 1,
                "member_count": 1,
                "thread_metadata": {
                    "archived": True,
                    "auto_archive_duration": 60,
                    "archive_timestamp": "2026-11-03T00:00:00+00:00",
                },
            },
        )
    return guild, threads


async def archived_threads():
    """Archived threads aren't in the server's cache, so a crawl must count their messages by the thread it is reading: as a thread or a forum post, under its parent channel and category."""
    guild, threads = server_with_threads()
    check(
        all(guild.get_channel_or_thread(thread.id) is None for thread in threads.values()),
        "the archived threads aren't in the server's cache",
    )

    async def history(channel, **_options):
        if isinstance(channel, discord.Thread):
            yield SimpleNamespace(
                id=channel.id * 1000,
                content="hello gg bad",
                author=SimpleNamespace(id=1, bot=False, roles=()),
                channel=channel,
                attachments=[],
                stickers=[],
                webhook_id=None,
                created_at=NOV,
                is_system=lambda: False,
            )

    async def archived(parent, *, private=False, **_options):
        if not private:
            yield threads[parent.id]

    async def crawl(keywords=(), **settings):
        """Crawls the server and returns the words counted under each channel and the keywords found there."""
        cog = cog_with(None)
        cog.crawl_slots = asyncio.Semaphore(2)
        scope = A.ChannelScope(guild, {1}, set())
        scope.rules = R.ServerRules(R.GuildRules(**settings), keywords)
        run, progress = new_run(), A.Progress()
        for channel in await cog._crawl_targets(guild, scope, progress):
            await cog._crawl_channel(channel, run, scope, progress)
        # Threads of a kind that isn't counted aren't read at all.
        expected = {
            thread.id
            for parent_id, thread in threads.items()
            if settings.get("count_threads" if parent_id == 100 else "count_forums", True)
        }
        if progress.read != len(expected) or run.finished.keys() & {t.id for t in threads.values()} != expected:
            check(False, f"the crawl reads the archived threads that count ({progress.read}, {run.finished})")
        tally = run.tally(1)
        words = {channel_id: counts[0] for (channel_id, _, _), counts in tally.monthly.items()}
        return words, {(channel_id, word) for channel_id, word, _, _ in tally.monthly_keywords}

    async def active(_guild):
        return []

    with (
        mock.patch.object(discord.Guild, "me", SimpleNamespace(id=999)),
        mock.patch.object(discord.Guild, "active_threads", active),
        mock.patch.object(discord.TextChannel, "archived_threads", archived),
        mock.patch.object(discord.ForumChannel, "archived_threads", archived),
        mock.patch.object(discord.TextChannel, "history", history),
        mock.patch.object(discord.Thread, "history", history),
        mock.patch.object(discord.TextChannel, "permissions_for", lambda *_: discord.Permissions.all()),
        mock.patch.object(discord.ForumChannel, "permissions_for", lambda *_: discord.Permissions.all()),
        mock.patch.object(discord.Thread, "permissions_for", lambda *_: discord.Permissions.all()),
    ):
        words, _ = await crawl()
        check(words == {100: 3, 200: 3, 300: 3}, f"archived threads count under their parent channel ({words})")
        words, _ = await crawl(count_threads=False)
        check(words == {200: 3, 300: 3}, f"with threads off only the forum and media posts count ({words})")
        words, _ = await crawl(count_forums=False)
        check(words == {100: 3}, f"with forums off neither a forum's nor a media channel's posts count ({words})")
        _, found = await crawl(
            (
                R.KeywordRule("gg", channel_mode="only", channels=frozenset({100})),
                R.KeywordRule("bad", channel_mode="exclude", channels=frozenset({200})),
            )
        )
        check(
            found == {(100, "gg"), (100, "bad"), (300, "bad")},
            f"a keyword's channel list reaches the archived threads of its channels ({sorted(found)})",
        )
        _, found = await crawl(
            (
                R.KeywordRule("gg", channel_mode="only", channels=frozenset({50})),
                R.KeywordRule("bad", channel_mode="exclude", channels=frozenset({50})),
            )
        )
        check(
            found == {(100, "gg"), (200, "gg"), (300, "gg")},
            f"and so does one that names their category ({sorted(found)})",
        )

    # A search gives only the thread's id, with its parent learned beside it.
    scope = A.ChannelScope(guild, {1}, set())
    scope.rules = R.ServerRules(R.GuildRules(count_threads=False, count_forums=False))
    scope.learn_threads([{"id": str(thread.id), "parent_id": str(thread.parent_id)} for thread in threads.values()])
    counted = [scope.measure("hello", 0, 0, thread.id, R.Author(1)) for thread in threads.values()]
    check(
        all(found == A.NOTHING for found in counted), f"a search's archived threads follow the same rules ({counted})"
    )


def http_error(status):
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(SimpleNamespace(status=status, reason="x"), {"code": 0, "message": "x"})


async def threads_search_leaves_out():
    """Search hits in threads that neither the cache nor the search's own list holds: each is looked up, and one that stays unknown is never counted as an ordinary channel."""
    guild, threads = server_with_threads()
    sent = discord.utils.time_snowflake(NOV)

    async def search(answers, ignored=(), learned=(), coverage=None, keywords=(), tally=None, **settings):
        """Runs one search page with a message in each thread of `answers` ({thread id: what each look-up gives, in order}); returns (the words counted under each channel, the progress, the look-ups made, the waits)."""
        asked, waits = [], []
        left = {thread_id: list(given) for thread_id, given in answers.items()}

        async def fetch_channel(_guild, channel_id):
            asked.append(channel_id)
            given = left[channel_id].pop(0) if len(left[channel_id]) > 1 else left[channel_id][0]
            if isinstance(given, Exception):
                raise given
            return given

        async def no_wait(seconds):
            waits.append(seconds)

        hits = [
            {
                "id": str(sent + n),
                "channel_id": str(thread_id),
                "author": {"id": "1"},
                "content": "hello there",
                "type": 0,
            }
            for n, thread_id in enumerate([*answers, *answers])
        ]
        cog = cog_with(None)
        cog._guild_blocked = lambda guild_id: False
        cog._search = mock.AsyncMock(
            return_value={"messages": [[hit] for hit in hits], "total_results": len(hits), "threads": list(learned)}
        )
        scope = A.ChannelScope(guild, {1}, set(ignored))
        scope.rules = R.ServerRules(R.GuildRules(**settings), keywords)
        tally, progress = tally or A.Tally(), A.Progress()
        with (
            mock.patch.object(discord.Guild, "fetch_channel", fetch_channel),
            mock.patch.object(A.asyncio, "sleep", no_wait),
        ):
            coverage = coverage or A.LiveCoverage([], {}, 10**19)
            await cog._search_window(guild, R.Author(1), 10**19, set(), tally, coverage, scope, progress)
        return {key[0]: counts[0] for key, counts in tally.monthly.items()}, progress, asked, waits

    found = {thread.id: [thread] for thread in threads.values()}
    words, progress, asked, _ = await search(found)
    check(
        words == {100: 4, 200: 4, 300: 4} and sorted(asked) == [101, 201, 301] and not progress.unreadable,
        f"threads that are looked up count under their parent, each asked for once ({words}, {asked})",
    )
    words, _, _, _ = await search(found, count_threads=False, count_forums=False)
    check(words == {}, f"and follow the thread and forum settings ({words})")

    for what, error in (
        ("is deleted", http_error(404)),
        ("is closed to the bot", http_error(403)),
        ("is of a kind discord.py doesn't know", discord.InvalidData("Unknown channel type")),
    ):
        for settings in ({}, {"count_threads": False}, {"count_forums": False}):
            words, progress, asked, waits = await search({101: [error], 201: [threads[200]]}, **settings)
            check(
                words == ({} if "count_forums" in settings else {200: 4})
                and progress.unreadable == [101]
                and asked == [101, 201]
                and not waits,
                f"a thread that {what} isn't counted and is listed, and the others still are ({settings}, {words}, {progress.unreadable}, {asked})",
            )
    words, progress, _, _ = await search({101: [http_error(404)]}, ignored={100})
    check(words == {}, f"nor does it get past an ignored parent channel ({words})")

    for error in (http_error(503), http_error(429), TimeoutError(), ConnectionResetError()):
        words, progress, asked, waits = await search({101: [error, error, threads[100]]}, count_threads=False)
        in_range = len(waits) == 2 and 5 <= waits[0] <= 10 <= waits[1] <= 20
        check(
            words == {} and len(asked) == 3 and in_range and not progress.unreadable,
            f"a look-up that fails for a moment ({type(error).__name__}) is tried again and the thread then follows its settings ({words}, {len(asked)} tries, waits {waits})",
        )
        try:
            await search({101: [error]})
            outcome = "counted"
        except A.SearchUnavailable:
            outcome = "history"
        check(
            outcome == "history",
            f"one that keeps failing ({type(error).__name__}) hands over to the channel history ({outcome})",
        )

    words, progress, asked, _ = await search({901: [None]}, learned=[{"id": "901", "parent_id": "999"}])
    check(
        words == {} and progress.unreadable == [901] and not asked,
        f"a thread whose parent channel isn't known can't be told from a forum post, so it isn't counted ({words}, {progress.unreadable})",
    )

    # A channel the cache doesn't hold yet, such as one made a moment ago, in a category the server ignores or a keyword leaves out.
    new = discord.TextChannel(
        state=guild._state, guild=guild, data={"id": 400, "type": 0, "name": "new", "position": 4, "parent_id": 50}
    )
    words, progress, asked, _ = await search({400: [new]})
    check(
        words == {400: 4} and asked == [400] and not progress.unreadable,
        f"a channel that is looked up counts as itself ({words}, {asked})",
    )
    for what, ignored in (("category", 50), ("id", 400)):
        words, progress, _, _ = await search({400: [new]}, ignored={ignored})
        check(words == {} and not progress.unreadable, f"and isn't counted when its {what} is ignored ({words})")
    for mode, expected in (("only", 2), ("exclude", 0)):
        rule = R.KeywordRule("hello", channel_mode=mode, channels=frozenset({50}))
        tally = A.Tally()
        await search({400: [new]}, keywords=(rule,), tally=tally)
        counted = sum(tally.keywords.values())
        check(counted == expected, f"a keyword's list with its category ({mode}) reaches it ({counted})")

    gone = {101: [http_error(404)]}
    for what, coverage, listed in (
        ("counted live", A.LiveCoverage([(sent - 1, None)], {}, 10**19), []),
        ("from before tracking", A.LiveCoverage([(sent + 10, None)], {}, 10**19), [101]),
    ):
        _, progress, _, _ = await search(gone, coverage=coverage)
        check(
            progress.unreadable == listed,
            f"a deleted thread whose messages are {what} is {'listed' if listed else 'not listed as left out'} ({progress.unreadable})",
        )

    # The summary says why a channel is missing: the permissions to give help a crawl, and not a thread that is gone.
    cog = cog_with(None)
    with mock.patch.object(discord.Guild, "get_member", lambda *_: None):
        for used_history, title in ((False, "Not counted"), (True, "Couldn't read")):
            progress = A.Progress(unreadable=[101], used_history=used_history)
            text = str(cog._summary_view(guild, "member", {1}, A.Tally(), 0, [], progress).to_components())
            check(
                title in text and "<#101>" in text and ("Read Message History" in text) == used_history,
                f"a {'crawl' if used_history else 'search'} lists what it left out as {title!r}, with advice that fits",
            )


async def thread_listings():
    """A crawl knows an archived thread only from its channel's listing, so a listing that fails is tried again, and one that keeps failing names the channel in the summary."""
    guild, threads = server_with_threads()

    # What was asked for, in order: "active", or (channel id, whether its private threads, what it goes on from).
    asked = []

    async def targets(errors, down=False, readable=lambda _channel: True, cog=None):
        """Lists what to read with `errors` ({channel id, or "active": what its listing raises, in order}); with `down` each error repeats for good. Returns (thread ids listed, the progress, seconds waited)."""
        left = {key: list(given) for key, given in errors.items()}
        clock = [0.0]
        asked.clear()

        def fail(key):
            given = left.get(key)
            if given:
                raise given[0] if down else given.pop(0)

        async def active(_guild):
            asked.append("active")
            fail("active")
            return []

        async def archived(parent, *, private=False, before=None, **_options):
            asked.append((parent.id, private, before))
            if down:
                # In an outage no thread arrives before the error.
                fail(parent.id)
            if not private and (before is None or threads[parent.id].archive_timestamp < before):
                yield threads[parent.id]
            fail(parent.id)

        async def no_wait(seconds):
            clock[0] += seconds

        scope, progress = A.ChannelScope(guild, {1}, set()), A.Progress()
        with (
            mock.patch.object(discord.Guild, "me", SimpleNamespace(id=999)),
            mock.patch.object(discord.Guild, "active_threads", active),
            mock.patch.object(discord.TextChannel, "archived_threads", archived),
            mock.patch.object(discord.ForumChannel, "archived_threads", archived),
            mock.patch.object(A, "can_read", lambda channel, _me: readable(channel)),
            mock.patch.object(A, "time", SimpleNamespace(monotonic=lambda: clock[0])),
            mock.patch.object(A.asyncio, "sleep", no_wait),
            mock.patch.object(discord.TextChannel, "permissions_for", lambda *_: discord.Permissions.all()),
            mock.patch.object(A.log, "warning"),
        ):
            found = await (cog or cog_with(None))._crawl_targets(guild, scope, progress)
        return sorted(c.id for c in found if isinstance(c, discord.Thread)), progress, clock[0]

    found, progress, waited = await targets({"active": [http_error(503)], 200: [TimeoutError(), http_error(429)]})
    check(
        found == [101, 201, 301] and not progress.failed and 10.0 <= waited <= 20.0,
        f"a listing of threads that fails for a moment is tried again ({found}, {progress.failed}, {waited:.0f} s)",
    )
    found, progress, waited = await targets({200: [http_error(403)]})
    check(
        not progress.failed and waited == 0.0,
        f"one Discord refuses is not tried again ({progress.failed}, {waited:.0f} s)",
    )
    found, progress, waited = await targets({"active": [http_error(503)]}, down=True)
    check(
        progress.failed == [100, 200, 300] and found == [101, 201, 301],
        f"without the server's list of active threads any channel may miss some, so all are named ({found}, {progress.failed})",
    )
    found, progress, waited = await targets({200: [http_error(503)]}, down=True)
    check(
        progress.failed == [200] and 101 in found and 301 in found and waited >= A.CRAWL_GIVE_UP_SECONDS,
        f"one that keeps failing names its channel in the summary and the others are still listed ({found}, {progress.failed}, {waited:.0f} s)",
    )
    found, progress, waited = await targets({key: [http_error(503)] for key in ("active", 100, 200, 300)}, down=True)
    check(
        set(progress.failed) == {100, 200, 300} and waited < A.CRAWL_GIVE_UP_SECONDS + A.CRAWL_RETRY_MAX_SECONDS,
        f"an outage is waited out once, not once per channel ({progress.failed}, {waited:.0f} s)",
    )
    check(len(progress.failed) == 3, f"and no channel is noted twice ({progress.failed})")
    # Active threads and one channel each show that Discord is down; a third listing that fails at once ends it.
    check(
        len([ask for ask in asked if ask[0] == 300]) == 0,
        f"once Discord was down for that long the rest isn't asked for ({asked[-4:]})",
    )

    await targets({200: [http_error(503)]})
    again = [before for channel_id, _, before in asked[1:] if channel_id == 200]
    check(
        again == [None, threads[200].archive_timestamp],
        f"a listing tried again goes on after the last thread it gave ({again})",
    )

    # Every request of a long listing brings one more thread and then fails, for longer altogether than an outage is waited out.
    older = [
        SimpleNamespace(id=1000 + n, archive_timestamp=threads[200].archive_timestamp - timedelta(days=n))
        for n in range(1, 400)
    ]

    async def slow(_forum, *, before=None, **_options):
        rest = [thread for thread in older if before is None or thread.archive_timestamp < before]
        for thread in rest[:1]:
            yield thread
        if rest[1:]:
            raise http_error(503)

    scope, progress, clock = A.ChannelScope(guild, {200}, set()), A.Progress(), [0.0]
    scope.check = lambda channel: (channel.id != 100 and channel.id != 300, 200)

    async def no_wait(seconds):
        clock[0] += seconds

    async def no_threads(_guild):
        return []

    with (
        mock.patch.object(discord.Guild, "me", SimpleNamespace(id=999)),
        mock.patch.object(discord.Guild, "active_threads", no_threads),
        mock.patch.object(discord.ForumChannel, "archived_threads", slow),
        mock.patch.object(A, "can_read", lambda *_: True),
        mock.patch.object(A, "time", SimpleNamespace(monotonic=lambda: clock[0])),
        mock.patch.object(A.asyncio, "sleep", no_wait),
        mock.patch.object(A.log, "warning"),
    ):
        found = await cog_with(None)._crawl_targets(guild, scope, progress)
    check(
        len(found) == len(older) and not progress.failed and clock[0] > A.CRAWL_GIVE_UP_SECONDS,
        f"a long listing that keeps getting on is never given up ({len(found)} of {len(older)}, {clock[0]:.0f} s)",
    )

    _, progress, _ = await targets({200: [http_error(403)], 100: [http_error(404)]})
    text = str(
        cog_with(None)
        ._summary_view(
            guild, "members", {1}, A.Tally(), 0, [], A.Progress(used_history=True, unlisted=progress.unlisted)
        )
        .to_components()
    )
    check(
        progress.unlisted == [100, 200] and "Couldn't read" in text and "<#200>" in text,
        f"a channel whose threads Discord won't list is named in the summary ({progress.unlisted})",
    )
    check(not progress.unreadable, f"and its own messages are still read ({progress.unreadable})")

    _, progress, _ = await targets({}, readable=lambda channel: channel.id != 201)
    check(progress.unreadable == [201], f"a thread that can't be read is named too ({progress.unreadable})")
    _, progress, _ = await targets({}, readable=lambda channel: channel.id not in (200, 201))
    check(progress.unreadable == [200], f"but not beside its own channel ({progress.unreadable})")

    chat = guild.get_channel(100)
    with mock.patch.object(chat, "_type", discord.ChannelType.news.value):
        await targets({})
    check(
        [private for channel_id, private, _ in asked[1:] if channel_id == 100] == [False],
        f"an announcement channel has no private threads to ask for ({asked})",
    )

    cog = cog_with(None)
    cog._guild_blocked = lambda _guild_id: len(asked) > 2
    try:
        await targets({key: [http_error(503)] for key in ("active", 100, 200, 300)}, down=True, cog=cog)
        stopped = False
    except A.AnalysisCancelled:
        stopped = True
    check(stopped and len(asked) == 3, f"a server that is banned or deleted ends the listing ({len(asked)} asked)")


async def channels_wordcounter_cannot_see():
    """A crawl of the whole server says how many channels Discord hides from the bot, and never which. One a manager added to the tracked list or the jar's rules is still named, and so is one that only lacks Read Message History."""
    discord_shims.install_channel_obfuscation_shim()

    async def nothing(*_args, **_options):
        return
        yield

    async def no_threads(_guild):
        return []

    def world(permissions):
        return server(
            [
                channel_payload("text", 500),
                channel_payload("text", 501, permission_overwrites=[NO_HISTORY]),
                *(channel_payload(kind, cid, hidden=True) for cid, kind in HIDDEN_KINDS.items()),
            ],
            permissions,
        )[2]

    async def crawl(permissions, watched, jar_rules=None, channels=None):
        """Lists what to read, as `_crawl` does for a run that already has `channels` finished. Returns (ids read, the progress, the ids saved as finished, the summary's text)."""
        guild, read = world(permissions), []
        cog, run, progress = cog_with(None), new_run(), A.Progress()
        run.finished.update(channels or {})
        progress.unreadable = [cid for cid, outcome in run.finished.items() if outcome == "unreadable"]

        async def read_channel(channel, *_args):
            read.append(channel.id)

        cog._crawl_channel = read_channel
        with (
            mock.patch.object(discord.Guild, "active_threads", no_threads),
            mock.patch.object(discord.TextChannel, "archived_threads", nothing),
            mock.patch.object(discord.ForumChannel, "archived_threads", nothing),
        ):
            await cog._crawl(guild, run, A.ChannelScope(guild, watched, set(), jar_rules), progress)
        text = str(cog._summary_view(guild, "members", {1}, A.Tally(), 0, [], progress).to_components())
        return read, progress, run.finished, text

    hidden = set(HIDDEN_KINDS)
    # As an administrator the cache gives the bot every permission everywhere, the hidden channels included.
    for who, permissions in (("an administrator", 8), ("without Administrator", 1 << 10 | 1 << 16 | 1 << 20)):
        read, progress, finished, text = await crawl(permissions, {1})
        named = [cid for cid in hidden if f"<#{cid}>" in text]
        check(not hidden & set(read), f"a hidden channel isn't read, {who} ({read})")
        check(
            not named and not hidden & set(progress.unreadable) and "4 channels WordCounter can't view" in text,
            f"the summary counts the hidden channels and names none, {who} ({named}, {progress.unreadable})",
        )
        check(
            ("<#501>" in text) == (permissions != 8),
            f"a channel that only lacks Read Message History is named, {who} ({progress.unreadable})",
        )
    limited = 1 << 10 | 1 << 16 | 1 << 20
    _, progress, _, text = await crawl(limited, {500, 511})
    check(
        progress.unreadable == [511] and "<#511>" in text and "can't view" not in text,
        f"a hidden channel on the tracked list is named, and the others aren't part of the run ({progress.unreadable})",
    )
    _, progress, _, text = await crawl(limited, {1}, {512: "include"})
    check(
        "<#512>" in text and "<#511>" not in text and "3 channels WordCounter can't view" in text,
        f"and so is one the jar's rules name ({progress.unreadable})",
    )
    _, _, _, text = await crawl(limited, {1}, None, {511: "done", 512: "unreadable"})
    check(
        "2 channels WordCounter can't view" in text and "<#511>" not in text and "<#512>" in text,
        "a resumed run counts them again, without the ones it had finished before they were hidden",
    )
    _, _, _, text = await crawl(limited, {1}, None, {511: "done", 512: "done", 513: "done"})
    check("1 channel WordCounter can't view" in text, "one is counted as one")


async def kinds_the_server_does_not_count():
    """Threads, forum posts and voice chats that are turned off are not asked for, not read and not missed when they can't be read. The swear jar has no such settings."""
    limited = 1 << 10 | 1 << 16
    # A text channel and a forum with an active thread each, and voice and stage channels the bot can't connect to.
    kinds = {600: "text", 700: "forum", 800: "voice", 900: "stage"}

    async def listed(jar_rules=None, **settings):
        """Returns (ids to read, the listings asked for, the channels named as unreadable)."""
        guild = server([channel_payload(kind, cid) for cid, kind in kinds.items()], limited)[2]
        for parent_id in (600, 700):
            guild._add_thread(thread_in(guild, parent_id))
        asked = []

        async def active(_guild):
            asked.append("active")
            return []

        async def archived(parent, **_options):
            asked.append(parent.id)
            return
            yield

        scope, progress = A.ChannelScope(guild, {1}, set(), jar_rules), A.Progress()
        scope.rules = R.ServerRules(R.GuildRules(**settings))
        with (
            mock.patch.object(discord.Guild, "active_threads", active),
            mock.patch.object(discord.TextChannel, "archived_threads", archived),
            mock.patch.object(discord.ForumChannel, "archived_threads", archived),
        ):
            targets = await cog_with(None)._crawl_targets(guild, scope, progress)
        return sorted(channel.id for channel in targets), asked, sorted(progress.unreadable)

    off = {"count_threads": False, "count_forums": False, "count_voice_chats": False}
    for name, given, expected in (
        ("every kind", {}, ([600, 1600, 1700], ["active", 600, 600, 700], [800, 900])),
        ("no threads", {"count_threads": False}, ([600, 1700], ["active", 700], [800, 900])),
        ("no forum posts", {"count_forums": False}, ([600, 1600], ["active", 600, 600], [800, 900])),
        ("no voice chats", {"count_voice_chats": False}, ([600, 1600, 1700], ["active", 600, 600, 700], [])),
        ("none of them", off, ([600], [], [])),
        (
            "none of them, for the jar",
            {**off, "jar_rules": {}},
            ([600, 1600, 1700], ["active", 600, 600, 700], [800, 900]),
        ),
    ):
        found = await listed(**given)
        check(found == expected, f"{name}: what is read, asked for and named as unreadable ({found})")


async def deleted_before_the_fallback():
    """The owner deletes a member's data while a search that then gives up is still waiting: no run may be left saved for them, or a restart would resume it and count them again."""
    for when in ("never", "searching", "saving"):
        saved, started, cards = [], [], []

        async def search(*_args, when=when):
            if when == "searching":
                await cog.forget_target(1, "user")
            raise A.SearchUnavailable("search kept failing")

        async def start(guild_id, *_args, should_skip, when=when, saved=saved, started=started):
            saved.append(guild_id)
            started.append(guild_id)
            if when == "saving":
                await cog.forget_target(1, "user")
            return True

        async def finish(guild_id, results, user_ids, saved=saved):
            if results or list(user_ids):
                check(False, "a run that is dropped writes nothing and marks nobody analyzed")
            saved.remove(guild_id)

        async def show(_status, view, cards=cards):
            cards.append("\n".join(str(item.content) for item in view.walk_children() if hasattr(item, "content")))

        async def is_user_analyzed(*_args):
            return False

        cog = cog_with(
            SimpleNamespace(is_user_analyzed=is_user_analyzed, start_analysis_run=start, finish_analysis_run=finish)
        )
        cog._guild_blocked = lambda guild_id: False
        cog._load_scope = mock.AsyncMock(
            return_value=(SimpleNamespace(read_at=1, rules=R.ServerRules(R.GuildRules(), ())), [])
        )
        cog._coverage = mock.AsyncMock(return_value=A.LiveCoverage([], {}, 10**18))
        cog._search_member, cog._run_crawl = search, mock.AsyncMock()
        cog._live_status = lambda *_args: contextlib.nullcontext()
        guild = SimpleNamespace(id=77, get_member=lambda user_id: None)
        interaction = SimpleNamespace(guild=guild, message=None, created_at=NOV)
        with mock.patch.object(A.StatusMessage, "show", show), mock.patch.object(A.log, "exception") as broke:
            await cog.run_member(interaction, PICKED)
        if when == "never":
            check(
                saved == [77] and cog._run_crawl.await_count == 1 and not broke.called,
                f"a search that gives up saves a run and reads channel history ({saved}, {cards})",
            )
        else:
            check(
                not saved
                and started == ([] if when == "searching" else [77])
                and not cog._run_crawl.await_count
                and "data was deleted" in "".join(cards)
                and not broke.called,
                f"a member whose data is deleted while {when} leaves no saved run, and the card says why ({saved}, {cards})",
            )


def card_text(view):
    return "\n".join(str(item.content) for item in view.walk_children() if hasattr(item, "content"))


async def deleted_while_reading():
    """The owner deletes a member's data while channel history is read, during the final write, or while the run was interrupted: nothing is saved for them, and the card says so instead of calling them analyzed."""

    async def crawl_run(kind, members, when):
        cards, marked, read = [], [], []

        async def get_analysis_run(_guild_id):
            if when == "starting":
                await cog.forget_target(1, "user")
            return {
                "totals": None,
                "kind": kind,
                "members": set(members),
                "cutoff": 10**18,
                "channels": {},
                "started_at": 0,
                "messages_read": 0,
            }

        async def finish(_guild_id, results, user_ids, *_args, **_options):
            if when == "writing":
                await cog.forget_target(1, "user")
            marked.append((sorted(results), sorted(user_ids)))
            return True

        async def crawl(_guild, run, _scope, _progress):
            read.append(run)
            for user_id in members:
                run.tally(user_id).add(10, NOV, stats(3))
            if when == "reading":
                await cog.forget_target(1, "user")

        async def show(view):
            cards.append(card_text(view))

        cog = cog_with(SimpleNamespace(get_analysis_run=get_analysis_run, finish_analysis_run=finish))
        cog._reserve(77)
        cog._guild_blocked = lambda guild_id: False
        cog._load_scope = mock.AsyncMock(
            return_value=(SimpleNamespace(read_at=1, rules=R.ServerRules(R.GuildRules(), ())), [])
        )
        cog._coverage = mock.AsyncMock(return_value=A.LiveCoverage([], {}, 10**18))
        cog._live_status = lambda *_args: contextlib.nullcontext()
        cog._crawl = crawl
        guild = SimpleNamespace(id=77, get_member=lambda user_id: None)
        with mock.patch.object(A.log, "exception") as broke:
            await cog._run_crawl(guild, SimpleNamespace(show=show))
        check(not broke.called and len(cards) == 1, f"a {kind} run ({when}) ends with one card and no error ({cards})")
        return cards[0], marked, len(read)

    card, marked, _ = await crawl_run("member", [1], "never")
    check(
        "<@1> is now marked as analyzed" in card and marked == [([1], [1])],
        f"a member whose history was read is saved and called analyzed ({marked}, {card!r})",
    )
    for when in ("reading", "writing"):
        card, marked, _ = await crawl_run("member", [1], when)
        check(
            "Analysis stopped" in card
            and "<@1>'s data was deleted" in card
            and "analyzed" not in card
            and marked == [([], [])],
            f"a member whose data is deleted while {when} isn't saved, and the card says why ({marked}, {card!r})",
        )
    for when, members, who in (("starting", [1], "<@1>"), ("interrupted", [], "This member")):
        card, marked, read = await crawl_run("member", members, when)
        check(
            f"{who}'s data was deleted" in card and marked == [([], [])] and not read,
            f"a run whose only member was deleted ({when}) is dropped without reading anything ({marked}, {read}, {card!r})",
        )
    card, marked, _ = await crawl_run("server", [1, 2, 3], "reading")
    check(
        "2 members are now marked as analyzed. 2 of them" in card and marked == [([2, 3], [2, 3])],
        f"a whole-server summary doesn't count a member deleted during the read ({marked}, {card!r})",
    )


async def deleted_during_the_search_write():
    """The same for a message search, whose write can wait for the database while the owner deletes the member's data."""
    for when in ("never", "writing"):
        cards, marked = [], []

        async def search(_guild, _user_id, _coverage, tally, *_args):
            tally.add(10, NOV, stats(3))

        async def save(_guild_id, results, user_ids, should_skip=None, read_at=None, when=when, marked=marked):
            if when == "writing":
                await cog.forget_target(1, "user")
            marked.append((sorted(results), sorted(user_ids)))
            return True

        async def show(_status, view, cards=cards):
            cards.append(card_text(view))

        cog = cog_with(
            SimpleNamespace(is_user_analyzed=mock.AsyncMock(return_value=False), save_retroactive_results=save)
        )
        cog._guild_blocked = lambda guild_id: False
        cog._load_scope = mock.AsyncMock(
            return_value=(SimpleNamespace(read_at=1, rules=R.ServerRules(R.GuildRules(), ())), [])
        )
        cog._coverage = mock.AsyncMock(return_value=A.LiveCoverage([], {}, 10**18))
        cog._search_member = search
        cog._live_status = lambda *_args: contextlib.nullcontext()
        guild = SimpleNamespace(id=77, get_member=lambda user_id: None)
        interaction = SimpleNamespace(guild=guild, message=None, created_at=NOV)
        with mock.patch.object(A.StatusMessage, "show", show), mock.patch.object(A.log, "exception") as broke:
            await cog.run_member(interaction, PICKED)
        expected = "is now marked as analyzed" if when == "never" else "data was deleted"
        check(
            len(cards) == 1
            and expected in cards[0]
            and marked == ([([1], [1])] if when == "never" else [([], [])])
            and not broke.called,
            f"a search whose member is deleted ({when}) during its write says what happened ({marked}, {cards})",
        )


async def main():
    restore_unit()
    await checkpoints()
    await commit_outcome()
    await final_write_retries()
    await archived_threads()
    await threads_search_leaves_out()
    await thread_listings()
    await channels_wordcounter_cannot_see()
    await kinds_the_server_does_not_count()
    await deleted_before_the_fallback()
    await deleted_while_reading()
    await deleted_during_the_search_write()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
