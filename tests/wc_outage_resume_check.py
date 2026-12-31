"""Checks how /analyze_chat, the swear jar and the stats panel ride out an outage.

/analyze_chat's start-up (tracking periods and resuming interrupted runs) is tried again while the database doesn't answer, instead of being given up for the life of the process. A channel whose history read keeps failing on a network error, a 429 or a Discord server error waits and tries again, and is marked failed only after CRAWL_GIVE_UP_SECONDS without a message read; any other refusal still gets CRAWL_ATTEMPTS tries. The swear jar keeps at most MAX_DAY_COUNTS unsaved day counts (oldest day dropped first, also when a failed flush puts its counts back), its daily pass skips a server that fails by itself and still pays the others and prunes, a pass that fails outright is tried again at the next upkeep, and a server the bot leaves loses its cached state. An outage in the middle of the swear jar's daily pass or the stats panel's pass ends that pass, is counted once as an outage and leaves the loop running. A server whose stats panel keeps failing is tried again after a wait that doubles up to an hour, without holding up the others. A dropped connection while a role is given or taken away skips that member only.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_outage_resume_check.py
"""

import asyncio
import collections
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs import stats_panel as P  # noqa: E402
from cogs import swear_jar as J  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils.mysql import LostCommit  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def http_error(status):
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"), {"code": 0, "message": "x"})


async def startup_retries():
    tries = []

    class Db:
        async def ensure_tracking_periods(self, starts):
            tries.append(len(tries))
            if len(tries) < 3:
                raise mysql_errors.OperationalError(2003, "Can't connect to MySQL server")

        async def list_analysis_runs(self):
            return []

    cog = A.AnalyzeChat.__new__(A.AnalyzeChat)
    cog.bot = SimpleNamespace(db=Db(), guilds=[], get_guild=lambda gid: None, is_ready=lambda: True)
    cog._started_up, cog._closed, cog._tasks, cog.running_guilds = False, False, set(), {}
    with (
        mock.patch.object(A, "STARTUP_RETRY_SECONDS", 0.001),
        mock.patch.object(A, "STARTUP_RETRY_MAX_SECONDS", 0.002),
        mock.patch.object(A.log, "warning"),
    ):
        await asyncio.wait_for(cog._startup(), 2)
        again = len(tries)
        await cog._startup()
    check(
        again == 3 and len(tries) == 3 and cog._started_up,
        f"start-up is tried again while the database is down and runs once it answers, then never again ({again} tries)",
    )


class Channel:
    def __init__(self, failures):
        self.id = 77
        self.failures = list(failures)
        self.reads = 0

    def history(self, limit=None, before=None):
        channel = self

        class History:
            def __aiter__(self):
                return self

            async def __anext__(self):
                channel.reads += 1
                if channel.failures:
                    raise channel.failures.pop(0)
                raise StopAsyncIteration

        return History()


async def crawl(failures, give_up=1.0):
    cog = A.AnalyzeChat.__new__(A.AnalyzeChat)
    cog.bot = SimpleNamespace(blacklisted=set())
    cog.crawl_slots = asyncio.Semaphore(1)
    run = SimpleNamespace(
        cursors={},
        coverage=A.LiveCoverage([], {}, 10**18),
        cutoff=10**18,
        finished={},
        counts_swears=False,
        nobody_left=lambda: False,
        authors=set(),
        forgotten=set(),
        may_read=asyncio.Event(),
    )
    run.may_read.set()
    channel = Channel(failures)
    progress = A.Progress()
    scope = SimpleNamespace(check=lambda c: (True, c.id))
    with (
        mock.patch.object(A, "CRAWL_RETRY_SECONDS", 0.001),
        mock.patch.object(A, "CRAWL_RETRY_MAX_SECONDS", 0.002),
        mock.patch.object(A, "CRAWL_GIVE_UP_SECONDS", give_up),
        mock.patch.object(A.log, "warning"),
    ):
        await asyncio.wait_for(cog._crawl_channel(channel, run, scope, progress), 5)
    return run.finished.get(77), channel.reads


