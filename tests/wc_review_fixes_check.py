"""The fixes from the overhaul's review, each held by a check: Message Stats keeps Message Word Count's plain word count whatever the server's rules, settings saves at the same time both land, keyword alerts forget their totals after a reset or deletion, keywords added under the Keyword tracker count everywhere, the keyword picker pages past 25, WordCounter never counts itself, the private-answer reason reaches every lookup, date errors say what is wrong, the website's rule pages recheck Manage Server, a keyword re-added in another case gets its counts back, long keywords can be picked in /count, and an edit or delete after a time zone change never takes a day's counts below zero.

Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_review_fixes_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from live_message import Shown  # noqa: E402
import wc_sqlite_db  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs import count as C  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from datetime import UTC

FAILS = []
GUILD_ID = 1


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def text_of(item):
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


def interaction(guild_id=GUILD_ID):
    state = {"done": False}

    async def defer(**_):
        state["done"] = True

    return SimpleNamespace(
        guild=SimpleNamespace(
            id=guild_id, name="G", icon=None, get_channel=lambda cid: None, roles=[], text_channels=[]
        ),
        guild_id=guild_id,
        channel=None,
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(
            is_done=lambda: state["done"], defer=AsyncMock(side_effect=defer), send_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
    )


async def message_stats(db):
    menus = C.Menus.__new__(C.Menus)
    menus.cog = SimpleNamespace(bot=SimpleNamespace(db=db))
    place = R.Place(5, frozenset({5}), "text", True, True)
    text = "one two three four five six seven eight nine ten"

    async def shown(author_id=7, roles=(), content=text):
        inter = interaction()
        message = SimpleNamespace(
            content=content,
            attachments=[],
            stickers=[],
            channel=None,
            webhook_id=None,
            is_system=lambda: False,
            author=SimpleNamespace(
                id=author_id, roles=[SimpleNamespace(id=r) for r in roles], bot=False, mention=f"<@{author_id}>"
            ),
        )
        with (
            patch.object(C, "place_of", lambda *a, **k: place),
            patch.object(C, "reply_privately", AsyncMock(return_value=(False, ""))),
        ):
            await menus.message_stats_callback(inter, message)
        return text_of(inter.followup.send.call_args.kwargs["view"].children[0])

    page = await shown()
    check(
        "has **10** words" in page and "**10** words ·" in page and "Added to this server's stats" in page,
        "Message Stats: a plain message has its 10 words",
    )
    await db.save_settings(GUILD_ID, {"ignore_prefixes": "!"}, ignored_roles=[70], ignored_users=[8])
    for who, roles, content, why in (
        (8, (), text, "This member's messages"),
        (7, (70,), text, "a role whose messages"),
        (7, (), "!" + text, "command prefix"),
    ):
        page = await shown(who, roles, content)
        check(
            "has **10** words" in page and "**10** words ·" in page and why in page,
            f"Message Stats still shows 10 words when it isn't counted ({why})",
        )
    await db.apply_preset(GUILD_ID, "keywords_only")
    page = await shown()
    check(
        "has **10** words" in page and "**10** words ·" in page,
        "Message Stats shows the words under the Keyword tracker too",
    )
    check("Not added to this server's stats" in page, "and says they aren't added when no keyword is in it")
    await db.add_keywords(GUILD_ID, ["three"])
    await db.save_keyword_rule(GUILD_ID, R.KeywordRule("three", channel_mode="everywhere"))
    check("Added to this server's stats" in await shown(), "and that it is added when one is")
    tracked, place = place, R.Place(5, frozenset({5}), "text", False, True)
    page = await shown()
    check(
        "Not added" not in page and "Only the keywords set to reach this channel" in page,
        f"in a channel that isn't counted it says that only its keywords were added ({page!r})",
    )
    place = tracked
    await db.save_settings(GUILD_ID, {"track_keywords": False})
    check(
        "Every kind of count for messages is turned off" in await shown(), "and says so when nothing at all is counted"
    )
    # Message Stats reports WordCounter's own messages (even with count_bots on) and system messages as not counted, matching Counter._context.
    await db.save_settings(GUILD_ID, {"track_words": True, "count_bots": True})
    menus.cog = SimpleNamespace(bot=SimpleNamespace(db=db, user=SimpleNamespace(id=999)))
    inter = interaction()
    own_msg = SimpleNamespace(
        content=text,
        attachments=[],
        stickers=[],
        channel=None,
        webhook_id=None,
        is_system=lambda: False,
        author=SimpleNamespace(id=999, roles=[], bot=True, mention="<@999>"),
    )
    with (
        patch.object(C, "place_of", lambda *a, **k: place),
        patch.object(C, "reply_privately", AsyncMock(return_value=(False, ""))),
    ):
        await menus.message_stats_callback(inter, own_msg)
    check(
        "WordCounter never counts its own messages"
        in text_of(inter.followup.send.call_args.kwargs["view"].children[0]),
        "Message Stats reports WordCounter's own messages as not counted even with count_bots on",
    )
    inter = interaction()
    sys_msg = SimpleNamespace(
        content=text,
        attachments=[],
        stickers=[],
        channel=None,
        webhook_id=None,
        is_system=lambda: True,
        author=SimpleNamespace(id=7, roles=[], bot=False, mention="<@7>"),
    )
    with (
        patch.object(C, "place_of", lambda *a, **k: place),
        patch.object(C, "reply_privately", AsyncMock(return_value=(False, ""))),
    ):
        await menus.message_stats_callback(inter, sys_msg)
    check(
        "System messages aren't counted" in text_of(inter.followup.send.call_args.kwargs["view"].children[0]),
        "Message Stats reports system messages as not counted",
    )
    sys_msg.is_system, sys_msg.type = lambda: False, discord.MessageType.poll_result
    inter = interaction()
    with (
        patch.object(C, "place_of", lambda *a, **k: place),
        patch.object(C, "reply_privately", AsyncMock(return_value=(False, ""))),
    ):
        await menus.message_stats_callback(inter, sys_msg)
    check(
        "System messages aren't counted" in text_of(inter.followup.send.call_args.kwargs["view"].children[0]),
        "a poll's results among them",
    )
    # KeywordCountsView disables its controls and drops its message reference on timeout.
    kw_view = C.KeywordCountsView(
        SimpleNamespace(db=db),
        SimpleNamespace(id=GUILD_ID, name="G"),
        1,
        SimpleNamespace(id=7, mention="<@7>"),
        5,
        0,
        "all",
    )
    await kw_view.load()
    fake_msg = SimpleNamespace(edit=AsyncMock())
    kw_view.message = fake_msg
    await kw_view.on_timeout()
    controls = [item for item in kw_view.walk_children() if isinstance(item, (discord.ui.Button, discord.ui.Select))]
    check(
        fake_msg.edit.called and kw_view.message is None and controls and all(item.disabled for item in controls),
        "KeywordCountsView disables its controls and clears self.message on timeout",
    )


async def concurrent_saves():
    """Two saves that start together, each statement slowed so they overlap, both land."""
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    plain = wc_sqlite_db.SqliteSession.execute

    async def slow(self, sql, args=()):
        await asyncio.sleep(0.01)
        return await plain(self, sql, args)

    with patch.object(wc_sqlite_db.SqliteSession, "execute", slow):
        await asyncio.gather(
            db.save_settings(GUILD_ID, {"track_words": False}),
            db.save_settings(GUILD_ID, {"show_global": True}),
            db.save_settings(GUILD_ID, {}, command_channels=[9]),
        )
        settings = (await db.get_rules(GUILD_ID)).settings
        check(
            not settings.track_words and settings.show_global and settings.command_channels == frozenset({9}),
            "three settings saves at once all land",
        )
        rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
        await asyncio.gather(
            db.save_keyword_rule(GUILD_ID, R.replace(rule, match_mode="contains")),
            db.save_settings(GUILD_ID, {"private_replies": True}),
        )
        rules = await db.get_rules(GUILD_ID)
        check(
            rules.keyword("bruh").match_mode == "contains"
            and rules.settings.private_replies
            and rules.settings.show_global,
            "a keyword rule and a setting saved together both land",
        )


async def alert_totals():
    """A milestone's running total starts again from the database after the server's counts are deleted, however they were."""
    from cogs.utils.alerts import KeywordAlerts

    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
    alerts = KeywordAlerts(SimpleNamespace(db=db))

    async def said(times):
        await db.apply_activity(GUILD_ID, 7, 5, 2026, 12, messages=1, keywords={"bruh": times})
        return await alerts._total(GUILD_ID, rule, times, 1)

    check(await said(10) == (0, 10), "the first total is read from the database")
    check(await said(5) == (10, 15), "then kept and added to")
    for name, clear in (
        ("a reset", db.reset_counts(GUILD_ID)),
        ("a re-analysis", db.allow_reanalysis(GUILD_ID)),
        ("a server wipe", db.reset_entire_server(GUILD_ID, counts=True, jar=False)),
    ):
        await said(3)
        await clear
        if name == "a server wipe":
            await db.add_keywords(GUILD_ID, ["bruh"])
        check(await said(10) == (0, 10), f"after {name} the total starts again from the database")
    other = db.counts_version(2)
    db.note_counts_cleared()
    check(db.counts_version(2) != other, "a data deletion (every server) changes every server's version")
    with patch.object(D, "MAX_KEPT_GUILDS", 3):
        before_reset = db.counts_version(50)
        db.note_counts_cleared(50)
        for guild_id in range(51, 60):
            db.note_counts_cleared(guild_id)
        kept = len(db._counts_cleared)
        check(
            kept <= 3 and db.counts_version(50) != before_reset,
            f"the servers whose counts were deleted are remembered up to a limit, and one dropped from the list still reads as changed ({kept} kept)",
        )

    # Posting a keyword alert inside a thread checks send_messages_in_threads rather than send_messages.
    class FakeThread(discord.Thread):
        def __init__(self, can_thread, can_text):
            self.id = 5
            self.locked = False
            self.send = AsyncMock()
            self._perms = discord.Permissions(
                view_channel=True, send_messages=can_text, send_messages_in_threads=can_thread
            )

        def permissions_for(self, _me):
            return self._perms

    alert_rule = R.replace(rule, alert_mode="every", alert_cooldown=0)
    ok_thread = FakeThread(can_thread=True, can_text=False)
    msg = SimpleNamespace(
        id=1,
        guild=SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(), get_channel_or_thread=lambda cid: None),
        channel=ok_thread,
        author=SimpleNamespace(mention="<@7>"),
    )
    await alerts._alert(msg, alert_rule, 1)
    check(
        ok_thread.send.called,
        "keyword alert posts in a thread when send_messages_in_threads is allowed even if send_messages is off",
    )
    no_thread = FakeThread(can_thread=False, can_text=True)
    msg_no = SimpleNamespace(
        id=2,
        guild=SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(), get_channel_or_thread=lambda cid: None),
        channel=no_thread,
        author=SimpleNamespace(mention="<@7>"),
    )
    await alerts._alert(msg_no, alert_rule, 1)
    check(
        not no_thread.send.called,
        "keyword alert skips a thread when send_messages_in_threads is denied even if send_messages is on",
    )


class AlertRoom:
    """A server whose keyword "bruh" was said 99 times, with an alert at every 100th, and the messages sent to it counted and heard as the counter does."""

    def __init__(self, db, conn, rule):
        from cogs.utils.alerts import KeywordAlerts

        self.db, self.conn = db, conn
        self.rules = SimpleNamespace(keywords=(rule,))
        self.alerts = KeywordAlerts(SimpleNamespace(db=db))
        self.posted = []
        self.ids = 0

    @classmethod
    async def open(cls, mode="milestone", reaction=""):
        db, conn = make_db()
        await db.add_keywords(GUILD_ID, ["bruh"])
        rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
        rule = R.replace(rule, alert_mode=mode, alert_step=100, alert_cooldown=0, alert_reaction=reaction)
        await db.apply_activity(GUILD_ID, 8, 5, 2026, 12, messages=99, keywords={"bruh": 99})
        return cls(db, conn, rule)

    async def say(self, times=1, react=None):
        self.ids += 1

        async def send(view, **_):
            self.posted.append(text_of(view.children[0]))

        perms = discord.Permissions(
            view_channel=True, send_messages=True, add_reactions=True, read_message_history=True
        )
        channel = SimpleNamespace(id=5, send=send, permissions_for=lambda _me: perms)
        message = SimpleNamespace(
            id=self.ids,
            guild=SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(id=999)),
            channel=channel,
            author=SimpleNamespace(mention="<@7>"),
            add_reaction=react or AsyncMock(),
        )
        await self.db.queue_activity(GUILD_ID, 7, 5, 2026, 12, messages=1, keywords={"bruh": times})
        self.alerts.heard(message, self.rules, {"bruh": times})

    async def settled_tasks(self):
        while self.alerts.tasks:
            await asyncio.gather(*self.alerts.tasks)
            # A finished task leaves the set in a callback of its own, which needs a turn of the loop.
            await asyncio.sleep(0)

    async def settled(self):
        """Waits for every alert, then returns (the total kept, the total in the database)."""
        await self.settled_tasks()
        await self.db.flush_activity()
        if self.db._flusher is not None:
            self.db._flusher.cancel()
        stored = self.conn.execute("SELECT SUM(count) FROM keyword_user WHERE keyword = 'bruh'").fetchone()[0]
        return self.alerts.totals[(GUILD_ID, "bruh")][1], stored


async def alert_bursts():
    """Messages that say a keyword together, before its total is in memory or while it is being read, pass a milestone exactly once and leave the kept total equal to the database's."""
    from cogs.utils import config as CFG

    plain = wc_sqlite_db.SqliteSession.execute

    async def arrive(room):
        await room.say()
        await room.db.flush_activity()

    for flush_seconds in (5, 0):
        with patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", flush_seconds, create=True):
            for burst in (2, 5):
                room = await AlertRoom.open()
                await asyncio.gather(*(room.say() for _ in range(burst)))
                kept, stored = await room.settled()
                check(
                    len(room.posted) == 1 and "**100** times" in room.posted[0] and kept == stored == 99 + burst,
                    f"{burst} messages at once pass 100 once (flush {flush_seconds} s, {len(room.posted)} posted, kept {kept}, stored {stored})",
                )

            # One more message at each step of the read of the first one (before it, between its statements and after it), written to the database as soon as it can be.
            wrong, steps = [], 0
            for step in range(40):
                room = await AlertRoom.open()
                seen = [0]
                late = []

                async def slow(self, sql, args=(), room=room, seen=seen, late=late, step=step):
                    if seen[0] == step:
                        late.append(asyncio.create_task(arrive(room)))
                    seen[0] += 1
                    await asyncio.sleep(0)
                    answer = await plain(self, sql, args)
                    # The total's answer takes its time, so a write that doesn't wait for the read gets in before it is used.
                    for _ in range(200 if "SUM(count)" in sql else 1):
                        await asyncio.sleep(0)
                    return answer

                with patch.object(wc_sqlite_db.SqliteSession, "execute", slow):
                    await room.say()
                    await room.settled_tasks()
                if not late:
                    break
                steps += 1
                await asyncio.gather(*late)
                kept, stored = await room.settled()
                if len(room.posted) != 1 or kept != 101 or stored != 101:
                    wrong.append((step, len(room.posted), kept, stored))
            check(
                not wrong and steps > 3,
                f"a message that arrives at any of the read's {steps} steps is counted once (flush {flush_seconds} s, wrong: {wrong})",
            )

    room = await AlertRoom.open(mode="every")
    for times in (2, 3, 1):
        await room.say(times)
    kept, stored = await room.settled()
    check(
        kept == stored == 105
        and [f"**{total}** times" in text for total, text in zip((101, 104, 105), room.posted)] == [True] * 3,
        f"replies to every message name each one's own total ({room.posted}, kept {kept}, stored {stored})",
    )

    # A keyword that is said all the time still has its total read again, which is how a deleted message reaches it.
    from cogs.utils import alerts as AL

    room = await AlertRoom.open()
    reads = AsyncMock(side_effect=room.db.get_keyword_total)
    with patch.object(room.db, "get_keyword_total", reads):
        for minutes in range(0, 25, 4):
            with patch.object(AL.time, "monotonic", lambda minutes=minutes: 1000.0 + minutes * 60):
                await room.say()
                await room.settled_tasks()
            if minutes == 0:
                # The message that reached 100 is deleted, so the next one is number 100 in the database.
                await room.db.queue_activity(GUILD_ID, 7, 5, 2026, 12, messages=-1, keywords={"bruh": -1})
    kept, stored = await room.settled()
    check(
        reads.await_count == 3 and kept == stored == 105,
        f"a keyword said every 4 minutes has its total read every {AL.TOTAL_SECONDS:.0f} s ({reads.await_count} reads in 24 minutes, kept {kept}, stored {stored})",
    )
    check(len(room.posted) == 1, f"and a deleted message doesn't post the milestone again ({len(room.posted)} posted)")

    async def broken(_emoji):
        raise OSError("connection lost")

    room = await AlertRoom.open(reaction="👍")
    await room.say()
    await room.settled()
    await room.say(react=broken)
    await room.settled_tasks()
    await room.say()
    kept, stored = await room.settled()
    check(
        kept == stored == 102 and not room.alerts.waiting,
        f"an alert that fails leaves the total right ({kept}, {stored})",
    )

    room = await AlertRoom.open()
    down = AsyncMock(side_effect=OSError("database gone"))
    with patch.object(room.db, "get_keyword_total", down):
        await room.say()
        await room.settled_tasks()
    await room.say()
    kept, stored = await room.settled()
    check(
        down.await_count == 1 and kept == stored == 101 and not room.alerts.waiting,
        f"and so does a total that couldn't be read ({kept}, {stored})",
    )


