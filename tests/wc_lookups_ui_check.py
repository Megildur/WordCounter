"""The lookups as people use them: /count, /leaderboard, /keyword list, Keyword Counts, Message Stats, Track a Word and the update note, run by a member of a server that discord.py's own ConnectionState built, over real counts on SQLite, with every press sent through discord.py's own view store.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_lookups_ui_check.py
"""

import asyncio
import itertools
import os
import sys
import time
import traceback
import types
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest import mock
from unittest.mock import AsyncMock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from hidden_channels import (  # noqa: E402
    ADMIN_ROLE,
    GUILD,
    channel_payload,
    member_payload,
    overwrite,
    server,
    thread_in,
)
from live_message import Message, http_error, words  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

from cogs import count as C  # noqa: E402
from cogs.counter_cmds import Counter_Cmds, SettingsMenuView  # noqa: E402
from cogs.keyword import Keyword  # noqa: E402
from cogs.utils import cards, components, discord_shims  # noqa: E402
from cogs.utils import rules as R  # noqa: E402

FAILS = []
LOBBY, GAMES, STAFF, STAFF_CHAT, CHAT, TWIN = 10, 11, 12, 13, 20, 14
ADA, BOSS, CYD, DEE = 1, 2, 3, 4
VIEW = discord.Permissions(view_channel=True).value
STAFF_ONLY = (overwrite(GUILD, deny=VIEW),)


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class World:
    """A server with its counts: #lobby and #games in the category Chat, open to everyone, and #staff and #staff-chat, which only administrators see. Boss is one and Ada, Cyd and Dee aren't."""

    def __init__(self, *, lobby=(), staff=STAFF_ONLY):
        self.client, self.state, self.guild = server(
            [
                channel_payload("category", CHAT, name="Chat"),
                channel_payload("text", LOBBY, name="lobby", parent_id=str(CHAT), overwrites=lobby),
                channel_payload("text", GAMES, name="games", parent_id=str(CHAT)),
                channel_payload("text", STAFF, name="staff", overwrites=staff),
                channel_payload("text", STAFF_CHAT, name="staff-chat", overwrites=staff),
            ],
            everyone=VIEW,
            members=[
                member_payload(ADA, name="Ada"),
                member_payload(BOSS, ADMIN_ROLE, name="Boss"),
                member_payload(CYD, name="Cyd"),
                member_payload(DEE, name="Dee"),
            ],
        )
        self.guild._add_thread(thread_in(self.guild, LOBBY))
        self.db, self.conn = make_db()
        self.client.db = self.db
        self.client.fetch_user = AsyncMock(side_effect=lambda uid: types.SimpleNamespace(display_name=f"Gone {uid}"))
        self.ids = itertools.count(9000)
        self.cog = types.SimpleNamespace(bot=self.client)

    async def track(self, *keywords, **settings):
        await self.db.enable_whole_server(GUILD)
        if keywords:
            await self.db.add_keywords(GUILD, list(keywords))
        if settings:
            await self.db.save_settings(GUILD, settings)

    async def said(self, user_id, channel_id, words=0, *, keywords=None, messages=1):
        when = datetime.now(UTC)
        await self.db.apply_activity(
            GUILD,
            user_id,
            channel_id,
            when.year,
            when.month,
            words=words,
            messages=messages,
            keywords=keywords,
            day=R.day_number(when, 0),
        )

    async def ask(self, run, who=ADA, where=LOBBY):
        """Runs a command as `who` in `where`, and returns what came of it."""
        asked = Asked(self, who, where)
        await run(asked)
        return asked

    async def count(self, who=ADA, where=LOBBY, what="words", **options):
        if isinstance(options.get("channel"), int):
            options["channel"] = self.guild.get_channel_or_thread(options["channel"])
        return await self.ask(lambda asked: C.Count.count.callback(self.cog, asked, what, **options), who, where)

    async def leaderboard(self, who=ADA, where=LOBBY, **options):
        if isinstance(options.get("channel"), int):
            options["channel"] = self.guild.get_channel_or_thread(options["channel"])
        return await self.ask(lambda asked: Counter_Cmds.leaderboard.callback(self.cog, asked, **options), who, where)

    async def keyword_counts(self, who=ADA, where=LOBBY, about=ADA):
        member, menus = self.guild.get_member(about), types.SimpleNamespace(cog=self.cog)
        return await self.ask(lambda asked: C.Menus.keyword_counts_callback(menus, asked, member), who, where)


