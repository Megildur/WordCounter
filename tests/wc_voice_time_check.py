"""Voice time, through the real code: who counts in a channel (`voice_time.counted`), the open stretches (`Ledger`: moves, checkpoints, settling a whole server, forgetting), how a stretch is cut into days and months (`pieces`), a member's months with their voice time (`with_voice_months`),the cog over fake servers and a fake database (`cogs/voice.py`), what one credit writes (`_plan_activity`), what a reset and a re-analysis delete (`_clear_counts`), and the overall ranking (`lookup.overall`). That the resets drop open stretches before their delete and again after it is checked in wc_resets_check.py. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_voice_time_check.py
"""

import asyncio
import contextlib
import logging
import os
import sys
import types
from datetime import UTC, datetime
from unittest import mock

from asyncmy.errors import OperationalError

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from hidden_channels import channel_payload, member_payload, role_payload, server  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs import voice as V  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import lookup as L  # noqa: E402
from cogs.utils import resets, resilience, stored_data  # noqa: E402
from cogs.utils.rules import GuildRules  # noqa: E402
from cogs.utils.voice_time import (  # noqa: E402
    CHECKPOINT_SECONDS,
    MAX_CREDIT_SECONDS,
    Credit,
    Ledger,
    Listener,
    Room,
    counted,
    duration,
    forget_voice,
    on_calendar,
    pieces,
    with_voice_months,
)

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def rules(**changes):
    return GuildRules(track_voice=True, **changes)


def stamp(*args):
    return datetime(*args, tzinfo=UTC).timestamp()


def counted_checks():
    ann, bob, cat = Listener(1), Listener(2), Listener(3)
    bot = Listener(9, bot=True)
    check(counted(rules(), Room(5, (ann, bob))) == {1, 2}, "two people in a counted channel both count")
    check(counted(GuildRules(), Room(5, (ann, bob))) == set(), "nothing counts while voice time is off (the default)")
    check(counted(rules(), Room(5, (ann, bob), afk=True)) == set(), "the AFK channel never counts")
    check(
        counted(rules(), Room(5, (ann, bob), tracked=False)) == set(), "a channel the server doesn't count never counts"
    )
    check(counted(rules(), Room(5, (ann, bot))) == set(), "a bot is no company: one person with a bot is alone")
    check(counted(rules(voice_count_alone=True), Room(5, (ann,))) == {1}, "alone counts when voice_count_alone is on")
    check(counted(rules(), Room(5, (bot, Listener(8, bot=True)))) == set(), "bots never count")
    muted = Listener(2, muted=True)
    check(counted(rules(), Room(5, (ann, muted))) == {1, 2}, "muted members count by default")
    check(
        counted(rules(voice_count_muted=False), Room(5, (ann, muted))) == {1},
        "muted members are left out when voice_count_muted is off",
    )
    deaf = Listener(2, muted=True, deafened=True)
    check(counted(rules(), Room(5, (ann, deaf))) == {1}, "deafened members are left out by default")
    check(
        counted(rules(voice_count_deafened=True, voice_count_muted=False), Room(5, (ann, deaf))) == {1, 2},
        "a deafened member counts when voice_count_deafened is on, even with muted members left out",
    )
    check(
        counted(rules(ignored_roles=frozenset({70})), Room(5, (ann, Listener(2, frozenset({70})), cat))) == {1, 3},
        "a role the server doesn't count is left out",
    )
    check(
        counted(rules(ignored_users=frozenset({3})), Room(5, (ann, bob, cat))) == {1, 2},
        "an ignored member is left out",
    )
    check(counted(rules(), Room(5, (ann, bob, cat)), blocked={2}) == {1, 3}, "a banned user is left out")
    check(
        counted(rules(), Room(5, (ann, bob)), blocked={2}) == set(), "and is no company: one person with them is alone"
    )
    check(
        counted(rules(voice_count_alone=True), Room(5, (ann, bob)), blocked={2}) == {1},
        "who counts when voice_count_alone is on",
    )


def ledger_checks():
    led = Ledger()
    check(
        led.settle_guild(1, {10: {100, 101}}, 1000.0) == [] and len(led) == 2, "joining opens a stretch for each member"
    )
    credits = led.settle_guild(1, {10: {101}, 20: {100}}, 1060.0)
    check(
        [(c.user_id, c.channel_id, c.started, c.ended) for c in credits] == [(100, 10, 1000.0, 1060.0)]
        and led.open_in(1) == {101: 10, 100: 20},
        "a move closes the old channel's stretch once and opens one in the new channel",
    )
    credits = led.settle_guild(1, {20: {100}, 10: {101}}, 1070.0)
    check(credits == [] and led.open_in(1) == {101: 10, 100: 20}, "settling again credits nothing twice")
    credits = led.checkpoint(1300.0)
    check(
        sorted((c.user_id, c.started, c.ended) for c in credits) == [(100, 1060.0, 1300.0), (101, 1000.0, 1300.0)]
        and led.checkpoint(1300.0) == [],
        "a checkpoint credits each open stretch up to now and starts it again from now",
    )
    credits = led.settle_guild(1, {20: {100}}, 1400.0)
    check(
        [(c.user_id, c.channel_id) for c in credits] == [(101, 10)] and led.open_in(1) == {100: 20},
        "settling a whole server closes the stretches in channels it no longer lists",
    )
    led.settle_guild(2, {30: {100, 102}}, 1400.0)
    check(
        led.guilds() == {1, 2} and led.forget(100) == 2 and led.guilds() == {2} and len(led) == 1,
        "forgetting a user drops their stretches in every server, uncredited",
    )
    led.settle_guild(2, {30: {102}, 31: {103}}, 1400.0)
    check(
        led.forget_where(2, channel_id=31) == 1 and led.open_in(2) == {102: 30},
        "forget_where drops only the stretches in the channel a reset clears",
    )
    check(led.forget_where(2, user_id=102) == 1 and len(led) == 0, "forget_where drops one member's stretch")
    led.settle_guild(3, {40: {1, 2}}, 0.0)
    check(led.forget(3) == 2 and len(led) == 0, "forgetting a server drops all its stretches")
    led.settle_guild(4, {50: {1}}, 10.0)
    led.settle_guild(5, {60: {2}}, 10.0)
    check(
        len(led.close_guild(4, 20.0)) == 1 and list(led.guilds()) == [5], "leaving a server closes only its stretches"
    )
    check([c.ended for c in led.close_all(30.0)] == [30.0] and len(led) == 0, "shutdown closes every stretch")