async def keyword_adds():
    """Keywords added under the Keyword tracker count everywhere; a keyword added again in another case gets its counts back; global numbers match a keyword in any case."""
    from cogs.utils import lookup as L

    db, conn = make_db()
    await db.add_keywords(GUILD_ID, ["alpha"])
    await db.apply_preset(GUILD_ID, "keywords_only")
    await db.add_keywords(GUILD_ID, ["beta"])
    modes = {k.keyword: k.channel_mode for k in (await db.get_rules(GUILD_ID)).keywords}
    check(
        modes == {"alpha": "everywhere", "beta": "everywhere"},
        f"a keyword added after the Keyword tracker counts in every channel ({modes})",
    )
    await db.apply_preset(GUILD_ID, "full")
    await db.add_keywords(GUILD_ID, ["gamma"])
    check(
        (await db.get_rules(GUILD_ID)).keyword("gamma").channel_mode == "server",
        "once other counts are on, new keywords follow the server's channels again",
    )
    await db.add_keywords(2, ["Hello"])
    await db.apply_activity(2, 7, 5, 2026, 12, messages=1, keywords={"Hello": 7})
    await db.remove_keywords(2, ["Hello"])
    added = (await db.add_keywords(2, ["hello"])).added
    rules = await db.get_rules(2)
    check(
        added == ["Hello"] and rules.keyword("Hello") is not None,
        f"a keyword added again in another case takes back the spelling of its counts ({added})",
    )
    check((await L.run(db, L.Query(2, "kw:Hello"))).total == 7, "so its counts come back")
    for guild_id, spelling in ((3, "BRUH"), (4, "bruh"), (5, "Bruh"), (6, "bruh"), (7, "bRuh")):
        conn.execute(
            "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, ?, 2)", (guild_id, spelling)
        )
    L._global_kept.clear()
    query = L.Query(3, "kw:BRUH", scope="global")
    total = await L.run(db, query)
    check(
        not total.refused and await L._global_numbers(db, query) == (5, 10),
        f"a global keyword count adds up every server's spelling ({await L._global_numbers(db, query)})",
    )


