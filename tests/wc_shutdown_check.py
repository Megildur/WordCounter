"""Checks how WordCounter stops (main.py's MyBot.close, the cogs' unloads and the database's close), without Discord or a database.

- background.wait_ended and cancel_loop wait for what they cancelled, and give up after their bound on a task that ignores its cancel.
- Counter's unload cancels and waits for its keyword alerts and its prune loop; VoiceTime's waits for its checkpoint before it closes every stretch; the other loops' unloads wait too.
- After the database closes nothing opens a new pool or starts a new flusher; its last write runs while it is still open and is bounded; a commit cancelled twice still counts once.
- The analytics loop waits for the bot to be ready, then runs at once; a start that ends before the database connected opens no pool at shutdown.
- VoiceTime.on_ready reads nothing for a server with nobody in voice and no open stretch.
- UNLOAD_LAST names real extension files, and MyBot.close stops the website, then the gateway, then unloads analytics after voice and the swear jar, so the analytics answers, the voice time, the jar's day counts and the waiting counts are all written before the pool closes. The bounds of every wait add up to at most SHUTDOWN_BUDGET_SECONDS.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_shutdown_check.py
"""

import asyncio
import logging
import os
import sys
import time
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

from discord.ext import tasks  # noqa: E402

from cogs.utils import background, config  # noqa: E402

# main.py sets up logging when it is imported; the daily log file is swapped for nothing so the check writes no file.
with mock.patch.object(config, "daily_log_handler", lambda name: logging.NullHandler()):
    import main  # noqa: E402

import web as wc_web  # noqa: E402
from cogs import analyze_chat, voice  # noqa: E402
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
        channel = types.SimpleNamespace(id=guild_id * 10, members=[object()] * members)
        self.voice_channels = [channel] if members else []
        self.stage_channels = []


class VoiceDb:
    def __init__(self, delay=0.0):
        self.reads = 0
        self.delay = delay
        self.queued = []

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
    cog = voice.VoiceTime(bot)
    await cog.on_ready()
    check(
        db.reads == 0,
        f"on_ready reads nothing for 50 servers with nobody in voice and no open stretch ({db.reads} reads)",
    )
    bot.guilds.append(FakeGuild(99, members=2))
    cog.ledger.settle_guild(7, {70: {700}}, time.time() - 60)
    bot.guilds.append(FakeGuild(7))
    await cog.on_ready()
    check(
        db.reads == 2,
        f"it settles only the server with people in voice and the one with an open stretch ({db.reads} reads)",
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
    cog2.ledger.settle_guild(6, {60: {600}}, time.time() - 120)
    seen = {}
    closing = cog2.ledger.close_all

    def close_all(now):
        seen["checkpoint ended"] = cog2.checkpoint.get_task() is None or cog2.checkpoint.get_task().done()
        return closing(now)

    cog2.ledger.close_all = close_all
    await cog2.cog_load()
    await asyncio.sleep(0.05)
    check(slow.reads == 1, "the checkpoint is mid-run, waiting on the database")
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
    with mock.patch.object(D, "create_pool", create_pool), mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0):
        await db.close()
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
                refused.append((name, False))
            except ConnectionError:
                refused.append((name, True))
        check(
            all(ok for _, ok in refused) and opened == [],
            f"after close nothing opens a new pool ({refused}, {len(opened)} opened)",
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
        close=lambda: order.append("pool.close"), wait_closed=wait_closed, terminate=lambda: order.append("terminate")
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
            and order == ["pool.close", "wait_closed"],
            f"a pool that finishes opening {name} for the shutdown is closed and never used ({result!r}, {order})",
        )
        check(
            took < 0.5 and (closed_by_then == order) == (name == "in time"),
            f"and the shutdown waits for it only within its bound ({took:.2f} s)",
        )

    # A block that finds no pool raises what an outage raises, which its callers handle.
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
    order = main.unload_order(loaded)
    check(
        order[-1] == "cogs.analytics"
        and sorted(order) == sorted(loaded)
        and order[:-1] == [n for n in loaded if n != "cogs.analytics"],
        f"analytics unloads last and the rest in load order ({order})",
    )
    budget = (
        wc_web.WEB_SHUTDOWN_SECONDS
        + main.GATEWAY_CLOSE_SECONDS
        + analyze_chat.UNLOAD_WAIT
        + background.STOP_SECONDS
        + D.COMMIT_WAIT_SECONDS
        + D.SHUTDOWN_FLUSH_SECONDS
        + D.COMMIT_WAIT_SECONDS
        + D.POOL_CLOSE_SECONDS
    )
    check(
        budget <= main.SHUTDOWN_BUDGET_SECONDS <= 10,
        f"the shutdown's bounded waits add up to {budget:.1f} s, within {main.SHUTDOWN_BUDGET_SECONDS:.0f} s",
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
        vt.ledger.settle_guild(1, {10: {2}}, time.time() - 90)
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
        f"MyBot.close stops the website, then closes the gateway with 1000, before any unload ({order[:2]})",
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


async def run():
    await helpers()
    await before_ready()
    await counter_unload()
    await voice_ready_and_unload()
    await database_closed()
    await closing_races()
    await second_cancel()
    await unload_order_and_budget()
    await full_close()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    code = asyncio.run(run())
    main.log_listener.stop()
    sys.exit(code)
