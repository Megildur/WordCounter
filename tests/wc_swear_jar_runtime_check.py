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
import discord  # noqa: E402
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import resets, stored_data  # noqa: E402
from cogs.utils import swear_store as S  # noqa: E402
from cogs.utils.sql_batch import errors  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402

FAILS = []
G, H, ALICE, BOB, CHANNEL = 10, 11, 20, 21, 30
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


async def world():
    made = World()
    SJ.time = S.time = made.clock
    await made.turn_on()
    return made


async def settle(times=30):
    """Lets every task that can go on do so."""
    for _ in range(times):
        await asyncio.sleep(0)


JAR_ROWS = ("jar_members", "jar_days", "jar_fines", "swears_users", "swears_channels", "jar_settings")


async def fine_behind(w, gate_text, other, message):
    """Starts `other`, waits until it stands at `gate_text` with the locks it holds, lets a swearing message in, and then lets both finish."""
    with gate(gate_text) as waiting:
        first = asyncio.create_task(other())
        await asyncio.wait_for(waiting.reached.wait(), 5)
        second = asyncio.create_task(w.jar.on_message(message))
        await settle()
        waiting.open()
        await asyncio.wait_for(asyncio.gather(first, second), 5)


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

    for name, act, gate_text, settings_stay in (
        ("a member's jar reset", member_reset, "DELETE FROM `jar_fines`", True),
        ("a whole-jar reset", jar_reset, "DELETE FROM `jar_fines`", True),
        ("a wipe of the jar", wiped, "DELETE FROM `jar_fines`", False),
        ("the member's data deletion", user_deleted, "jar_fines", True),
        ("the server's data deletion", server_deleted, "jar_fines", False),
        ("the member's ban", user_banned, "jar_fines", True),
        ("the jar being turned off", turned_off, "UPDATE jar_settings SET enabled = 0", True),
    ):
        w = await world()
        # The settings are cached before, as in a server where people talk.
        await w.jar.state(G)
        message = w.message(1)
        await fine_behind(w, gate_text, lambda w=w, act=act: act(w), message)
        left = {table: w.rows(f"SELECT COUNT(*) FROM {table}")[0][0] for table in JAR_ROWS}
        want = dict.fromkeys(JAR_ROWS, 0) | {"jar_settings": int(settings_stay)}
        check(left == want, f"a fine that waited behind {name} brings nothing back ({left})")
        check(not w.jar.recent and not w.jar.spam_until, f"and it isn't remembered for the spam rule ({name})")
        check(
            not message.add_reaction.called, f"and the message gets no reaction for a fine that wasn't saved ({name})"
        )
        check(not getattr(w.jar, "_working", ()), f"and no message stays listed as being worked on ({name})")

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


async def swears_around_midnight():
    """A swear on a day whose predecessors aren't paid yet leaves their pay as it was earned, and still ends the streak."""
    for streak, pay, name in ((6, 4, "7-day"), (29, 11, "30-day")):
        w = await world()
        w.behind(days=1)
        w.has(ALICE, balance=-10, streak=streak, best=streak)
        w.day(ALICE, TODAY - 1, 5)
        await w.jar.on_message(w.message(1, "damn", at=TODAY * DAY + 60))
        shown = await w.db.jar_member(G, ALICE, 0)
        page = (await w.db.dashboard_member_bundle(G, ALICE, 0))["jar_member"]
        board = await w.db.jar_leaderboard(G, "streak")
        check(
            shown["streak"] == page["streak"] == 0 and not board,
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


async def main():
    logging.disable(logging.CRITICAL)
    with (
        patch.object(SqliteSession, "execute", gated_execute),
        patch.object(SJ, "find_channel", AsyncMock(return_value=True)),
        patch.object(SJ, "jar_checks", lambda *_: (True, CHANNEL)),
        patch.object(SJ, "left_alone", lambda *_: False),
        patch.object(SJ, "staff_powers", lambda *_: []),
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
    swears_around_midnight,
    cached_state,
)

asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