async def own_messages():
    """With bots counted, other bots' messages count and WordCounter's own never do."""
    from cogs.counter import Counter

    db, conn = make_db()
    conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (?, 1)", (GUILD_ID,))
    await db.save_settings(GUILD_ID, {"count_bots": True})
    counter = Counter.__new__(Counter)
    counter.turns = {}
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    guild = SimpleNamespace(id=GUILD_ID, get_channel=lambda cid: None, get_channel_or_thread=lambda cid: None)
    channel = SimpleNamespace(id=5, category_id=None)

    def message(author_id):
        return SimpleNamespace(
            guild=guild, channel=channel, is_system=lambda: False, author=SimpleNamespace(id=author_id, bot=True)
        )

    with patch("cogs.counter.place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)):
        check(await counter._context(message(999)) is None, "WordCounter never counts its own messages")
        check(
            await counter._context(message(555)) is not None, "another bot's message still reaches the counting rules"
        )


async def bot_stats():
    """/stats user and User Stats show another bot's counts where the server counts bots, and say bots have no stats anywhere else and for WordCounter itself, which is never counted."""
    from cogs import counter as CT

    db, conn = make_db()
    conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (?, 1)", (GUILD_ID,))
    await db.apply_activity(GUILD_ID, 555, 5, 2026, 12, words=12, messages=3)
    counter = CT.Counter.__new__(CT.Counter)
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    shown = []

    class Pages:
        def __init__(self, _guild, user, _author_id, overall, *_, **__):
            shown.append((user.id, overall[:2]))

        async def start(self, *_args, **_kwargs):
            pass

    async def asked(user_id, is_bot=True):
        shown.clear()
        inter = interaction()
        user = SimpleNamespace(id=user_id, bot=is_bot, display_name="Someone", mention=f"<@{user_id}>")
        with (
            patch.object(CT, "can_attach", AsyncMock(return_value=True)),
            patch.object(CT.cards, "avatar", AsyncMock(return_value=None)),
            patch.object(CT.cards, "stats_card", lambda *_: b""),
            patch.object(CT.cards, "picture_file", lambda *_: None),
            patch.object(CT, "UserStatsPaginator", Pages),
        ):
            await counter.user_stats(inter, user)
        refused = inter.response.send_message.call_args or inter.followup.send.call_args
        if refused is not None:
            return refused.kwargs["ephemeral"] and text_of(refused.kwargs["view"].children[0])
        return list(shown)

    await db.save_settings(GUILD_ID, {"count_bots": False})
    answer = await asked(555)
    check("Bots don't have stats." in str(answer), f"a bot has no stats where bots aren't counted ({answer})")
    await db.save_settings(GUILD_ID, {"count_bots": True})
    answer = await asked(555)
    check(answer == [(555, (12, 3))], f"a counted bot's stats show where the server counts bots ({answer})")
    answer = await asked(999)
    check("Bots don't have stats." in str(answer), f"WordCounter itself never has stats ({answer})")


async def private_reasons():
    """Every lookup that answers privately because of command channels says why: none throws the reason away, and the shared helper sends it."""
    import re
    from cogs.utils.components import explain_private

    for path in ("cogs/count.py", "cogs/counter.py", "cogs/counter_cmds.py", "cogs/keyword.py"):
        source = open(path, encoding="utf-8").read()
        callers = re.findall(r"(\w+), (\w+) = await (?:reply|lookup\.answer)_privately", source)
        dropped = [why for _, why in callers if why == "_"]
        check(
            callers and not dropped and all(source.count(why) >= 2 for _, why in callers),
            f"{path}: every reply_privately reason is shown ({len(callers)} callers)",
        )
    inter = interaction()
    await inter.response.defer()
    await explain_private(inter, "Answered privately: this server keeps WordCounter's public answers in <#9>.")
    sent = inter.followup.send.call_args.kwargs
    check(
        sent.get("ephemeral") is True and "<#9>" in text_of(sent["view"].children[0]),
        "the reason goes privately to the person who asked",
    )
    quiet = interaction()
    await explain_private(quiet, "")
    check(not quiet.followup.send.called, "and nothing is sent without one")


def dates():
    """Typed dates: a start in the future says so, week forms aren't dates, one-digit months and days are."""
    from datetime import date, datetime
    from cogs.utils import lookup as L

    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    try:
        L.window("all", now=now, start=date(2027, 1, 1))
        check(False, "a start date in the future is refused")
    except ValueError as error:
        check("is in the future" in str(error), f"a start date in the future says so ({error})")
    for typed, wanted in (
        ("2026-12-08", date(2026, 12, 8)),
        ("2026/1/5", date(2026, 1, 5)),
        ("2026.03.09", date(2026, 3, 9)),
    ):
        check(L.parse_day(typed) == wanted, f"{typed} is a date")
    for typed in ("2026W501", "20261208", "2026-13-01", "2026-02-30", "yesterday"):
        try:
            L.parse_day(typed)
            check(False, f"{typed} is refused")
        except ValueError as error:
            check("isn't a date" in str(error), f"{typed} is refused with how to write a date")


async def web_rechecks():
    """Every handler of the website's rule pages refuses a person without Manage Server by itself, even if the guard before it let them through."""
    os.environ.setdefault("API_TOKEN", "test-bot-token")
    from web import rules_pages as W

    handlers = [route.handler for route in W.routes]
    refused = 0
    with (
        patch.object(W, "member_access", AsyncMock(return_value=(SimpleNamespace(id=GUILD_ID), None, False))),
        patch.object(W, "manager_only", lambda request: "refused"),
    ):
        for handler in handlers:
            refused += (
                await handler(SimpleNamespace(match_info={"guild_id": str(GUILD_ID), "page": "counted"})) == "refused"
            )
    check(
        len(handlers) == 8 and refused == 8,
        f"all {len(handlers)} rule page handlers recheck Manage Server ({refused} refused)",
    )


def long_keywords():
    """A keyword longer than an autocomplete value can hold is still found from its suggestion, also when two keywords start the same."""
    from cogs.utils import lookup as L

    long_one = "a" * 150
    rules = R.ServerRules(R.GuildRules(), (R.KeywordRule(long_one), R.KeywordRule("bruh")))
    check(
        C.resolve_metric(rules, C.keyword_choice(long_one).value) == L.KEYWORD_PREFIX + long_one,
        "a 150-character keyword picked from the suggestions is found",
    )
    twins = R.ServerRules(R.GuildRules(), (R.KeywordRule(long_one), R.KeywordRule(long_one + "b")))
    check(
        C.resolve_metric(twins, C.keyword_choice(long_one + "b").value) == L.KEYWORD_PREFIX + long_one + "b",
        "and isn't taken for another that starts the same",
    )
    check(
        C.resolve_metric(rules, "kw:bruh") == "kw:bruh" and C.resolve_metric(rules, "BRUH") == "kw:bruh",
        "short keywords resolve as before",
    )


def labels(menu):
    found = {}

    def walk(item):
        label = getattr(item, "label", None) or getattr(item, "placeholder", None)
        if label:
            found[label] = item
        for child in getattr(item, "children", []):
            walk(child)

    for top in menu.children:
        walk(top)
    return found


async def keyword_picker_pages():
    """/settings can open the rule of every keyword, past the first 25 and over 100 characters, a page at a time."""
    from cogs.counter_cmds import SettingsMenuView
    from cogs.utils.components import TEXT_BUDGET

    db, _ = make_db()
    long_one = "z" * 150
    await db.add_keywords(GUILD_ID, [f"word{n:02d}" for n in range(60)] + [long_one])
    guild = SimpleNamespace(id=GUILD_ID, name="G", icon=None, get_channel=lambda cid: None, roles=[], text_channels=[])
    menu = Shown(SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild, 1))
    await menu.load_state()
    menu.active_tab = "keywords"
    menu.build_ui()
    found = labels(menu)
    check(
        "Keywords 1–25 of 61" in found and found["Previous keywords"].disabled and not found["Next keywords"].disabled,
        "61 keywords: the first page of 25, with Next",
    )
    await found["Next keywords"].callback(interaction())
    await found_next(menu, "Keywords 26–50 of 61", "word25")
    found = labels(menu)
    await found["Next keywords"].callback(interaction())
    found = labels(menu)
    options = [o.value for o in found["Change how a keyword is counted"].options]
    check(
        "Keywords 51–61 of 61" in found and found["Next keywords"].disabled and options[-1] == long_one[:100],
        "the last page holds the long keyword, cut to 100 characters",
    )
    remove = [o.value for o in found["Remove keywords"].options]
    check(
        remove == [f"word{n:02d}" for n in range(50, 60)] + [long_one[:100]],
        "the remove select shows the same page, with the long keyword",
    )
    pick = interaction()
    pick.data = {"values": [long_one[:100]]}
    await found["Change how a keyword is counted"].callback(pick)
    check(
        menu.active_tab == "keyword" and menu.keyword_name == long_one,
        "picking the cut value opens the 150-character keyword's rule",
    )
    top = menu.children[0]
    count = sum(1 for _ in _walk(top))
    check(count <= 40 and len(text_of(top)) <= TEXT_BUDGET, f"the long keyword's page fits ({count} components)")


