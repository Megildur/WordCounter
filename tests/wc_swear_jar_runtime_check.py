"""The swear jar while things happen at once: fines, the daily pay, resets, deletions and switching the jar off, through the real SwearJar cog, resets.py, stored_data.py and swear_store.py on SQLite (tests/helpers/wc_sqlite_db.py).

A race is played with a paused read or write: the statement of one side waits at a gate while the other side starts, so the order is the same on every run. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_swear_jar_runtime_check.py
"""

import asyncio
import contextlib
import datetime
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import aiohttp  # noqa: E402
import discord  # noqa: E402
import web_site  # noqa: E402
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import member_lookup, mysql, resets, resilience, stored_data  # noqa: E402
from cogs.utils import swear_store as S  # noqa: E402
from cogs.utils.sql_batch import errors  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402

FAILS = []
G, H, ALICE, BOB, CAROL, CHANNEL = 10, 11, 20, 21, 22, 30
DAY = 86400
# The day the checks take as today, and noon of it.
TODAY = 20_000
NOON = TODAY * DAY + DAY // 2


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Clock:
    """Stands in for the time module of the cog and the store: `now` is what time() says, and monotonic() follows it."""

    def __init__(self, now=NOON):
        self.now = float(now)

    def time(self):
        return self.now

    def monotonic(self):
        return self.now


class Gate:
    """Holds the first statement that contains `text` until `open` is called. `reached` is set once it waits there."""

    def __init__(self, text):
        self.text = text
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    def open(self):
        self.go.set()


gates = []
statements = []
real_execute = SqliteSession.execute


async def gated_execute(self, sql, args=()):
    text = " ".join(sql.split())
    statements.append(text)
    for gate in list(gates):
        if gate.text in text:
            gates.remove(gate)
            gate.reached.set()
            await gate.go.wait()
    return await real_execute(self, sql, args)


@contextlib.contextmanager
def gate(text):
    """A Gate for one statement, opened at the latest when the block ends."""
    waiting = Gate(text)
    gates.append(waiting)
    try:
        yield waiting
    finally:
        waiting.open()
        if waiting in gates:
            gates.remove(waiting)


