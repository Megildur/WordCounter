"""Bans, on the real tables: a ban and the lifting of one take effect whatever happens to the database's answer, and what /owner blacklist says about them is what happened. What a banned server or user can still set off is checked too: the events, the odd payload, the loops that act by themselves and a repeated start.

The cases about the command call it as Discord does and press the button it was answered with. Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_blacklist_check.py
"""

import asyncio
import contextlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402
from wc_owner_data_check import (  # noqa: E402
    ADMIN,
    ALICE,
    BOB,
    BOT,
    CAROL,
    CHANNEL,
    FAILS,
    G,
    G2,
    HOME,
    O,
    Press,
    S,
    check,
    fill,
    make_bot,
    watched,
)
from wc_sqlite_db import Block, SqliteSession, make_db  # noqa: E402
import Server_log  # noqa: E402
from main import MyBot  # noqa: E402
from cogs import counter as C, stats_panel as P, swear_jar as J, voice as V  # noqa: E402
from cogs.analytics import Analytics  # noqa: E402
from cogs.utils import blacklist, config, mysql  # noqa: E402
from cogs.utils.counting import MessageStats  # noqa: E402
from cogs.utils.rules import ServerRules  # noqa: E402

BAN_WRITES = ("INSERT INTO blacklist", "DELETE FROM blacklist")


@contextlib.contextmanager
def losing_the_answer(*, saved):
    """The connection drops while a ban is written or lifted: after the database `saved` it, so only its answer is lost, or before."""
    execute, commit, leave = SqliteSession.execute, SqliteSession.commit, Block.__aexit__

    async def noting(self, sql, args=()):
        if " ".join(sql.split()).startswith(BAN_WRITES):
            self.ban_written = True
        return await execute(self, sql, args)

    def lose(session):
        if saved:
            session.conn.commit()
        else:
            session.conn.rollback()
        session.ban_written = False
        raise mysql.LostCommit(2013, "Lost connection")

    async def committing(self):
        if getattr(self, "ban_written", False):
            lose(self)
        await commit(self)

    async def leaving(self, kind, error, trace):
        session = self.owner.db
        try:
            if kind is None and getattr(session, "ban_written", False):
                lose(session)
        finally:
            await leave(self, kind, error, trace)

    with (
        patch.object(SqliteSession, "execute", noting),
        patch.object(SqliteSession, "commit", committing),
        patch.object(Block, "__aexit__", leaving),
    ):
        yield


async def ban(bot, kind, target_id, *, press_it=True):
    """/owner blacklist Add, and its button when it offers one. Returns what the command answered and the press on its button, or None when there was no button to press."""
    asked = Press()
    await O.OwnerCog.blacklist.callback(O.OwnerCog(bot), asked, "Add", kind, str(target_id), "spam")
    panel = asked.shown[-1]
    if not isinstance(panel, O.DataConfirmView) or not press_it:
        return asked, None
    pressed = Press()
    await panel.confirmed(pressed)
    return asked, pressed


async def lift(bot, target_id):
    asked = Press()
    await O.OwnerCog.blacklist.callback(O.OwnerCog(bot), asked, "Remove", None, str(target_id), None)
    return asked


def banned(conn, target_id):
    return conn.execute("SELECT COUNT(*) FROM blacklist WHERE target_id = ?", (target_id,)).fetchone()[0] == 1


def rows_of(conn, user_id):
    return sum(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user_id,)).fetchone()[0]
        for table in ("server", "daily_counts", "web_sessions")
    )


async def log_in(db, user_id):
    """Signs someone in on the website and reads the session once, so it is kept in memory too."""
    await db.create_web_session(f"token{user_id}", user_id, 3600)
    await db.web_session_user(f"token{user_id}")