async def crawl_outages():
    outage = [aiohttp.ClientConnectionError("no route")] * 6 + [
        OSError("Temporary failure in name resolution"),
        http_error(503),
        http_error(429),
    ]
    outcome, reads = await crawl(outage)
    check(
        outcome == "done" and reads == 10,
        f"a channel read through an outage of 9 failures (network, DNS, 503, 429) finishes once Discord answers ({outcome}, {reads} reads)",
    )
    outcome, reads = await crawl([aiohttp.ClientConnectionError("no route")] * 10_000, give_up=0.05)
    check(outcome == "failed", f"a channel that keeps failing past CRAWL_GIVE_UP_SECONDS is marked failed ({outcome})")
    outcome, reads = await crawl([http_error(400)] * 5)
    check(
        outcome == "failed" and reads == A.CRAWL_ATTEMPTS,
        f"a refusal that won't fix itself (400) still gets CRAWL_ATTEMPTS tries ({outcome}, {reads})",
    )


def jar():
    cog = J.SwearJar(SimpleNamespace(tree=mock.MagicMock()))
    cog.states = {1: object(), 2: object()}
    return cog


def jar_server(guild_id):
    return SimpleNamespace(id=guild_id, unavailable=False, me=object(), get_role=lambda role_id: None)


async def day_counts_bounded():
    cog = jar()
    with mock.patch.object(J, "MAX_DAY_COUNTS", 5), mock.patch.object(J.log, "warning"):
        for key in ((1, 1, 10), (1, 2, 10), (1, 1, 11), (1, 1, 12), (1, 2, 12)):
            cog._count_day(key)
        cog._count_day((1, 1, 12))
        cog._count_day((1, 3, 13))
        after_new = sorted(cog.day_counts)
        cog._count_day((1, 4, 13))
        cog._count_day((1, 9, 9))
        old_day_left_out = (1, 9, 9) not in cog.day_counts

        class Walked(collections.defaultdict):
            walks = 0

            def __iter__(self):
                Walked.walks += 1
                return super().__iter__()

        cog.day_counts = Walked(int, cog.day_counts)
        for user in range(20, 220):
            cog._count_day((1, user, 9))
        late_walks, late_kept = Walked.walks, len(cog.day_counts)
        # Room is made and filled with an older day than the one looked up before, which is then the day to drop.
        del cog.day_counts[(1, 1, 11)]
        cog._count_day((1, 5, 10))
        cog._count_day((1, 6, 12))
        oldest_again = sorted({day for _, _, day in cog.day_counts})

        class FailingDb:
            async def jar_add_day_messages(self, counts):
                raise mysql_errors.OperationalError(2013, "Lost connection")

        cog.bot = SimpleNamespace(db=FailingDb())
        for user in range(4, 9):
            cog._count_day((1, user, 14))
        try:
            await cog._flush_days()
        except mysql_errors.OperationalError:
            pass
        kept = len(cog.day_counts)
    check(
        after_new == [(1, 1, 11), (1, 1, 12), (1, 2, 12), (1, 3, 13)],
        f"a new count past MAX_DAY_COUNTS drops the oldest day's counts ({after_new})",
    )
    check(old_day_left_out, "a count older than everything kept is the one left out when full")
    check(
        late_walks <= 1 and late_kept == 5,
        f"200 counts left out in a row look for the oldest day at most once ({late_walks} walks, {late_kept} kept)",
    )
    check(oldest_again == [12, 13], f"the oldest day is looked up again after a new count ({oldest_again})")
    check(kept <= 5, f"a failed flush puts its counts back within MAX_DAY_COUNTS ({kept})")


