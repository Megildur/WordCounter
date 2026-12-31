"""Checks how WordCounter stops (main.py's MyBot.close, the cogs' unloads and the database's close), without Discord or a database.

- background.wait_ended, close_all and cancel_loop wait for what they cancelled, give up after their bound on a task that ignores its cancel, and log the error of one whose clean-up fails.
- Counter's unload cancels and waits for its keyword alerts and its prune loop; VoiceTime's waits for its checkpoint before it closes every stretch; the other loops' unloads wait too.
- After the database closes nothing opens a new pool or starts a new flusher; its last write runs while it is still open and is bounded; a commit cancelled twice still counts once.
- The analytics loop waits for the bot to be ready, then runs at once; a start that ends before the database connected opens no pool at shutdown.
- The database's regular write of the waiting counts ends before the cogs save, so one that hangs doesn't keep the swear jar from its last save, and its batch joins the last write.
- VoiceTime.on_ready reads nothing for a server with nobody in voice and no open stretch.
- UNLOAD_LAST names real extension files, and MyBot.close stops the website and the gateway, lets the interaction gates' last notices go out and ends the name lookups, then unloads analytics after voice and the swear jar, so the analytics answers, the voice time, the jar's day counts and the waiting counts are all written before the pool closes. The limits of its stages add up to less than SHUTDOWN_BUDGET_SECONDS and each covers the waits inside it; a whole shutdown against a database that never answers, or where nothing answers at all, keeps to them, with every count that can still be saved in the last write.
- The extensions of a stage unload side by side; one that never ends is named in the log and left behind, one that fails stops nothing else, and neither does an HTTP session that can't be closed.
- A second close(), one that is cancelled and the end of `async with bot` all wait for the shutdown that is under way and change nothing about it; nor does a SIGTERM or SIGINT, and a run that failed still ends with its error.
- With no time left a last save still queues what it holds, and one that ignores its cancel is left behind. The join log's thread is waited for off the event loop.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_shutdown_check.py
"""

import asyncio
import contextlib
import gc
import logging
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import aiohttp  # noqa: E402
from aiohttp import web as aiohttp_web  # noqa: E402
from discord.ext import commands, tasks  # noqa: E402

from cogs.utils import background, blacklist, components, config, expired, resilience, runtime, startup  # noqa: E402

# main.py sets up logging when it is imported, and Server_log.py has a log file too; the daily log files are swapped for nothing so the check writes no file.
with mock.patch.object(config, "daily_log_handler", lambda name: logging.NullHandler()):
    import main  # noqa: E402
    import Server_log  # noqa: E402

import web as wc_web  # noqa: E402
from cogs import analyze_chat, swear_jar, voice  # noqa: E402
from cogs.counter import Counter  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils.alerts import KeywordAlerts  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def helpers():
    cleaned = []

    async def tidy():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # Clean-up that awaits, as a flush putting its counts back does.
            await asyncio.sleep(0.05)
            cleaned.append("tidy")
            raise

    task = asyncio.create_task(tidy())
    await asyncio.sleep(0)
    task.cancel()
    await background.wait_ended([task, None], "test")
    check(
        task.done() and cleaned == ["tidy"], "wait_ended returns only once a cancelled task has finished its clean-up"
    )

    cleaned.clear()
    several = [asyncio.create_task(tidy()) for _ in range(3)]
    await asyncio.sleep(0)

    async def closes_itself():
        # One of the tasks may be the one that asks for the close, as a button press that reloads its own module does.
        await background.close_all([*several, None, asyncio.current_task()], "test")
        cleaned.append("closer")

    closer = asyncio.create_task(closes_itself())
    await asyncio.wait({closer}, timeout=5)
    check(
        all(task.cancelled() for task in several)
        and cleaned == ["tidy"] * 3 + ["closer"]
        and not closer.cancelled()
        and closer.exception() is None,
        f"close_all cancels every task but the one it runs in, and returns once their clean-up is done ({cleaned})",
    )

    stop = asyncio.Event()

    async def stubborn():
        # Ignores cancels until the check lets it go, so asyncio.run never waits on it.
        while not stop.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue

    stuck = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    stuck.cancel()
    began = time.monotonic()
    await background.wait_ended([stuck], "test", timeout=0.2)
    took = time.monotonic() - began
    check(
        not stuck.done() and 0.15 < took < 1.0,
        f"a task that ignores its cancel holds the unload only for the bound ({took:.2f} s)",
    )
    stop.set()
    await stuck

    loop_cleaned = []

    @tasks.loop(seconds=60)
    async def looping():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            loop_cleaned.append("loop")
            raise

    looping.start()
    await asyncio.sleep(0.01)
    await background.cancel_loop(looping)
    check(loop_cleaned == ["loop"] and not looping.is_running(), "cancel_loop waits for the run it cut off to end")
    await background.cancel_loop(looping)
    check(True, "cancel_loop on a loop that isn't running returns at once")


async def failed_clean_up():
    """A task whose clean-up fails as it is stopped says so in the log, once and by name, instead of leaving asyncio to find the unread error whenever its memory is freed."""

    async def fails_to_clean_up():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("clean-up") from None

    async def stopped():
        task = asyncio.create_task(fails_to_clean_up())
        await asyncio.sleep(0)
        task.cancel()
        await background.wait_ended([task], "probe")

    async def ended():
        # A plain cancel is no failure.
        task = asyncio.create_task(asyncio.Event().wait())
        await asyncio.sleep(0)
        task.cancel()
        await background.wait_ended([task], "probe")

    async def read_already():
        # Its own done callback reads the error, so wait_ended leaves it alone.
        task = asyncio.create_task(fails_to_clean_up())
        task.add_done_callback(lambda done: done.exception())
        await asyncio.sleep(0)
        task.cancel()
        await background.wait_ended([task], "probe")

    unread = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, context: unread.append(context["message"]))
    try:
        for case, expected in ((stopped, [("A probe task failed", "clean-up")]), (ended, []), (read_already, [])):
            with mock.patch.object(background.log, "error") as logged:
                await case()
            gc.collect()
            await asyncio.sleep(0)
            told = [(call.args[0] % call.args[1:], str(call.kwargs["exc_info"])) for call in logged.call_args_list]
            check(told == expected and not unread, f"{case.__name__}: wait_ended logs {expected} ({told}, {unread})")
            unread.clear()
    finally:
        loop.set_exception_handler(None)