class World:
    """A bot with the real database layer and the real swear jar cog, in one server whose jar is on."""

    def __init__(self):
        self.clock = Clock()
        self.db, self.conn = make_db()
        self.cogs = {}
        self.people = {}
        self.guild = self.server(G)
        self.guild.get_member.side_effect = self.people.get
        self.bot = SimpleNamespace(
            db=self.db,
            tree=MagicMock(),
            cogs=self.cogs,
            get_cog=self.cogs.get,
            blacklisted=set(),
            user=None,
            guilds=[self.guild],
        )
        self.bot.get_guild = lambda guild_id: discord.utils.get(self.bot.guilds, id=guild_id)
        self.jar = self.cogs["SwearJar"] = SJ.SwearJar(self.bot)

    @staticmethod
    def server(guild_id):
        guild = MagicMock(spec=discord.Guild, id=guild_id, unavailable=False, roles=[], members=[])
        guild.get_role.return_value = None
        guild.get_member.return_value = None
        return guild

    async def turn_on(self, guild_id=G):
        await self.db.jar_set_enabled(guild_id, True, TODAY, SJ.week_index(TODAY))
        self.jar.invalidate(guild_id)

    def message(self, message_id, text="fuck", *, author=ALICE, at=None):
        author = MagicMock(spec=discord.Member, id=author, bot=False, roles=[], mention=f"<@{author}>")
        sent = MagicMock(spec=discord.Message, id=message_id, content=text, guild=self.guild, author=author)
        sent.channel = MagicMock(spec=discord.TextChannel, id=CHANNEL)
        sent.channel.permissions_for.return_value = discord.Permissions.all()
        sent.created_at = datetime.datetime.fromtimestamp(self.clock.now if at is None else at, datetime.UTC)
        sent.is_system.return_value = False
        return sent

    def rows(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def put(self, sql, *args):
        self.conn.execute(sql, args)
        self.conn.commit()

    def behind(self, *, days, week=False, guild_id=G):
        """Leaves the server's last `days` finished days unpaid, and this week's Potty Mouth role not looked at when `week` is set."""
        self.put(
            "UPDATE jar_settings SET processed_day = ?, rotated_week = ? WHERE guild_id = ?",
            TODAY - 1 - days,
            SJ.week_index(TODAY) - int(week),
            guild_id,
        )

    def day(self, user_id, day, messages, *, fined=0, guild_id=G):
        self.put("REPLACE INTO jar_days VALUES (?, ?, ?, ?, ?)", guild_id, user_id, day, messages, fined)

    def has(self, user_id, *, balance=0, streak=0, best=0, guild_id=G):
        self.put(
            "REPLACE INTO jar_members (guild_id, user_id, balance, streak, best_streak) VALUES (?, ?, ?, ?, ?)",
            guild_id,
            user_id,
            balance,
            streak,
            best,
        )

    def role(self, role_id, *, potty=False, holders=()):
        """Makes a role the bot may give and sets it as the Potty Mouth or the clean streak role."""
        role = MagicMock(spec=discord.Role, id=role_id, members=list(holders))
        roles = {role.id: role for role in self.guild.roles} | {role_id: role}
        self.guild.roles = list(roles.values())
        self.guild.get_role.side_effect = roles.get
        self.put(f"UPDATE jar_settings SET {'potty' if potty else 'clean'}_role_id = ? WHERE guild_id = ?", role_id, G)
        return role

    def person(self, user_id, *roles):
        """A member of the server with these roles, whose `roles` don't change when one is given or taken, as in the moment before Discord's own event comes."""
        found = MagicMock(spec=discord.Member, id=user_id, bot=False, roles=list(roles), mention=f"<@{user_id}>")
        self.people[user_id] = found
        self.guild.members = list(self.people.values())
        return found

    def member(self, user_id=ALICE):
        """(balance, streak, best_streak) as stored, or None."""
        found = self.rows(
            "SELECT balance, streak, best_streak FROM jar_members WHERE guild_id = ? AND user_id = ?", G, user_id
        )
        return found[0] if found else None


RealJarState = SJ.JarState


async def world():
    made = World()
    SJ.time = S.time = made.clock
    # The class took the real clock for the moment a state was loaded, by which every kept one would be too old here.
    SJ.JarState = lambda *args, **fields: RealJarState(*args, **{"loaded_at": made.clock.monotonic(), **fields})
    await made.turn_on()
    return made


async def settle(times=30):
    """Lets every task that can go on do so."""
    for _ in range(times):
        await asyncio.sleep(0)


JAR_ROWS = ("jar_members", "jar_days", "jar_fines", "swears_users", "swears_channels", "jar_settings")


async def fine_behind(w, gate_text, other, message, *, early=False):
    """Starts `other`, waits until it stands at `gate_text` with the locks it holds, lets a swearing message in, and then lets both finish. With `early` the message came in before `other` began, and its swears are found once `other` stands there. Returns whether the fine had asked the database before `other` went on."""
    looking, asked = asyncio.Event(), []
    find, record, kept = SJ._find_swears, w.db.jar_record_fine, await w.jar.state(G)

    async def slow_find(matcher, text):
        await looking.wait()
        return await find(matcher, text)

    async def recorded(*args, **fields):
        asked.append(waiting.go.is_set())
        return await record(*args, **fields)

    with (
        gate(gate_text) as waiting,
        patch.object(SJ, "_find_swears", slow_find),
        patch.object(w.db, "jar_record_fine", recorded),
    ):
        fining = asyncio.create_task(w.jar.on_message(message)) if early else None
        await settle()
        first = asyncio.create_task(other())
        await asyncio.wait_for(waiting.reached.wait(), 5)
        looking.set()
        # On MySQL the settings that a reset has read again come over a connection of their own, without waiting for it. Here there is one connection, so they are put back.
        w.jar.states.setdefault(G, kept)
        fining = fining or asyncio.create_task(w.jar.on_message(message))
        await settle()
        waiting.open()
        await asyncio.wait_for(asyncio.gather(first, fining), 5)
    return asked == [False]


async def fines_under_way():
    """A fine that waits for the locks behind something that takes the member's or the server's data away writes nothing back."""

    async def member_reset(w):
        assert await resets.reset_jar_member(w.bot, G, ALICE) is None

    async def jar_reset(w):
        assert await resets.reset_jar_all(w.bot, G) is None

    async def wiped(w):
        assert await resets.wipe_server(w.bot, G, counts=False, jar=True) is None

    async def user_deleted(w):
        await stored_data.delete(w.bot, ALICE, "user")

    async def server_deleted(w):
        await stored_data.delete(w.bot, G, "server")

    async def user_banned(w):
        w.bot.blacklisted.add(ALICE)
        await stored_data.delete(w.bot, ALICE, "user")

    async def turned_off(w):
        await w.db.jar_set_enabled(G, False, TODAY, 0)

    # Each with whether the settings stay, whether delete mode still removes the message, and what a message has to do with it: "early" came in before it began and "during" while it runs, whose fine waits for a lock ("waits") or not.
    fines = "DELETE FROM `jar_fines`"
    for name, act, gate_text, settings_stay, removed, moments in (
        ("a member's jar reset", member_reset, fines, True, True, {"early": False, "during": True}),
        ("a whole-jar reset", jar_reset, fines, True, True, {"early": False, "during": True}),
        ("a wipe of the jar", wiped, fines, False, None, {"early": False, "during": True}),
        # A message sent while a member's data is being deleted is new activity, as it is for the word counts, so only an earlier one is given up.
        ("the member's data deletion", user_deleted, "jar_fines", True, True, {"early": False}),
        ("the server's data deletion", server_deleted, "jar_fines", False, None, {"early": False, "during": True}),
        ("the member's ban", user_banned, "jar_fines", True, True, {"early": False, "during": False}),
        (
            "the jar being turned off",
            turned_off,
            "UPDATE jar_settings SET enabled = 0",
            True,
            False,
            {"early": True, "during": True},
        ),
    ):
        for moment, waits in moments.items():
            await fine_given_up(f"{name} ({moment})", act, gate_text, settings_stay, removed, moment == "early", waits)

    # The other way round: the reset finds the message earlier still, while its swears are looked for.
    w = await world()
    await w.jar.state(G)
    looking, found = asyncio.Event(), asyncio.Event()

    async def slow_find(matcher, text):
        looking.set()
        await found.wait()
        return matcher.find(text)

    with patch.object(SJ, "_find_swears", slow_find):
        fining = asyncio.create_task(w.jar.on_message(w.message(2)))
        await looking.wait()
        await resets.reset_jar_member(w.bot, G, ALICE)
        found.set()
        await asyncio.wait_for(fining, 5)
    check(w.member() is None, f"a message that came in before a reset isn't fined after it ({w.member()})")

    # Nothing outlasts the reset: the next message is fined and remembered as any other.
    await w.jar.on_message(w.message(3))
    check(
        w.member() == (-4, 0, 0) and len(w.jar.recent[(G, ALICE)]) == 1,
        f"the first swear after a reset is fined at once ({w.member()})",
    )
    await w.jar.on_message(w.message(4, author=BOB))
    check(w.member(BOB) == (-4, 0, 0), "and so is another member's")


async def fine_given_up(name, act, gate_text, settings_stay, removed, early, waits):
    """Plays one message against `act` with delete mode off and on, and checks that nothing of its fine is left."""
    for delete_mode in (0, 1):
        w = await world()
        w.put("UPDATE jar_settings SET delete_mode = ?", delete_mode)
        message = w.message(1)
        waited = await fine_behind(w, gate_text, lambda w=w: act(w), message, early=early)
        if delete_mode:
            # None is for a jar that goes away with its settings: the message may be judged by either.
            check(
                removed is None or message.delete.await_count == int(removed),
                f"delete mode {'still removes' if removed else 'leaves'} the message of a fine given up for {name} ({message.delete.await_count})",
            )
            continue
        check(waited == waits, f"the fine {'waits' if waits else 'does not ask'} while {name} runs ({waited})")
        left = {table: w.rows(f"SELECT COUNT(*) FROM {table}")[0][0] for table in JAR_ROWS}
        want = dict.fromkeys(JAR_ROWS, 0) | {"jar_settings": int(settings_stay)}
        check(left == want, f"a fine that waited behind {name} brings nothing back ({left})")
        check(not w.jar.recent and not w.jar.spam_until, f"and it isn't remembered for the spam rule ({name})")
        check(
            not message.add_reaction.called, f"and the message gets no reaction for a fine that wasn't saved ({name})"
        )
        check(not getattr(w.jar, "_working", ()), f"and no message stays listed as being worked on ({name})")


async def spam_rule_follows_the_database():
    """Only a fine that was saved counts toward the spam rule."""
    w = await world()
    real_commit = SqliteSession.commit

    async def lost(self):
        raise errors.OperationalError(2013, "Lost connection to MySQL server during query")

    await w.jar.state(G)
    with patch.object(SqliteSession, "commit", lost):
        for number in range(SJ.SPAM_LIMIT + 1):
            with contextlib.suppress(errors.OperationalError):
                await w.jar.on_message(w.message(100 + number))
    check(SqliteSession.commit is real_commit, "the commit is the real one again")
    check(
        not w.jar.recent and not w.jar.spam_until,
        f"fines that couldn't be saved don't count toward the spam rule ({dict(w.jar.recent)}, {w.jar.spam_until})",
    )
    for number in range(SJ.SPAM_LIMIT + 1):
        await w.jar.on_message(w.message(200 + number))
    amounts = [row[0] for row in w.rows("SELECT amount FROM jar_fines ORDER BY message_id")]
    check(
        amounts == [4] * SJ.SPAM_LIMIT + [4 * SJ.SPAM_MULTIPLIER],
        f"saved ones do: the fine after {SJ.SPAM_LIMIT} in a row is doubled ({amounts})",
    )
    w.clock.now += SJ.SPAM_PENALTY + SJ.SPAM_WINDOW + 1
    await w.jar.on_message(w.message(300))
    check(
        w.rows("SELECT amount FROM jar_fines WHERE message_id = 300") == [(4,)] and len(w.jar.recent[(G, ALICE)]) == 1,
        "and once the penalty is over a fine is single again",
    )


async def daily_pay_against_the_rest():
    """The daily pass pays each day once, and nothing at all for a jar that was wiped, deleted or turned off since the pass read its settings."""

    async def turned_off(w):
        await w.db.jar_set_enabled(G, False, TODAY, 0)

    async def wiped(w):
        assert await resets.wipe_server(w.bot, G, counts=False, jar=True) is None

    async def deleted(w):
        await stored_data.delete(w.bot, G, "server")

    for name, act, rows_left in (("turned off", turned_off, 1), ("wiped", wiped, 0), ("deleted", deleted, 0)):
        w = await world()
        w.behind(days=2, week=True)
        w.day(ALICE, TODAY - 2, 9)
        w.day(ALICE, TODAY - 1, 9)
        # The pass has read the server's settings when the jar goes.
        real = w.db.jar_credit_day

        async def after(*args, w=w, act=act, real=real):
            await act(w)
            return await real(*args)

        with patch.object(w.db, "jar_credit_day", after):
            await w.jar.run_daily(TODAY)
        settings = w.rows("SELECT enabled, processed_day, rotated_week FROM jar_settings")
        check(
            w.member() is None and len(settings) == rows_left,
            f"a jar {name} during the daily pass pays nobody and gets no settings row back ({w.member()}, {settings})",
        )
        if rows_left:
            check(
                settings == [(0, TODAY - 3, SJ.week_index(TODAY) - 1)],
                f"and its days and week stay as they were ({settings})",
            )

    w = await world()
    w.behind(days=1, week=True)
    w.role(7, potty=True)

    async def wiped_meanwhile(*_):
        await wiped(w)

    with patch.object(w.db, "jar_top_fined", wiped_meanwhile):
        await w.jar.run_daily(TODAY)
    left = w.rows("SELECT * FROM jar_settings")
    check(not left, f"a jar wiped while the Potty Mouth role is looked at gets no settings row back ({left})")

    w = await world()
    w.behind(days=1)
    w.day(ALICE, TODAY - 1, 9)
    with gate("SELECT d.user_id") as waiting:
        one = asyncio.create_task(w.db.jar_credit_day(G, TODAY - 1, 5, SJ.credit_for))
        await asyncio.wait_for(waiting.reached.wait(), 5)
        two = asyncio.create_task(w.db.jar_credit_day(G, TODAY - 1, 5, SJ.credit_for))
        await settle()
        waiting.open()
        paid = await asyncio.wait_for(asyncio.gather(one, two), 5)
    check(
        paid == [[(ALICE, 1)], None] and w.member() == (1, 1, 1),
        f"a day asked for twice at once is paid once ({paid}, {w.member()})",
    )


async def many_servers():
    """The daily pass over many servers: those where nobody wrote are marked together, and the minute's own work goes on during a long pass."""
    week = SJ.week_index(TODAY)
    w = await world()
    others = [w.server(100 + number) for number in range(1, 41)]
    w.bot.guilds += others
    for guild in others:
        await w.turn_on(guild.id)
        w.behind(days=2, week=True, guild_id=guild.id)
    w.behind(days=2, week=True)
    # Two servers with somebody to pay, one with a Potty Mouth role and nobody writing, one that is banned, one in an outage.
    w.day(ALICE, TODAY - 1, 9)
    w.day(BOB, TODAY - 2, 9, guild_id=101)
    w.put("UPDATE jar_settings SET potty_role_id = 7 WHERE guild_id = 102")
    w.bot.blacklisted.add(103)
    others[3].unavailable = True
    # Someone fined today in a server where nobody wrote on the days before.
    w.has(CAROL, streak=5, best=5, guild_id=105)
    w.day(CAROL, TODAY, 1, fined=1, guild_id=105)
    statements.clear()
    await w.jar.run_daily(TODAY)
    asked = len(statements)
    behind = w.rows("SELECT guild_id, processed_day, rotated_week FROM jar_settings WHERE processed_day < ?", TODAY - 1)
    check(
        behind == [(103, TODAY - 3, week - 1), (104, TODAY - 3, week - 1)],
        f"every server is up to date but the banned one and the one in an outage ({behind})",
    )
    weeks = w.rows("SELECT COUNT(*) FROM jar_settings WHERE rotated_week = ?", week)
    check(weeks == [(39,)], f"and so is their week ({weeks})")
    check(
        w.rows("SELECT guild_id, user_id, balance, streak FROM jar_members ORDER BY guild_id")
        == [(G, ALICE, 1, 1), (101, BOB, 1, 1), (105, CAROL, 0, 5)],
        "the two members who wrote are paid",
    )
    check(asked <= 45, f"41 servers two days behind take few statements, not several each ({asked})")
    shown = (await w.db.jar_lookup(105, member=CAROL))["member"]
    await w.jar.run_daily(TODAY + 1)
    left = w.rows("SELECT streak FROM jar_members WHERE guild_id = 105")
    check(
        shown["streak"] == 0 and left == [(0,)],
        f"a streak that ended today stays ended while the quiet days before it are passed ({shown['streak']}, {left})",
    )

    # Somebody's counts for an unpaid day are saved after the pass read which servers are quiet.
    w = await world()
    w.behind(days=1)
    with gate("UPDATE jar_settings SET processed_day") as waiting:
        daily = asyncio.create_task(w.jar.run_daily(TODAY))
        await asyncio.wait_for(waiting.reached.wait(), 5)
        w.day(ALICE, TODAY - 1, 9)
        waiting.open()
        await asyncio.wait_for(daily, 5)
    still = w.rows("SELECT processed_day FROM jar_settings")
    await w.jar.run_daily(TODAY)
    check(
        still == [(TODAY - 2,)] and w.member() == (1, 1, 1),
        f"a server that isn't quiet any more stays due and is paid by the next pass ({still}, {w.member()})",
    )

    # A pass of many minutes: messages counted during it are saved during it.
    w = await world()
    w.bot.guilds += [w.server(guild_id) for guild_id in range(101, 106)]
    saved = []
    real = w.db.jar_credit_day

    async def slow(guild_id, *args):
        saved.append(w.rows("SELECT COALESCE(SUM(messages), 0) FROM jar_days WHERE day = ?", TODAY)[0][0])
        w.jar._count_day((G, ALICE, TODAY))
        w.clock.now += 25
        return await real(guild_id, *args)

    for guild_id in range(101, 106):
        await w.turn_on(guild_id)
        w.behind(days=1, guild_id=guild_id)
        w.day(ALICE, TODAY - 1, 9, guild_id=guild_id)
    with patch.object(w.db, "jar_credit_day", slow):
        await w.jar.upkeep.coro(w.jar)
    check(
        saved == [0, 0, 0, 3, 3],
        f"day counts are saved about once a minute while a long pass is under way ({saved})",
    )


async def old_days_go():
    """Day counts are deleted after DAY_HISTORY_DAYS also where no daily pay does it: the jar is off, WordCounter left, or nobody writes."""
    for name, change in (
        ("whose jar is off", "UPDATE jar_settings SET enabled = 0"),
        ("with no settings", "DELETE FROM jar_settings"),
    ):
        w = await world()
        w.put(change)
        first_kept = TODAY - S.DAY_HISTORY_DAYS
        for user in range(7):
            w.day(user + 1, first_kept - 1 - user, 3)
        w.day(ALICE, first_kept, 3)
        with patch.object(S, "PRUNE_BATCH", 3, create=True):
            await w.jar.run_daily(TODAY)
        left = w.rows("SELECT user_id, day FROM jar_days")
        check(left == [(ALICE, first_kept)], f"a server {name} keeps no older day counts ({left})")

    # A server that can't be paid for weeks: the fined day that ended a streak is deleted before any pay came past it.
    w = await world()
    w.guild.unavailable = True
    w.put("UPDATE jar_settings SET processed_day = ?", TODAY - 20)
    for user_id, fined in ((ALICE, 1), (BOB, 0)):
        w.has(user_id, balance=-4, streak=6, best=6)
        w.day(user_id, TODAY - 18, 1, fined=fined)
    await w.jar.run_daily(TODAY)
    kept = (w.member(ALICE), w.member(BOB), w.rows("SELECT COUNT(*) FROM jar_days")[0][0])
    check(
        kept == ((-4, 0, 6), (-4, 6, 6), 0),
        f"a streak that a fine ended stays over when the fined day is deleted unpaid, and others go on ({kept})",
    )


async def the_pass_and_the_switch_take_turns():
    """What the daily pass changes in many servers at once and the switch of one jar never run side by side, which MySQL could end as a deadlock."""
    w = await world()
    w.behind(days=2, week=True)
    for name, act in (
        ("the pass", lambda: w.db.jar_pass_quiet([G], TODAY - 1, SJ.week_index(TODAY))),
        ("the switch", lambda: w.db.jar_set_enabled(G, False, TODAY, 0)),
    ):
        async with w.db._flush_lock:
            statements.clear()
            waiting = asyncio.create_task(act())
            await settle()
            early = list(statements)
        await asyncio.wait_for(waiting, 5)
        after = len(statements)
        check(not early and after, f"{name} waits for the flush lock ({len(early)} early, {after} after)")
    week = w.rows("SELECT rotated_week FROM jar_settings")
    await w.db.jar_mark_week(G, 9_999)
    check(w.rows("SELECT rotated_week FROM jar_settings") == week, "a jar that is off gets no week marked")


async def edits():
    """An edit adds the swears and the price it raised, to messages whose record is still kept, and nothing else."""

    async def long_on():
        """A world whose jar was on before every message."""
        w = await world()
        w.put("UPDATE jar_coverage SET started = 0")
        return w

    async def edit(w, message_id, text, *, system=False, at=None):
        after = w.message(message_id, text, at=at)
        after.is_system.return_value = system
        await w.jar.on_message_edit(SimpleNamespace(content="before"), after)
        return after

    def kept(w):
        return w.rows(
            "SELECT f.swears, f.amount, f.units, u.count, c.count, m.balance FROM jar_fines f, swears_users u, swears_channels c, jar_members m"
        )

    w = await long_on()
    await w.jar.on_message(w.message(1, "fuck"))
    w.clock.now += DAY
    w.has(ALICE, balance=-4, streak=2, best=2)
    # Three mild swears are 3 units, and the message was fined 4.
    await edit(w, 1, "damn damn damn")
    check(kept(w) == [(3, 4, 4, 3, 3, -4)], f"more swears that cost no more are counted without a fine ({kept(w)})")
    check(w.member() == (-4, 2, 2), f"and leave the clean streak alone ({w.member()})")
    check(len(w.jar.recent[(G, ALICE)]) == 1, "nor do they count toward the spam rule")
    for text in ("damn", "damn damn damn", "fuck"):
        await edit(w, 1, text)
    check(kept(w) == [(3, 4, 4, 3, 3, -4)], f"taking words away and back again charges and counts nothing ({kept(w)})")
    after = await edit(w, 1, "fuck damn damn")
    check(kept(w) == [(3, 6, 6, 3, 3, -6)], f"a dearer edit is fined for the difference ({kept(w)})")
    check(after.add_reaction.await_count == 1 and not after.delete.await_count, "and answered with the reaction")

    await w.jar.on_message(w.message(4, "fuck"))
    await w.db.jar_update(G, delete_mode=1)
    w.jar.invalidate(G)
    after = await edit(w, 4, "damn damn")
    said = after.channel.send.await_args
    check(
        after.delete.await_count == 1 and said is not None and "fined" not in text_of(said.kwargs["view"]),
        f"in delete mode a message with more swears goes, also when they cost nothing ({after.delete.await_count})",
    )

    # The fine's record goes after FINE_HISTORY_DAYS, and with it what the message was charged for.
    for days, name in ((S.FINE_HISTORY_DAYS - 0.5, "just younger than"), (S.FINE_HISTORY_DAYS, "of")):
        w = await long_on()
        sent = w.clock.now
        await w.jar.on_message(w.message(2, "fuck", at=sent))
        w.clock.now = sent + days * DAY + 1
        with patch.object(S, "PRUNE_BATCH", 1, create=True):
            await w.db.jar_prune_fines()
        left = len(w.rows("SELECT 1 FROM jar_fines"))
        await edit(w, 2, "fuck.", at=sent)
        check(
            w.member()[0] == -4 and left == (days < S.FINE_HISTORY_DAYS),
            f"an edit of a fined message {name} {S.FINE_HISTORY_DAYS} days isn't charged again ({w.member()}, {left})",
        )
    w = await long_on()
    await edit(w, 3, "fuck", system=True)
    check(not w.rows("SELECT 1 FROM jar_fines"), "a notice of Discord's own isn't fined when it changes")
    for kind in (discord.MessageType.poll_result, discord.MessageType.thread_starter_message):
        notice = w.message(5, "fuck")
        notice.type = kind
        await w.jar.on_message(notice)
        await w.jar.on_message_edit(SimpleNamespace(content="before"), notice)
        check(
            not w.rows("SELECT 1 FROM jar_fines") and not w.jar.day_counts,
            f"nor is a {kind.name} Discord posts in a member's name, which is no active day of theirs either",
        )

    w = await world()
    for number in range(7):
        w.put("INSERT INTO jar_fines VALUES (?, ?, ?, ?, 1, 4, ?, 4)", number, G, ALICE, CHANNEL, NOON - 31 * DAY)
    w.put("INSERT INTO jar_fines VALUES (9, ?, ?, ?, 1, 4, ?, 4)", G, ALICE, CHANNEL, NOON)
    statements.clear()
    with patch.object(S, "PRUNE_BATCH", 3):
        await w.db.jar_prune_fines()
    left = w.rows("SELECT message_id FROM jar_fines")
    batches = len(statements)
    check(left == [(9,)] and batches == 3, f"old fines are deleted a batch at a time ({left}, {batches} batches)")


async def the_switch():
    """Turning the jar on and off keeps its coverage periods in order, and turning on one that is on changes nothing."""

    def periods(w):
        return w.rows("SELECT started, ended FROM jar_coverage ORDER BY started")

    w = await world()
    w.behind(days=1, week=True)
    was = w.rows("SELECT enabled, processed_day, rotated_week FROM jar_settings")
    first = periods(w)
    await w.db.jar_set_enabled(G, True, TODAY, SJ.week_index(TODAY))
    now = w.rows("SELECT enabled, processed_day, rotated_week FROM jar_settings")
    check(
        now == was and periods(w) == first,
        f"turning on a jar that is on still leaves yesterday to be paid ({was}, {now})",
    )

    stamps = [first[0][0]]
    with patch.object(S, "now_snowflake", lambda: stamps[0]):
        for turn_on in (False, True, False, True):
            await w.db.jar_set_enabled(G, turn_on, TODAY, 0)
        same = periods(w)
        # The clock is set back an hour.
        stamps[0] -= 3600 * 1000 << 22
        for turn_on in (False, True):
            await w.db.jar_set_enabled(G, turn_on, TODAY, 0)
    for found, name in ((same, "in the same millisecond"), (periods(w), "with a clock set back")):
        ends = [moment for period in found for moment in period if moment is not None]
        check(
            ends == sorted(ends) and [end for _, end in found].count(None) == 1 and found[-1][1] is None,
            f"switching {name} leaves periods in order, the last one open ({found})",
        )
    check(len(periods(w)) == 4, f"one for each time it was on ({len(periods(w))})")

    # Two switches at once: the one that waits for the other is also the later one.
    w = await world()
    began = periods(w)[0][0]
    taken = iter(range(began + 1000, began + 9000, 1000))
    with patch.object(S, "now_snowflake", lambda: next(taken)):
        async with w.db._guild_lock(G):
            off = asyncio.create_task(w.db.jar_set_enabled(G, False, TODAY, 0))
            await settle()
            held = next(taken)
        await off
    ended = periods(w)[0][1]
    check(ended > held, f"a switch is stamped once it has the server's lock ({ended - began}, {held - began})")


async def partial_saves():
    """The settings and the goal change only what is named."""
    w = await world()
    await w.db.jar_set_goal(G, "Pizza", 40, CHANNEL, True)
    before = w.rows("SELECT * FROM jar_settings")
    await w.db.jar_update(G)
    check(w.rows("SELECT * FROM jar_settings") == before, "no settings to change are no error, and change none")
    goal = "SELECT channel_id, ping FROM jar_goals"
    for fields, expected in (
        ({}, (CHANNEL, 1)),
        ({"ping": False}, (CHANNEL, 0)),
        ({"channel_id": CHANNEL + 1}, (CHANNEL + 1, 0)),
        ({"channel_id": None, "ping": True}, (None, 1)),
    ):
        await w.db.jar_update_goal(G, **fields)
        check(w.rows(goal) == [expected], f"a goal saved with {fields} is {expected} ({w.rows(goal)})")

    # The website's form, when the browser sent no channel with it.
    await w.db.jar_update_goal(G, channel_id=CHANNEL, ping=True)
    said = await web_site.jar_form(w.db, w.guild, w.person(ALICE), "goal_update")
    check(
        said == "goal_updated_quiet" and w.rows(goal) == [(CHANNEL, 0)],
        f"a goal form without a channel leaves the goal's own ({said}, {w.rows(goal)})",
    )


@contextlib.contextmanager
def lost_answer(*, saved, then=None):
    """The next commit's answer is lost: MySQL carried it out (`saved`) or didn't. `then` is what the statement after it runs into, if anything."""
    real_commit, execute = SqliteSession.commit, SqliteSession.execute
    lost = []

    async def commit(self):
        if lost:
            return await real_commit(self)
        lost.append(True)
        if saved:
            await real_commit(self)
        else:
            self.conn.rollback()
        raise mysql.LostCommit(2013, "Lost connection to MySQL server during query")

    async def failing(self, sql, args=()):
        if lost and then is not None:
            raise then
        return await execute(self, sql, args)

    with patch.object(SqliteSession, "commit", commit), patch.object(SqliteSession, "execute", failing):
        yield lost


async def lost_answers():
    """A fine whose commit got no answer is looked up: a saved one is answered like any other, once, and one that wasn't saved, or that nobody can look up, isn't."""
    down = errors.OperationalError(2003, "Can't connect to MySQL server")
    everything = "SELECT balance, fines FROM jar_members", "SELECT swears, amount FROM jar_fines"
    for name, saved, then, answered in (
        ("saved", True, None, True),
        ("not saved", False, None, False),
        ("saved, but the database stays away", True, down, False),
    ):
        w = await world()
        clean = w.role(70)
        alice = w.person(ALICE, clean)
        await w.db.jar_set_goal(G, "Pizza", 4, CHANNEL, False)
        w.jar.invalidate(G)
        await w.jar.state(G)
        swear = w.message(1)
        swear.author = alice
        with patch.object(w.jar, "_announce_goal", AsyncMock()) as announced:
            with lost_answer(saved=saved, then=then) as lost, contextlib.suppress(errors.OperationalError):
                await w.jar.on_message(swear)
            seen = (swear.add_reaction.await_count, alice.remove_roles.await_count, announced.await_count)
            check(lost and seen == (int(answered),) * 3, f"{name}: reaction, role taken, goal announced {seen}")
            fined = len(w.jar.recent[G, ALICE])
            check(fined == int(answered), f"{name}: and counted for the spam rule {fined} time(s)")
            stored = [w.rows(sql) for sql in everything]
            check(stored == ([[(-4, 4)], [(1, 4)]] if saved else [[], []]), f"{name}: the database has {stored}")
            if then is None:
                again = w.message(1)
                again.author = alice
                await w.jar.on_message(again)
                stored = [w.rows(sql) for sql in everything]
                check(stored == [[(-4, 4)], [(1, 4)]], f"{name}: looking at it again charges it once in all ({stored})")

    # An edit whose words cost no more is counted without a fine, and so is one whose answer was lost.
    w = await world()
    counts = {"day": TODAY, "on_saved": (called := []).append}
    await w.db.jar_record_fine(G, ALICE, CHANNEL, 5, swears=1, amount=4, **counts)
    with lost_answer(saved=True):
        member, reached, added, _ = await w.db.jar_record_fine(G, ALICE, CHANNEL, 5, swears=3, amount=3, **counts)
    check(
        member["balance"] == -4 and reached is None and added == 0 and len(called) == 1,
        f"more swears for less money are counted and not charged ({member}, {added}, {len(called)})",
    )
    check(w.rows("SELECT count FROM swears_users") == [(3,)], "each of them once")


async def the_notice():
    """Delete mode's notice says what the member owes the way the wallet does."""
    for balance, expected in ((0, "Debt: **$1.00**"), (9, "Wallet: **$1.25**")):
        w = await world()
        w.put("UPDATE jar_settings SET delete_mode = 1")
        w.has(ALICE, balance=balance)
        swear = w.message(1)
        await w.jar.on_message(swear)
        shown = text_of(swear.channel.send.await_args.kwargs["view"])
        check(expected in shown, f"with {balance} saved, the notice says {expected} ({shown[-60:]!r})")


async def word_changes():
    """A change to the word list that both stores words and forgets some is saved whole or not at all, from Discord and the website."""

    async def on_discord(w):
        # "hell" goes back to its default tier and "yeet" is the server's own, so one is forgotten and one is stored.
        view = SJ.JarSettingsView(w.jar, w.guild, ALICE)
        await view._apply_words("add", ["hell", "yeet"], 1)

    async def on_the_website(w):
        await web_site.jar_form(w.db, w.guild, None, "words_add", words="hell, yeet", tier="1")

    for where, save in (("Discord", on_discord), ("the website", on_the_website)):
        for lost in (True, False):
            w = await world()
            w.put("INSERT INTO jar_words VALUES (?, 'hell', 3, 0)", G)
            commits, real_commit = [], SqliteSession.commit

            async def commit(self, lost=lost, commits=commits, real_commit=real_commit):
                commits.append(1)
                if lost and len(commits) == 2:
                    raise errors.OperationalError(2013, "Lost connection to MySQL server during query")
                await real_commit(self)

            with patch.object(SqliteSession, "commit", commit), contextlib.suppress(errors.OperationalError):
                await save(w)
            stored = w.rows("SELECT word, tier FROM jar_words")
            check(
                stored == [("yeet", 1)] and len(commits) == 1,
                f"a change from {where} is one save{', which no lost connection cuts in half' if lost else ''} ({stored}, {len(commits)})",
            )


async def word_edits_wait_their_turn():
    """An edit of the word list is worked out only once it holds the server's lock, because on MySQL another change could be saved between its read and its write."""
    w = await world()
    seen = []

    def plan(overrides, settings):
        seen.append([key for key, _, _ in overrides])
        return SJ.word_changes("remove", ["yeet"], None, overrides)

    async with w.db._guild_lock(G):
        edit = asyncio.create_task(w.db.jar_edit_words(G, plan))
        await settle()
        check(not seen, "an edit waits for whoever has the server's lock")
        w.put("INSERT INTO jar_words VALUES (?, 'yeet', 3, 0)", G)
    await edit
    check(
        seen == [["yeet"]] and not w.rows("SELECT word FROM jar_words"), f"and works with what is saved then ({seen})"
    )


async def the_goal_message():
    """The message about a reached goal pings only when the goal asks for it and WordCounter may still do it, and isn't sent where it can't post."""
    w = await world()
    settings = await w.db.jar_settings(G)
    channel = MagicMock(spec=discord.TextChannel, id=CHANNEL, send=AsyncMock())
    w.guild.get_channel.return_value = channel
    for ping, may_post, may_ping in ((1, 1, 1), (1, 1, 0), (0, 1, 1), (1, 0, 1)):
        channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=bool(may_post), mention_everyone=bool(may_ping)
        )
        channel.send.reset_mock()
        await w.jar._announce_goal(
            w.guild, settings, {"label": "Pizza", "target": 40, "channel_id": CHANNEL, "ping": ping}
        )
        sent = [
            (call.kwargs["allowed_mentions"].everyone, call.kwargs["view"]) for call in channel.send.await_args_list
        ]
        told = [(everyone, "@everyone" in text_of(view)) for everyone, view in sent]
        pinged = bool(ping and may_ping)
        check(
            told == ([(pinged, pinged)] if may_post else []),
            f"a goal with ping {ping}, posting {may_post} and pinging {may_ping} allowed: {told}",
        )