async def daily_pass():
    cog = jar()
    paid, pruned = [], []

    class Db:
        async def jar_add_day_messages(self, counts):
            pass

        async def jar_due_guilds(self, today, week):
            return [1, 2]

        async def jar_settings(self, guild_id):
            if guild_id == 1:
                raise mysql_errors.OperationalError(1205, "Lock wait timeout exceeded")
            return {
                "enabled": 1,
                "processed_day": 98,
                "clean_role_id": None,
                "rotated_week": 10**6,
                "potty_role_id": None,
            }

        async def jar_credit_day(self, guild_id, day, active, credit_for):
            paid.append((guild_id, day))
            return []

        async def jar_prune_fines(self):
            pruned.append(1)

    cog.bot = SimpleNamespace(db=Db(), blacklisted=set(), get_guild=jar_server)
    with mock.patch.object(J.log, "exception"):
        await cog.run_daily(100)
    check(
        paid == [(2, 99)] and pruned == [1],
        f"a server that fails is skipped, the next one is still paid and old fines are pruned ({paid}, {pruned})",
    )

    cog = jar()
    calls = []

    async def flaky_daily(today):
        calls.append(today)
        if len(calls) == 1:
            raise mysql_errors.OperationalError(2003, "Can't connect to MySQL server")

    async def nothing():
        pass

    cog.run_daily, cog._flush_days = flaky_daily, nothing
    # Each upkeep is a minute after the last, as the loop runs them; keep_running's wait after a database error is shorter than that.
    now = 1000.0
    with mock.patch.object(J.log, "exception"), mock.patch.object(resilience, "clock", lambda: now):
        await J.SwearJar.upkeep.coro(cog)
        after_failure = cog.last_daily
        now += 60
        await J.SwearJar.upkeep.coro(cog)
        after_success = cog.last_daily
        now += 60
        await J.SwearJar.upkeep.coro(cog)
    check(
        after_failure == float("-inf") and after_success != float("-inf") and len(calls) == 2,
        f"a daily pass that fails is tried again at the next upkeep, and one that worked waits DAILY_INTERVAL ({len(calls)} passes)",
    )

    cog = jar()
    await cog.on_guild_remove(SimpleNamespace(id=1))
    check(1 not in cog.states and 2 in cog.states, "a server the bot leaves loses its cached jar state")


async def daily_pass_outage():
    """The database goes away in the middle of the daily pass: run through the real upkeep, as the loop runs it."""
    resilience._trackers.clear()
    cog = jar()
    now, asked, paid, pruned = [0.0], [], [], []
    failing = [mysql_errors.OperationalError(2013, "Lost connection")]

    class Db:
        async def jar_due_guilds(self, today, week):
            return [1, 2, 3]

        async def jar_settings(self, guild_id):
            asked.append(guild_id)
            if failing and guild_id == 2:
                raise failing[0]
            return {
                "enabled": 1,
                "processed_day": 0,
                "clean_role_id": None,
                "rotated_week": 10**6,
                "potty_role_id": None,
            }

        async def jar_credit_day(self, guild_id, day, active, credit_for):
            paid.append(guild_id)
            return []

        async def jar_prune_fines(self):
            pruned.append(1)

    cog.bot = SimpleNamespace(
        db=Db(),
        blacklisted=set(),
        get_guild=jar_server,
    )
    with (
        mock.patch.object(J.log, "exception") as logged,
        mock.patch.object(resilience.log, "warning") as outage,
        mock.patch.object(resilience, "clock", lambda: now[0]),
    ):
        await J.SwearJar.upkeep.coro(cog)
        down = resilience.tracker("database")
        check(
            asked == [1, 2] and not pruned and down.offline and down.failures == 1 and outage.call_count == 1,
            f"a database that goes away ends the swear jar's daily pass, counted once as an outage (servers asked {asked}, {down.failures} failures, {outage.call_count} lines)",
        )
        check(
            cog.last_daily == float("-inf") and not logged.called,
            "and the pass isn't taken as done, nor logged as one server's own trouble",
        )
        failing.clear()
        asked.clear()
        paid.clear()
        now[0] += 120
        await J.SwearJar.upkeep.coro(cog)
        check(
            asked == [1, 3, 2] and set(paid) == {1, 2, 3} and pruned == [1] and not down.offline,
            f"once it answers the next upkeep runs the whole pass and ends the outage ({asked}, offline {down.offline})",
        )

        cog.last_daily = float("-inf")
        failing.append(TimeoutError())
        asked.clear()
        try:
            await J.SwearJar.upkeep.coro(cog)
            raised = None
        except TimeoutError as error:
            raised = error
        check(
            raised is not None and asked == [1, 2] and not logged.called,
            f"a timeout ends the pass too and goes to discord.py, which runs the loop again ({raised!r}, {asked})",
        )
        failing.clear()
        await J.SwearJar.upkeep.coro(cog)