async def a_ban_whose_answer_is_lost():
    """A ban the database saved without its answer arriving is in force, and one it didn't save changes nothing."""
    db, conn = make_db()
    fill(conn)
    await log_in(db, ALICE)
    bot = make_bot(db, users={ALICE})
    with losing_the_answer(saved=True):
        _, pressed = await ban(bot, "User", ALICE)
    check(banned(conn, ALICE) and ALICE in bot.blacklisted, "a saved ban whose answer was lost is in force")
    check(rows_of(conn, ALICE) == 0, "with their data deleted")
    check(await db.web_session_user(f"token{ALICE}") is None, "and their login ended")
    check(pressed.text.startswith("### Blacklisted"), f"which is what it says ({pressed.text})")

    # The ban's own write ends their logins, before anything of theirs is deleted
    for lost in (False, True):
        db, conn = make_db()
        fill(conn)
        await log_in(db, ALICE)
        with losing_the_answer(saved=True) if lost else contextlib.nullcontext():
            try:
                await db.add_to_blacklist(ALICE, "user", None, ADMIN)
                raised = False
            except Exception:
                raised = True
        check(raised is lost, f"the ban's write raises only when its answer was lost ({raised}, {lost})")
        check(
            await db.web_session_user(f"token{ALICE}") is None,
            f"the ban's write ends their login by itself (answer lost: {lost})",
        )

    db, conn = make_db()
    fill(conn)
    before = rows_of(conn, ALICE)
    bot = make_bot(db, users={ALICE})
    with losing_the_answer(saved=False):
        _, pressed = await ban(bot, "User", ALICE)
    check(not banned(conn, ALICE) and ALICE not in bot.blacklisted, "a ban that wasn't saved isn't in force")
    check(rows_of(conn, ALICE) == before, "and their data is still there")
    check(
        "Not blacklisted" in pressed.text and "Nothing was deleted" in pressed.text,
        f"which is what it says ({pressed.text})",
    )


async def lifting_whose_answer_is_lost():
    """A lifted ban whose answer was lost is lifted in memory as well, also when the command is run again after it."""
    db, conn = make_db()
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db, users={ALICE})
    bot.blacklisted.add(ALICE)
    with losing_the_answer(saved=True):
        answered = await lift(bot, ALICE)
    check(
        not banned(conn, ALICE) and ALICE not in bot.blacklisted and "Ban lifted" in answered.text,
        f"a ban deleted without an answer is lifted ({answered.text})",
    )

    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot.blacklisted.add(ALICE)
    with losing_the_answer(saved=False), contextlib.suppress(mysql.LostCommit):
        await lift(bot, ALICE)
    check(banned(conn, ALICE) and ALICE in bot.blacklisted, "one that is still saved stays in force")

    conn.execute("DELETE FROM blacklist")
    conn.commit()
    answered = await lift(bot, ALICE)
    check(
        ALICE not in bot.blacklisted and "Ban lifted" in answered.text,
        f"a ban that only memory still has is lifted ({answered.text})",
    )
    answered = await lift(bot, ALICE)
    check("Not blacklisted" in answered.text, f"and then there is none ({answered.text})")


async def banning_again():
    """Someone banned already gets the ban in force if memory missed it, and is told about data that is left."""
    db, conn = make_db()
    fill(conn)
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db, users={ALICE})
    asked, pressed = await ban(bot, "User", ALICE)
    check(pressed is None and "Already blacklisted" in asked.text, f"a second ban asks nothing ({asked.text})")
    check(ALICE in bot.blacklisted, "and a ban memory missed is in force from then on")
    check(
        "still stores data" in asked.text and "/owner delete_data" in asked.text,
        f"data that is left is named, with how to delete it ({asked.text})",
    )
    await S.delete(bot, ALICE, "user")
    asked, _ = await ban(bot, "User", ALICE)
    check("still stores data" not in asked.text, f"with nothing left it isn't ({asked.text})")
    conn.execute("INSERT INTO count_ignored_users (guild_id, user_id) VALUES (?, ?)", (G, ALICE))
    conn.commit()
    asked, _ = await ban(bot, "User", ALICE)
    check("still stores data" not in asked.text, f"nor when only what a deletion keeps is left ({asked.text})")