def never_ready_bot():
    forever = asyncio.Event()

    async def wait_until_ready():
        await forever.wait()

    return types.SimpleNamespace(
        wait_until_ready=wait_until_ready,
        tree=types.SimpleNamespace(remove_command=lambda *a, **k: None),
        guilds=[],
        blacklisted=set(),
    )


async def counter_unload():
    bot = never_ready_bot()
    ended = []

    async def ready_now():
        return None

    async def prune(*args, **kwargs):
        # Mid-run when the unload comes, with a clean-up that awaits.
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            ended.append("prune")
            raise

    bot.wait_until_ready = ready_now
    bot.db = types.SimpleNamespace(prune_daily=prune)
    alerts = KeywordAlerts(bot)

    async def alert(n):
        try:
            await asyncio.sleep(30)
        finally:
            ended.append(n)

    for n in range(3):
        task = asyncio.create_task(alert(n))
        alerts.tasks.add(task)
        task.add_done_callback(alerts.tasks.discard)
    await asyncio.sleep(0)
    cog = Counter.__new__(Counter)
    cog.bot = bot
    cog.alerts = alerts
    cog.user_stats_menu = types.SimpleNamespace(name="User Stats", type=None)
    with mock.patch("cogs.counter.PRUNE_AFTER_SECONDS", 0):
        cog.prune_daily.start()
        await asyncio.sleep(0.01)
    prune_task = cog.prune_daily.get_task()
    await cog.cog_unload()
    check(
        sorted(ended, key=str) == [0, 1, 2, "prune"] and not alerts.tasks and prune_task.done(),
        f"Counter's unload cancels and waits for its keyword alerts and its prune loop, mid-run ({sorted(ended, key=str)}, {len(alerts.tasks)} left)",
    )


class FakeGuild:
    def __init__(self, guild_id, members=0):
        self.id = guild_id
        self.unavailable = False
        self.afk_channel = None
        channel = types.SimpleNamespace(id=guild_id * 10)
        channel.members = [types.SimpleNamespace(voice=types.SimpleNamespace(channel=channel)) for _ in range(members)]
        self.voice_channels = [channel] if members else []
        self.stage_channels = []


class VoiceDb:
    def __init__(self, delay=0.0):
        self.reads = 0
        self.delay = delay
        self.queued = []
        self.forget_listeners = []

    async def voice_servers(self, guild_ids):
        self.reads += 1
        return set(guild_ids)

    async def get_guild_tracking_config(self, guild_id):
        self.reads += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return set(), set()

    async def get_rules(self, guild_id):
        return types.SimpleNamespace(settings=types.SimpleNamespace(utc_offset=0, track_voice=False))

    async def queue_activity(self, *args, **kwargs):
        self.queued.append((args, kwargs))


async def voice_ready_and_unload():
    db = VoiceDb()
    bot = types.SimpleNamespace(db=db, blacklisted=set(), guilds=[FakeGuild(n) for n in range(1001, 1051)])
    bot.get_guild = lambda guild_id: next((g for g in bot.guilds if g.id == guild_id), None)
    cog = voice.VoiceTime(bot)
    await cog.on_ready()
    check(
        db.reads == 0,
        f"on_ready reads nothing for 50 servers with nobody in voice and no open stretch ({db.reads} reads)",
    )
    bot.guilds.append(FakeGuild(99, members=2))
    cog.ledger.settle_guild(7, {70: {700}}, time.monotonic() - 60)
    bot.guilds.append(FakeGuild(7))
    await cog.on_ready()
    check(
        db.reads == 3,
        f"it asks once which servers with people in voice count it, and settles only that one and the one with an open stretch ({db.reads} reads)",
    )
    check(cog.ledger.open_in(7) == {}, "the server whose member left during the gap has their stretch closed")

    # The checkpoint is cut off mid-run (waiting on the database); the unload waits for it before closing every stretch.
    slow = VoiceDb(delay=0.3)
    ready = asyncio.Event()
    ready.set()

    async def wait_until_ready():
        await ready.wait()

    bot2 = types.SimpleNamespace(
        db=slow, blacklisted=set(), guilds=[FakeGuild(5, members=1)], wait_until_ready=wait_until_ready
    )
    cog2 = voice.VoiceTime(bot2)
    cog2.ledger.settle_guild(6, {60: {600}}, time.monotonic() - 120)
    seen = {}
    closing = cog2.ledger.close_all

    def close_all(now):
        seen["checkpoint ended"] = cog2.checkpoint.get_task() is None or cog2.checkpoint.get_task().done()
        return closing(now)

    cog2.ledger.close_all = close_all
    await cog2.cog_load()
    await asyncio.sleep(0.05)
    check(slow.reads == 2, "the checkpoint is mid-run, waiting on the database")
    task = cog2.checkpoint.get_task()
    await cog2.cog_unload()
    check(
        seen.get("checkpoint ended") is True and task.done() and slow.queued,
        f"VoiceTime's unload waits for the checkpoint before closing and queueing every stretch ({seen}, {len(slow.queued)} queued)",
    )