async def swears_around_midnight():
    """A swear on a day whose predecessors aren't paid yet leaves their pay as it was earned, and still ends the streak."""
    for streak, pay, name in ((6, 4, "7-day"), (29, 11, "30-day")):
        w = await world()
        w.behind(days=1)
        w.has(ALICE, balance=-10, streak=streak, best=streak)
        w.day(ALICE, TODAY - 1, 5)
        await w.jar.on_message(w.message(1, "damn", at=TODAY * DAY + 60))
        shown = (await w.db.jar_lookup(G, member=ALICE))["member"]
        page = (await w.db.dashboard_member_bundle(G, ALICE, 0))["jar_member"]
        board = await w.db.jar_leaderboard(G, "streak")
        check(
            shown["streak"] == page["streak"] == 0 and board == ([], 0),
            f"a swear a minute after midnight shows as a streak of 0 at once ({shown['streak']}, {page['streak']}, {board})",
        )
        paid = await w.db.jar_credit_day(G, TODAY - 1, 5, SJ.credit_for)
        check(
            w.member() == (-11 + pay, 0, streak + 1) and paid == [(ALICE, 0)],
            f"and yesterday still pays its {name} bonus and the best streak, and leaves no streak behind ({w.member()}, {paid})",
        )

    # Three days behind: clean on the first, fined on the second, clean on the third.
    w = await world()
    w.has(ALICE, streak=5, best=5)
    w.has(BOB, streak=5, best=5)
    w.behind(days=3)
    for day in (3, 1):
        w.day(ALICE, TODAY - day, 5)
        w.day(BOB, TODAY - day, 5)
    await w.jar.on_message(w.message(2, "damn", at=(TODAY - 2) * DAY + 60))
    check(
        w.member()[1:] == (5, 5),
        f"a fine two days ahead of the pay keeps the streak for the day between ({w.member()})",
    )
    await w.jar.run_daily(TODAY)
    check(
        w.member() == (-1 + 1 + 1, 1, 6),
        f"a day fined in the middle ends the streak there: the day before still pays the 6th, the one after the 1st ({w.member()})",
    )
    check(
        w.member(BOB) == (1 + 4, 7, 7), f"another member's streak goes on over a day without messages ({w.member(BOB)})"
    )

    # Longer away than DAY_HISTORY_DAYS: the fine was on a day that is never paid.
    w = await world()
    w.has(ALICE, streak=9, best=9)
    w.behind(days=S.DAY_HISTORY_DAYS + 4)
    w.day(ALICE, TODAY - S.DAY_HISTORY_DAYS - 2, 1, fined=1)
    w.day(ALICE, TODAY - S.DAY_HISTORY_DAYS, 5)
    await w.jar.run_daily(TODAY)
    check(w.member() == (1, 1, 9), f"a fine on a day that is skipped ends the streak too ({w.member()})")

    # Midnight passes while the message waits.
    w = await world()
    w.behind(days=1)
    w.clock.now = TODAY * DAY + 0.05
    await w.jar.on_message(w.message(3, "damn", at=TODAY * DAY - 0.05))
    await w.jar._flush_days()
    days = w.rows("SELECT day, messages, fined FROM jar_days ORDER BY day")
    check(days == [(TODAY - 1, 1, 1)], f"a swear sent just before midnight is fined on the day it counts for ({days})")

    # An edit counts on the day it is made.
    w = await world()
    before, after = w.message(4, "hello", at=NOON - DAY), w.message(4, "damn", at=NOON - DAY)
    w.jar.states.clear()
    w.put("UPDATE jar_coverage SET started = 0")
    await w.jar.on_message_edit(before, after)
    days = w.rows("SELECT day, fined FROM jar_days")
    check(days == [(TODAY, 1)], f"a swear edited into yesterday's message counts on today ({days})")

    # The day was paid already: the streak ends at once.
    w = await world()
    w.has(ALICE, streak=6, best=6)
    await w.jar.on_message(w.message(5, "damn", at=TODAY * DAY - 1))
    check(w.member() == (-1, 0, 6), f"a late swear on a day already paid ends the streak at once ({w.member()})")

    # Turned off before the pay ran: the days will never be paid, and the streak must not come back with the jar.
    w = await world()
    w.has(ALICE, streak=6, best=6)
    w.behind(days=1)
    await w.jar.on_message(w.message(6, "damn", at=TODAY * DAY + 60))
    await w.db.jar_set_enabled(G, False, TODAY, 0)
    await w.db.jar_set_enabled(G, True, TODAY + 1, SJ.week_index(TODAY))
    check(w.member()[1:] == (0, 6), f"a jar turned off before the pay ends the streaks its fines ended ({w.member()})")