async def a_deletion_that_breaks_off():
    """When the delete fails partway, the card says what is gone, that the rest may be left, and that the ban stands. The login ends with the ban itself."""

    def breaking(text):
        if text.startswith("DELETE FROM `server`"):
            raise OSError("gone")

    for as_ban in (True, False):
        db, conn = make_db()
        fill(conn)
        await log_in(db, ALICE)
        bot = make_bot(db, users={ALICE})
        with watched(db, breaking):
            if as_ban:
                _, pressed = await ban(bot, "User", ALICE)
            else:
                asked = Press()
                await O.OwnerCog.delete_data.callback(O.OwnerCog(bot), asked, "User", str(ALICE))
                pressed = Press()
                await asked.shown[-1].confirmed(pressed)
        what = "a ban" if as_ban else "a deletion"
        check(
            "Deleted 2 rows from 1 table" in pressed.text and "Not finished" in pressed.text,
            f"{what} that breaks off says what is gone and that it isn't all ({pressed.text})",
        )
        check("Run `/owner delete_data`" in pressed.text, "and how to delete the rest")
        if as_ban:
            check("can't use WordCounter any more" in pressed.text, "with the ban in force")
            check(banned(conn, ALICE) and ALICE in bot.blacklisted, "as it is")
        else:
            check("Deletion not finished" in pressed.text, "under a title that says so")

    db, conn = make_db()
    fill(conn)
    await log_in(db, ALICE)
    await log_in(db, BOB)
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    left = [user for (user,) in conn.execute("SELECT user_id FROM web_sessions")]
    check(left == [BOB], f"the ban itself deletes their logins, and nobody else's ({left})")

    def at_once(text):
        if text.startswith("SELECT COUNT(*)"):
            raise OSError("gone")

    bot = make_bot(db, users={BOB})
    asked, _ = await ban(bot, "User", BOB, press_it=False)
    with watched(db, at_once):
        pressed = Press()
        await asked.shown[-1].confirmed(pressed)
    check(
        "No row is known to be deleted" in pressed.text and "Not finished" in pressed.text,
        f"one that fails before it deleted anything doesn't say there was nothing ({pressed.text})",
    )


async def two_at_once():
    """Reading a ban while it is being lifted can't put it back in memory."""
    db, conn = make_db()
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db)
    bot.blacklisted.add(ALICE)
    read, go_on = asyncio.Event(), asyncio.Event()
    real = db.blacklist_entry

    async def slow(target_id):
        entry = await real(target_id)
        read.set()
        await go_on.wait()
        return entry

    with patch.object(db, "blacklist_entry", slow):
        reading = asyncio.create_task(blacklist.entry(bot, ALICE))
        await asyncio.wait_for(read.wait(), 5)
        lifting = asyncio.create_task(blacklist.remove(bot, ALICE))
        for _ in range(5):
            await asyncio.sleep(0)
        go_on.set()
        await asyncio.wait_for(asyncio.gather(reading, lifting), 5)
    check(not banned(conn, ALICE) and ALICE not in bot.blacklisted, "a ban read while it is lifted stays lifted")


async def a_server_it_isn_t_in():
    """The question before banning a server says whether WordCounter is in it, so a mistyped ID stands out."""
    db, _ = make_db()
    bot = make_bot(db, guilds=(G,))
    known, _ = await ban(bot, "Server", G, press_it=False)
    unknown, _ = await ban(bot, "Server", G2, press_it=False)
    check("stays in the server" in known.text, f"one it is in ({known.text})")
    check(
        "isn't in a server with that ID" in unknown.text and "stays in the server" not in unknown.text,
        f"one it isn't in ({unknown.text})",
    )