class Asked:
    """One use of a command: what it was answered (`answers`: the words, and whether only the member sees them) and the message with buttons it left (`on`)."""

    type = discord.InteractionType.application_command
    # A paginator asks whether it was given an interaction or a channel.
    __class__ = discord.Interaction

    def __init__(self, world, who, where):
        self.world, self.client, self.guild, self.guild_id = world, world.client, world.guild, GUILD
        self.user = world.guild.get_member(who)
        self.channel = world.guild.get_channel_or_thread(where)
        self.channel_id = where
        self.app_permissions = discord.Permissions.all()
        self.permissions = discord.Permissions.none()
        self.extras, self.data, self.command = {}, {}, None
        self.answers, self.on, self.deferred, self.loading = [], None, None, False
        self.response = types.SimpleNamespace(
            is_done=lambda: self.deferred is not None or bool(self.answers),
            defer=self._defer,
            send_message=self._respond,
        )
        self.followup = types.SimpleNamespace(send=self._follow_up)

    @property
    def text(self):
        return "\n".join(said for said, _ in self.answers)

    @property
    def private(self):
        """Whether nobody else saw any of it."""
        return all(private for _, private in self.answers)

    async def _defer(self, *, ephemeral=False, thinking=False):
        self.deferred, self.loading = ephemeral, True

    async def _respond(self, **what):
        return types.SimpleNamespace(resource=await self._answer(**what))

    async def _follow_up(self, *, view, ephemeral=False, wait=False, **more):
        # The first follow-up fills the "thinking" message, so it is seen by whoever sees that.
        if self.loading:
            ephemeral, self.loading = self.deferred, False
        return await self._answer(view=view, ephemeral=ephemeral, **more)

    async def _answer(self, *, view, ephemeral=False, **more):
        message = Message(self.world.state, view, user=self.user, client=self.client, message_id=next(self.world.ids))
        message.channel = self.channel
        message.sent_with.append(more)
        self.answers.append((words(view), ephemeral))
        if self.on is None and view.is_dispatchable():
            self.on = message
        return types.SimpleNamespace(id=message.id, edit=lambda *, view, **kwargs: message.edit(view, kwargs))

    async def delete_original_response(self):
        self.loading = False

    async def original_response(self):
        flags = types.SimpleNamespace(loading=self.loading, ephemeral=bool(self.deferred))
        return types.SimpleNamespace(id=self.on.id if self.on else 1, flags=flags)

    async def edit_original_response(self, *, view, **kwargs):
        await self.on.edit(view, kwargs)

    async def press(self, label, **how):
        """Presses a button on the message and waits until that is done."""
        press = self.on.press(label, **how)
        await press.done()
        return press

    def menu(self, placeholder):
        """The menu with these words on the message."""
        return next(
            item
            for item in self.on.on_screen.walk_children()
            if isinstance(item, discord.ui.Select) and item.placeholder == placeholder
        )

    async def pick(self, placeholder, *values, **how):
        """Picks from a menu on the message and waits until that is done."""
        return await self.press("", custom_id=self.menu(placeholder).custom_id, values=values, **how)


def shown(asked):
    """The words on the message now."""
    return words(asked.on.on_screen)


def labels(asked):
    """The words on the message's buttons now."""
    return [label for label, _, _ in asked.on.drawn]


async def private_channels():
    """WC-C11-01: a channel only some can see is never answered about in front of everyone."""
    world = World()
    await world.track("bruh")
    await world.said(BOSS, STAFF, 700)
    await world.said(ADA, LOBBY, 30)
    kept = "not everyone in this server can see that channel"
    for private in (None, False):
        asked = await world.count(BOSS, channel=STAFF, private=private)
        check(asked.private and "700" in asked.text, f"/count about a staff channel answers privately ({private})")
        check(kept in asked.text, f"and says why ({asked.text!r})")
        asked = await world.leaderboard(BOSS, channel=STAFF, private=private)
        check(asked.private and "700" in asked.text, f"so does /leaderboard ({private})")
        check(kept in asked.text, "and it says why too")
    asked = await world.count(BOSS, channel=STAFF, private=True)
    check(asked.private and kept not in asked.text, "somebody who asked for a private answer isn't told why it is one")
    asked = await world.count(BOSS, where=STAFF, channel=STAFF)
    check(not asked.private and kept not in asked.text, "in the staff channel itself the answer is public")
    asked = await world.count(BOSS, where=STAFF, channel=STAFF_CHAT)
    check(not asked.private, "and in one the same people see")
    asked = await world.count(BOSS, where=LOBBY, channel=GAMES)
    check(not asked.private and kept not in asked.text, "a channel everyone sees is answered about in public")
    asked = await world.count(ADA, channel=LOBBY + 1000)
    check(not asked.private, "so is a thread in one")

    # The channel closes to most people while a public answer about it is up.
    for ask in (world.count, world.leaderboard):
        asked = await ask(BOSS, where=GAMES, channel=LOBBY)
        before = shown(asked)
        world.guild.get_channel(LOBBY)._overwrites = list(world.guild.get_channel(STAFF)._overwrites)
        await world.said(ADA, LOBBY, 5)
        press = await (asked.pick("Show", "members") if ask == world.count else asked.press("Messages"))
        check(
            shown(asked) == before and any("can see that channel" in told for told in press.told),
            f"a public {ask.__name__} answer stops once its channel isn't open to everyone ({press.told})",
        )
        world.guild.get_channel(LOBBY)._overwrites = []