async def day_counts():
    """The unsaved messages of a day against a reset, and what saving them writes."""

    def stored(w):
        return w.rows("SELECT user_id, messages FROM jar_days ORDER BY user_id")

    # The resets forget the member in every server or in this one; what they write afterwards counts at once.
    for name, wipe in (
        ("a member's reset", lambda w: resets.reset_jar_member(w.bot, G, ALICE)),
        ("a deletion", lambda w: stored_data.delete(w.bot, ALICE, "user")),
    ):
        w = await world()
        await w.jar.on_message(w.message(1, "hello"))
        await wipe(w)
        for number in range(2, 5):
            await w.jar.on_message(w.message(number, "hello"))
        await w.jar._flush_days()
        check(stored(w) == [(ALICE, 3)], f"messages sent right after {name} count toward the day ({stored(w)})")

    # A save is cut off while a reset waits behind it.
    w = await world()
    w.jar.day_counts.update({(G, ALICE, TODAY): 5, (G, BOB, TODAY): 3})
    with gate("INSERT INTO jar_days") as waiting:
        flush = asyncio.create_task(w.jar._flush_days())
        await asyncio.wait_for(waiting.reached.wait(), 5)
        reset = asyncio.create_task(resets.reset_jar_member(w.bot, G, ALICE))
        await settle()
        flush.cancel()
        await asyncio.wait([flush, reset], timeout=5)
    await w.jar._flush_days()
    check(stored(w) == [(BOB, 3)], f"a save cut off during a reset puts back only what the reset left ({stored(w)})")

    # The counts of an outage wait to be written; the day counts don't write them on the way.
    w = await world()
    w.db._hold([("server", (G, ALICE), 3)])
    w.jar.day_counts[(G, ALICE, TODAY)] = 2
    statements.clear()
    await w.jar._flush_days()
    check(
        stored(w) == [(ALICE, 2)] and all("jar_days" in text for text in statements) and len(statements) == 1,
        f"saving the day counts writes only them ({statements})",
    )