async def database_closed():
    db = D.WordCounterDatabase(types.SimpleNamespace())
    opened = []

    async def create_pool():
        opened.append(1)
        return object()

    order = []

    class Pool:
        def close(self):
            order.append("pool.close")

        async def wait_closed(self):
            return None

        def terminate(self):
            order.append("terminate")

    db.pool = Pool()

    async def flush_held():
        order.append(("flush", db._closed, db._activity.count))
        db._activity.take()

    db._flush_held = flush_held
    db._activity.add(("server", (1, 2)), 3)
    db.remember_web_servers(9, [{"id": "1"}])
    timer = db._web_servers[9][2]
    with mock.patch.object(D, "create_pool", create_pool), mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0):
        await db.close()
        check(
            timer is not None and timer.cancelled() and not db._web_servers,
            f"closing drops the kept server lists and the timers that would have dropped them ({len(db._web_servers)} left)",
        )
        check(
            order == [("flush", False, 1), "pool.close"] and db._closed and db.pool is None,
            f"the last write runs while the database is still open, then it is marked closed and the pool closes ({order})",
        )
        refused = []
        for name, step in (
            ("ensure_connected", db.ensure_connected),
            ("connect_pool", db.connect_pool),
            ("a db_session block", lambda: db.db_session.__aenter__()),
        ):
            try:
                await step()
                refused.append((name, "let in", None))
            except ConnectionError as error:
                verdict = "to wait out" if resilience.is_transient_error(error) else "over"
                refused.append((name, verdict, resilience.dependency_of(error)))
        check(
            all(found == ["over", "database"] for _, *found in refused) and opened == [],
            f"after close nothing opens a new pool, and the refusal isn't an outage to wait out ({refused}, {len(opened)} opened)",
        )
        db._hold([("server", (1, 2), 1)])
        check(db._flusher is None, "after close a straggling count starts no flusher")
        db._activity.take()

    # A database that stopped answering: the last write gives up after SHUTDOWN_FLUSH_SECONDS and the counts are reported lost.
    db2 = D.WordCounterDatabase(types.SimpleNamespace())
    db2.pool = Pool()

    async def hangs():
        await asyncio.sleep(30)

    db2._flush_held = hangs
    db2._activity.add(("server", (1, 2)), 3)
    began = time.monotonic()
    with mock.patch.object(D, "SHUTDOWN_FLUSH_SECONDS", 0.2), mock.patch.object(D.log, "error") as logged:
        await db2.close()
    took = time.monotonic() - began
    check(
        took < 1.0 and db2._closed and logged.called,
        f"a last write that hangs is cut off after its bound and logged ({took:.2f} s)",
    )


def empty_pool(order):
    async def wait_closed():
        order.append("wait_closed")

    return types.SimpleNamespace(
        close=lambda: order.append("pool.close"),
        wait_closed=wait_closed,
        terminate=lambda: order.append("terminate"),
        _free=[types.SimpleNamespace(close=lambda: order.append("connection.close"))],
    )


async def closing_races():
    # The last write's commit gets through just as its time runs out: every count is saved, so none is reported lost.
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.pool = empty_pool([])
    session = CommitSession()

    async def write(session, taken):
        return None

    async def flush_held():
        await db.flush_into(session)

    db._write_activity, db._flush_held = write, flush_held
    db._activity.add(("server", (1, 2)), 3)
    with mock.patch.object(D, "SHUTDOWN_FLUSH_SECONDS", 0.05), mock.patch.object(D.log, "error") as logged:
        await db.close()
    check(
        session.commits == 1 and not logged.called,
        f"a commit that ends after the bound was saved, so nothing is reported lost ({session.commits} commit, {logged.call_count} errors)",
    )

    # A count that arrives while the last write runs, from something still going: it is reported lost and starts no flusher.
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.pool = empty_pool([])
    flushers = []

    async def flush_and_count():
        db._activity.take()
        await asyncio.sleep(0)
        db._hold([("server", (1, 2), 1)])
        flushers.append(db._flusher)

    db._flush_held = flush_and_count
    with mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0), mock.patch.object(D.log, "error") as logged:
        db._hold([("server", (1, 2), 3)])
        flusher = db._flusher
        await db.close()
    check(
        flushers == [None] and db._flusher is None and flusher.done(),
        f"a count that arrives during the last write starts no flusher ({flushers})",
    )
    check(
        logged.call_count == 1 and logged.call_args.args[1] == "1",
        f"and is reported lost ({[call.args for call in logged.call_args_list]})",
    )

    # close comes while another task is still opening the pool.
    for seconds, name in ((0.05, "in time"), (0.6, "too late")):
        db = D.WordCounterDatabase(types.SimpleNamespace())
        order = []
        opening = asyncio.Event()

        async def create_pool():
            opening.set()
            await asyncio.sleep(seconds)
            return empty_pool(order)

        with (
            mock.patch.object(D, "create_pool", create_pool),
            mock.patch.object(D, "POOL_CLOSE_SECONDS", 0.3),
            mock.patch.object(D.log, "warning"),
        ):
            connecting = asyncio.create_task(db.connect_pool())
            await opening.wait()
            began = time.monotonic()
            await db.close()
            took = time.monotonic() - began
            closed_by_then = list(order)
            result = (await asyncio.gather(connecting, return_exceptions=True))[0]
        check(
            isinstance(result, ConnectionError)
            and db.pool is None
            and db._keeper is None
            and order == ["terminate", "connection.close"],
            f"a pool that finishes opening {name} for the shutdown is closed at once, its free connection too, and never used ({result!r}, {order})",
        )
        check(
            took < 0.5 and (closed_by_then == order) == (name == "in time"),
            f"and the shutdown waits for it only within its bound ({took:.2f} s)",
        )

    # A block that finds no pool raises a ConnectionError, which its callers handle.
    async def connect_pool():
        return None

    block = D.SessionPool(types.SimpleNamespace(pool=None, connect_pool=connect_pool))
    try:
        await block.__aenter__()
        raised = None
    except Exception as error:
        raised = error
    check(
        isinstance(raised, ConnectionError), f"a block with no pool to borrow from raises ConnectionError ({raised!r})"
    )


class CommitSession:
    def __init__(self):
        self.commits = 0
        self.connection = types.SimpleNamespace(connected=True, get_transaction_status=lambda: True)

    async def commit(self):
        await asyncio.sleep(0.15)
        self.commits += 1


async def second_cancel():
    db = D.WordCounterDatabase(types.SimpleNamespace())

    async def write(session, taken):
        return None

    db._write_activity = write
    db._activity.add(("server", (1, 2)), 3)
    session = CommitSession()
    task = asyncio.create_task(db.flush_into(session))
    await asyncio.sleep(0.03)
    task.cancel()
    await asyncio.sleep(0.03)
    task.cancel()
    try:
        await task
        outcome = "returned"
    except asyncio.CancelledError:
        outcome = "cancelled"
    check(
        outcome == "cancelled" and session.commits == 1 and not db._activity,
        f"a commit cancelled twice still finishes once and its counts aren't kept to be written again ({outcome}, {session.commits} commits, {db._activity.count} kept)",
    )