def _walk(item):
    yield item
    for child in getattr(item, "children", []):
        yield from _walk(child)


async def found_next(menu, label, first):
    found = labels(menu)
    options = [o.value for o in found["Change how a keyword is counted"].options]
    check(label in found and options[0] == first and len(options) == 25, f"Next shows {label}")
    menu.active_tab = "keywords"
    menu.build_ui()


def help_time_frames():
    """/help's /count page names only time frames /count has."""
    source = open("cogs/help.py", encoding="utf-8").read()
    check(
        "this week" not in source and "the last 7 or 30 days" in source,
        '/help offers the time frames /count has (no "this week")',
    )


async def edits_and_deletes():
    """The live counter's edits and deletes: a delete takes a message's counts out, not when the server stops following deletes, and an edit of a message older than a counting change leaves it alone."""
    from datetime import datetime, timedelta
    from cogs import counter as CT
    from cogs.utils import config as CFG

    db, conn = make_db()
    await db.enable_whole_server(GUILD_ID)
    counter = CT.Counter.__new__(CT.Counter)
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    counter.alerts = SimpleNamespace(heard=lambda *a: None)
    counter.counted_as, counter.left_out, counter.zones, counter.turns = {}, {}, {}, {}
    guild = SimpleNamespace(id=GUILD_ID)
    sent = [0]

    def message(content):
        sent[0] += 1
        # Sent now, after tracking began, a millisecond apart so each has its own id.
        when = datetime.now(UTC) + timedelta(milliseconds=sent[0])
        return SimpleNamespace(
            id=discord.utils.time_snowflake(when),
            created_at=when,
            guild=guild,
            channel=SimpleNamespace(id=5),
            content=content,
            attachments=[],
            stickers=[],
            webhook_id=None,
            is_system=lambda: False,
            author=SimpleNamespace(id=7, bot=False, roles=[]),
        )

    def words():
        return conn.execute("SELECT COALESCE(SUM(count), 0) FROM server WHERE guild_id = ?", (GUILD_ID,)).fetchone()[0]

    with (
        patch.object(CT, "place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)),
        patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", 0, create=True),
    ):
        first = message("one two three")
        await counter.on_message(first)
        check(words() == 3, "a message is counted")
        await counter.on_message_delete(first)
        check(words() == 0, "deleting it takes its words out")
        second = message("four five")
        await counter.on_message(second)
        await db.save_settings(GUILD_ID, {"follow_deletes": False})
        await counter.on_message_delete(second)
        check(words() == 2, "with Follow deletes off, a delete keeps the counts")
        await db.save_settings(GUILD_ID, {"follow_deletes": True})
        third = message("six seven eight")
        await counter.on_message(third)
        await asyncio.sleep(0.05)
        await db.save_settings(GUILD_ID, {"words_skip_links": True})
        edited = SimpleNamespace(**{**vars(third), "content": "six"})
        await counter.on_message_edit(third, edited)
        check(words() == 5, "an edit of a message from before a counting change leaves its counts alone")
        await asyncio.sleep(0.05)
        fresh = message("alpha beta")
        await counter.on_message(fresh)
        await counter.on_message_edit(fresh, SimpleNamespace(**{**vars(fresh), "content": "alpha beta gamma"}))
        check(words() == 8, "an edit of a message from after it still changes its counts")


async def prefix_edits():
    """An edit that adds or removes a command prefix the server ignores leaves every counter table as if the message had been sent that way: the message counts of the member, channel, month, day and hour change with its words."""
    from datetime import datetime, timedelta
    from cogs import counter as CT
    from cogs.utils import config as CFG
    from cogs.utils import database as D

    when = datetime.now(UTC)
    set_up = discord.utils.time_snowflake(when - timedelta(seconds=1))

    async def tables_after(flush_seconds, *steps):
        """Runs (event, text, text after an edit) steps on one message and returns every row left in the counter tables. Another member's message in the same hour stays counted throughout."""
        db, conn = make_db()
        # Every run sends its message at the same moment, so all of them count it in the same hour, and the server was set up before it.
        with patch.object(D, "now_snowflake", lambda: set_up):
            await db.enable_whole_server(GUILD_ID)
            await db.add_keywords(GUILD_ID, ["bruh"])
            await db.save_settings(GUILD_ID, {"ignore_prefixes": "!"})
        counter = CT.Counter.__new__(CT.Counter)
        counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
        counter.alerts = SimpleNamespace(heard=lambda *a: None)
        counter.counted_as, counter.left_out, counter.zones, counter.turns = {}, {}, {}, {}

        def message(content, author=7, after=0):
            sent = when + timedelta(milliseconds=after)
            return SimpleNamespace(
                id=discord.utils.time_snowflake(sent),
                created_at=when,
                guild=SimpleNamespace(id=GUILD_ID),
                channel=SimpleNamespace(id=5),
                content=content,
                attachments=[],
                stickers=[],
                webhook_id=None,
                is_system=lambda: False,
                author=SimpleNamespace(id=author, bot=False, roles=[]),
            )

        with (
            patch.object(CT, "place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)),
            patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", flush_seconds, create=True),
        ):
            await counter.on_message(message("someone else here", author=8, after=1))
            for event, text, *edited in steps:
                if event == "edit":
                    await counter.on_message_edit(message(text), message(edited[0]))
                else:
                    await getattr(counter, event)(message(text))
            await db.flush_activity()
        kept = {}
        # The swear jar's tables aren't made here, and the counter never writes them.
        made = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in sorted(made & {*D.COUNT_TABLES, D.MONTHLY_TABLE}):
            found = sorted(tuple(row) for row in conn.execute(f"SELECT * FROM `{table}`"))
            if found:
                kept[table] = found
        if db._flusher is not None:
            db._flusher.cancel()
        return kept

    plain, command = "hello bruh world", "!hello bruh world"
    for flush_seconds, label in ((0, "written at once"), (5, "waiting in memory")):
        counted = await tables_after(flush_seconds, ("on_message", plain))
        nothing = await tables_after(flush_seconds)
        check(
            {"message_user", "message_channels", "hourly_counts", D.MONTHLY_TABLE} <= counted.keys()
            and counted != nothing,
            f"a counted message is in every message table ({label}, {sorted(counted)})",
        )
        for what, steps, expected in (
            ("taking the prefix off counts the message", (("on_message", command), ("edit", command, plain)), counted),
            ("adding the prefix takes the message out", (("on_message", plain), ("edit", plain, command)), nothing),
            (
                "deleting it after the prefix was taken off leaves the other member's counts",
                (("on_message", command), ("edit", command, plain), ("on_message_delete", plain)),
                nothing,
            ),
            (
                "deleting it after the prefix was added leaves no message behind",
                (("on_message", plain), ("edit", plain, command), ("on_message_delete", command)),
                nothing,
            ),
            (
                "an edit of the words alone leaves the message count",
                (("on_message", "bruh"), ("edit", "bruh", plain)),
                counted,
            ),
        ):
            found = await tables_after(flush_seconds, *steps)
            wrong = {
                table: (found.get(table), expected.get(table))
                for table in found.keys() | expected.keys()
                if found.get(table) != expected.get(table)
            }
            check(not wrong, f"{what} ({label}, wrong (found, expected): {wrong})")


async def unfollowed_edits():
    """In a server that follows deletes but not edits, deleting an edited message takes out what it counted for when it was sent, never the counts of its new text."""
    from datetime import datetime, timedelta
    from cogs import counter as CT
    from cogs.utils import config as CFG

    async def left(*steps, followed_later=False):
        """Another message of the member's is counted (2 words), then one message goes through the texts in `steps` and is deleted. Returns the member's (words, messages, "bruh"s)."""
        db, conn = make_db()
        await db.enable_whole_server(GUILD_ID)
        await db.add_keywords(GUILD_ID, ["bruh"])
        await db.save_settings(GUILD_ID, {"ignore_prefixes": "!", "follow_edits": False})
        bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999), tree=SimpleNamespace(add_command=lambda _: None))
        counter = CT.Counter(bot)
        # Sent just after the settings above were saved, and before edits are followed again.
        await asyncio.sleep(0.003)
        when = datetime.now(UTC)
        await asyncio.sleep(0.003)

        def message(content, after=0):
            return SimpleNamespace(
                id=discord.utils.time_snowflake(when + timedelta(milliseconds=after)),
                created_at=when,
                guild=SimpleNamespace(id=GUILD_ID),
                channel=SimpleNamespace(id=5),
                content=content,
                attachments=[],
                stickers=[],
                webhook_id=None,
                is_system=lambda: False,
                author=SimpleNamespace(id=7, bot=False, roles=[]),
            )

        def total(table, column="count"):
            return conn.execute(f"SELECT COALESCE(SUM({column}), 0) FROM {table}").fetchone()[0]

        with (
            patch.object(CT, "place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)),
            patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", 0, create=True),
        ):
            await counter.on_message(message("stays bruh", after=1))
            await counter.on_message(message(steps[0]))
            for index, (old, new) in enumerate(zip(steps, steps[1:])):
                if followed_later and index == len(steps) - 2:
                    await db.save_settings(GUILD_ID, {"follow_edits": True})
                await counter.on_message_edit(message(old), message(new))
            await counter.on_message_delete(message(steps[-1]))
        return (total("server"), total("message_user", "messages"), total("keyword_user")), len(counter.counted_as)

    for what, steps in (
        ("an ignored command edited into a message", ("!hi bruh all", "hi bruh all")),
        ("a message edited into an ignored command", ("hi bruh all", "!hi bruh all")),
        ("a message edited twice", ("one", "one two bruh", "bruh bruh bruh bruh")),
    ):
        for later in (False, True):
            found = await left(*steps, followed_later=later)
            check(
                found == ((2, 1, 1), 0),
                f"{what}, then deleted, leaves the member's other message{', also when edits are followed by the last one' if later else ''} ({found})",
            )

    with patch.object(CT, "MAX_COUNTED_AS", 3), patch.object(CT.Counter, "_stats", lambda *_: "stats"):
        rules = SimpleNamespace(settings=SimpleNamespace(follow_edits=False, follow_deletes=True))
        bot = SimpleNamespace(
            tree=SimpleNamespace(add_command=lambda _: None), db=SimpleNamespace(counting_since=lambda: 0)
        )
        counter = CT.Counter(bot)
        with patch.object(counter, "_context", AsyncMock(return_value=(rules, None))):
            for number in range(5):
                texts = (SimpleNamespace(id=number, content=text, attachments=[], stickers=[]) for text in "ab")
                await counter.on_message_edit(*texts)
        check(list(counter.counted_as) == [2, 3, 4], f"only the newest are kept ({list(counter.counted_as)})")


async def manager_rechecks():
    """Track a Word and the settings modals refuse someone without Manage Server, even once opened."""
    from cogs.utils import settings_pages as P

    plain = SimpleNamespace(is_timed_out=lambda: False, guild_permissions=SimpleNamespace(manage_guild=False), id=3)

    def member_inter():
        inter = interaction()
        inter.user = plain
        inter.response.send_message = AsyncMock()
        inter.response.send_modal = AsyncMock()
        return inter

    menus = C.Menus.__new__(C.Menus)
    menus.cog = SimpleNamespace(bot=SimpleNamespace(db=None))
    inter = member_inter()
    await menus.track_word_callback(inter, SimpleNamespace(content="hello there"))
    view = inter.response.send_message.call_args.kwargs.get("view")
    check(
        inter.response.send_message.call_args.kwargs.get("ephemeral") and not isinstance(view, C.TrackWordView),
        "Track a Word refuses a member without Manage Server",
    )
    took = []

    async def took_value(_, text):
        took.append(text)

    modal = P.TextModal("T", "L", "", "", took_value)
    inter = member_inter()
    if await modal.interaction_check(inter):
        await modal.on_submit(inter)
    check(
        not took and inter.response.send_message.called,
        "a settings text box refuses a member who lost Manage Server while it was open",
    )


async def alert_cooldown():
    """A keyword set to reply every time waits out its cooldown between replies."""
    from cogs.utils.alerts import KeywordAlerts

    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    rule = R.replace((await db.get_rules(GUILD_ID)).keyword("bruh"), alert_mode="every", alert_cooldown=60)
    alerts = KeywordAlerts(SimpleNamespace(db=db))
    channel = SimpleNamespace(
        id=5, send=AsyncMock(), permissions_for=lambda me: discord.Permissions(view_channel=True, send_messages=True)
    )
    guild = SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(id=999), get_channel_or_thread=lambda cid: channel)
    message = SimpleNamespace(
        id=1, guild=guild, channel=channel, author=SimpleNamespace(mention="<@7>"), add_reaction=AsyncMock()
    )
    for _ in range(3):
        await alerts._alert(message, rule, 1)
    check(channel.send.await_count == 1, f"three hits inside the cooldown give one reply ({channel.send.await_count})")
    alerts.last_reply[(GUILD_ID, "bruh")] -= 61
    await alerts._alert(message, rule, 1)
    check(channel.send.await_count == 2, "and the next one after it replies again")