async def lifted_while_it_is_added():
    """A ban lifted, or looked up, while another press is still adding it leaves memory saying what the list says."""
    for name, held, first, second in (
        ("lifted while it is added", "add_to_blacklist", "add", "remove"),
        ("added while it is looked up", "blacklist_entry", "entry", "add"),
    ):
        db, conn = make_db()
        bot = make_bot(db)
        reached, go_on = asyncio.Event(), asyncio.Event()
        real = getattr(db, held)

        async def slow(*args, real=real, reached=reached, go_on=go_on):
            answer = await real(*args)
            reached.set()
            await go_on.wait()
            return answer

        calls = {
            "add": lambda bot=bot: blacklist.add(bot, ALICE, "user", None, ADMIN),
            "remove": lambda bot=bot: blacklist.remove(bot, ALICE),
            "entry": lambda bot=bot: blacklist.entry(bot, ALICE),
        }
        with patch.object(db, held, slow):
            one = asyncio.create_task(calls[first]())
            await asyncio.wait_for(reached.wait(), 5)
            other = asyncio.create_task(calls[second]())
            # Time enough for the second to finish, if nothing made it wait for the first.
            await asyncio.wait({other}, timeout=0.2)
            go_on.set()
            await asyncio.wait_for(asyncio.gather(one, other), 5)
        listed, blocked = banned(conn, ALICE), ALICE in bot.blacklisted
        check(bool(listed) == blocked == (second == "add"), f"a ban {name}: listed {listed}, in force {blocked}")


async def what_was_under_way():
    """Work that had already begun when its author or server was banned saves nothing about them, although it was let through when it started."""
    guild = server_of(G)
    for banning in (None, ALICE, G):
        who = {None: "nobody", ALICE: "its author", G: "its server"}[banning]
        want = banning is None
        bot = SimpleNamespace(blacklisted=set(), user=None, tree=MagicMock(), get_guild=lambda _: guild)

        async def ban_now(*_):
            if banning is not None:
                bot.blacklisted.add(banning)
            return 0, True

        bot.db = SimpleNamespace(
            get_guild_tracking_config=AsyncMock(return_value=({CHANNEL}, set())),
            get_rules=AsyncMock(return_value=ServerRules()),
            counting_since=lambda: 0,
            queue_activity=AsyncMock(return_value=True),
            jar_record_fine=AsyncMock(return_value=(None, None, 0, False)),
        )
        message = message_in(guild, ALICE)
        message.configure_mock(id=1, content="one", attachments=[], stickers=[], created_at=discord.utils.utcnow())
        message.is_system.return_value = False
        edited = MagicMock(spec=discord.Message, content="one two", attachments=[], stickers=[])

        counter = C.Counter(bot)
        counter.alerts = MagicMock()
        counter._counted_at = ban_now
        counts = {"one": MessageStats(1, 0, 0, {"k": 1}), "one two": MessageStats(2, 0, 0, {"k": 2})}
        counter._stats = lambda _rules, _place, of: counts[of.content]

        async def read(_):
            await ban_now()
            return ServerRules()

        for what, event, reads in (
            ("sent", lambda: counter.on_message(message), read),
            ("edited", lambda: counter.on_message_edit(message, edited), bot.db.get_rules),
            ("deleted", lambda: counter.on_message_delete(message), bot.db.get_rules),
        ):
            bot.blacklisted.clear()
            bot.db.queue_activity.reset_mock()
            with patch.object(bot.db, "get_rules", reads), patch.object(C, "place_of", MagicMock()):
                await event()
            saved = bot.db.queue_activity.await_count
            check(saved == want, f"a message being {what} while {who} is banned is counted {saved} times")
        check(counter.alerts.heard.called == want, f"and its keyword alerts start only for nobody banned ({who})")

        bot.blacklisted.clear()

        async def find(*_):
            await ban_now()
            return [1]

        jar = J.SwearJar.__new__(J.SwearJar)
        jar.bot = bot
        state = SimpleNamespace(settings={"delete_mode": False}, matcher=object(), live_since=0)
        jar.state = AsyncMock(return_value=state)
        jar._working = set()
        jar._checks, jar._count_day = lambda *_: (True, CHANNEL), lambda *_: None
        message.author.bot = False
        with patch.multiple(J, _find_swears=find, prices=lambda _: {}, fine_for=lambda *_: (1, 10)):
            await jar.on_message(message)
        fined = bot.db.jar_record_fine.await_count
        check(fined == want, f"a swear being looked for while {who} is banned is fined {fined} times")

    bot.blacklisted.clear()
    voice = V.VoiceTime(bot)

    async def read(_):
        bot.blacklisted.add(G)
        return V.VoiceRules()

    voice._read, voice._rooms = read, lambda *_: {CHANNEL: {BOB}}
    await voice.settle(guild)
    check(not voice.ledger.open_in(G), "a server banned while its voice channels are read starts no voice time")