async def bypasses():
    """WC-C11-02: tracking that is off, a database that doesn't answer and a server that isn't in memory never lead to an answer the server doesn't allow."""
    world = World()
    await world.track("bruh")
    await world.said(ADA, LOBBY, 420)
    await world.db.disable_server_tracking(GUILD)
    asked = await world.count(scope="global")
    check("420" in asked.text, "global numbers are there while tracking is off here")
    for label in ("Whole server", "This channel"):
        before = shown(asked)
        press = await asked.press(label)
        check(
            shown(asked) == before and any("Tracking is off" in told for told in press.told),
            f"but {label} on that answer says that tracking is off ({press.told}, {shown(asked)!r})",
        )
    await world.track()
    press = await asked.press("Whole server")
    check("in the whole server" in shown(asked) and not press.told, "and opens once it is on")

    world = World()
    await world.track("bruh", private_replies=True)
    reads = []

    async def failing(guild_id, read=world.db.get_rules):
        reads.append(guild_id)
        if len(reads) == 1:
            raise ConnectionError("the database is away")
        return await read(guild_id)

    for what in ("bruh", "words"):
        reads.clear()
        asked = Asked(world, ADA, LOBBY)
        came = None
        with mock.patch.object(world.db, "get_rules", failing):
            try:
                await C.Count.count.callback(world.cog, asked, what)
            except ConnectionError as error:
                came = error
        check(
            came is not None and not asked.answers and asked.deferred is None,
            f"/count {what} without the server's rules is an outage, not an answer ({asked.answers}, {asked.deferred})",
        )

    async def hanging(guild_id):
        await asyncio.sleep(30)

    asked, came, began = Asked(world, ADA, LOBBY), None, time.monotonic()
    with mock.patch.object(world.db, "get_rules", hanging), mock.patch.object(components, "RULES_WAIT", 0.05):
        try:
            await asyncio.wait_for(C.Count.count.callback(world.cog, asked, "words"), 2)
        except Exception as error:
            came = error
        check(
            isinstance(came, TimeoutError) and time.monotonic() - began < 1.5 and not asked.response.is_done(),
            "a database that doesn't answer is given up on while the command can still be answered",
        )
    asked = await world.count()
    check(asked.private and "words" in asked.text, "with the rules read, the private answers setting holds")

    asked = Asked(world, ADA, LOBBY)
    asked.guild = None
    await Keyword.keyword_list.callback(world.cog, asked)
    check(
        asked.private and "bruh" not in asked.text and "only works in a server" in asked.text,
        f"/keyword list says nothing of a server that isn't in memory ({asked.answers})",
    )


async def raw_text():
    """WC-C11-03: what a server typed (a keyword, a reaction, a category's name) shows as it was typed, never as a link or as bold text."""
    world = World()
    link = "[Click](https://evil.test)"
    await world.track(link, "a*b*c")
    world.guild.get_channel(CHAT).name = f"General {link} @everyone"
    await world.said(ADA, LOBBY, 3, keywords={link: 2, "a*b*c": 1})
    for keyword in (link, "a*b*c"):
        asked = await world.count(what=keyword)
        check(f"### `{keyword}` · All time" in asked.text, f"/count shows a keyword as typed ({asked.text!r})")
    for asked in (await world.count(channel=CHAT), await world.leaderboard(channel=CHAT)):
        check(link not in asked.text and "General" in asked.text, f"and a category's name ({asked.text!r})")
    rule = (await world.db.get_rules(GUILD)).keyword(link)
    for reaction, ok in (("🔥", True), ("<:pepe:12345678901234567>", True), (link, False), ("**x**", False)):
        # A row an older version or somebody at the database wrote; a form refuses it.
        world.conn.execute("UPDATE keyword SET alert_reaction = ? WHERE keyword = ?", (reaction, link))
        world.conn.commit()
        world.db.forget_kept()
        rule = (await world.db.get_rules(GUILD)).keyword(link)
        asked = await world.ask(lambda asked: Keyword.keyword_list.callback(world.cog, asked))
        panel = discord.ui.Container()
        menu = SettingsMenuView(world.client, world.guild, BOSS)
        menu._keyword_alerts(panel, rule)
        for where, text in (("/keyword list", asked.text), ("/settings", words(panel))):
            check((reaction in text.replace(f"`{link}`", "")) == ok, f"{where} shows the reaction {reaction}: {ok}")