async def unload_order_and_budget():
    root = Path(main.__file__).resolve().parent
    for name in main.UNLOAD_LAST:
        check((root / (name.replace(".", "/") + ".py")).is_file(), f"UNLOAD_LAST names a real extension file ({name})")
    loaded = ("web", "Status", "cogs.analytics", "cogs.counter", "cogs.swear_jar", "cogs.voice")
    others, last = main.unload_order(loaded)
    check(
        last == ["cogs.analytics"] and others == [n for n in loaded if n != "cogs.analytics"],
        f"analytics unloads after all the others ({others}, {last})",
    )

    # The limits as a real close hands them out, one stage after another.
    stages = []
    real_stage = main.MyBot._stage
    bot = main.MyBot()
    began = time.monotonic()

    async def recorded(self, seconds, steps):
        stages.append((time.monotonic() - began, seconds))
        await real_stage(self, seconds, steps)

    with mock.patch.object(main.MyBot, "_stage", recorded):
        await bot.close()
    limits = (
        main.CONNECTIONS_SECONDS,
        main.MODULES_SECONDS,
        main.LAST_MODULES_SECONDS,
        main.DISCORD_CLOSE_SECONDS,
        main.DATABASE_SECONDS,
    )
    check(
        [seconds for _, seconds in stages[:-1]] == list(limits[:-1])
        and sum(limits) < main.SHUTDOWN_BUDGET_SECONDS <= 10
        and main.DATABASE_SECONDS <= stages[-1][1] <= sum(limits),
        f"the stages' limits add up to {sum(limits):.2f} s, less than the {main.SHUTDOWN_BUDGET_SECONDS:.0f} s a shutdown may take, and the last stage gets what the others left ({stages})",
    )
    margin = main.STAGE_END_SECONDS
    # aiohttp waits for the requests, then for the ones it cancelled (`website_takes_twice`).
    check(
        max(2 * wc_web.WEB_SHUTDOWN_SECONDS, main.GATEWAY_CLOSE_SECONDS, background.STOP_SECONDS)
        <= main.CONNECTIONS_SECONDS - margin,
        "the website, the gateway and the database's own tasks fit in the first stage",
    )
    check(
        swear_jar.UNLOAD_SAVE_SECONDS == 1.5
        and max(analyze_chat.UNLOAD_WAIT, background.STOP_SECONDS + swear_jar.UNLOAD_SAVE_SECONDS)
        <= main.MODULES_SECONDS - margin
        and background.STOP_SECONDS + swear_jar.UNLOAD_SAVE_SECONDS + background.CUT_OFF_SECONDS < main.MODULES_SECONDS,
        "the swear jar's last save keeps its 1.5 s after a loop that was slow to stop, and a commit it had sent still ends in its stage",
    )
    check(
        background.HAND_OVER_SECONDS + background.CUT_OFF_SECONDS < main.LAST_MODULES_SECONDS,
        "so does the hand-over of the website's answers in the stage after it",
    )
    check(
        background.STOP_SECONDS > D.COMMIT_WAIT_SECONDS and background.CUT_OFF_SECONDS > D.COMMIT_WAIT_SECONDS,
        "a loop or a save cancelled in the middle of a commit has time to end before its unload stops waiting for it",
    )


# Modules for the limits of a shutdown: each takes a moment to unload, or never ends and won't be cancelled while its name is in HANGING.
LIMIT_EXTENSIONS = {
    name: f"""
import asyncio
from discord.ext import commands
from zl_record import EVENTS, HANGING

class Limited(commands.Cog, name="{name}"):
    async def cog_unload(self):
        EVENTS.append("{name} began")
        while "{name}" in HANGING:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0.2)
        EVENTS.append("{name} ended")

async def setup(bot):
    await bot.add_cog(Limited())
"""
    for name in ("zl_one", "zl_two", "zl_hangs", "zl_last")
} | {"zl_record": "EVENTS = []\nHANGING = set()\n"}


@contextlib.asynccontextmanager
async def limited_bot(*names):
    """A bot with those of LIMIT_EXTENSIONS loaded."""
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(main, "UNLOAD_LAST", ("zl_last",)):
        for name, source in LIMIT_EXTENSIONS.items():
            Path(tmp, f"{name}.py").write_text(source, encoding="utf-8")
        sys.path.insert(0, tmp)
        try:
            bot = main.MyBot()
            for name in names:
                await bot.load_extension(name)
            import zl_record

            try:
                yield bot, zl_record.EVENTS, zl_record.HANGING
            finally:
                zl_record.HANGING.clear()
                await asyncio.sleep(0.3)
        finally:
            sys.path.remove(tmp)
            for name in LIMIT_EXTENSIONS:
                sys.modules.pop(name, None)


async def side_by_side():
    """Modules that don't need each other unload at the same time, so slow ones share one wait, and one that never ends is left behind."""
    async with limited_bot("zl_last", "zl_two", "zl_one") as (bot, events, _):
        await bot.close()
        check(
            events[:2] == ["zl_two began", "zl_one began"] and events[4:] == ["zl_last began", "zl_last ended"],
            f"modules unload side by side and the last ones after them ({events})",
        )

    async with limited_bot("zl_hangs", "zl_one", "zl_last") as (bot, events, hanging):
        hanging.add("zl_hangs")
        bot.db.pool = empty_pool(order := [])
        with (
            mock.patch.object(main, "MODULES_SECONDS", 0.5, create=True),
            mock.patch.object(main.log, "warning") as warned,
        ):
            closing = asyncio.create_task(bot.close())
            await asyncio.wait({closing}, timeout=5)
            ended = closing.done()
            hanging.clear()
            await closing
        named = [call.args for call in warned.call_args_list if "zl_hangs" in str(call.args)]
        check(
            ended and named and {"zl_one ended", "zl_last ended"} <= set(events) and "pool.close" in order,
            f"a module that never ends doesn't cost the others their last saves, nor the database its close, and the log names it ({events}, {order}, {named})",
        )