def pieces_checks():
    start = stamp(2026, 11, 30, 23, 55)
    check(
        pieces(start, start + 600) == [(2026, 11, 20261130, 300), (2026, 12, 20261201, 300)],
        "a stretch over UTC midnight at a month's end is cut into its day and its month",
    )
    check(
        pieces(start, start + 600, utc_offset=120) == [(2026, 11, 20261201, 300), (2026, 12, 20261201, 300)],
        "the day follows the server's time zone and the month follows UTC",
    )
    local = stamp(2026, 12, 5, 21, 25)
    check(
        pieces(local, local + 600, utc_offset=150) == [(2026, 12, 20261205, 300), (2026, 12, 20261206, 300)],
        "a stretch over the server's own midnight is cut there",
    )
    longest = sum(p[3] for p in pieces(start, start + 10 * 3600))
    check(
        longest == MAX_CREDIT_SECONDS == 3 * CHECKPOINT_SECONDS,
        f"a stretch longer than three checkpoints (the program stood still) is cut to that ({longest} s)",
    )
    ends = (1000.4, 1300.7, 1600.2)
    saved = [
        pieces(*on_calendar(Credit(1, 100, 10, began, ended), ended + 0.9, start + ended))
        for began, ended in zip(ends, ends[1:])
    ]
    check(
        sum(piece[3] for part in saved for piece in part) == 1600 - 1000,
        "stretches that follow each other add up to the whole, no second lost",
    )
    check(pieces(50.0, 50.9) == [], "less than a second counts nothing")
    check(
        [duration(s) for s in (0, 45, 60, 754, 3600, 11100, 360000)]
        == ["0s", "45s", "1m", "12m", "1h 00m", "3h 05m", "100h 00m"],
        "durations read as seconds, minutes, then hours and minutes",
    )


def month_checks():
    """A member's months with their voice time (`with_voice_months`), as /stats user and the website show them."""

    def month(year, number, **counts):
        empty = {"words": 0, "messages": 0, "attachments": 0, "emojis": 0, "keywords": {}, "channels": {}}
        return {"year": year, "month": number, **empty, **counts}

    def both(months):
        return [(m["year"], m["month"], m["messages"], m["voice"]) for m in months]

    sent = [month(2027, 1, messages=4), month(2026, 11, messages=2)]
    found = with_voice_months(sent, {(2027, 1): 60, (2026, 12): 30, (2026, 9): 0, (2025, 12): 7})
    check(
        both(found) == [(2027, 1, 4, 60), (2026, 12, 0, 30), (2026, 11, 2, 0), (2025, 12, 0, 7)],
        f"months with only voice time are added, one without any isn't, newest first ({both(found)})",
    )
    check(all(set(m) == set(month(1, 1)) | {"voice"} for m in found), "an added month has every number the others have")
    check("voice" not in sent[0], "and the months given to it aren't changed")
    check(
        both(with_voice_months([], {(2026, 12): 5})) == [(2026, 12, 0, 5)] and with_voice_months([], {}) == [],
        "a member who never wrote has the months they were in voice, and one who did neither has none",
    )


async def start_checks():
    """As the bot becomes ready, `on_ready` and the first checkpoint both settle every server, at the same time."""
    bot, db, cog = many_servers(5, rules())
    clock = [stamp(2026, 12, 10, 12, 0)]

    def slowly(read):
        async def slow(asked):
            await asyncio.sleep(0)
            return await read(asked)

        return slow

    for name in ("voice_servers", "get_guild_tracking_config", "get_rules"):
        setattr(db, name, slowly(getattr(db, name)))
    with running(clock):
        await asyncio.gather(cog.on_ready(), cog.checkpoint.coro(cog))
        check(len(cog.ledger) == 10, f"both together open one stretch for each member ({len(cog.ledger)})")
        clock[0] += 100
        await asyncio.gather(cog.on_ready(), cog.checkpoint.coro(cog))
        await cog.cog_unload()
    total = sum(q[4] for q in db.queued)
    check(total == 10 * 100, f"and nobody's time is counted twice ({total} s for 10 members of 100 s)")


class FakeDb:
    def __init__(self, settings, watched=frozenset({1}), fail=False):
        self.settings, self.watched, self.fail = settings, set(watched), fail
        self.queued = []
        # What was read, in order.
        self.asked = []
        self.forget_listeners = []

    def changed(self, guild_id):
        """A server's settings were saved, or (None) those of any server may have been."""
        for heard in self.forget_listeners:
            heard(guild_id)

    def ask(self, what):
        self.asked.append(what)
        if self.fail:
            raise self.fail if isinstance(self.fail, Exception) else RuntimeError("database down")

    async def voice_servers(self, guild_ids):
        self.ask("servers")
        return set(guild_ids) if self.watched and self.settings.track_voice else set()

    async def get_guild_tracking_config(self, guild_id):
        self.ask("channels")
        return self.watched, set()

    async def get_rules(self, guild_id):
        self.ask("rules")
        return types.SimpleNamespace(settings=self.settings)

    async def queue_activity(self, guild_id, user_id, channel_id, year, month, **kw):
        self.queued.append((guild_id, user_id, channel_id, kw["day"], kw["voice"]))


def fake_member(uid, bot=False, mute=False, deaf=False):
    state = types.SimpleNamespace(self_mute=mute, mute=False, self_deaf=deaf, deaf=False, suppress=False, channel=None)
    return types.SimpleNamespace(id=uid, bot=bot, roles=[], voice=state)


# The voice state of someone who isn't in voice.
OUT = fake_member(0).voice


class FakeChannel:
    """A voice channel whose members' voice states point at it, as discord.py's do."""

    def __init__(self, cid, members):
        self.id = cid
        self.members = members

    @property
    def members(self):
        return self._members

    @members.setter
    def members(self, members):
        self._members = members
        for member in members:
            member.voice.channel = self