async def daily_pruning():
    """prune_daily deletes the days older than it keeps and nothing newer."""
    db, conn = make_db()
    conn.executemany(
        "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (1, 1, 1, ?, 'words', 5)",
        [(20260101,), (20260601,), (20261201,)],
    )
    conn.executemany(
        "INSERT INTO daily_keywords (guild_id, user_id, channel_id, keyword, day, count) VALUES (1, 1, 1, 'bruh', ?, 5)",
        [(20260101,), (20261201,)],
    )
    removed = await db.prune_daily(20260815, batch=1)
    days = [row[0] for row in conn.execute("SELECT day FROM daily_counts ORDER BY day")] + [
        row[0] for row in conn.execute("SELECT day FROM daily_keywords")
    ]
    check(
        removed == 3 and days == [20261201, 20261201],
        f"old days are pruned in batches and recent ones kept ({removed}, {days})",
    )


async def scoped_forgetting():
    """A write to one server's settings makes the layer forget only that server's kept rules (the test helper now does what MySQL's session does)."""
    db, _ = make_db()
    await db.get_rules(2)
    kept_before = 2 in db._rules_kept
    await db.save_settings(GUILD_ID, {"show_global": True})
    check(
        kept_before and 2 in db._rules_kept and GUILD_ID not in db._rules_kept,
        "saving one server's settings forgets that server's kept rules only",
    )
    check((await db.get_rules(GUILD_ID)).settings.show_global, "and its next read sees the change")