async def bans_that_lock_out():
    """An owner, the administrator who asks and a server with the owner commands can't be banned, and neither can someone while Discord can't say who the owners are."""

    async def never(user):
        await asyncio.sleep(3600)

    for name, kind, target_id, is_owner, says in (
        ("an owner", "User", ALICE, AsyncMock(return_value=True), "an owner of WordCounter"),
        ("yourself", "User", ADMIN, AsyncMock(return_value=False), "your own ID"),
        ("a server with /owner", "Server", HOME, AsyncMock(return_value=False), "ALLOWED_GUILDS"),
        ("someone while the look-up fails", "User", ALICE, AsyncMock(side_effect=TimeoutError()), "Try again"),
        ("someone while the look-up hangs", "User", ALICE, never, "Try again"),
    ):
        db, conn = make_db()
        bot = make_bot(db, users={ALICE, ADMIN})
        bot.is_owner = is_owner
        with patch.object(O, "OWNER_LOOKUP_SECONDS", 0.05, create=True):
            asked, _ = await asyncio.wait_for(ban(bot, kind, target_id), 5)
        check(
            not banned(conn, target_id) and "Can't blacklist that" in asked.text and says in asked.text,
            f"banning {name} is refused ({asked.text.splitlines()[-1:]})",
        )


def server_of(guild_id, **known):
    return MagicMock(spec=discord.Guild, id=guild_id, unavailable=False, **known)


async def leaving_a_banned_server():
    """WordCounter leaving a banned server reaches the cogs, which forget the server then. Nothing else from it does."""
    bot = MyBot()
    bot.loop = asyncio.get_running_loop()
    bot.blacklisted.add(G)
    heard = []

    def hears(event):
        async def listener(guild):
            heard.append((event, guild.id))

        bot.add_listener(listener, f"on_{event}")

    for event in ("guild_remove", "guild_join", "guild_update"):
        hears(event)
    for event in ("guild_join", "guild_update", "guild_remove"):
        bot.dispatch(event, server_of(G))
    bot.dispatch("guild_join", server_of(HOME))
    async with asyncio.timeout(5):
        while ("guild_join", HOME) not in heard:
            await asyncio.sleep(0)
    check(
        sorted(heard) == sorted([("guild_remove", G), ("guild_join", HOME)]),
        f"of a banned server's events, only WordCounter leaving it reaches the cogs ({heard})",
    )


async def a_banned_server_left_quietly():
    """Leaving a banned server is neither counted in the analytics nor written to the join log, which leave its joining out too. Any other server is in both."""
    db = SimpleNamespace(count_events=AsyncMock())
    bot = SimpleNamespace(blacklisted={G}, db=db)
    counts, joins = Analytics(bot), Server_log.ServerJoinLogger.__new__(Server_log.ServerJoinLogger)
    joins.bot, joins.logger, joins.send_webhook_message = bot, MagicMock(), AsyncMock()
    with (
        patch.object(Server_log, "guild_log_view", lambda *_, **__: None),
        patch.object(Server_log, "owner_display_name", AsyncMock(return_value="Dee")),
    ):
        for guild_id, said in ((G, 0), (G2, 1)):
            for cog in (counts, joins):
                await cog.on_guild_remove(server_of(guild_id, owner="Dee", owner_id=CAROL))
            found = [
                db.count_events.await_count,
                joins.logger.info.call_count,
                joins.send_webhook_message.await_count,
            ]
            check(found == [said] * 3, f"leaving server {guild_id}: counted, logged and posted {found}, want {said}")