def fake_guild(channels, afk=None):
    voice = [FakeChannel(cid, members) for cid, members in channels.items()]
    return types.SimpleNamespace(id=1, unavailable=False, voice_channels=voice, stage_channels=[], afk_channel=afk)


def voice_payload(user_id, channel_id, **flags):
    """What Discord sends for someone in a voice or stage channel, or who left it (None)."""
    off = dict.fromkeys(("self_mute", "self_deaf", "self_stream", "self_video", "mute", "deaf", "suppress"), False)
    return {"user_id": str(user_id), "channel_id": channel_id and str(channel_id), "session_id": "s", **off, **flags}


def real_server(kind="voice", users=(100, 101)):
    """A bot with a database that counts everything, its VoiceTime cog, and discord.py's own server with one voice or stage channel (10)."""
    client, state, guild = server(
        [channel_payload(kind, 10)], members=[member_payload(uid, name=f"Member {uid}") for uid in users]
    )
    db = FakeDb(rules())
    bot = types.SimpleNamespace(
        db=db, blacklisted=set(), guilds=[guild], get_guild=client.get_guild, get_cog=lambda name: None
    )
    return state, guild, db, V.VoiceTime(bot)


@contextlib.contextmanager
def running(clock, jump=(0,)):
    """The cog at the time clock[0] (Unix seconds), with the host's own clock off by jump[0] and every channel counted. The steady clock it measures with starts from another number, as a real one does."""
    place = types.SimpleNamespace(tracked=True, server_on=True)
    with (
        mock.patch.object(V.time, "time", lambda: clock[0] + jump[0]),
        mock.patch.object(V, "clock", lambda: clock[0] - 1_700_000_000, create=True),
        mock.patch.object(V, "place_of", lambda *a: place),
    ):
        yield


async def clock_checks():
    """The host sets its clock while two members are in a call."""
    for what, step, first, then in (
        ("stays as it is", 0, 240, 50),
        ("is set back 5 minutes", -300, 240, 50),
        ("is set back 5 minutes", -300, 240, 400),
        ("is set 2 hours ahead", 7200, 5, 0),
        ("is set 2 hours ahead", 7200, 240, 50),
    ):
        state, guild, db, cog = real_server()
        clock, jump = [stamp(2026, 12, 10, 12, 0)], [0]
        with running(clock, jump):
            for uid in (100, 101):
                guild._update_voice_state(voice_payload(uid, 10), 10)
            await cog.on_guild_available(guild)
            clock[0] += first
            jump[0] = step
            await cog.checkpoint.coro(cog)
            clock[0] += then
            guild._update_voice_state(voice_payload(100, None), None)
            await cog.settle(guild)
        saved = sum(q[4] for q in db.queued if q[1] == 100)
        check(saved == first + then, f"a call of {first + then} s is saved whole when the clock {what} ({saved} s)")

    state, guild, db, cog = real_server()
    clock = [stamp(2026, 12, 31, 23, 58, 30)]
    with running(clock):
        for uid in (100, 101):
            guild._update_voice_state(voice_payload(uid, 10), 10)
        await cog.on_guild_available(guild)
        clock[0] += 240
        await cog.checkpoint.coro(cog)
    check(
        [q[3:] for q in db.queued if q[1] == 100] == [(20261231, 90), (20270101, 150)],
        f"a call over midnight is saved under both days ({db.queued})",
    )


def many_servers(count, settings, watched=frozenset({1})):
    """A cog over `count` servers with two people in voice in each."""
    guilds = []
    for guild_id in range(1, count + 1):
        guilds.append(fake_guild({10: [fake_member(100), fake_member(101)]}))
        guilds[-1].id = guild_id
    db = FakeDb(settings, watched)
    bot = types.SimpleNamespace(db=db, blacklisted=set(), guilds=guilds, get_cog=lambda name: None)
    bot.get_guild = lambda guild_id: next((g for g in bot.guilds if g.id == guild_id), None)
    return bot, db, V.VoiceTime(bot)


async def read_checks():
    """How much is read from the database, 90 ms away, and for which voice changes."""
    clock = [stamp(2026, 12, 10, 12, 0)]
    with running(clock):
        for what, settings, watched in (("voice time", GuildRules(), {1}), ("tracking", rules(), set())):
            bot, db, cog = many_servers(20, settings, watched)
            await cog.checkpoint.coro(cog)
            check(
                len(db.asked) == 1,
                f"a checkpoint over 20 servers with {what} off asks once for all of them ({len(db.asked)} reads)",
            )
            db.asked.clear()
            await cog.settle(bot.guilds[0])
            check(
                db.asked.count("rules") == (what == "voice time"),
                f"a voice change in a server with {what} off reads no more than it needs ({db.asked})",
            )
            check(not cog._known, f"and keeps nothing in memory for it ({set(cog._known)})")
        bot, db, cog = many_servers(3, rules())
        await cog.on_ready()
        check(
            sorted(cog.ledger.guilds()) == [1, 2, 3] and set(cog._known) == {1, 2, 3},
            f"every server that counts voice time is settled ({sorted(cog.ledger.guilds())})",
        )
        db.settings = GuildRules()
        clock[0] += 60
        db.queued.clear()
        await cog.checkpoint.coro(cog)
        check(
            len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 360,
            f"one that turned it off meanwhile has its stretches closed ({len(cog.ledger)} open)",
        )
        bot.guilds = bot.guilds[:1]
        for guild in bot.guilds:
            guild.voice_channels[0].members = []
        await cog.on_ready()
        check(set(cog._known) <= {1}, f"a server that left while nobody was in voice is forgotten ({set(cog._known)})")

        state, guild, db, cog = real_server(users=(100, 101, 9))
        robot = guild.get_member(9)
        robot._user.bot = True

        async def sent(uid, **flags):
            """How many times the database is asked when discord.py takes this voice state in and hands it to the cog."""
            payload = voice_payload(uid, 10, **flags)
            member, before, after = guild._update_voice_state(payload, 10)
            db.asked.clear()
            await cog.on_voice_state_update(member or guild.get_member(uid), before, after)
            return len(db.asked)

        joined = [await sent(100), await sent(101)]
        check(all(joined) and len(cog.ledger) == 2, f"joining a call is settled ({joined} reads)")
        for what, uid, flags in (
            ("starts to stream", 100, {"self_stream": True}),
            ("turns the camera on", 100, {"self_stream": True, "self_video": True}),
            ("stops both", 100, {}),
            ("asks to speak on a stage", 101, {"request_to_speak_timestamp": "2026-12-10T12:00:00+00:00"}),
            ("is a bot that joins", 9, {}),
            ("is a bot that is muted", 9, {"mute": True}),
        ):
            asked = await sent(uid, **flags)
            check(asked == 0, f"a member who {what} changes nobody's voice time, so nothing is read ({asked} reads)")
        for flag in ("self_mute", "mute", "self_deaf", "deaf", "suppress"):
            changes = [await sent(100, **{flag: True}), await sent(100)]
            check(all(changes), f"a change of {flag} is settled, both ways ({changes} reads)")