async def cached_state():
    """The cached settings: one read of the past never replaces a newer one, and the cache holds only servers WordCounter is in."""
    # The settings change after a read was asked for and before it took its first step.
    w = await world()
    real_bundle, answer = w.db.jar_bundle, asyncio.Event()
    reads = []

    async def first_read_waits(*args, **options):
        reads.append(1)
        first = len(reads) == 1
        bundle = await real_bundle(*args, **options)
        if first:
            await answer.wait()
        return bundle

    with patch.object(w.db, "jar_bundle", first_read_waits):
        old = asyncio.create_task(w.jar.state(G))
        while G not in w.jar._building:
            await asyncio.sleep(0)
        started = bool(reads)
        w.jar.invalidate(G)
        await settle()
        await w.db.jar_update(G, tokens_per_unit=9)
        w.jar.invalidate(G)
        new = await w.jar.state(G)
        answer.set()
        await asyncio.wait_for(old, 5)
    check(
        not started and len(reads) == 2 and w.jar.states[G] is new and new.settings["tokens_per_unit"] == 9,
        f"settings read before a change don't replace the ones read after it ({w.jar.states[G].settings['tokens_per_unit']})",
    )

    w = await world()
    with patch.object(SJ, "MAX_KEPT_GUILDS", 3, create=True):
        for guild_id in (1, 2, 3):
            await w.jar.state(guild_id)
        w.clock.now += SJ.STATE_TTL + 1
        for guild_id in (1, 4):
            await w.jar.state(guild_id)
    check(list(w.jar.states) == [3, 1, 4], f"the cache is bounded and drops the oldest read ({list(w.jar.states)})")

    # A server that removed WordCounter while the gateway was down: no guild_remove, it is only missing from the new session.
    w = await world()
    for guild_id in (G, H):
        await w.jar.state(guild_id)
        w.jar._register_fine((guild_id, ALICE), w.clock.now)
        w.jar.spam_until[(guild_id, ALICE)] = w.clock.now + 60
        w.jar._daily_last[guild_id] = None
        w.jar._count_day((guild_id, ALICE, TODAY))
    if hasattr(w.jar, "on_ready"):
        await w.jar.on_ready()
    held = {
        "states": set(w.jar.states),
        "recent": {key[0] for key in w.jar.recent},
        "spam_until": {key[0] for key in w.jar.spam_until},
        "_daily_last": set(w.jar._daily_last),
    }
    check(all(ids == {G} for ids in held.values()), f"a new session forgets the servers that are gone ({held})")
    check(len(w.jar.day_counts) == 2, "their unsaved day counts still go in with the next flush")
    await w.jar.on_guild_remove(w.guild)
    check(
        not (w.jar.states or w.jar.recent or w.jar.spam_until or w.jar._daily_last),
        "and so does a server that removes it while it is connected",
    )