async def closes_overlap():
    """A close() that arrives while another is under way waits for that one, whoever asks and at whatever point, and changes nothing about its order."""
    real_close = commands.Bot.close
    for how in ("close()", "a close() that is cancelled", "the end of `async with bot`", "the end, late"):
        async with limited_bot("zl_last", "zl_one") as (bot, events, _):
            bot.db.pool = empty_pool(order := [])

            async def slow_drain(order=order):
                # Long enough that whoever doesn't wait for the pool is seen to be early.
                await asyncio.sleep(0.2)
                order.append("wait_closed")

            bot.db.pool.wait_closed = slow_drain

            async def discord_closes(self, events=events):
                events.append("discord closed")
                await real_close(self)

            async def until(done):
                async with asyncio.timeout(5):
                    while not done():
                        await asyncio.sleep(0.01)

            with mock.patch.object(commands.Bot, "close", discord_closes):
                first = asyncio.create_task(bot.close())
                await until(lambda events=events: "zl_one began" in events)
                if how == "the end, late":
                    await until(bot.is_closed)
                other = asyncio.create_task(
                    bot.__aexit__(None, None, None) if how.startswith("the end") else bot.close()
                )
                await asyncio.sleep(0)
                if how == "a close() that is cancelled":
                    other.cancel()
                    await asyncio.gather(other, return_exceptions=True)
                    waited = not first.done()
                else:
                    await asyncio.wait_for(other, 5)
                    await asyncio.sleep(0)
                    waited = first.done()
                await asyncio.wait_for(first, 5)
                await bot.close()
            wanted = ["zl_one began", "zl_one ended", "zl_last began", "zl_last ended", "discord closed"]
            check(events == wanted, f"{how} during a close leaves its order alone ({events})")
            check(
                waited and order.count("pool.close") == 1,
                f"{how} during a close waits for it, and the pool closes once ({waited}, {order})",
            )


async def signal_mid_close():
    """The host's stop signal arriving while a bot that failed is already closing: the last saves still finish, and the run still ends with the error."""
    for signame in ("SIGTERM", "SIGINT"):
        async with limited_bot("zl_last", "zl_one") as (bot, events, _):
            bot.db.pool = empty_pool(order := [])
            handlers = {}

            def loop_factory(handlers=handlers):
                loop = asyncio.new_event_loop()
                loop.add_signal_handler = handlers.__setitem__
                return loop

            async def fails(token, bot=bot, events=events, handlers=handlers, signame=signame):
                async def signal_later():
                    while "zl_one began" not in events:
                        await asyncio.sleep(0.01)
                    handlers[getattr(runtime.signal, signame)]()

                bot.signalled = asyncio.create_task(signal_later())
                raise RuntimeError("a start that failed")

            with (
                mock.patch.object(bot, "login", fails),
                mock.patch.object(runtime, "loop_factory", lambda factory=loop_factory: factory),
                mock.patch.object(runtime.sys, "platform", "linux"),
            ):
                try:
                    await asyncio.to_thread(runtime.run_bot, bot, "token")
                    ended = "without an error"
                except RuntimeError as error:
                    ended = str(error)
            check(
                events[-1:] == ["zl_last ended"] and order.count("pool.close") == 1 and bot.stopping.is_set(),
                f"{signame} during a close leaves the last saves and the pool their time ({events}, {order})",
            )
            check(ended == "a start that failed", f"and the run still ends with the error that stopped it ({ended})")


async def session_fails():
    """The HTTP session failing to close doesn't leave the database's last write running on its own."""
    bot = main.MyBot()
    bot.db.pool = empty_pool([])

    async def flush_held():
        await asyncio.sleep(0.1)
        bot.db._activity.take()

    asked = []

    async def fails(**kwargs):
        asked.append(kwargs)
        raise OSError("no")

    bot.db._flush_held = flush_held
    bot.db._activity.add(("server", (1, 2)), 3)
    with mock.patch.object(main, "close_session", fails), mock.patch.object(main.log, "error") as logged:
        try:
            await bot.close()
            raised = None
        except OSError as error:
            raised = error
        waited = bot.db._closed and not bot.db._activity
        await asyncio.sleep(0.2)
    check(
        waited and raised is None and logged.call_count == 1,
        f"an HTTP session that can't be closed is logged, and the last write is still waited for ({waited}, {raised!r}, {logged.call_count} logged)",
    )
    check(asked == [{"for_good": True}], f"and the bot asks once for a close that lets no new session open ({asked})")


async def stuck_commit():
    """An unload's last write that takes longer to clean up than a commit may is left behind."""
    let_go = asyncio.Event()

    async def stubborn():
        while not let_go.is_set():
            try:
                await let_go.wait()
            except asyncio.CancelledError:
                continue

    handing = asyncio.create_task(background.hand_over(stubborn(), "voice time", 0.02))
    began = time.monotonic()
    await asyncio.wait({handing}, timeout=2)
    took = time.monotonic() - began
    let_go.set()
    await handing
    check(took < 1.0, f"a last write that ignores its cancel holds its unload only for its bounds ({took:.2f} s)")


async def no_time_left():
    """With no time left, a hand-over still puts its counts with the waiting ones, which is its first step."""
    queued = []

    async def save():
        queued.append(1)
        await asyncio.sleep(5)

    with background.ends_within(0):
        await background.hand_over(save(), "voice time")
    check(queued == [1], f"a hand-over with no time left still queues its counts ({queued})")