async def voice_servers_checks():
    db, conn = make_db()
    conn.executemany("INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)", [(1, 1), (1, 5), (2, 7), (4, 1)])
    conn.executemany(
        "INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, ?)",
        [(1, "track_voice", "1"), (2, "track_voice", "0"), (3, "track_voice", "1"), (4, "track_voice", "1")],
    )
    conn.commit()
    found = [await db.voice_servers(asked) for asked in ((1, 2, 3, 9), (), (4,))]
    check(
        found == [{1}, set(), {4}],
        f"the servers that count voice time have it on and count at least one channel ({found})",
    )


async def unload_checks():
    """The cog is reloaded while voice events, a new session or a server coming back still read a server's rules: those readers belong to the old cog, and go on after it is gone."""
    for what, count, start in (
        ("two voice changes", 2, lambda cog, guild: cog.settle(guild)),
        ("a new session", 1, lambda cog, guild: cog.on_ready()),
        ("a server that is back", 1, lambda cog, guild: cog.on_guild_available(guild)),
    ):
        state, guild, db, old = real_server()
        clock = [stamp(2026, 12, 10, 12, 0)]
        with running(clock):
            for uid in (100, 101):
                guild._update_voice_state(voice_payload(uid, 10), 10)
            await old.on_guild_available(guild)
            clock[0] += 100
            waiting = []
            read = db.get_guild_tracking_config

            async def slow_rules(guild_id, waiting=waiting, read=read):
                waiting.append(asyncio.Event())
                await waiting[-1].wait()
                return await read(guild_id)

            db.get_guild_tracking_config = slow_rules
            late = [asyncio.create_task(start(old, guild)) for _ in range(count)]
            while len(waiting) < count:
                await asyncio.sleep(0)
            await old.cog_unload()
            db.get_guild_tracking_config = read
            new = V.VoiceTime(old.bot)
            await new.on_guild_available(guild)
            waiting[0].set()
            await late[0]
            clock[0] += 50
            guild._update_voice_state(voice_payload(100, None), None)
            await new.settle(guild)
            waiting[-1].set()
            await asyncio.gather(*late)
            saved = sum(q[4] for q in db.queued if q[1] == 100)
            check(
                saved == 150 and len(old.ledger) == 0,
                f"150 s in a call are saved once over a reload with {what} under way ({saved} s, {len(old.ledger)} open in the old cog)",
            )
            db.get_guild_tracking_config = mock.AsyncMock(side_effect=read)
            await start(old, guild)
            reads = db.get_guild_tracking_config.await_count
            check(reads == 0 and len(old.ledger) == 0, f"and the old cog reads nothing more ({reads} reads)")


async def outage_ghost_checks():
    """Someone who leaves voice while Discord has the server in an outage, on discord.py's own objects: their old voice state stays in its cache, and the channel goes on listing them."""
    for left, alone in (((), False), ((101,), False), ((101,), True)):
        state, guild, db, cog = real_server()
        db.settings = rules(voice_count_alone=alone)
        for uid in (100, 101):
            guild._update_voice_state(voice_payload(uid, 10), 10)
        await cog.on_guild_available(guild)
        both = set(cog.ledger.open_in(guild.id))
        guild.unavailable = True
        await cog.on_guild_unavailable(guild)
        back = {
            "id": str(guild.id),
            "name": "Server",
            "owner_id": "1",
            "unavailable": False,
            "roles": [role_payload(guild.id, 0)],
            "members": [member_payload(uid, name=f"Member {uid}") for uid in (100, 101)],
            "channels": [channel_payload("voice", 10)],
            "voice_states": [voice_payload(uid, 10) for uid in left],
        }
        same = state._get_create_guild(back)
        listed = {member.id for member in guild.voice_channels[0].members}
        await cog.on_guild_available(guild)
        want = set(left) if alone else set()
        check(
            both == {100, 101} and same is guild and listed == {100, 101} and set(cog.ledger.open_in(guild.id)) == want,
            f"after an outage only who is still in voice counts, and who left is no company ({len(left)} still there, alone counts: {alone}; discord.py lists {listed}, {cog.ledger.open_in(guild.id)} count)",
        )
        db.fail = True
        cog.ledger.settle_guild(guild.id, {10: {100, 101}}, 0.0)
        await cog.settle(guild)
        check(
            100 not in cog.ledger.open_in(guild.id),
            "nor does who left go on counting while the server's rules can't be read",
        )