async def a_payload_that_makes_no_sense():
    """What arrives on the gateway never breaks the connection, however it is shaped: discord.py lets an error in a parser end it."""
    bot = SimpleNamespace(blacklisted={ALICE, G})
    for data in ({"member": "text"}, {"member": {"user": "text"}}, {"user": [1]}, "text", None):
        try:
            with patch.object(blacklist.log, "warning") as noted:
                found = blacklist.blocked_kind(bot, data)
        except Exception as error:
            found, noted = error, MagicMock(called=False)
        check(found is None and noted.called, f"the interaction {data!r} is let through and logged ({found!r})")
    for data, kind in (
        ({"member": {"user": {"id": str(ALICE)}}, "guild_id": str(HOME)}, "user"),
        ({"user": {"id": str(BOB)}, "guild_id": str(G)}, "server"),
        ({"user": {"id": str(BOB)}}, None),
    ):
        found = blacklist.blocked_kind(bot, data)
        check(found == kind, f"a proper interaction is still checked ({found} for {kind})")


def member_of(guild, user_id):
    return MagicMock(spec=discord.Member, id=user_id, guild=guild)


def message_in(guild, user_id):
    author = member_of(guild, user_id) if guild else MagicMock(spec=discord.User, id=user_id)
    return MagicMock(spec=discord.Message, author=author, guild=guild)


async def who_an_event_is_about():
    """A banned person or server is found wherever an event names them, and a banned server wins over a banned person."""
    fine, off = server_of(G2), server_of(G)
    bot = SimpleNamespace(blacklisted={ALICE, G})
    channel = MagicMock(spec=discord.TextChannel, id=BOB, guild=off)
    for what, args, kind in (
        ("a message of a banned person", (message_in(fine, ALICE),), "user"),
        ("one in a DM", (message_in(None, ALICE),), "user"),
        ("a message in a banned server", (message_in(off, BOB),), "server"),
        ("a banned person in a banned server", (message_in(off, ALICE),), "server"),
        ("a banned server itself", (off,), "server"),
        ("a channel of a banned server", (channel,), "server"),
        ("a banned member's voice change", (member_of(fine, ALICE), object(), object()), "user"),
        ("a member of a banned server", (member_of(off, BOB),), "server"),
        ("a banned person's raw reaction", (SimpleNamespace(guild_id=G2, user_id=ALICE),), "user"),
        ("a raw deletion in a banned server", (SimpleNamespace(guild_id=G, user_id=None),), "server"),
        ("a command used by a banned person", (SimpleNamespace(user=member_of(fine, ALICE), guild=fine),), "user"),
        ("a reply that carries a banned person's message", (SimpleNamespace(message=message_in(fine, ALICE)),), "user"),
        ("a second argument in a banned server", (message_in(fine, BOB), message_in(off, BOB)), "server"),
        ("anyone else's message", (message_in(fine, BOB),), None),
        ("an event with nothing in it", (), None),
    ):
        found = blacklist.blocked_by(bot, args)
        check(found == kind, f"{what}: banned is {found}, want {kind}")
    check(
        blacklist.blocked_by(SimpleNamespace(blacklisted=set()), (message_in(off, ALICE),)) is None,
        "with nobody banned everything goes on",
    )


async def who_still_hears_of_it():
    """Of a banned person's events only the cogs that police a server hear; of a banned server's, none. Both go through the bot's own dispatch."""
    heard = []

    class Policing(commands.Cog):
        acts_on_blacklisted = True

        @commands.Cog.listener()
        async def on_message(self, message):
            heard.append(("policing", message.author.id))

    class Counting(commands.Cog):
        @commands.Cog.listener()
        async def on_message(self, message):
            heard.append(("counting", message.author.id))

    bot = MyBot()
    bot.loop = asyncio.get_running_loop()
    # The bot's own handler runs the prefix commands, which nobody here has typed.
    bot.on_message = AsyncMock()
    await bot.add_cog(Policing())
    await bot.add_cog(Counting())
    bot.blacklisted.update({ALICE, G})
    for guild_id, user_id, want, own in (
        (G2, ALICE, ["policing"], 0),
        (G, ALICE, [], 0),
        (G, BOB, [], 0),
        (G2, BOB, ["counting", "policing"], 1),
    ):
        heard.clear()
        bot.on_message.reset_mock()
        bot.dispatch("message", message_in(server_of(guild_id), user_id))
        for _ in range(3):
            await asyncio.sleep(0)
        found = sorted(name for name, _ in heard)
        check(
            found == want and bot.on_message.await_count == own,
            f"user {user_id} in server {guild_id}: heard by {found}, want {want} (the bot's own handler {bot.on_message.await_count})",
        )