async def slow_join_log():
    """The writer of the join log, held up by the disk, doesn't hold the event loop."""
    cog = Server_log.ServerJoinLogger(mock.Mock())
    await cog.cog_load()
    real_stop, hold = cog.listener.stop, threading.Event()

    def stop():
        hold.wait(1.0)
        real_stop()

    cog.listener.stop = stop
    turns = 0

    async def count_turns():
        nonlocal turns
        while True:
            await asyncio.sleep(0.01)
            turns += 1

    counting = asyncio.create_task(count_turns())
    with mock.patch.object(background, "STOP_SECONDS", 0.2), mock.patch.object(background.log, "warning") as warned:
        began = time.monotonic()
        await cog.cog_unload()
        took = time.monotonic() - began
    counting.cancel()
    hold.set()
    check(
        turns > 2 and took < 0.8 and warned.call_count == 1,
        f"a join log whose disk hangs leaves the loop running and is given up on ({turns} turns, {took:.2f} s, {warned.call_count} warnings)",
    )


async def nothing_answers():
    """A whole shutdown where nothing answers and nothing can be cancelled (but the pool's wait, which the driver ends at a cancel), with every limit cut to a fifth."""
    scale = 0.2
    released, asked = asyncio.Event(), set()

    async def pool_in_use():
        asked.add("pool")
        await released.wait()

    async def never(what):
        asked.add(what)
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                continue

    patches = [
        mock.patch.object(module, name, getattr(module, name) * scale)
        for module in (main, background, D)
        for name in vars(module)
        if name.endswith("_SECONDS") and not name.startswith(("LOOP_SPREAD", "ACTIVITY_", "DNS_"))
    ]
    async with limited_bot("zl_one", "zl_hangs", "zl_last") as (bot, _, hanging):
        hanging.update(("zl_one", "zl_hangs", "zl_last"))
        budget = main.SHUTDOWN_BUDGET_SECONDS * scale
        db = bot.db
        db.pool = types.SimpleNamespace(
            close=lambda: None, wait_closed=pool_in_use, terminate=lambda: asked.add("terminate"), _free=[]
        )
        db._keeper = asyncio.create_task(never("keep-warm"))
        db._flusher = asyncio.create_task(never("flusher"))
        db._flush_held = lambda: never("last write")
        db._activity.add(("server", (1, 2)), 3)
        bot.web_runner = types.SimpleNamespace(cleanup=lambda: never("website"))
        bot.ws = types.SimpleNamespace(open=True, close=lambda code: never("gateway"))
        notice = startup._background.spawn(never("notice"))
        await asyncio.sleep(0)
        for patch in patches:
            patch.start()
        try:
            with (
                mock.patch.object(commands.Bot, "close", lambda self: never("Discord")),
                mock.patch.object(main, "close_session", lambda **kwargs: never("HTTP session")),
                mock.patch.object(D.log, "error") as lost,
            ):
                began = time.monotonic()
                closing = asyncio.create_task(bot.close())
                await asyncio.wait({closing}, timeout=budget + 3)
                took = time.monotonic() - began
                ended = closing.done()
        finally:
            for patch in patches:
                patch.stop()
            released.set()
            hanging.clear()
        await asyncio.gather(notice, closing, return_exceptions=True)
        check(
            ended
            and took < budget + 0.3
            and {"website", "gateway", "last write", "terminate", "Discord", "HTTP session"} <= asked,
            f"a shutdown where nothing at all answers still ends inside its budget ({took:.2f} s of {budget:.2f} s, {sorted(asked)})",
        )
        check(
            any("lost" in call.args[0] for call in lost.call_args_list), "and the counts it couldn't write are reported"
        )


async def website_takes_twice():
    """What the budget counts for the website: a request that never ends, cancel or not, holds its shutdown for twice WEB_SHUTDOWN_SECONDS."""
    reached, let_go = asyncio.Event(), asyncio.Event()

    async def stubborn(request):
        reached.set()
        while not let_go.is_set():
            try:
                await asyncio.wait_for(let_go.wait(), 5)
            except asyncio.CancelledError:
                continue
        return aiohttp_web.Response()

    app = aiohttp_web.Application()
    app.router.add_get("/", stubborn)
    runner = aiohttp_web.AppRunner(app, shutdown_timeout=0.5)
    await runner.setup()
    site = aiohttp_web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    async with aiohttp.ClientSession() as session:
        asking = asyncio.create_task(session.get(f"http://127.0.0.1:{port}/"))
        await asyncio.wait_for(reached.wait(), 5)
        began = time.monotonic()
        await runner.cleanup()
        took = time.monotonic() - began
        let_go.set()
        await asyncio.gather(asking, return_exceptions=True)
    # Between twice and three times the 0.5 s, with room for a busy machine's timers.
    check(
        0.9 < took < 1.45,
        f"a request that won't end holds the website's shutdown for its bound twice, and not a third time ({took:.2f} s)",
    )


async def hung_database(flush_seconds):
    """A whole shutdown while the database takes every statement and answers none."""
    bot = main.MyBot()
    db = bot.db
    tries = []

    async def hangs(*args):
        tries.append(sorted({table for table, _key in db._activity.ops}))
        await asyncio.sleep(5)

    db._flush_held = db.jar_add_day_messages = db._apply_now = hangs
    with (
        mock.patch.object(D, "SHUTDOWN_FLUSH_SECONDS", 0.3),
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", flush_seconds),
        mock.patch.object(D.log, "error") as lost,
        mock.patch.object(swear_jar.log, "error") as jar_lost,
    ):
        async with bot:
            db.pool = empty_pool([])
            for name in ("cogs.analytics", "cogs.swear_jar", "cogs.voice"):
                await bot.load_extension(name)
            # Loading an extension runs its file again, so this is the module the cog reads its bound from.
            sys.modules["cogs.swear_jar"].UNLOAD_SAVE_SECONDS = 0.3
            bot.get_cog("Analytics").answered("home page", 200)
            bot.get_cog("SwearJar").day_counts[(1, 2, 20000)] += 4
            # Forty people in voice: written one after another they would never fit in the bound.
            bot.get_cog("VoiceTime").ledger.settle_guild(1, {10: set(range(100, 140))}, time.monotonic() - 90)
            began = time.monotonic()
    took = time.monotonic() - began
    # The jar's save beside the voice time's hand-over, the last write, and with ACTIVITY_FLUSH_SECONDS at 0 the website answers' hand-over.
    bound = 0.6 + (background.HAND_OVER_SECONDS if flush_seconds <= 0 else 0)
    check(
        0.5 < took < bound + 0.5,
        f"ACTIVITY_FLUSH_SECONDS {flush_seconds}: with a database that never answers the shutdown takes its bounds and no longer ({took:.2f} s, bounds {bound:.2f} s)",
    )
    last = tries[-1] if tries else []
    check(
        "analytics_daily_global" in last and "voice_users" in last,
        f"and the last write still has the voice time and the website's answers to save ({last})",
    )
    people = sum(1 for table, _key in db._activity.ops if table == "voice_users")
    check(
        people == 40 and lost.call_count == 1 and "lost" in lost.call_args.args[0],
        f"with every member's voice time in it, and what it can't save is reported lost once ({people} members, {lost.call_count} errors)",
    )
    check(
        jar_lost.call_count == 1 and jar_lost.call_args.args[1:] == ("1", "not done in 0.3 s"),
        f"the swear jar says which counts it couldn't save ({[call.args[1:] for call in jar_lost.call_args_list]})",
    )