async def last_rules_checks():
    """While a server's rules can't be read, the last ones known go on deciding who counts among those who already did."""
    for what, settings, change, want in (
        ("nothing changes", {}, None, {100, 101, 102}),
        ("one is deafened", {}, lambda bot, move: move(101, 10, self_deaf=True), {100, 102}),
        (
            "one is muted, where the muted don't count",
            {"voice_count_muted": False},
            lambda bot, move: move(101, 10, mute=True),
            {100, 102},
        ),
        ("one is banned from WordCounter", {}, lambda bot, move: bot.blacklisted.add(101), {100, 102}),
        ("all but one leave", {}, lambda bot, move: (move(101, None), move(102, None)), set()),
        (
            "all but one leave, where one alone counts",
            {"voice_count_alone": True},
            lambda bot, move: (move(101, None), move(102, None)),
            {100},
        ),
        ("one leaves and one is banned", {}, lambda bot, move: (move(101, None), bot.blacklisted.add(102)), set()),
        ("someone joins", {}, lambda bot, move: move(103, 10), {100, 101, 102}),
    ):
        _, guild, db, cog = real_server(users=(100, 101, 102, 103))
        db.settings = rules(**settings)

        def move(uid, channel_id, guild=guild, **flags):
            guild._update_voice_state(voice_payload(uid, channel_id, **flags), channel_id)

        for uid in (100, 101, 102):
            move(uid, 10)
        await cog.on_guild_available(guild)
        before = set(cog.ledger.open_in(guild.id))
        db.fail = True
        if change is not None:
            change(cog.bot, move)
        await cog.settle(guild)
        now = set(cog.ledger.open_in(guild.id))
        check(
            before == {100, 101, 102} and now == want,
            f"the rules can't be read and {what}: {len(want)} go on counting ({now})",
        )


@contextlib.contextmanager
def logged():
    """What the voice time cog logs, as the bot's own handler gets it: (the records that would be written, how often each outage tracker was told of a failure). The trackers are new ones, so nothing is known to be down yet."""
    kept = []

    class Keep(logging.Handler):
        def emit(self, record):
            kept.append(record)

    handler = Keep()
    trackers = {}
    with mock.patch.object(resilience, "_trackers", trackers), mock.patch.object(V.log, "propagate", False):
        resilience.install_outage_log_filter([handler])
        V.log.addHandler(handler)
        try:
            yield kept, trackers
        finally:
            V.log.removeHandler(handler)


async def outage_checks():
    """The database can't be reached for a while, or answers with an error."""
    clock = [stamp(2026, 12, 10, 12, 0)]
    gone = OperationalError(2003, "Can't connect to MySQL server")
    with running(clock):
        bot, db, cog = many_servers(20, rules())
        await cog.on_ready()
        db.asked.clear()
        db.fail = gone
        clock[0] += 100
        bot.guilds[4].voice_channels[0].members = []
        with logged() as (written, trackers):
            raised = None
            try:
                await cog.checkpoint.coro.__wrapped__(cog)
            except OperationalError as error:
                raised = error
            check(
                len(db.asked) == 1,
                f"a checkpoint over 20 servers that count asks a database that is down once ({len(db.asked)} reads)",
            )
            check(raised is gone, f"and the loop is told, so it waits and counts the outage ({raised!r})")
            check(
                not written and "database" in trackers and trackers["database"].offline,
                f"nothing is logged for it but the outage itself ({[r.getMessage() for r in written]}, {set(trackers)})",
            )
            check(
                sum(q[4] for q in db.queued) == 20 * 2 * 100 and cog.ledger.open_in(5) == {} and len(cog.ledger) == 38,
                f"everyone's time so far is saved, and those who left stop counting ({sum(q[4] for q in db.queued)} s, {len(cog.ledger)} open)",
            )
        newcomers, db, cog = many_servers(20, rules())
        db.fail = gone
        with logged() as (written, trackers):
            await cog.on_ready()
            await cog.settle(newcomers.guilds[0])
            check(
                len(db.asked) == 2 and not written and "database" in trackers,
                f"a new session and a voice change during an outage each ask once and log nothing of their own ({len(db.asked)} reads, {len(written)} lines)",
            )

        bug = RuntimeError("no such column")
        bot, db, cog = many_servers(2, rules())
        db.fail = bug
        with logged() as (written, trackers):
            await cog.checkpoint.coro(cog)
            await cog.settle(bot.guilds[0])
            check(
                len(written) == 2 and all(r.exc_info and r.exc_info[1] is bug for r in written) and not trackers,
                f"an error that isn't an outage is logged with its traceback ({[bool(r.exc_info) for r in written]})",
            )

        for what, error, lines in (("an outage", gone, 0), ("a bug", bug, 2)):
            bot, db, cog = many_servers(1, rules())
            await cog.on_ready()
            clock[0] += 60

            async def refuse(*args, error=error, **kwargs):
                raise error

            db.queue_activity = db.flush_activity = refuse
            with logged() as (written, trackers), mock.patch.object(V.config, "ACTIVITY_FLUSH_SECONDS", 0):
                await cog._save(cog.ledger.close_guild(1, clock[0] - 1_700_000_000)[:1])
                check(
                    len(written) == lines and all(r.exc_info for r in written) and bool(trackers) == (lines == 0),
                    f"voice time that can't be queued or written because of {what} is reported as one ({len(written)} lines, {set(trackers)})",
                )