def refusal(kind, status):
    return kind(SimpleNamespace(status=status, reason="refused"), "refused")


def clean_for(w, user_id, *, days=1):
    """Leaves a member one clean day short of the clean streak role for the oldest of the `days` unpaid days."""
    w.has(user_id, streak=SJ.CLEAN_ROLE_STREAK - 1, best=SJ.CLEAN_ROLE_STREAK - 1)
    for day in range(TODAY - days, TODAY):
        w.day(user_id, day, 9)


async def roles():
    """The two roles: given and taken once, never to someone who lost the streak meanwhile, and a week Discord didn't take is tried again."""
    w = await world()
    w.behind(days=4)
    w.role(6)
    alice = w.person(ALICE)
    clean_for(w, ALICE, days=4)
    await w.jar.run_daily(TODAY)
    check(alice.add_roles.await_count == 1, f"four days caught up give the role once ({alice.add_roles.await_count})")

    # The new role shows in the member's own roles only once Discord's event has come.
    swears = [w.message(1), w.message(2)]
    for swear in swears:
        await w.jar.on_message(swear)
    taken = [swear.author.remove_roles.await_count for swear in swears]
    check(taken == [1, 0], f"a swear before Discord's event for the new role still takes it, once ({taken})")

    for name, lose in (
        ("a swear", lambda w: w.jar.on_message(w.message(1))),
        ("a reset", lambda w: resets.reset_jar_member(w.bot, G, ALICE)),
        ("a whole-jar reset", lambda w: resets.reset_jar_all(w.bot, G)),
        ("a deletion", lambda w: stored_data.delete(w.bot, ALICE, "user")),
    ):
        for moment in ("before", "during"):
            w = await world()
            w.behind(days=1)
            role = w.role(6)
            alice, bob = w.person(ALICE), w.person(BOB)
            clean_for(w, ALICE)
            clean_for(w, BOB)
            real = w.db.jar_credit_day

            async def paid_then_lost(*args, w=w, lose=lose, real=real):
                paid = await real(*args)
                await lose(w)
                return paid

            async def lost_as_it_is_given(*_, w=w, lose=lose, **__):
                await lose(w)

            if moment == "before":
                w.db.jar_credit_day = paid_then_lost
            else:
                alice.add_roles.side_effect = lost_as_it_is_given
            await w.jar.run_daily(TODAY)
            if moment == "before":
                ok = not alice.add_roles.called
            else:
                ok = alice.remove_roles.await_args_list and alice.remove_roles.await_args.args == (role,)
            check(ok, f"{name} {moment} the clean streak role is given leaves the member without it")
            check(
                name == "a whole-jar reset" or bob.add_roles.await_count == 1,
                f"and another member still gets theirs ({name}, {moment})",
            )

    w = await world()
    role = w.role(6)
    alice = w.person(ALICE, role)
    w.has(ALICE, streak=20, best=20)
    await resets.reset_jar_member(w.bot, G, ALICE)
    check(alice.remove_roles.await_count == 1, "a member whose jar is reset loses the clean streak role")
    alice.remove_roles.side_effect = refusal(discord.Forbidden, 403)
    said = await resets.reset_jar_member(w.bot, G, ALICE)
    with patch.object(w.db, "jar_bundle", AsyncMock(side_effect=errors.OperationalError(2013, "lost"))):
        said = said or await resets.reset_jar_member(w.bot, G, ALICE)
    check(said is None, f"a role that can't be taken doesn't call the reset failed ({said!r})")

    # The week's Potty Mouth.
    outage = refusal(discord.DiscordServerError, 503)
    for name, error, again in (
        ("503", outage, True),
        ("a dropped connection", aiohttp.ServerDisconnectedError(), True),
        ("a missing permission", refusal(discord.Forbidden, 403), False),
    ):
        w = await world()
        w.behind(days=0, week=True)
        bob, carol = w.person(BOB), w.person(CAROL)
        role = w.role(7, potty=True, holders=[bob, carol])
        bob.roles = carol.roles = [role]
        alice = w.person(ALICE)
        w.put(
            "INSERT INTO jar_fines (guild_id, message_id, user_id, channel_id, amount, swears, fined_at) VALUES (?, 1, ?, 1, 4, 1, ?)",
            G,
            ALICE,
            SJ.week_start(TODAY) - DAY,
        )
        alice.add_roles.side_effect = bob.remove_roles.side_effect = carol.remove_roles.side_effect = error
        raised = None
        try:
            await w.jar.run_daily(TODAY)
        except Exception as caught:
            raised = caught
        week = w.rows("SELECT rotated_week FROM jar_settings")[0][0]
        asked = sum(p.add_roles.await_count + p.remove_roles.await_count for p in (alice, bob, carol))
        check(
            (raised is error, week == SJ.week_index(TODAY)) == (again, not again),
            f"Potty Mouth and {name}: the week is {'tried again' if again else 'done'} ({raised!r}, {week})",
        )
        check(asked == (3 if again else 1), f"and Discord is asked {asked} times")
        if again:
            alice.add_roles.side_effect = bob.remove_roles.side_effect = carol.remove_roles.side_effect = None
            await w.jar.run_daily(TODAY)
            check(
                alice.add_roles.await_count == 2
                and w.rows("SELECT rotated_week FROM jar_settings")[0][0] == SJ.week_index(TODAY),
                "and the next pass moves the role",
            )

    # The member list doesn't have the winner.
    w = await world()
    w.behind(days=0, week=True)
    role = w.role(7, potty=True)
    w.put(
        "INSERT INTO jar_fines (guild_id, message_id, user_id, channel_id, amount, swears, fined_at) VALUES (?, 1, ?, 1, 4, 1, ?)",
        G,
        ALICE,
        SJ.week_start(TODAY) - DAY,
    )
    alice = MagicMock(spec=discord.Member, id=ALICE, roles=[])
    w.guild.fetch_member = AsyncMock(return_value=alice)
    await w.jar.run_daily(TODAY)
    check(alice.add_roles.await_count == 1, "a winner missing from the member list is asked of Discord")
    for status, kind, ends in ((503, discord.DiscordServerError, True), (403, discord.Forbidden, False)):
        w.behind(days=0, week=True)
        member_lookup.forget(G)
        w.guild.fetch_member = AsyncMock(side_effect=refusal(kind, status))
        raised = None
        try:
            await w.jar.run_daily(TODAY)
        except member_lookup.Unanswered as caught:
            raised = caught
        waits = not w.jar._daily_waits.due(G)
        left = w.rows("SELECT rotated_week FROM jar_settings")[0][0]
        check(
            (raised is not None, waits, left) == (ends, not ends, SJ.week_index(TODAY) - 1),
            f"when Discord answers that lookup with {status}, {'the pass ends as in any outage' if ends else 'only this server waits'} and the week is tried again ({raised!r}, {waits}, {left})",
        )
        w.jar.invalidate(G)

    # An outage while the clean streak role is given.
    w = await world()
    w.behind(days=1)
    w.role(6)
    crowd = [w.person(100 + number) for number in range(SJ.MAX_ROLE_FAILURES + 3)]
    for person in crowd:
        clean_for(w, person.id)
        person.add_roles.side_effect = outage
    raised = None
    try:
        await w.jar.run_daily(TODAY)
    except discord.DiscordServerError as caught:
        raised = caught
    asked = sum(person.add_roles.await_count for person in crowd)
    check(
        raised is outage and asked == SJ.MAX_ROLE_FAILURES,
        f"an outage while the clean streak role is given ends the pass after {SJ.MAX_ROLE_FAILURES} members ({raised!r}, {asked})",
    )

    # A server in an outage has no roles or members to go by, and one that isn't loaded has no WordCounter in it.
    for name, change in (("in an outage", {"unavailable": True}), ("not loaded yet", {"me": None})):
        w = await world()
        w.behind(days=1, week=True)
        w.guild.configure_mock(**change)
        await w.jar.run_daily(TODAY)
        left = w.rows("SELECT processed_day, rotated_week FROM jar_settings")
        check(left == [(TODAY - 2, SJ.week_index(TODAY) - 1)], f"a server {name} is left for later ({left})")

    # A server that fails by itself waits longer each time and doesn't hold the others up.
    w = await world()
    w.bot.guilds.append(w.server(H))
    await w.turn_on(H)
    tried = []

    async def broken(guild_id, *_):
        tried.append(guild_id)
        if guild_id == G:
            raise ValueError("this server's own fault")
        return []

    now, week = [0.0], SJ.week_index(TODAY)
    due = [S.DueJar(guild_id, TODAY - 2, week, False, False) for guild_id in (G, H)]
    with patch.object(resilience, "clock", lambda: now[0]), patch.object(w.db, "jar_credit_day", broken):
        for _ in range(24):
            await w.jar._run_daily_each(due, TODAY, week)
            now[0] += 600
        by_then = tried.count(G)
        w.jar.invalidate(G)
        await w.jar._run_daily_each(due, TODAY, week)
    check(
        by_then == 5 and tried.count(H) == 25,
        f"a server that keeps failing is tried {by_then} times in four hours and the other every time",
    )
    check(tried.count(G) == 6, "and at once after its settings change")