async def write_in_the_way():
    """The regular write of the waiting counts hangs, holding the lock every counter write takes, when the bot stops: the swear jar still saves its day counts, and the counts of the write that was cut off go with the last one."""
    bot = main.MyBot()
    db = bot.db
    hung, saved, last = asyncio.Event(), [], []

    async def flush_held():
        if not hung.is_set():
            hung.set()
            await asyncio.sleep(30)
        last.extend(db._activity.take())

    async def jar_write(rows):
        async with db._flush_lock:
            saved.extend(rows)

    db._flush_held, db.jar_add_day_messages = flush_held, jar_write
    with (
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 0.01),
        mock.patch.object(D, "SHUTDOWN_FLUSH_SECONDS", 0.3),
        mock.patch.object(D.log, "error") as lost,
    ):
        async with bot:
            db.pool = empty_pool([])
            await bot.load_extension("cogs.swear_jar")
            sys.modules["cogs.swear_jar"].UNLOAD_SAVE_SECONDS = 0.3
            bot.get_cog("SwearJar").day_counts[(1, 2, 20000)] += 4
            db._hold([("server", (1, 2), 3)])
            await asyncio.wait_for(hung.wait(), 5)
    check(
        saved == [(1, 2, 20000, 4)] and last == [("server", (1, 2))] and not lost.call_count,
        f"a write of the waiting counts that hangs doesn't keep the swear jar from its last save ({saved}, last write {last}, {lost.call_count} errors)",
    )


async def straight_away():
    """ACTIVITY_FLUSH_SECONDS at 0 with a database that answers: unloading one module, as a reload does, still saves what it held at once."""
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.pool = empty_pool([])
    writes = []

    async def flush_held():
        writes.append(len([1 for table, _key in db._activity.take() if table == "voice_users"]))

    db._flush_held = flush_held
    cog = voice.VoiceTime(types.SimpleNamespace(db=db, blacklisted=set(), guilds=[]))
    cog.ledger.settle_guild(1, {10: {100, 101, 102}}, time.monotonic() - 90)
    with mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 0):
        await cog.cog_unload()
    check(
        writes == [3] and not db._activity,
        f"ACTIVITY_FLUSH_SECONDS 0: a reload of voice time writes every member's time, in one write ({writes})",
    )


async def cut_off_checkpoint():
    """ACTIVITY_FLUSH_SECONDS at 0 and a stop in the middle of a voice checkpoint's write: the checkpoint has already started every stretch again, so the time it took is only in that write, and the next one has to have it."""
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.pool = empty_pool([])
    writing = asyncio.Event()
    saved = {}

    async def flush_held():
        if not writing.is_set():
            writing.set()
            await asyncio.sleep(5)
        for (table, key), delta in db._activity.take().items():
            if table == "voice_users":
                saved[key] = delta

    db._flush_held = flush_held
    bot = types.SimpleNamespace(db=db, blacklisted=set(), guilds=[], wait_until_ready=mock.AsyncMock())
    cog = voice.VoiceTime(bot)
    cog._settle_all = mock.AsyncMock()
    cog.ledger.settle_guild(1, {10: set(range(100, 140))}, time.monotonic() - 300)
    with (
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 0),
        mock.patch.object(voice.log, "error") as errors,
    ):
        await cog.cog_load()
        await asyncio.wait_for(writing.wait(), 5)
        await cog.cog_unload()
    check(
        len(saved) == 40 and not db._activity and not errors.call_count,
        f"ACTIVITY_FLUSH_SECONDS 0: a stop in the middle of a checkpoint keeps every member's voice time ({len(saved)} of 40 saved)",
    )


async def late_commit():
    """An unload's last write whose commit gets through just after the time for it ran out isn't called a failure, and one that fails is."""

    async def gets_through():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            raise

    async def fails():
        raise ConnectionError("gone")

    for save, warnings in ((gets_through, 0), (fails, 1)):
        with mock.patch.object(background.log, "warning") as warned:
            await background.hand_over(save(), "voice time", 0.02)
        check(
            warned.call_count == warnings,
            f"a last write that {save.__name__.replace('_', ' ')} gives {warnings} warnings ({warned.call_count})",
        )