async def change_checks():
    """A server changes its settings while members are in a call, through the real saves of /settings and the dashboard."""

    async def voice_off(db):
        await db.save_settings(1, {"track_voice": False})

    async def tracking_off(db):
        await db.disable_server_tracking(1)

    async def ignore_one(db):
        await db.save_settings(1, {}, ignored_users=[102])

    async def zone(db):
        await db.save_settings(1, {"utc_offset": 60})

    async def elsewhere(db):
        await db.save_settings(2, {"track_voice": True})

    async def voice_on(db):
        await db.save_settings(1, {"track_voice": True})

    people = {100, 101, 102}
    for what, start, change, first, then, saved in (
        ("voice time is turned off", True, voice_off, people, set(), {100: 1, 101: 1, 102: 1}),
        ("tracking is turned off", True, tracking_off, people, set(), {100: 1, 101: 1, 102: 1}),
        ("one of them is no longer counted", True, ignore_one, people, {100, 101}, {100: 300, 101: 300, 102: 1}),
        ("the time zone is changed", True, zone, people, people, {100: 300, 101: 300, 102: 300}),
        ("another server turns it on", True, elsewhere, people, people, {100: 300, 101: 300, 102: 300}),
        ("voice time is turned on", False, voice_on, set(), people, {100: 299, 101: 299, 102: 299}),
    ):
        db, conn = make_db()
        await db.enable_whole_server(1)
        await db.enable_whole_server(2)
        await db.save_settings(1, {"track_voice": start})
        guild = fake_guild({10: [fake_member(uid) for uid in sorted(people)]})
        other = fake_guild({20: []})
        other.id = 2
        servers = {1: guild, 2: other}
        ready = asyncio.Event()
        bot = types.SimpleNamespace(
            db=db,
            blacklisted=set(),
            guilds=list(servers.values()),
            get_guild=servers.get,
            get_cog=lambda name: None,
            wait_until_ready=ready.wait,
        )
        cog = V.VoiceTime(bot)
        totals = dict.fromkeys(people, 0)

        async def queue(guild_id, user_id, *args, voice, totals=totals, **kwargs):
            totals[user_id] += voice

        db.queue_activity = queue
        clock = [stamp(2026, 12, 10, 12, 0)]
        with running(clock):
            await cog.cog_load()
            await cog.settle(guild)
            before = set(cog.ledger.open_in(1))
            clock[0] += 1
            await change(db)
            for _ in range(20):
                await asyncio.sleep(0)
            now = set(cog.ledger.open_in(1))
            clock[0] += 299
            await cog.checkpoint.coro(cog)
            check(
                before == first and now == then,
                f"{what} during a call: it applies at once ({len(before)} counted, then {len(now)})",
            )
            check({u: s for u, s in totals.items() if s} == saved, f"and only the counted time is saved ({totals})")
            await cog.cog_unload()
            reads = []
            db.get_rules = lambda guild_id, reads=reads: reads.append(guild_id)
            await voice_on(db)
            for _ in range(20):
                await asyncio.sleep(0)
            check(not reads and len(cog.ledger) == 0, f"and an unloaded cog no longer hears of changes ({reads})")

    # One settle for a burst of changes, and none for a server with nobody in voice.
    bot, db, cog = many_servers(3, rules())
    bot.wait_until_ready = asyncio.Event().wait
    bot.guilds[2].voice_channels[0].members = []
    with running([stamp(2026, 12, 10, 12, 0)]):
        await cog.cog_load()
        for _ in range(5):
            db.changed(1)
        db.changed(3)
        db.changed(99)
        db.changed(None)
        for _ in range(20):
            await asyncio.sleep(0)
        check(
            db.asked == ["channels", "rules"] and cog.ledger.guilds() == {1},
            f"five changes at once settle the server once, and a server with nobody in voice isn't read ({db.asked})",
        )
        await cog.cog_unload()


async def stage_checks():
    """A stage's audience, which Discord mutes with `suppress` alone, on discord.py's own objects."""
    for muted_count in (True, False):
        _, guild, db, cog = real_server("stage", (100, 101, 102))
        db.settings = rules(voice_count_muted=muted_count)
        for uid, suppress in ((100, False), (101, True), (102, True)):
            guild._update_voice_state(voice_payload(uid, 10, suppress=suppress), 10)
        await cog.on_guild_available(guild)
        want = {100, 101, 102} if muted_count else {100}
        check(
            set(cog.ledger.open_in(guild.id)) == want,
            f"a stage's audience counts as muted (muted members count: {muted_count}, {set(cog.ledger.open_in(guild.id))} count)",
        )