async def daily_pass_stuck_server():
    """A server whose own statement always takes longer than the read limit raises 2013, the same as an outage: it must not keep the servers after it from being paid, nor the fines from being pruned."""
    resilience._trackers.clear()
    cog = jar()
    paid, pruned, stuck = set(), [], {1, 2}

    class Db:
        async def jar_due_guilds(self, today, week):
            return [guild_id for guild_id in (1, 2, 3, 4) if guild_id not in paid]

        async def jar_settings(self, guild_id):
            if guild_id in stuck:
                raise mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query (read timeout)")
            return {
                "enabled": 1,
                "processed_day": 98,
                "clean_role_id": None,
                "rotated_week": 10**6,
                "potty_role_id": None,
            }

        async def jar_credit_day(self, guild_id, day, active, credit_for):
            paid.add(guild_id)
            return []

        async def jar_prune_fines(self):
            pruned.append(1)

    cog.bot = SimpleNamespace(
        db=Db(),
        blacklisted=set(),
        get_guild=jar_server,
    )

    async def passes(count):
        for _ in range(count):
            try:
                await cog.run_daily(100)
            except mysql_errors.OperationalError:
                pass

    await passes(3)
    check(
        paid == {3, 4} and pruned == [1],
        f"servers that look like an outage each time are taken last, after the others and the pruning ({paid}, {pruned})",
    )
    first = next(iter(cog._daily_last))
    stuck.remove(3 - first)
    await passes(2)
    check(
        paid == {3, 4, 3 - first} and list(cog._daily_last) == [first],
        f"one that works again is paid even behind one that doesn't, and is no longer taken last ({paid}, {cog._daily_last})",
    )
    stuck.clear()
    await passes(1)
    check(paid == {1, 2, 3, 4} and not cog._daily_last, f"and in the end every server is paid ({paid})")


async def roles_without_discord():
    """A connection that drops while one member gets the clean streak role doesn't keep it from the others, who wouldn't be tried again: their day is already credited."""
    cog, given, taken = jar(), [], []
    role = SimpleNamespace(id=5)

    def member(user_id, roles):
        async def change(done, error):
            if error is not None:
                raise error
            done.append(user_id)

        error = aiohttp.ServerDisconnectedError() if user_id == 1 else TimeoutError() if user_id == 2 else None
        return SimpleNamespace(
            id=user_id,
            roles=roles,
            add_roles=lambda *_args, **_kwargs: change(given, error),
            remove_roles=lambda *_args, **_kwargs: change(taken, error),
        )

    guild = SimpleNamespace(id=1, get_role=lambda role_id: role)
    with (
        mock.patch.object(J, "left_alone", lambda *_args: False),
        mock.patch.object(J, "staff_powers", lambda *_args: []),
    ):
        try:
            await cog._set_role(
                guild, 5, add=[member(n, []) for n in (1, 2, 3)], remove=[member(n, [role]) for n in (1, 2, 3)]
            )
        except (aiohttp.ClientError, TimeoutError) as error:
            given.append(type(error).__name__)
    check(
        given == [3] and taken == [3], f"a dropped connection skips one member's role, not the rest ({given}, {taken})"
    )