async def in_step():
    """WC-C11-05: whatever happens to a press on a /count or Keyword Counts answer, what it shows and what it goes by next stay the same thing."""
    world = World()
    await world.track("bruh")
    await world.said(ADA, LOBBY, 630, keywords={"bruh": 3})
    await world.said(ADA, GAMES, 750, keywords={"bruh": 47})
    lobby, everywhere = ("630", f"<#{LOBBY}>"), ("1,380", "the whole server")
    lobby_hits, all_hits = ("**3**", f"<#{LOBBY}>"), ("**50**", "this server")
    asks = (
        ("/count", world.count, "run", lobby, everywhere),
        ("Keyword Counts", world.keyword_counts, "keyword_leaders", lobby_hits, all_hits),
    )
    for name, ask, reads, here, server_wide in asks:

        def says(asked, wanted, other):
            text = shown(asked)
            return all(part in text for part in wanted) and not any(part in text for part in other)

        asked = await ask()
        started, real = asyncio.Event(), getattr(C.lookup, reads)

        async def slow_first(*args, started=started, read=real, **kwargs):
            first = not started.is_set()
            started.set()
            found = await read(*args, **kwargs)
            await asyncio.sleep(0.05 if first else 0)
            return found

        await asked.press("This channel")
        check(says(asked, here, server_wide), f"{name}: This channel shows it ({shown(asked)!r})")
        server_id = asked.on.id_of("Whole server")
        await asked.press("Whole server")
        with mock.patch.object(C.lookup, reads, slow_first):
            first = asked.on.press("This channel")
            await started.wait()
            asked.on.press(custom_id=server_id)
            await first.done()
        check(says(asked, server_wide, here), f"{name}: the later of two quick presses wins whole ({shown(asked)!r})")

        async def away(*args, **kwargs):
            raise ConnectionError("the database is away")

        with mock.patch.object(C.lookup, reads, away):
            await asked.press("This channel")
        check(says(asked, server_wide, here), f"{name}: a lookup that fails changes nothing on the screen")
        await asked.pick("Time frame", "30d")
        check(
            says(asked, server_wide, here) and "Last 30 days" in shown(asked),
            f"{name}: and the next press goes on from what is shown ({shown(asked)!r})",
        )

        asked.on.fail = http_error(500, 0)
        press = await asked.press("This channel")
        check(any("Couldn't change" in told for told in press.told), f"{name}: a refused edit is told ({press.told})")
        await asked.pick("Time frame", "all")
        check(says(asked, server_wide, here), f"{name}: and isn't what the next press goes by ({shown(asked)!r})")

        await asked.press("This channel", too_late=True)
        check(says(asked, here, server_wide), f"{name}: a press Discord gave up on still changes the message")

    for person in range(100, 125):
        await world.said(person, LOBBY, person)
    asked = await world.count(show="members")
    await asked.press("Next")
    asked.on.fail = http_error(500, 0)
    await asked.press("Next")
    await asked.press("Next")
    await asked.press("Previous")
    check("2/3" in labels(asked), f"a page that couldn't be shown isn't counted as turned ({labels(asked)})")
    later = asked.on.id_of("Next")
    asked.on.press(custom_id=later)
    last = asked.on.press(custom_id=later)
    await last.done()
    check("3/3" in labels(asked) and "Nobody" not in shown(asked), f"Next stops at the last page ({labels(asked)})")


async def who_it_is_about():
    """WC-C11-06: a /count answer says whose numbers it shows, names the members who left, and says who isn't in its ranking."""
    world = World()
    await world.track("bruh", show_global=True)
    await world.said(ADA, LOBBY, 20)
    await world.said(CYD, LOBBY, 400)
    ada = world.guild.get_member(ADA)
    asked = await world.count(member=ada, scope="global")
    check("420" in asked.text and "<@1>" not in asked.text, f"a global total isn't one member's ({asked.text!r})")
    await asked.press("Whole server")
    check("# 20\nwords in the whole server by <@1>" in shown(asked), "their total here is")
    await asked.press("Global")
    check("<@1>" not in shown(asked), f"and Global leaves their name out again ({shown(asked)!r})")
    gone = types.SimpleNamespace(id=700, mention="<@700>", display_name="Old *friend*")
    asked = await world.count(member=gone)
    check(
        "Old \\*friend\\*" in asked.text and "<@700>" not in asked.text, f"someone who left has a name ({asked.text!r})"
    )

    for person in range(100, 114):
        await world.said(person, LOBBY, person)
    asked = await world.count(show="members")
    text = shown(asked)
    check("Gone 113 (left)" in text and "<@113>" not in text, f"members who left are listed by name ({text!r})")
    check(f"<@{CYD}>" in text, "and the ones who are here by mention")
    await asked.press("Next")
    check("Gone 101 (left)" in shown(asked) and "<@101>" not in shown(asked), "on every page")
    check("aren't ranked" not in shown(asked), "with nothing said about who isn't there, since everybody is")
    await world.track(include_left=False)
    asked = await world.count(show="members")
    check(
        "Gone" not in asked.text and "aren't ranked" in asked.text and "1,911" in asked.text,
        f"a server that hides them is told that the total has them ({asked.text!r})",
    )
    await asked.pick("Show", "total")
    check("aren't ranked" not in shown(asked), "but not where nothing is ranked")
    with mock.patch.object(C.lookup, "RANK_LIMIT", 5):
        await asked.pick("Show", "members")
        check("Only the first 5 members are ranked." in shown(asked), f"a cut ranking says so ({shown(asked)!r})")
        board = await world.leaderboard()
        check("Only the first 5 members are ranked." in board.text, "as /leaderboard does")