async def asks_only_what_it_may():
    """A missing permission is seen before Discord is asked: refused requests count against the whole bot."""
    everything = discord.Permissions.all()
    for lacks, deletes, deleted, noticed, reacted in (
        ((), True, 1, 1, 0),
        (("manage_messages",), True, 0, 0, 1),
        (("send_messages",), True, 1, 0, 0),
        (("manage_messages", "add_reactions"), True, 0, 0, 0),
        (("add_reactions",), False, 0, 0, 0),
        (("read_message_history",), False, 0, 0, 0),
        (("view_channel",), True, 0, 0, 0),
        ((), False, 0, 0, 1),
    ):
        w = await world()
        await w.db.jar_update(G, delete_mode=int(deletes))
        message = w.message(1)
        have = discord.Permissions(everything.value)
        have.update(**dict.fromkeys(lacks, False))
        message.channel.permissions_for.return_value = have
        await w.jar.on_message(message)
        got = (message.delete.await_count, message.channel.send.await_count, message.add_reaction.await_count)
        check(
            got == (deleted, noticed, reacted) and w.member() == (-4, 0, 0),
            f"{'delete' if deletes else 'react'} mode without {', '.join(lacks) or 'anything missing'}: {got} deletes, notices and reactions, and the fine is saved",
        )


class Pressed:
    """A slash command or a message menu as Discord sends it, keeping what was answered: `said` is (text, private) of each answer."""

    # isinstance goes by this, and the paginator asks whether it was given an interaction.
    __class__ = discord.Interaction

    def __init__(self, w, *, manager=False, channel=CHANNEL):
        self.said = []
        self.deferred = None
        self.guild, self.guild_id = w.guild, G
        user = w.person(ALICE)
        user.is_timed_out.return_value = False
        user.guild_permissions = discord.Permissions(manage_guild=manager)
        user.display_name = "Alice"
        self.user = user
        self.type = discord.InteractionType.application_command
        self.app_permissions = discord.Permissions.all()
        self.channel = MagicMock(spec=discord.TextChannel, id=channel, guild=w.guild, category_id=None)
        self.response = SimpleNamespace(
            is_done=lambda: self.deferred is not None, defer=self._defer, send_message=self._first
        )
        self.followup = SimpleNamespace(send=self._followup)
        self.delete_original_response = AsyncMock(side_effect=self._deleted)

    async def _defer(self, ephemeral=False, **_):
        self.deferred = ephemeral
        self.loading = True

    async def _first(self, *, view, ephemeral=False, **_):
        self.deferred = ephemeral
        self.loading = False
        self._keep(view, ephemeral)

    async def _deleted(self):
        self.loading = False

    async def _followup(self, *, view, ephemeral=False, **_):
        # The first follow-up fills the "thinking" message, which is as private as the defer was.
        self._keep(view, self.deferred if self.loading else ephemeral)
        self.loading = False
        return MagicMock()

    def _keep(self, view, private):
        text = "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))
        self.said.append((text, private))


async def run_command(w, name, **pressed):
    """Uses /swearjar wallet, top or goal, or the message menu, and returns what it answered."""
    press = Pressed(w, **pressed)
    await getattr(SJ.SwearJar, name).callback(w.jar, press)
    return press


async def private_answers():
    """The lookups follow the server's private replies and command channels, as every other lookup does."""
    commands = ("wallet", "top", "goal")
    for name in commands:
        w = await world()
        press = await run_command(w, name)
        check(len(press.said) == 1 and not press.said[0][1], f"/swearjar {name} answers in public ({press.said})")

        await w.db.save_settings(G, {"private_replies": True})
        press = await run_command(w, name)
        check(
            len(press.said) == 1 and press.said[0][1],
            f"/swearjar {name} answers only the person where the server makes lookups private ({press.said})",
        )

        await w.db.save_settings(G, {"private_replies": False}, command_channels=[CHANNEL + 1])
        press = await run_command(w, name)
        check(
            len(press.said) == 2
            and all(private for _, private in press.said)
            and f"<#{CHANNEL + 1}>" in press.said[1][0],
            f"/swearjar {name} answers privately outside the command channels, and says where to go ({press.said})",
        )
        press = await run_command(w, name, channel=CHANNEL + 1)
        check(len(press.said) == 1 and not press.said[0][1], f"/swearjar {name} answers in public inside them")
        press = await run_command(w, name, manager=True)
        check(len(press.said) == 1 and not press.said[0][1], f"/swearjar {name} answers a manager in public anywhere")

        await w.db.jar_set_enabled(G, False, TODAY, 0)
        for channel in (CHANNEL, CHANNEL + 1):
            press = await run_command(w, name, channel=channel)
            check(
                len(press.said) == 1 and press.said[0][1] and "off" in press.said[0][0],
                f"/swearjar {name} says privately that the jar is off ({press.said})",
            )