async def cog_checks():
    db = FakeDb(rules())
    bot = types.SimpleNamespace(db=db, blacklisted=set(), guilds=[], get_cog=lambda name: None)
    bot.get_guild = lambda guild_id: next((g for g in bot.guilds if g.id == guild_id), None)
    cog = V.VoiceTime(bot)
    ann, bob, robo = fake_member(100), fake_member(101), fake_member(9, bot=True)
    guild = fake_guild({10: [ann, bob, robo]})
    bot.guilds = [guild]
    for member in (ann, bob, robo):
        member.guild = guild
    clock = [stamp(2026, 12, 10, 12, 0)]
    with running(clock):
        await cog.on_voice_state_update(ann, OUT, ann.voice)
        check(set(cog.ledger.open_in(1)) == {100, 101}, "a voice event opens a stretch for each person, not the bot")
        clock[0] += 125
        guild.voice_channels[0].members = [ann, robo]
        await cog.on_voice_state_update(bob, bob.voice, OUT)
        check(
            sorted(db.queued) == [(1, 100, 10, 20261210, 125), (1, 101, 10, 20261210, 125)],
            "when one of two leaves, both stretches close (the other is alone) and each is queued as voice seconds",
        )
        guild.voice_channels[0].members = [ann, bob]
        await cog.on_ready()
        db.queued.clear()
        clock[0] += 300
        db.fail = True
        await cog.checkpoint.coro(cog)
        check(
            sorted(db.queued) == [(1, 100, 10, 20261210, 300), (1, 101, 10, 20261210, 300)],
            "a checkpoint saves the time so far even while the rules can't be read",
        )
        db.queued.clear()
        guild.voice_channels[0].members = [ann]
        clock[0] += 300
        await cog.checkpoint.coro(cog)
        clock[0] += 300
        await cog.checkpoint.coro(cog)
        check(
            [sum(q[4] for q in db.queued if q[1] == uid) for uid in (100, 101)] == [300, 300] and len(cog.ledger) == 0,
            "while the rules can't be read, a member who left stops counting at the next settle, and so does the one left alone",
        )
        db.fail = False
        guild.voice_channels[0].members = [ann, bob]
        await cog.on_guild_available(guild)
        db.queued.clear()
        bot.blacklisted.add(1)
        guild.voice_channels[0].members = []
        await cog.on_voice_state_update(ann, ann.voice, OUT)
        check(db.queued == [] and len(cog.ledger) == 0, "a banned server's stretches are dropped, not saved")
        bot.blacklisted.clear()
        # However a ban finds a stretch open, nothing of it is saved: at a checkpoint, once the server is out of sight, as it removes WordCounter, at the unload, and for a banned member.
        everyone = [ann, bob]
        for banned, what, event in (
            (1, "at a checkpoint", lambda: cog.checkpoint.coro(cog)),
            (1, "when a new session no longer has the server", cog.on_ready),
            (1, "as the server removes WordCounter", lambda: cog.on_guild_remove(guild)),
            (1, "when an outage hides the server", lambda: cog.on_guild_unavailable(guild)),
            (100, "at a checkpoint, for a member", lambda: cog.checkpoint.coro(cog)),
        ):
            guild.voice_channels[0].members = everyone
            bot.guilds = [guild]
            await cog.on_guild_available(guild)
            db.queued.clear()
            bot.blacklisted.add(banned)
            if event == cog.on_ready:
                bot.guilds = []
            clock[0] += 60
            await event()
            clock[0] += 60
            await cog.checkpoint.coro(cog)
            check(
                not [q for q in db.queued if banned in q[:2]] and 100 not in cog.ledger.open_in(1),
                f"a ban saves no voice time {what} ({db.queued}, {cog.ledger.open_in(1)} open)",
            )
            bot.blacklisted.clear()
        bot.guilds = [guild]
        guild.voice_channels[0].members = everyone
        await cog.on_guild_available(guild)
        db.queued.clear()
        bot.get_cog = lambda name: cog if name == "VoiceTime" else None
        forget_voice(bot, 1, 100)
        check(set(cog.ledger.open_in(1)) == {101}, "forget_voice drops the reset member's open stretch")
        clock[0] += 60
        await cog.cog_unload()
        check(db.queued == [(1, 101, 10, 20261210, 60)] and len(cog.ledger) == 0, "unloading saves every open stretch")
        cog = V.VoiceTime(bot)
        db.queued.clear()
        db.settings = GuildRules()
        guild.voice_channels[0].members = [ann, bob]
        await cog.on_guild_available(guild)
        check(len(cog.ledger) == 0, "nothing opens while voice time is off")
        db.settings = rules()
        guild.afk_channel = guild.voice_channels[0]
        await cog.on_guild_available(guild)
        check(len(cog.ledger) == 0, "nothing opens in the AFK channel")
        guild.afk_channel = None
        guild.voice_channels[0].members = [ann, bob]
        await cog.on_guild_available(guild)
        db.queued.clear()
        clock[0] += 60
        await cog.forget_target(100, "user")
        check(
            set(cog.ledger.open_in(1)) == {101} and not db.queued,
            "deleting a person's data drops their open stretch without saving it, and leaves the others",
        )
        await cog.forget_target(1, "server")
        check(len(cog.ledger) == 0 and not db.queued, "deleting a server's data drops every stretch open in it")
        await cog.on_guild_available(guild)
        guild.unavailable = True
        clock[0] += 300
        await cog.checkpoint.coro(cog)
        clock[0] += 3600
        await cog.checkpoint.coro(cog)
        check(
            len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 600,
            "a server found unavailable at a checkpoint has its stretches closed, and nothing more is credited while it's away",
        )

        # The gateway was down and a new session began. Each way a server can be out of sight by then, with two people who were in voice before.
        async def in_voice():
            """Starts over with both members in voice in server 1, and returns a moment later."""
            guild.unavailable = False
            bot.guilds = [guild]
            await cog.on_guild_available(guild)
            db.queued.clear()
            clock[0] += 60

        async def later():
            """What two more checkpoints, ten minutes apart, credit."""
            before = sum(q[4] for q in db.queued)
            for _ in range(2):
                clock[0] += 600
                await cog.checkpoint.coro(cog)
            return sum(q[4] for q in db.queued) - before

        for what, event in (("the new session", cog.on_ready), ("a checkpoint", lambda: cog.checkpoint.coro(cog))):
            await in_voice()
            bot.guilds = []
            await event()
            check(
                len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 120 and 1 not in cog._known,
                f"{what} closes the stretches of a server WordCounter is no longer in and saves the time up to then ({len(cog.ledger)} open)",
            )
            extra = await later()
            check(extra == 0, f"and nobody there is credited again ({extra} s more)")
        await in_voice()
        guild.unavailable = True
        await cog.on_ready()
        check(
            len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 120,
            f"the new session closes the stretches of a server in an outage ({len(cog.ledger)} open)",
        )
        check(await later() == 0, "and nobody there is credited until it is back")
        await in_voice()
        check(set(cog.ledger.open_in(1)) == {100, 101}, "when it is back, both count again")
        guild.unavailable = True
        await cog.on_guild_unavailable(guild)
        check(
            len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 120,
            "a server that goes into an outage while connected has its stretches closed at once",
        )
        check(await later() == 0, "and nobody there is credited until it is back")

        # While the closed time is being written, the server comes back and its members start again.
        await in_voice()
        bot.guilds = []
        saving = cog._save

        async def slow_save(credits):
            if credits and not bot.guilds:
                bot.guilds = [guild]
                await cog.settle(guild)
            await saving(credits)

        cog._save = slow_save
        await cog.on_ready()
        cog._save = saving
        check(
            set(cog.ledger.open_in(1)) == {100, 101},
            f"a server that comes back while its old time is saved keeps the stretches it started again ({cog.ledger.open_in(1)})",
        )

        # A settle is still reading the server's rules when the server goes out of sight. It saw the members in voice before that, and must not start them again.
        reading = db.get_guild_tracking_config

        async def removed():
            bot.guilds = []
            await cog.on_guild_remove(guild)

        async def outage():
            guild.unavailable = True
            await cog.on_guild_unavailable(guild)

        async def new_session_without_it():
            bot.guilds = []
            await cog.on_ready()

        async def new_session_with_it():
            # The same server in a new object, where everyone has left voice meanwhile.
            bot.guilds = [fake_guild({10: []})]
            await cog.on_ready()

        for what, event in (
            ("removes WordCounter", removed),
            ("goes into an outage", outage),
            ("is missing from a new session", new_session_without_it),
            ("is replaced by a new session", new_session_with_it),
        ):
            for rules_fail in (False, True):
                await in_voice()
                asked, go_on = asyncio.Event(), asyncio.Event()

                async def slow_rules(guild_id, asked=asked, go_on=go_on, rules_fail=rules_fail):
                    if not asked.is_set():
                        asked.set()
                        await go_on.wait()
                        if rules_fail:
                            raise RuntimeError("database down")
                    return await reading(guild_id)

                db.get_guild_tracking_config = slow_rules
                settling = asyncio.create_task(cog.checkpoint.coro(cog))
                await asyncio.wait_for(asked.wait(), 5)
                await event()
                go_on.set()
                await settling
                db.get_guild_tracking_config = reading
                extra = await later()
                check(
                    len(cog.ledger) == 0 and sum(q[4] for q in db.queued) == 120 and extra == 0,
                    f"a server that {what} while a checkpoint reads its rules{' (and fails to)' if rules_fail else ''} stays closed ({len(cog.ledger)} open, {sum(q[4] for q in db.queued)} s saved)",
                )
                if not bot.guilds:
                    check(1 not in cog._known, "and its rules aren't kept")