async def stats_panel_outage():
    resilience._trackers.clear()
    now, tried = [0.0], []
    error = [mysql_errors.OperationalError(2013, "Lost connection")]

    async def delete_stats_panel(guild_id):
        tried.append(guild_id)
        if error:
            raise error[0]

    cog = P.StatsPanel(None)
    cog._draw = mock.AsyncMock(return_value=(None, b""))
    cog.bot = SimpleNamespace(
        db=SimpleNamespace(
            stats_panels=mock.AsyncMock(return_value=[(1, 10, 100), (2, 20, 200), (3, 30, 300)]),
            delete_stats_panel=delete_stats_panel,
        ),
        blacklisted=set(),
        get_guild=lambda guild_id: None,
        is_ready=lambda: True,
    )
    down = resilience.tracker("database")
    with (
        mock.patch.object(P.log, "exception") as logged,
        mock.patch.object(resilience.log, "warning") as outage,
        mock.patch.object(resilience, "clock", lambda: now[0]),
    ):
        await P.StatsPanel.updates.coro(cog)
        check(
            tried == [1] and down.offline and down.failures == 1 and outage.call_count == 1 and not logged.called,
            f"a database that goes away ends the stats panel's pass, counted once as an outage (panels {tried}, {down.failures} failures, {outage.call_count} lines)",
        )
        error[0] = mysql_errors.OperationalError(1205, "Lock wait timeout exceeded")
        tried.clear()
        now[0] += P.FIRST_BACKOFF
        await P.StatsPanel.updates.coro(cog)
        check(
            tried == [1, 2, 3] and logged.call_count == 3 and not down.offline,
            f"one panel's own error is logged and the next ones are still updated ({tried}, {logged.call_count} logged)",
        )

    # A panel posted again whose new message can't be saved: the copy is taken down whatever the error, and an outage is passed on.
    gone = discord.NotFound(SimpleNamespace(status=404, reason="x"), {"code": 10008, "message": "Unknown Message"})
    message = SimpleNamespace(edit=mock.AsyncMock(side_effect=gone), delete=mock.AsyncMock())
    channel = SimpleNamespace(get_partial_message=lambda message_id: message)
    cog._send = mock.AsyncMock(return_value=SimpleNamespace(id=555))
    cog.bot.get_guild = lambda guild_id: SimpleNamespace(id=guild_id, unavailable=False, me=object())
    cog.bot.get_channel = lambda channel_id: channel
    for code, expected in ((2013, "raised"), (1205, True)):
        message.delete.reset_mock()
        cog.bot.db.set_stats_panel_message = mock.AsyncMock(side_effect=mysql_errors.OperationalError(code, "x"))
        with (
            mock.patch.object(P, "panel_view", lambda *a: None),
            mock.patch.object(P, "missing_in", lambda channel: []),
            mock.patch.object(P.cards, "picture_file", lambda *a: None),
            mock.patch.object(P.log, "warning") as logged,
        ):
            try:
                outcome = await cog.refresh((1, 10, 100), None, b"")
            except mysql_errors.OperationalError:
                outcome = "raised"
        check(
            outcome == expected and message.delete.await_count == 1 and logged.called == (expected is True),
            f"a reposted panel that can't be saved (error {code}) is taken down again ({outcome}, {message.delete.await_count} deleted)",
        )

    # The totals can't be read: the panel still updates with a dash, and the outage is counted instead of logged at every update.
    resilience._trackers.clear()
    cog.bot.guilds, cog.bot.latency = [], 0.05
    for code, counted in ((2013, 1), (1205, 0)):
        resilience._trackers.clear()
        cog.bot.db.get_global_totals = mock.AsyncMock(side_effect=mysql_errors.OperationalError(code, "x"))
        with (
            mock.patch.object(P.people, "unique_users", lambda bot: (0, True)),
            mock.patch.object(P, "slash_commands", lambda bot: 0),
            mock.patch.object(P.log, "warning") as logged,
            mock.patch.object(resilience.log, "warning"),
        ):
            figures = await cog.figures()
        failures = resilience.tracker("database").failures
        check(
            figures.words is None and failures == counted and logged.called == (not counted),
            f"totals that can't be read (error {code}) leave a dash, {'counted on the outage' if counted else 'logged'} ({failures} counted)",
        )
    resilience._trackers.clear()