async def track_a_word():
    """WC-C11-07: Track a Word offers only words, takes one pick, and tells what it did also when Discord won't show it."""
    said = (
        "<@123456789> <@!12> <@&5> <#77> </count:99> </owner sync:98> <t:1700000000:R> <:pepe:123456789012345678> "
        "<a:blob:123456789012345679> @everyone [click](https://evil.test/a?b=c) [read this](<https://evil.test>) "
        "https://plain.test/path, ||secret|| `code` > # - **bold** c++ naïve 🔥"
    )
    offered = C.message_words(said)
    wanted = ["click", "read", "this", "secret", "code", "bold", "c++", "naïve", "🔥"]
    check(offered == wanted, f"Track a Word offers the words and none of the markup ({offered})")
    began = time.monotonic()
    for piece in ("https://", "<@1", "](", "<a:a", "</a ", "|`"):
        C.message_words(piece * (4000 // len(piece)))
    check(time.monotonic() - began < 0.5, "and reads a message made to be slow at once")

    world = World()
    await world.track()
    menus = types.SimpleNamespace(cog=world.cog)

    async def track_word(content):
        message = types.SimpleNamespace(content=content)
        return await world.ask(lambda asked: C.Menus.track_word_callback(menus, asked, message), BOSS)

    asked = await track_word("hello there")
    picker = asked.menu("Words to track").custom_id
    first = asked.on.press(custom_id=picker, values=["hello"])
    second = asked.on.press(custom_id=picker, values=["hello"])
    await first.done()
    check(
        "Now tracking `hello`" in shown(asked) and not first.told and not second.told and second.response.is_done(),
        f"two quick picks add the word once, and say so ({shown(asked)!r}, {second.told})",
    )
    asked = await track_word("again there")
    asked.on.fail = http_error(500, 0)
    press = await asked.pick("Words to track", "again")
    check(
        any("Now tracking `again`" in told for told in press.told),
        f"what was added is told when the panel can't show it ({press.told})",
    )
    await asked.pick("Words to track", "there")
    check("Now tracking `there`" in shown(asked), f"and the panel still works ({shown(asked)!r})")
    asked = await track_word("late")
    await asked.pick("Words to track", "late", too_late=True)
    check("Now tracking `late`" in shown(asked), "a pick Discord gave up on is shown through the message")
    # Spellings with letters nobody sees, kept from when the words were tracked before.
    long_ones = [f"{'a' * 90}{n:02}" for n in range(25)]
    world.conn.executemany(
        "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, ?, 5)",
        [(GUILD, word + "\u200b" * 150) for word in long_ones],
    )
    world.conn.commit()
    asked = await track_word(" ".join(long_ones))
    await asked.pick("Words to track", *long_ones)
    text = shown(asked)
    check("Now tracking" in text and len(text) <= 3800, f"the answer fits a message ({len(text)} characters)")


async def update_note():
    """WC-C11-07: the note after an update is hidden by one press, and says so also when Discord won't change it."""
    world, dismissed = World(), []

    async def dismiss(guild_id, real=world.db.dismiss_update_notice):
        dismissed.append(guild_id)
        await real(guild_id)

    async def note():
        world.conn.execute("INSERT OR REPLACE INTO guild_settings VALUES (?, 'update_notice', '1')", (GUILD,))
        world.conn.execute("DELETE FROM update_notice_seen")
        world.conn.commit()
        world.db.forget_kept()
        world.db.forget_update_notice_seen(GUILD)
        dismissed.clear()
        cog, command = Counter_Cmds(world.client), types.SimpleNamespace(qualified_name="count")
        asked = Asked(world, BOSS, LOBBY)
        await asked.response.defer(ephemeral=True)
        await cog.on_app_command_completion(asked, command)
        return asked

    with mock.patch.object(world.db, "dismiss_update_notice", dismiss):
        asked = await note()
        hide = asked.on.id_of("Got it, hide this")
        first, second = asked.on.press(custom_id=hide), asked.on.press(custom_id=hide)
        await first.done()
        check(
            len(dismissed) == 1 and "Hidden." in shown(asked) and not second.told and second.response.is_done(),
            f"a double click on the update note hides it once ({dismissed}, {second.told})",
        )
        asked = await note()
        await asked.press("Got it, hide this", too_late=True)
        check(len(dismissed) == 1 and "Hidden." in shown(asked), "a press Discord gave up on hides it too")
        asked = await note()
        asked.on.fail = http_error(500, 0)
        press = await asked.press("Got it, hide this")
        check(any("Hidden." in told for told in press.told), f"it is told when the note can't show it ({press.told})")
        check(asked.on.heard(asked.on.id_of("Got it, hide this")), "and the button goes on answering")


async def suggestions():
    """WC-C11-08: every keyword suggested for /count is one that Discord takes and that /count then finds, and suggestions never wait for a slow database."""
    world = World()
    alike = [f"{'a' * 97}{end}" for end in ("", "111", "222", "x" * 150)]
    await world.track("Bruh", "kw:odd", *alike)
    rules = await world.db.get_rules(GUILD)

    async def suggested(typed):
        return await C.metric_choices(world.client, Asked(world, ADA, LOBBY), typed)

    choices = await suggested("aaa")
    check(
        len(choices) == 4 and len({c.value for c in choices}) == 4 and len({c.name for c in choices}) == 4,
        f"keywords that start alike are told apart ({[(c.name, c.value) for c in choices]})",
    )
    check(all(len(c.name) <= 100 and len(c.value) <= 100 for c in choices), "in what Discord takes")
    found = [C.resolve_metric(rules, choice.value) for choice in choices]
    check(
        sorted(found, key=str) == sorted(f"kw:{keyword}" for keyword in alike), "and each finds the one it was made for"
    )
    for typed in ("kw:bruh", "KW:Bruh", "bruh", " BRUH "):
        check(C.resolve_metric(rules, typed) == "kw:Bruh", f"{typed!r} finds the keyword in any case")
    check(C.resolve_metric(rules, "kw:odd") == "kw:kw:odd", "also one that begins like that itself")
    for typed in ("kw:bru", "BRU"):
        check([c.value for c in await suggested(typed)] == ["kw:Bruh"], f"{typed!r} suggests it")
    check(len(await suggested("")) == 11, "with nothing typed, the five stats come before the keywords")

    async def hanging(guild_id):
        await asyncio.sleep(30)

    began = time.monotonic()
    with mock.patch.object(world.db, "get_rules", hanging), mock.patch.object(components, "RULES_WAIT", 0.05):
        try:
            stats = await asyncio.wait_for(suggested(""), 2)
        except TimeoutError:
            stats = []
    check(len(stats) == 5 and time.monotonic() - began < 1.5, "a database that doesn't answer leaves the five stats")


async def message_stats():
    """WC-C11-09: Message Stats gives the numbers a message really added, and tells apart what is in it but isn't counted here."""
    world = World()
    await world.track("bruh", "yo", track_links=False, track_unicode_emojis=False, track_keywords=False)
    menus = types.SimpleNamespace(cog=world.cog)

    async def stats(content, where=LOBBY, who=ADA):
        message = types.SimpleNamespace(
            content=content,
            attachments=[],
            stickers=[],
            channel=world.guild.get_channel(where),
            author=world.guild.get_member(who),
            webhook_id=None,
            is_system=lambda: False,
        )
        return (await world.ask(lambda asked: C.Menus.message_stats_callback(menus, asked, message))).text

    def says(text, *parts, without=()):
        return all(part in text for part in parts) and not any(part in text for part in without)

    said = "hello bruh https://x.com 😀"
    text = await stats(said)
    check(
        says(text, "Added to this server's stats.", "By this server's rules", "**0** attachments · **0** emojis"),
        f"a counted message shows only the numbers it added ({text!r})",
    )
    check(
        says(text, "but not counted here: **1** attachment, **1** emoji, `bruh`"), "and what else is in it, set apart"
    )
    await world.track(track_links=True, track_unicode_emojis=True, track_keywords=True)
    text = await stats(said)
    check(
        says(text, "**1** attachment · **1** emoji", "`bruh`: **1**", without=("not counted here",)),
        f"with every count on nothing is set apart ({text!r})",
    )
    await world.db.save_keyword_rule(
        GUILD, R.KeywordRule("bruh", people_mode="only", users=frozenset({CYD}), channel_mode="everywhere")
    )
    text = await stats("bruh yo")
    check(
        says(text, "`yo`: **1**", "not counted here: `bruh`", without=("`bruh`: **1**",)),
        f"a keyword counted for somebody else isn't listed as counted ({text!r})",
    )

    await world.db.save_keyword_rule(
        GUILD, R.KeywordRule("bruh", channel_mode="exclude", channels=frozenset({LOBBY}), people_mode="everyone")
    )
    await world.db.disable_server_tracking(GUILD)
    await world.db.add_watched_channels(GUILD, [LOBBY])
    text = await stats("well bruh", where=GAMES)
    check(
        says(text, "Not added", "What's in this message", "**2** words", without=("By this server's rules",)),
        f"a message that isn't counted shows what it holds, not what it counted for ({text!r})",
    )
    await world.db.save_keyword_rule(GUILD, R.KeywordRule("yo", channel_mode="everywhere"))
    text = await stats("well bruh yo", where=GAMES)
    check(
        says(text, "Only the keywords", "**0** words", "`yo`: **1**", "not counted here: **3** words, `bruh`"),
        f"where only a keyword reaches, only that is counted ({text!r})",
    )


async def nothing_cut():
    """WC-C11-10: long lists show every keyword on some page, a channel's history stands once, and every board says which days it has."""

    async def through(asked):
        """What each page says, from the one shown to the last."""
        pages = [shown(asked)]
        while any(getattr(i, "label", "") == "Next" and not i.disabled for i in asked.on.on_screen.walk_children()):
            await asked.press("Next")
            pages.append(shown(asked))
        return pages

    world = World()
    await world.track(*(f"{n:02}{'k' * 200}" for n in range(35)))
    pages = await through(await world.ask(lambda asked: Keyword.keyword_list.callback(world.cog, asked)))
    lost = [n for n in range(35) if not any(f"`{n:02}{'k' * 200}`" in page for page in pages)]
    check(not lost, f"/keyword list has every long keyword on some page ({lost} on none of {len(pages)})")
    world = World()
    await world.track(*(f"word{n:02}" for n in range(35)))
    pages = await through(await world.ask(lambda asked: Keyword.keyword_list.callback(world.cog, asked)))
    check([page.count("`word") for page in pages] == [30, 5], "and short ones thirty to a page")

    world = World()
    long_ones = [f"{n}{'q' * 249}" for n in range(5)]
    await world.track(*long_ones)
    for person in range(100, 114):
        await world.said(person, LOBBY, person, keywords=dict.fromkeys(long_ones, person))
    world.conn.executemany(
        "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages) VALUES (?, 1, ?, ?, ?, 9, 1)",
        [(GUILD, LOBBY, 2020 + n // 12, n % 12 + 1) for n in range(23)],
    )
    world.conn.commit()
    asked = await world.leaderboard(channel=LOBBY)
    check(shown(asked).count("words · ") == 24, f"a channel's months stand on its first page ({shown(asked)!r})")
    await asked.press("Next")
    check("Monthly history" not in shown(asked), "and not again on the next")
    await asked.press("Keywords")
    text = shown(asked)
    check(
        all(f"`{keyword}`" in text for keyword in long_ones) and "Monthly history" not in text and "…" not in text,
        f"the keywords tab has all of its keywords whole ({text[:300]!r}, {len(text)} characters)",
    )
    check(text.count("🥇") == 5, "each with who says it most")

    world = World()
    many = [f"{n:02}{'z' * 200}" for n in range(30)]
    await world.track(*many)
    await world.said(ADA, LOBBY, 9, keywords=dict.fromkeys(many, 4))
    asked = await world.keyword_counts()
    named = shown(asked).count("**4**")
    check(
        named > 10 and f"and {30 - named} more" in shown(asked),
        f"Keyword Counts says how many it has no room for ({named}, {shown(asked)[-80:]!r})",
    )

    starts = "Day-by-day counts here start on"
    asked = await world.leaderboard(timeframe="30d")
    check(starts in shown(asked), "a board of 30 days says when the days begin")
    await asked.press("Keywords")
    check(starts in shown(asked), f"the keywords tab says it too ({shown(asked)[-150:]!r})")
    asked = await world.keyword_counts()
    await asked.pick("Time frame", "30d")
    check(starts in shown(asked), "and so does Keyword Counts")

    asked = await world.leaderboard(timeframe="month")
    real, later = C.lookup.window, datetime.now(UTC) + timedelta(days=40)
    with mock.patch.object(C.lookup, "window", lambda *args, **options: real(*args, **{**options, "now": later})):
        await asked.press("Keywords")
        check(
            f"{later:%B %Y}" in shown(asked) and "No keyword use" in shown(asked),
            f"a board left open into the next month reads that month, and says so ({shown(asked)[:200]!r})",
        )


async def leaderboard_reads():
    """WC-C11-11: /leaderboard reads a board and a channel's history together, waits once for names and pictures, and keeps the pictures while it is open, but never the numbers."""
    world = World()
    await world.track("bruh", track_voice=True)
    for person in (ADA, CYD, DEE, *range(100, 104)):
        await world.said(person, LOBBY, 1000 - person)
    reads, real_reads = [], world.db.flush_activity

    async def noted():
        reads.append(1)
        await real_reads()

    # Every read of the counter tables begins with one flush.
    with mock.patch.object(world.db, "flush_activity", noted):
        for metric in ("words", "overall"):
            reads.clear()
            asked = await world.leaderboard(channel=LOBBY, metric=metric)
            check(
                len(reads) == 1 and "Monthly history" in shown(asked) and "Ada" in shown(asked),
                f"a channel's {metric} and its history are one read ({len(reads)})",
            )
        reads.clear()
        await asked.press("Messages")
        check(len(reads) == 1 and "Monthly history" in shown(asked), "the history isn't read again for another tab")

    looking, together, faces, drawn = asyncio.Event(), [], [], []

    async def fetch_user(uid):
        looking.set()
        return types.SimpleNamespace(display_name=f"Gone {uid}")

    async def avatar(person, size=128):
        faces.append(person.id)
        try:
            await asyncio.wait_for(looking.wait(), 0.3)
            together.append(True)
        except TimeoutError:
            together.append(False)
        return b"face"

    def podium(entries):
        drawn.append(entries)
        return b"picture"

    world.client.fetch_user = fetch_user
    with mock.patch.object(cards, "avatar", avatar), mock.patch.object(cards, "podium", podium):
        # Nobody has looked these up before, so their names have to be fetched.
        for person in range(200, 204):
            await world.said(person, GAMES, 5000 - person)
        for person in (ADA, CYD, DEE):
            await world.said(person, GAMES, 9000, messages=5)
        asked = await world.leaderboard(channel=GAMES)
        check(
            together == [True] * 3 and "Gone 200" in shown(asked),
            f"the names and the pictures are fetched at the same time ({together})",
        )
        await asked.press("Messages")
        await asked.press("Words")
        check(sorted(faces) == [ADA, CYD, DEE], f"each picture is fetched once for all tabs ({faces})")
        check(len(drawn) == 2, f"a podium that didn't change isn't drawn again ({len(drawn)} drawn)")
        await world.said(ADA, GAMES, 700)
        await asked.press("Messages")
        await asked.press("Words")
        check(
            "9,700" in shown(asked) and "9,700" in drawn[-1][0][2],
            f"the numbers are read again each time ({shown(asked)[:200]!r}, {drawn[-1]})",
        )


async def fine_print():
    """WC-C11-12: a ranking points out the person who asked, and the texts beside the numbers say what is true."""

    def row(text, name):
        return next((line for line in text.splitlines() if name in line), "")

    world = World()
    await world.track("bruh", show_global=True, default_timeframe="7d")
    await world.said(ADA, LOBBY, 50, keywords={"bruh": 2})
    await world.said(CYD, LOBBY, 60, keywords={"bruh": 1})
    for person in range(100, 114):
        await world.said(person, LOBBY, 900 + person)
    for name, asked in (
        ("/leaderboard", await world.leaderboard()),
        ("/count", await world.count(show="members")),
    ):
        check("← you" not in shown(asked), f"{name}: nobody else is marked")
        check(f"<@{ADA}> is number 16." in shown(asked), f"{name} says where they are ({shown(asked)[-160:]!r})")
        await asked.press("Next")
        text = shown(asked)
        marked = row(text, "Ada" if name == "/leaderboard" else f"<@{ADA}>")
        check(
            marked.endswith("← you") and text.count("← you") == 1 and "is number" not in text,
            f"{name} marks their own line on its page ({marked!r})",
        )
    asked = await world.leaderboard(metric="keywords")
    check(row(shown(asked), "Ada").endswith("← you"), "so does the keywords tab")
    asked = await world.leaderboard(DEE)
    check("is number" not in shown(asked), "somebody without a count isn't given a place")

    asked = await world.count(member=world.guild.get_member(ADA), show="members")
    check(
        "Top members" not in asked.text and any(option.default for option in asked.menu("Show").options),
        f"a ranking of one member is their total ({asked.text!r})",
    )
    asked = await world.count(scope="global")
    check("left out" not in asked.text, f"global numbers that nothing was chosen for don't warn ({asked.text!r})")
    check("(1 server)" in asked.text, "and count one server as one")
    asked = await world.count(scope="global", timeframe="7d")
    check("left out" in asked.text, "a time frame that was chosen is still said to be left out")

    thread = LOBBY + 1000
    asked = await world.leaderboard(channel=thread, timeframe="all")
    check(
        "Ada" not in asked.text and "Gone 113" in asked.text and "Threads count under their channel" in asked.text,
        f"/leaderboard takes a thread as its channel ({asked.text[-200:]!r})",
    )
    kinds = {option.name: option.channel_types for option in Counter_Cmds.leaderboard.parameters}["channel"]
    check(discord.ChannelType.public_thread in kinds, f"and Discord offers threads for it ({kinds})")
    # One that was archived: Discord sends it with the command, and it isn't in the server's list.
    gone = world.guild.get_thread(thread)
    world.guild._remove_thread(gone)
    for asked, number in (
        (await world.leaderboard(channel=gone, timeframe="all"), "1,013"),
        (await world.count(channel=gone, timeframe="all"), "14,201"),
    ):
        check(number in asked.text and f"<#{LOBBY}>" in asked.text, f"also an archived one ({asked.text[:120]!r})")

    asked = await world.leaderboard(metric="voice")
    check("voice time is turned off" in asked.text, f"an empty board that is turned off says so ({asked.text!r})")
    await world.track(track_voice=True)
    asked = await world.leaderboard(metric="voice")
    check("Nothing recorded yet." in asked.text and "turned off" not in asked.text, "and not one that is on")

    async def listed(who=ADA, **options):
        return await world.ask(lambda asked: Keyword.keyword_list.callback(world.cog, asked, **options), who)

    asked = await listed()
    check("1 keyword(s) are counted" in asked.text and "Admins" not in asked.text, "/keyword list says who changes it")
    check("Manage Server" in asked.text and not asked.private, f"namely who has Manage Server ({asked.text!r})")
    check((await listed(private=True)).private, "and answers privately when asked to")
    await world.track(track_keywords=False)
    asked = await listed()
    check(
        "are counted" not in asked.text and "turned off" in asked.text, f"with keywords off it says so ({asked.text!r})"
    )

    menus = types.SimpleNamespace(cog=world.cog)

    async def track_word(word):
        message = types.SimpleNamespace(content=word)
        asked = await world.ask(lambda asked: C.Menus.track_word_callback(menus, asked, message), BOSS)
        opened = shown(asked)
        await asked.pick("Words to track", word)
        return opened, shown(asked)

    opened, done = await track_word("first")
    check("every channel when it counts only keywords" in opened, f"Track a Word says where words count ({opened!r})")
    check("keywords are turned off" in done, f"and that keywords are off ({done!r})")
    await world.track(track_keywords=True)
    check("turned off" not in (await track_word("second"))[1], "and nothing of the kind while they are on")
    await world.db.disable_server_tracking(GUILD)
    _, done = await track_word("third")
    check("Now tracking `third`" in done and "tracking is off" in done, f"or that tracking is ({done!r})")
    asked = await listed()
    check("tracking is off" in asked.text, "as /keyword list does")


PARTS = (
    private_channels,
    bypasses,
    raw_text,
    in_step,
    who_it_is_about,
    track_a_word,
    update_note,
    suggestions,
    message_stats,
    nothing_cut,
    leaderboard_reads,
    fine_print,
)


async def main():
    discord_shims.install_channel_obfuscation_shim()
    with ExitStack() as pictures:
        pictures.enter_context(mock.patch.object(cards, "avatar", AsyncMock(return_value=None)))
        pictures.enter_context(mock.patch.object(cards, "podium", lambda entries: b"picture"))
        for part in PARTS:
            try:
                await asyncio.wait_for(part(), 30)
            except Exception:
                traceback.print_exc()
                check(False, f"{part.__name__} ran to its end")
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