def press_by(user_id, guild_id=None, *, kind=2):
    """A slash command (2), or its autocomplete (4), as the gateway sends it."""
    person = {"id": str(user_id), "username": "someone", "discriminator": "0", "avatar": None}
    where = {"user": person}
    if guild_id is not None:
        member = {"user": person, "roles": [], "joined_at": None, "permissions": "0", "flags": 0, "deaf": False}
        where = {"member": member | {"mute": False}, "guild_id": str(guild_id)}
    return {
        "id": "4242",
        "application_id": "1",
        "type": kind,
        "token": "t",
        "version": 1,
        "entitlements": [],
        "authorizing_integration_owners": {},
        "attachment_size_limit": 1,
        "channel": {"id": "5", "type": 1, "recipients": []},
        "data": {"id": "9", "name": "stats", "type": 1, "options": []},
    } | where


async def what_the_banned_are_told():
    """Someone banned gets one private notice for a command and no choices for an autocomplete, and discord.py never sees either. Installing the gate twice changes nothing, and once it is out everyone gets through."""
    client = discord.Client(intents=discord.Intents.none())
    client.blacklisted = {ALICE, G}
    # discord.py looks for the bot among the server's members, so it has to be logged in as someone.
    client._connection.user = MagicMock(spec=discord.ClientUser, id=BOT)
    went_on, notices, choices = [], [], []
    parsers = client._connection.parsers
    parsers["INTERACTION_CREATE"] = went_on.append

    async def notice(self, *, view, ephemeral):
        notices.append((" ".join(item.content for item in view.walk_children() if hasattr(item, "content")), ephemeral))

    async def suggest(self, found):
        choices.append(found)

    blacklist.install(client)
    blacklist.install(client)
    with (
        patch.object(discord.InteractionResponse, "send_message", notice),
        patch.object(discord.InteractionResponse, "autocomplete", suggest),
    ):
        for what, payload, title in (
            ("a banned person", press_by(ALICE, G2), "You can't use WordCounter"),
            ("a banned person in a DM", press_by(ALICE), "You can't use WordCounter"),
            ("someone in a banned server", press_by(BOB, G), "WordCounter is off in this server"),
        ):
            notices.clear()
            parsers["INTERACTION_CREATE"](payload)
            await blacklist._background.let_finish(5)
            check(
                len(notices) == 1 and title in notices[0][0] and notices[0][1] is True and not went_on,
                f"{what} is told once, privately ({[text[:40] for text, _ in notices]})",
            )
            check(
                all(word in notices[0][0] for word in (config.SUPPORT_URL, config.SUPPORT_EMAIL)),
                "with where to ask about it",
            )
        notices.clear()
        parsers["INTERACTION_CREATE"](press_by(ALICE, G2, kind=4))
        await blacklist._background.let_finish(5)
        check(choices == [[]] and not notices and not went_on, f"an autocomplete gets no choices ({choices})")
        parsers["INTERACTION_CREATE"](press_by(BOB, G2))
        check(len(went_on) == 1 and not notices, "anyone else's command goes on to discord.py")
        blacklist.uninstall(client)
        parsers["INTERACTION_CREATE"](press_by(ALICE, G2))
        check(len(went_on) == 2, "and with the gate taken out, everyone's does")