async def daily_floor_after_time_zone_change():
    """An edit or a delete of a message whose time zone is no longer kept (`Counter.zones`) goes by the server's own, so after a time zone change it can take the counts off the neighbouring day. Such a decrement stops at zero and empties the row, and never leaves a day below zero."""
    from datetime import datetime, timedelta
    from cogs import counter as CT
    from cogs.utils import config as CFG
    from cogs.utils import database as D

    for table in D.DAILY_TABLES:
        update, prune = D._decrement_sql(table)
        check(
            "SET count = GREATEST(0, count - ?)" in update and prune.endswith("AND count <= 0"),
            f"{table}: a decrement is floored at zero and an emptied row deleted",
        )
    db, conn = make_db()
    await db.enable_whole_server(GUILD_ID)
    await db.add_keywords(GUILD_ID, ["bruh"])
    counter = CT.Counter.__new__(CT.Counter)
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    counter.alerts = SimpleNamespace(heard=lambda *a: None)
    counter.counted_as, counter.left_out, counter.zones, counter.turns = {}, {}, {}, {}
    sent = [0]
    now = datetime.now(UTC)
    minutes = now.hour * 60 + now.minute
    # A time zone a few minutes past the day's edge, so the same moment falls on the day before (or after), within the setting's -720 to 840 minutes.
    shift = -(minutes + 5) if minutes <= 715 else 1440 - minutes + 5

    def message(content):
        sent[0] += 1
        when = datetime.now(UTC) + timedelta(milliseconds=sent[0])
        return SimpleNamespace(
            id=discord.utils.time_snowflake(when),
            created_at=when,
            guild=SimpleNamespace(id=GUILD_ID),
            channel=SimpleNamespace(id=5),
            content=content,
            attachments=[],
            stickers=[],
            webhook_id=None,
            is_system=lambda: False,
            author=SimpleNamespace(id=7, bot=False, roles=[]),
        )

    def day_rows(table):
        column = "metric" if table == "daily_counts" else "keyword"
        return {
            (day, name): count
            for day, name, count in conn.execute(
                f"SELECT day, {column}, count FROM {table} WHERE guild_id = ?", (GUILD_ID,)
            ).fetchall()
        }

    await asyncio.sleep(0.01)
    home, shifted = R.day_number(now, 0), R.day_number(now, shift)
    check(home != shifted, f"the shifted time zone puts this moment on another day ({home} and {shifted})")
    with (
        patch.object(CT, "place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)),
        patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", 0, create=True),
    ):
        first = message("one two bruh")
        await counter.on_message(first)
        await db.save_settings(GUILD_ID, {"utc_offset": shift})
        check(
            (await db.get_rules(GUILD_ID)).settings.rules_at < first.id,
            "a time zone change doesn't stop edits and deletes of older messages",
        )
        await counter.on_message(message("x"))
        counter.zones.clear()
        await counter.on_message_delete(first)
        counts = day_rows("daily_counts")
        check(
            counts.get((home, "words")) == 3
            and (shifted, "words") not in counts
            and (shifted, "messages") not in counts,
            f"deleting the older message takes 3 words off the shifted day, which had 1: it stops at zero and the row goes ({counts})",
        )
        third = message("a b c d e bruh bruh")
        await counter.on_message(third)
        await db.save_settings(GUILD_ID, {"utc_offset": 0})
        counter.zones.clear()
        await counter.on_message_edit(third, SimpleNamespace(**{**vars(third), "content": "a"}))
        counts, keywords = day_rows("daily_counts"), day_rows("daily_keywords")
        check(
            (home, "words") not in counts and (home, "bruh") not in keywords,
            f"an edit taking 6 words and 2 keywords off a day with 3 and 1 empties those rows ({counts}, {keywords})",
        )
        negatives = [
            row for table in D.DAILY_TABLES for row in conn.execute(f"SELECT * FROM {table} WHERE count < 0").fetchall()
        ]
        check(not negatives, f"no day is ever below zero ({negatives})")
        check(
            conn.execute("SELECT count FROM server WHERE guild_id = ? AND user_id = 7", (GUILD_ID,)).fetchone()[0] == 2,
            "the all-time count stays exact (1 + 1 left)",
        )


async def main():
    db, _ = make_db()
    await message_stats(db)
    await concurrent_saves()
    await alert_totals()
    await alert_bursts()
    await keyword_adds()
    await own_messages()
    await bot_stats()
    await private_reasons()
    dates()
    await web_rechecks()
    long_keywords()
    await keyword_picker_pages()
    help_time_frames()
    await edits_and_deletes()
    await prefix_edits()
    await unfollowed_edits()
    await manager_rechecks()
    await alert_cooldown()
    await daily_pruning()
    await scoped_forgetting()
    await daily_floor_after_time_zone_change()
    print(f"wc_review_fixes_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