async def stats_panel_backoff():
    """A server whose panel keeps failing is tried less and less often, by itself, and an update that works, a new panel or the panel's end clears its wait."""
    resilience._trackers.clear()
    now, edits, sent, failing = [0.0], [], [], {}
    panels = [(1, 10, 100), (2, 20, 200)]
    saving, missing = [], []

    def refusal(status, kind=discord.HTTPException, code=0):
        return kind(SimpleNamespace(status=status, reason="x", headers={}), {"code": code, "message": "x"})

    class Channel:
        def __init__(self, channel_id):
            self.id, self.mention = channel_id, f"<#{channel_id}>"
            self.guild = SimpleNamespace(id=channel_id // 10, me=object())

        def get_partial_message(self, _message_id):
            async def edit(**_options):
                edits.append(self.guild.id)
                if failing.get(self.guild.id):
                    raise failing[self.guild.id]

            return SimpleNamespace(edit=edit, delete=mock.AsyncMock())

        async def send(self, **_options):
            sent.append(self.guild.id)
            if failing.get("send"):
                raise failing["send"]
            return SimpleNamespace(id=999)

    async def set_message(*_args):
        if saving:
            raise saving[0]
        return True

    guilds = {1: SimpleNamespace(id=1, unavailable=False, me=object())}
    guilds[2] = SimpleNamespace(id=2, unavailable=False, me=object())
    with mock.patch.object(P.tasks.Loop, "start"):
        cog = P.StatsPanel(
            SimpleNamespace(
                db=SimpleNamespace(
                    stats_panels=mock.AsyncMock(side_effect=lambda: list(panels)),
                    stats_panel=mock.AsyncMock(return_value=None),
                    set_stats_panel_message=set_message,
                    save_stats_panel=mock.AsyncMock(),
                    delete_stats_panel=mock.AsyncMock(),
                ),
                get_guild=guilds.get,
                get_channel=Channel,
                is_ready=lambda: True,
                blacklisted=set(),
            )
        )
    cog._draw = mock.AsyncMock(return_value=(None, b""))

    async def passes(count):
        """Runs `count` passes, UPDATE_MINUTES apart, and returns in which of them server 1 was tried."""
        tried = []
        for number in range(count):
            before = edits.count(1)
            await P.StatsPanel.updates.coro(cog)
            if edits.count(1) > before:
                tried.append(number)
            now[0] += P.UPDATE_MINUTES * 60
        return tried

    def fresh():
        for kept in (edits, sent, failing, saving, missing, cog._backoff.waits):
            kept.clear()
        cog._draw.reset_mock()
        resilience._trackers.clear()

    with (
        mock.patch.object(resilience, "clock", lambda: now[0]),
        mock.patch.object(P, "panel_view", lambda *a: None),
        mock.patch.object(P, "missing_in", lambda channel: tuple(missing)),
        mock.patch.object(P.cards, "picture_file", lambda *a: None),
        mock.patch.object(P.log, "warning"),
        mock.patch.object(P.log, "exception"),
        mock.patch.object(resilience.log, "warning"),
    ):
        failing[1] = refusal(403, discord.Forbidden)
        tried = await passes(43)
        check(
            tried == [0, 2, 6, 14, 26, 38] and edits.count(2) == 43,
            f"a refused panel is tried again after 10, 20, 40 and then 60 minutes, and the other server's at every pass ({tried}, {edits.count(2)})",
        )
        failing.clear()
        now[0] += P.MAX_BACKOFF
        healed = await passes(3)
        failing[1] = refusal(500)
        again = await passes(3)
        check(
            healed == [0, 1, 2] and again == [0, 2],
            f"an update that works clears the wait, so the next failure starts at the first one again ({healed}, {again})",
        )

        fresh()
        failing[1] = refusal(429)
        tried = await passes(7)
        check(
            tried == [0, 6] and edits.count(2) == 5,
            f"a 429 stops its pass and keeps the server waiting half an hour ({tried}, {edits.count(2)})",
        )

        fresh()
        failing[1] = TimeoutError()
        tried = await passes(3)
        check(
            tried == [0, 2] and edits == [1, 2, 1],
            f"a panel that times out every time doesn't keep the ones after it from being updated ({tried}, {edits})",
        )

        gone = refusal(404, discord.NotFound, P.UNKNOWN_MESSAGE)
        for label, prepare, posts in (
            ("the permission to post it again is missing", lambda: missing.append("Send Messages"), 0),
            ("posting it again is refused", lambda: failing.update(send=refusal(403)), 2),
            ("posting it again times out", lambda: failing.update(send=TimeoutError()), 2),
            ("the new message can't be saved", lambda: saving.append(mysql_errors.OperationalError(1205, "x")), 2),
            ("the database goes away meanwhile", lambda: saving.append(mysql_errors.OperationalError(2013, "x")), 2),
        ):
            fresh()
            failing[1] = gone
            prepare()
            tried = await passes(3)
            check(tried == [0, 2] and sent.count(1) == posts, f"a panel waits when {label} ({tried}, {sent})")

        fresh()
        failing.update({1: gone, "send": refusal(429)})
        tried = await passes(7)
        check(tried == [0, 6], f"a 429 while posting it again waits half an hour too ({tried})")

        fresh()
        failing[1] = gone
        await passes(1)
        waits = cog._backoff.waits
        check(not waits and sent == [1], f"a panel that was posted again doesn't wait ({waits}, {sent})")

        fresh()
        failing[1], guilds[1].me = gone, None
        tried = await passes(2)
        check(
            tried == [0, 1] and not cog._backoff.waits,
            f"a gap in the member cache isn't counted as a failure ({tried}, {cog._backoff.waits})",
        )
        guilds[1].me = object()

        fresh()
        failing[1] = failing[2] = refusal(403)
        await passes(2)
        check(
            cog._draw.await_count == 1, f"a pass with every panel waiting draws nothing ({cog._draw.await_count} drawn)"
        )

        await cog._post((1, 10, 100), Channel(10))
        check(list(cog._backoff.waits) == [2], f"a panel posted anew starts without a wait ({cog._backoff.waits})")

        # The COMMIT of the new place got no answer, so what the database holds afterwards decides what is said and which message goes.
        titles = {}
        for label, held in (
            ("saved", {"return_value": (1, 11, 999)}),
            ("not saved", {"return_value": (1, 10, 100)}),
            ("unknown", {"side_effect": mysql_errors.OperationalError(2006, "gone")}),
        ):
            cog._delete_message = mock.AsyncMock()
            with (
                mock.patch.object(cog.bot.db, "save_stats_panel", mock.AsyncMock(side_effect=LostCommit(2013, "lost"))),
                mock.patch.object(cog.bot.db, "stats_panel", mock.AsyncMock(**held)),
            ):
                answer = await cog._post((1, 10, 100), Channel(11))
            titles[label] = (answer.title, [call.args[1] for call in cog._delete_message.await_args_list])
        del cog._delete_message
        check(
            titles["saved"][1] == [100] and titles["saved"][0] != "Couldn't save it",
            f"a move that was saved after all counts as one, and the old panel goes ({titles['saved']})",
        )
        check(
            titles["not saved"] == ("Couldn't save it", [999]),
            f"one that wasn't takes the new panel down and says so ({titles['not saved']})",
        )
        check(
            titles["unknown"] == ("Not sure it was saved", [999]),
            f"one nobody can tell about is never called failed ({titles['unknown']})",
        )
        await cog.on_guild_remove(guilds[2])
        check(not cog._backoff.waits, f"a server that is left takes its wait along ({cog._backoff.waits})")
        fresh()
        failing[1] = refusal(403)
        await passes(1)
        panels.pop(0)
        await passes(1)
        check(not cog._backoff.waits, f"so does a panel that is gone without an event ({cog._backoff.waits})")
    resilience._trackers.clear()


async def main():
    await startup_retries()
    await crawl_outages()
    await day_counts_bounded()
    await daily_pass()
    await daily_pass_outage()
    await daily_pass_stuck_server()
    await roles_without_discord()
    await stats_panel_outage()
    await stats_panel_backoff()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