async def full_close():
    bot = main.MyBot()
    order = []
    db = bot.db

    class Pool:
        def close(self):
            order.append("pool.close")

        async def wait_closed(self):
            return None

        def terminate(self):
            pass

    async def flush_held():
        tables = sorted({table for (table, _key) in db._activity.take()})
        order.append(("flush", tables))

    async def jar_write(rows):
        rows = list(rows)
        order.append(("jar", len(rows), db._closed))

    db._flush_held = flush_held
    db.jar_add_day_messages = jar_write

    class Runner:
        async def cleanup(self):
            order.append("web")

    class Ws:
        open = True

        async def close(self, code):
            order.append(("gateway", code))
            self.open = False

    async with bot:
        db.pool = Pool()
        await bot.load_extension("cogs.analytics")
        await bot.load_extension("cogs.swear_jar")
        await bot.load_extension("cogs.voice")
        await asyncio.sleep(0)
        analytics = bot.get_cog("Analytics")
        jar = bot.get_cog("SwearJar")
        vt = bot.get_cog("VoiceTime")
        analytics.answers[(20000, "pages 2xx")] = 3
        jar.day_counts[(1, 2, 20000)] += 4
        vt.ledger.settle_guild(1, {10: {2}}, time.monotonic() - 90)
        real_hand_over = analytics.hand_over

        async def hand_over():
            order.append(("analytics", vt.ledger.guilds() == set(), not jar.day_counts))
            await real_hand_over()

        analytics.hand_over = hand_over
        bot.web_runner = Runner()
        bot.ws = Ws()
    flushes = [step for step in order if isinstance(step, tuple) and step[0] == "flush"]
    tables = flushes[-1][1] if flushes else []
    check(
        order[:2] == ["web", ("gateway", 1000)],
        f"MyBot.close stops the website and closes the gateway with 1000 before any unload ({order[:2]})",
    )
    check(
        ("jar", 1, False) in order and ("analytics", True, True) in order,
        f"analytics hands over after the voice stretches closed and the jar's day counts were written ({[s for s in order if isinstance(s, tuple) and s[0] in ('jar', 'analytics')]})",
    )
    check(
        order[-1] == "pool.close"
        and order.index(flushes[-1]) < order.index("pool.close")
        and "analytics_daily_global" in tables
        and any(t.startswith("voice") for t in tables),
        f"the last write holds the analytics answers and the voice time, before the pool closes ({tables}, {order[-2:]})",
    )
    check(
        bot._shutting_down and db._closed and not bot.extensions,
        "afterwards every extension is gone and the database is closed",
    )


async def last_notices():
    """A notice an interaction gate is sending when the bot stops goes out before the HTTP session closes; one Discord never takes is cancelled."""
    for gate in (startup, blacklist, expired):
        bot = main.MyBot()
        sent = []

        async def notice(bot=bot, sent=sent):
            await asyncio.sleep(0.02)
            sent.append(not bot.is_closed())

        async def never():
            await asyncio.sleep(30)

        async with bot:
            tasks_ = [gate._background.spawn(notice()), gate._background.spawn(never())]
            began = time.monotonic()
        took = time.monotonic() - began
        name = gate.__name__.rpartition(".")[2]
        check(
            sent == [True] and tasks_[1].done() and not len(gate._background) and took < main.GATE_ANSWERS_SECONDS + 1,
            f"a stop lets the {name} gate's notice go out and cancels one that never ends ({sent}, {len(gate._background)} left, {took:.2f} s)",
        )
        for task in tasks_:
            task.cancel()
        await asyncio.gather(*tasks_, return_exceptions=True)


async def before_ready():
    """The analytics loop while the start still waits: it hands nothing over before the bot is ready, and a start that ends there opens no database pool to write the website's answers."""
    opened = []

    async def create_pool():
        opened.append(1)
        raise ConnectionError("no database in this check")

    async def is_owner(user):
        bot.owner_id = 1
        return False

    with mock.patch.object(D, "create_pool", create_pool):
        bot = main.MyBot()
        async with bot:
            bot.is_owner = mock.AsyncMock(side_effect=is_owner)
            bot._connection.user = types.SimpleNamespace(id=5)
            await bot.load_extension("cogs.analytics")
            cog = bot.get_cog("Analytics")
            cog.answered("home page", 200)
            await asyncio.sleep(0.05)
            check(
                cog.answers and not bot.db._activity and bot.db._flusher is None and not bot.is_owner.await_count,
                f"before the bot is ready the website's answers stay with the cog ({len(cog.answers)} held, {bot.db._activity.count} handed over)",
            )
            bot._ready.set()
            await asyncio.sleep(0.05)
            check(
                not cog.answers and bot.db._activity.count == 1 and bot.is_owner.await_count == 1,
                f"as soon as it is ready they are handed over and the owner is looked up, not a minute later ({bot.db._activity.count} handed over, {bot.is_owner.await_count} look-up)",
            )
            bot.db._activity.take()

        for waiting in (True, False):
            bot = main.MyBot()
            bot.db.waiting_at_start = waiting
            with mock.patch.object(D.log, "warning") as logged:
                async with bot:
                    await bot.load_extension("cogs.analytics")
                    bot.get_cog("Analytics").answered("home page", 200)
                    await asyncio.sleep(0)
            told = [call.args for call in logged.call_args_list if "before its database connected" in call.args[0]]
            check(
                opened == [] and bot.db._closed and told and told[0][1] == "1",
                f"a start that ends before the database connected opens no pool at shutdown and says what is lost ({len(opened)} opened, {told})",
            )


async def names_under_way():
    """A lookup of a member's name that is still waiting for Discord is stopped before the HTTP session closes."""
    bot = main.MyBot()
    ended = []

    async def fetch_user(user_id):
        try:
            await asyncio.sleep(30)
        finally:
            ended.append(not bot.is_closed())

    client = types.SimpleNamespace(get_user=lambda _user_id: None, fetch_user=fetch_user)
    async with bot:
        with mock.patch.object(components, "NAME_WAIT", 0.02):
            await components.display_names(client, types.SimpleNamespace(get_member=lambda _user_id: None), [1, 2])
    check(ended == [True, True], f"a stop ends the name lookups while the HTTP session is still open ({ended})")


async def run():
    await helpers()
    await failed_clean_up()
    await before_ready()
    await counter_unload()
    await voice_ready_and_unload()
    await database_closed()
    await closing_races()
    await second_cancel()
    await side_by_side()
    await closes_overlap()
    await signal_mid_close()
    await session_fails()
    await stuck_commit()
    await slow_join_log()
    await nothing_answers()
    await no_time_left()
    await unload_order_and_budget()
    await website_takes_twice()
    await hung_database(2.0)
    await hung_database(0)
    await write_in_the_way()
    await straight_away()
    await cut_off_checkpoint()
    await late_commit()
    await full_close()
    await last_notices()
    await names_under_way()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    code = asyncio.run(run())
    main.log_listener.stop()
    sys.exit(code)