@contextlib.contextmanager
def trips():
    """Lists the round trips that touch a jar table while the block runs, each as the statements it sent together."""
    sent, real_batch = [], SqliteSession.run_many

    async def batch(self, batched):
        batched = list(batched)
        before = len(sent)
        answers = await real_batch(self, batched)
        # The fake sends a batch one statement at a time, and each was listed on its way.
        del sent[before:]
        if any("jar_" in sql or "swears_" in sql for sql, _ in batched):
            sent.append([sql for sql, _ in batched])
        return answers

    async def alone(self, sql, args=()):
        if "jar_" in sql or "swears_" in sql:
            sent.append([sql])
        return await gated_execute(self, sql, args)

    with patch.object(SqliteSession, "run_many", batch), patch.object(SqliteSession, "execute", alone):
        yield sent


def text_of(container):
    return "\n".join(item.content for item in container.walk_children() if isinstance(item, discord.ui.TextDisplay))


async def one_trip_each():
    """Each command reads the jar once, however much it shows, and the wallet's picture is fetched meanwhile."""
    w = await world()
    w.has(ALICE, balance=-7, streak=0, best=12)
    w.put("INSERT INTO swears_users VALUES (?, ?, 4321)", G, ALICE)
    await w.db.jar_set_goal(G, "Pizza", 40, CHANNEL, False)
    await w.jar.on_message(w.message(1, "fuck damn"))

    with trips() as sent:
        press = await run_command(w, "wallet")
    check(
        len(sent) == 1 and all(part in press.said[0][0] for part in ("4,323", "best 12")),
        f"/swearjar wallet shows everything from one read ({len(sent)}, {press.said})",
    )
    with trips() as sent:
        press = await run_command(w, "goal")
    check(
        len(sent) == 1 and "Pizza" in press.said[0][0] and "12%" in press.said[0][0],
        f"/swearjar goal takes one read ({len(sent)}, {press.said})",
    )
    for message_id, said in ((1, "2 swear(s)"), (2, "wasn't fined")):
        press = Pressed(w)
        with trips() as sent:
            await w.jar.message_fine(press, w.message(message_id))
        check(
            len(sent) == 1 and said in press.said[0][0] and "best 12" in press.said[0][0] and press.said[0][1],
            f"the message menu takes one read for a message that says {said!r} ({len(sent)}, {press.said})",
        )
    check(
        "**Debt**\n**$3.00**" in press.said[0][0] and "-$" not in press.said[0][0].replace("\\", ""),
        f"a debt is the amount owed, without a minus ({press.said})",
    )
    for age, known in ((S.FINE_HISTORY_DAYS * DAY - 1, True), (S.FINE_HISTORY_DAYS * DAY, False)):
        press = Pressed(w)
        await w.jar.message_fine(press, w.message(5, at=w.clock.now - age))
        said = press.said[0][0]
        check(
            ("wasn't fined" in said) is known and ("30 days" in said and "no telling" in said) is not known,
            f"a message {age / DAY:.2f} days old {'was not fined' if known else 'is too old to tell'} ({said[:200]!r})",
        )
    press, bots = Pressed(w), w.message(3)
    bots.author.bot = True
    with trips() as sent:
        await w.jar.message_fine(press, bots)
    said, private = press.said[0]
    check(not sent and "aren't fined" in said and private, f"and none for a bot's message ({len(sent)}, {press.said})")

    asked, ended = [], []

    async def slow_picture(member):
        asked.append(member.id)
        try:
            await asyncio.sleep(3600)
        finally:
            ended.append(member.id)

    with patch.object(SJ.cards, "avatar", slow_picture):
        with gate("FROM jar_settings") as waiting:
            opening = asyncio.create_task(run_command(w, "wallet"))
            await asyncio.wait_for(waiting.reached.wait(), 5)
            await settle()
            check(asked == [ALICE], f"the wallet's picture is asked for while the database is read ({asked})")
            w.put("UPDATE jar_settings SET enabled = 0")
            waiting.open()
            done, _ = await asyncio.wait([opening], timeout=5)
        await settle()
        check(bool(done) and ended == [ALICE], f"and let go of when the jar turns out to be off ({ended})")
        opening.cancel()


async def rankings():
    """/swearjar top reads at most the first thousand of a ranking, says how many there are, and always has members who are level in the same order."""
    w = await world()
    crowd = range(1000, 2005)
    w.conn.executemany(
        "INSERT INTO jar_members (guild_id, user_id, balance, streak, best_streak) VALUES (?, ?, ?, ?, 9)",
        [(G, uid, -5 if uid % 2 else 5, 3) for uid in crowd],
    )
    w.conn.executemany("INSERT INTO swears_users VALUES (?, ?, 8)", [(G, uid) for uid in crowd])
    w.put("INSERT INTO swears_users VALUES (?, ?, 0)", G, ALICE)
    w.put("INSERT INTO swears_users VALUES (?, ?, 9)", G, BOB)
    w.bot.get_user = lambda uid: SimpleNamespace(id=uid, display_name=f"Member {uid}", name=f"m{uid}", bot=False)
    board = SJ.JarTopPaginator(w.bot, w.guild, ALICE, await w.db.jar_settings(G))
    expected = {
        "swears": (100, "1,006 member(s), the first 1,000 listed", [BOB, 2004]),
        "debt": (51, "502 member(s)", [2003, 2001]),
        "wallet": (51, "503 member(s)", [2004, 2002]),
        "streak": (100, "1,005 member(s), the first 1,000 listed", [2004, 2003]),
    }
    for tab, (pages, footer, first) in expected.items():
        with trips() as sent, patch.object(w.db, "flush_activity", AsyncMock()) as flushed:
            await board.load(tab)
        shown = text_of(await board.format_page(board.pages[0]))
        top = [uid for uid, _ in board.pages[0][:2]]
        check(
            len(board.pages) == pages and footer in shown and top == first and not flushed.await_count,
            f"the {tab} ranking has {pages} pages, its order and '{footer}', and flushes nothing ({len(board.pages)}, {top}, {flushed.await_count}, {shown[-60:]!r})",
        )
        check(len(sent) == 1, f"with one read ({len(sent)})")
    w.put("UPDATE swears_users SET count = 1 WHERE user_id = ?", BOB)
    w.put("DELETE FROM swears_users WHERE user_id != ?", BOB)
    await board.load("swears")
    shown = text_of(await board.format_page(board.pages[0]))
    check(shown.count("1 swear\n") == 1, f"one swear is '1 swear' ({shown[-60:]!r})")


async def the_message_menu():
    """The Swear Jar message menu is on the command tree while the cog is loaded, and only then."""
    w = await world()
    check(not w.bot.tree.add_command.called, "a cog that was only made has put nothing on the command tree")
    with patch.object(w.jar.upkeep, "start"):
        await w.jar.cog_load()
    w.bot.tree.add_command.assert_called_once_with(w.jar.fine_menu)
    await w.jar.cog_unload()
    w.bot.tree.remove_command.assert_called_once_with("Swear Jar", type=discord.AppCommandType.message)


async def main():
    logging.disable(logging.CRITICAL)
    with (
        patch.object(SqliteSession, "execute", gated_execute),
        patch.object(SJ, "find_channel", AsyncMock(return_value=True)),
        patch.object(SJ, "jar_checks", lambda *_: (True, CHANNEL)),
        patch.object(SJ, "left_alone", lambda *_: False),
        patch.object(SJ, "staff_powers", lambda *_: []),
        patch.object(SJ.cards, "avatar", AsyncMock(return_value=None)),
    ):
        for part in PARTS:
            try:
                await part()
            except Exception as error:
                check(False, f"{part.__name__} broke off: {type(error).__name__}: {error}")


PARTS = (
    fines_under_way,
    spam_rule_follows_the_database,
    daily_pay_against_the_rest,
    many_servers,
    old_days_go,
    edits,
    the_switch,
    the_pass_and_the_switch_take_turns,
    partial_saves,
    lost_answers,
    the_notice,
    word_changes,
    word_edits_wait_their_turn,
    the_goal_message,
    swears_around_midnight,
    day_counts,
    cached_state,
    roles,
    asks_only_what_it_may,
    private_answers,
    one_trip_each,
    rankings,
    the_message_menu,
)

asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