async def the_jars_daily_pass():
    """A row that is still there for someone banned gives them no role, and a banned server gets no pass at all."""
    given, taken, passed = [], [], []

    def member(user_id, *roles):
        async def add_roles(role, **_):
            given.append((role.id, user_id))

        async def remove_roles(role, **_):
            taken.append((role.id, user_id))

        return SimpleNamespace(id=user_id, roles=list(roles), add_roles=add_roles, remove_roles=remove_roles)

    clean, potty = SimpleNamespace(id=1, members=[]), SimpleNamespace(id=2, members=[])
    members = {ALICE: member(ALICE), BOB: member(BOB), CAROL: member(CAROL, potty)}
    potty.members = [members[CAROL]]

    def guild(guild_id):
        return SimpleNamespace(
            id=guild_id, unavailable=False, me=object(), get_role={1: clean, 2: potty}.get, get_member=members.get
        )

    async def jar_settings(guild_id):
        passed.append(guild_id)
        return {"enabled": 1, "clean_role_id": 1, "potty_role_id": 2}

    cog = J.SwearJar(
        SimpleNamespace(
            tree=MagicMock(),
            blacklisted={G, ALICE},
            get_guild={G: guild(G), G2: guild(G2)}.get,
            db=SimpleNamespace(
                jar_settings=jar_settings,
                jar_credit_day=AsyncMock(return_value=[(ALICE, 1000), (BOB, 1000)]),
                jar_top_fined=AsyncMock(return_value=ALICE),
                jar_mark_week=AsyncMock(),
            ),
        )
    )
    with patch.object(J, "left_alone", lambda *_: False), patch.object(J, "staff_powers", lambda *_: []):
        due = [J.DueJar(guild_id, 98, 0, True, False) for guild_id in (G, G2)]
        await cog._run_daily_each(due, 100, J.week_index(100))
    check(passed == [G2], f"the jar's daily pass leaves a banned server out ({passed})")
    check(given == [(1, BOB)], f"someone banned gets neither the clean streak role nor Potty Mouth ({given})")
    check(taken == [(2, CAROL)], f"last week's Potty Mouth still ends ({taken})")


async def a_banned_servers_panel():
    """The stats panel of a banned server is left alone, and its row still goes once WordCounter has left the server."""
    sent = []
    here = {G: server_of(G), G2: server_of(G2)}

    async def edit(**_):
        sent.append("edit")

    channel = SimpleNamespace(get_partial_message=lambda _: SimpleNamespace(edit=edit))
    cog = P.StatsPanel(None)
    db = SimpleNamespace(delete_stats_panel=AsyncMock())
    cog.bot = SimpleNamespace(
        blacklisted={G}, db=db, get_guild=here.get, get_channel=lambda _: channel, is_ready=lambda: True
    )
    with patch.object(P, "panel_view", lambda *_: None), patch.object(P.cards, "picture_file", lambda *_: None):
        going_on = await cog.refresh((G, 1, 2), None, b"")
        check(going_on and not sent, f"a banned server's stats panel isn't updated, and the pass goes on ({sent})")
        await cog.refresh((G2, 1, 2), None, b"")
        check(sent == ["edit"], f"another server's is ({sent})")
        del here[G]
        await cog.refresh((G, 1, 2), None, b"")
    check(db.delete_stats_panel.await_count == 1, "a banned server WordCounter has left loses its panel's row")


async def a_start_that_is_repeated():
    """The start-up may run twice, and a ban lifted between the two doesn't stay in memory."""
    bot = MyBot()
    bot.db = SimpleNamespace(connect=AsyncMock(side_effect=[{ALICE, BOB}, {BOB}]), waiting_at_start=True)
    held = bot.blacklisted
    await bot._connect_database()
    await bot._connect_database()
    check(bot.blacklisted == {BOB} and bot.blacklisted is held, f"the second start's list counts ({bot.blacklisted})")


async def main() -> int:
    for case in (
        leaving_a_banned_server,
        a_banned_server_left_quietly,
        a_payload_that_makes_no_sense,
        who_an_event_is_about,
        who_still_hears_of_it,
        what_the_banned_are_told,
        the_jars_daily_pass,
        a_banned_servers_panel,
        a_start_that_is_repeated,
        bans_that_lock_out,
        a_ban_whose_answer_is_lost,
        lifting_whose_answer_is_lost,
        banning_again,
        a_deletion_that_breaks_off,
        two_at_once,
        lifted_while_it_is_added,
        a_server_it_isn_t_in,
        what_was_under_way,
    ):
        try:
            await case()
        except Exception as error:
            check(False, f"{case.__name__} raised {type(error).__name__}: {error}")
    print(f"\nFAILED: {len(FAILS)} checks" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