async def wiped_checks():
    """A server is reset or deleted, with the real reset and deletion over the real database methods, while a settle has already read the rules it had before."""

    async def wipe(bot):
        await resets.wipe_server(bot, 1, counts=True, jar=False)

    async def delete(bot):
        await stored_data.delete(bot, 1, "server")

    for what, event in (("wiped", wipe), ("deleted", delete)):
        db, conn = make_db()
        await db.enable_whole_server(1)
        conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (1, 'track_voice', '1')")
        conn.commit()
        guild = fake_guild({10: [fake_member(100), fake_member(101)]})
        cogs = {}
        bot = types.SimpleNamespace(
            db=db, blacklisted=set(), guilds=[guild], cogs=cogs, get_guild=lambda _: guild, get_cog=cogs.get
        )
        cog = cogs["VoiceTime"] = V.VoiceTime(bot)
        clock = [stamp(2026, 12, 10, 12, 0)]
        with running(clock):
            await cog.settle(guild)
            check(set(cog.ledger.open_in(1)) == {100, 101}, "both members count before it")
            db.forget_kept()
            read, asked, go_on = db.get_rules, asyncio.Event(), asyncio.Event()

            async def slow_rules(guild_id, read=read, asked=asked, go_on=go_on):
                answer = await read(guild_id)
                if not asked.is_set():
                    asked.set()
                    await go_on.wait()
                return answer

            db.get_rules = slow_rules
            settling = asyncio.create_task(cog.settle(guild))
            await asyncio.wait_for(asked.wait(), 5)
            clock[0] += 60
            await event(bot)
            go_on.set()
            await settling
            opened = cog.ledger.open_in(1)
            clock[0] += 300
            await cog.checkpoint.coro(cog)
            await db.flush_activity()
            saved = conn.execute("SELECT user_id, seconds FROM voice_users").fetchall()
            check(
                opened == {} and saved == [],
                f"a server {what} while a settle has its old rules starts no voice time again ({opened} open, {saved} saved)",
            )


def plan_checks():
    changes, _, monthly = D.WordCounterDatabase._plan_activity(
        1, 2, 3, 2026, 12, 0, 0, 0, 0, None, day=20261210, voice=90
    )
    tables = {(table, delta) for table, _, delta in changes}
    check(
        tables == {("voice_channels", 90), ("voice_users", 90), ("daily_counts", 90), ("voice_monthly", 90)}
        and monthly == (0, 0, 0, 0),
        "one voice credit adds its seconds to the voice tables, its day and its month, and nothing else",
    )
    daily = [key for table, key, _ in changes if table == "daily_counts"]
    check(daily and "voice" in daily[0], "the daily row is the voice metric's")


class RecordingDb:
    def __init__(self):
        self.statements = []

    async def run_many(self, statements):
        self.statements += list(statements)
        return [types.SimpleNamespace(rows=[]) for _ in statements]


async def clear_checks():
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.db = RecordingDb()
    await db._clear_counts(1, None, None)
    reset = " ".join(sql for sql, _ in db.db.statements)
    db.db = RecordingDb()
    await db._clear_counts(1, None, None, keep_voice=True)
    again = [sql for sql, _ in db.db.statements]
    check(all(f"`{t}`" in reset for t in D.VOICE_TABLES), "a counts reset deletes voice time with the rest")
    check(
        not any(f"`{t}`" in sql for t in D.VOICE_TABLES for sql in again)
        and any("`daily_counts`" in sql and "metric <> 'voice'" in sql for sql in again),
        "a re-analysis keeps voice time, its daily rows included",
    )
    db.db = RecordingDb()
    await db._clear_counts(1, None, 10)
    check(
        any("voice_channels" in sql for sql, _ in db.db.statements)
        and any("`voice_monthly`" in sql for sql, _ in db.db.statements),
        "a channel reset clears that channel's voice time and its months",
    )
    check(
        all(
            t in D.COUNT_DATA_TABLES and any(s.startswith(f"CREATE TABLE IF NOT EXISTS {t} (") for s in D.SCHEMA)
            for t in D.VOICE_TABLES
        ),
        "the voice tables are created and counted as count data (reset and deleted with the rest)",
    )


async def overall_checks():
    db, conn = make_db()
    conn.executemany("INSERT INTO message_user (guild_id, user_id, messages) VALUES (7, ?, ?)", [(1, 10), (2, 50)])
    conn.executemany(
        "INSERT INTO voice_users (guild_id, user_id, seconds) VALUES (7, ?, ?)", [(1, 3600), (3, 119), (4, 59)]
    )
    result = await L.overall(db, L.Query(7))
    check(
        result.rows == [(1, 70), (2, 50), (3, 1)] and result.total == 121,
        f"overall points are messages plus each member's whole minutes in voice, ranked ({result.rows}, {result.total})",
    )
    check(
        [L.number("voice", 3700), L.amount("voice", 59), L.amount(L.OVERALL, 1), L.number("words", 1204)]
        == ["1h 01m", "59s", "1 point", "1,204"],
        "voice reads as a duration and overall as points",
    )


def name_checks():
    check(V.VoiceTime.__name__ == "VoiceTime", "the cog's name is VoiceTime, the name the resets ask for")


async def main():
    counted_checks()
    ledger_checks()
    pieces_checks()
    month_checks()
    await cog_checks()
    await start_checks()
    await clock_checks()
    await read_checks()
    await voice_servers_checks()
    await unload_checks()
    await outage_ghost_checks()
    await stage_checks()
    await last_rules_checks()
    await outage_checks()
    await change_checks()
    await wiped_checks()
    plan_checks()
    await clear_checks()
    await overall_checks()
    name_checks()


asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
