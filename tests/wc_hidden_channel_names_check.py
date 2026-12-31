"""Checks that no menu, answer or log passes off the name Discord makes up for a channel WordCounter can't see as the channel's own, that the settings menus name a channel or category only to someone who can see it, and that /count and /leaderboard read and name only the channels their readers can see. The servers are built by discord.py's own ConnectionState.

Run from the WordCounter repo root:
    python tests/wc_hidden_channel_names_check.py
"""

import asyncio
import logging
import os
import sys
import types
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
    role_payload,
    server,
    thread_in,
)

import Errors  # noqa: E402
from cogs.count import Count  # noqa: E402
from cogs.counter import UserStatsPaginator  # noqa: E402
from cogs.counter_cmds import Counter_Cmds, LeaderboardPaginator, SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView, SwearJar  # noqa: E402
from cogs.utils import components, discord_shims, lookup  # noqa: E402
from cogs.utils.rules import ServerRules  # noqa: E402
from cogs.utils.swear_store import JAR_DEFAULTS  # noqa: E402
from web.dashboard import channel_label  # noqa: E402

FAILS = []
CATEGORY, HIDDEN, INSIDE, SEEN, SEEN_CATEGORY, GONE = 40, 41, 42, 43, 44, 49
STAFF, LOUNGE = 60, 61
VIEW = discord.Permissions(view_channel=True).value
MADE_UP = "___hidden___"


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def world():
    """A server with a hidden category, a hidden channel, a channel WordCounter sees in the hidden category, and a channel and a category it sees."""
    return server(
        [
            channel_payload("category", CATEGORY, hidden=True),
            channel_payload("text", HIDDEN, hidden=True),
            channel_payload("text", INSIDE, name="inside", parent_id=str(CATEGORY)),
            channel_payload("text", SEEN, name="lobby"),
            channel_payload("category", SEEN_CATEGORY, name="Chat"),
        ],
        everyone=discord.Permissions(view_channel=True).value,
        members=[member_payload(1)],
    )


def shown(container):
    """Every text and menu option in a container, with the backslashes that escape Markdown taken out."""
    found = []
    for item in container.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            found.append(item.content)
        elif isinstance(item, discord.ui.Select):
            found.extend(option.label for option in item.options)
    return "\n".join(found).replace("\\", "")


def labels(container):
    return {
        int(option.value): option.label
        for item in container.walk_children()
        if isinstance(item, discord.ui.Select)
        for option in item.options
        if option.value.isdecimal()
    }


def named_in_text():
    guild = world()[2]
    text = components.summarize_channels(guild, [1, CATEGORY, HIDDEN, SEEN_CATEGORY], limit=40, sep=", ", empty="None")
    check(
        text == f"**Entire server**, **Hidden category** ({CATEGORY}), <#{HIDDEN}>, **Chat** (category)",
        f"a list of channels says which category is hidden, by its ID ({text})",
    )


def remove_menus():
    client, _, guild = world()
    ids = {CATEGORY, HIDDEN, SEEN, SEEN_CATEGORY, GONE}
    settings = SettingsMenuView(client, guild, 1)
    settings.watched_ids = ids
    jar = JarSettingsView(types.SimpleNamespace(bot=client), guild, 1)
    jar.settings = {"skip_age_restricted": True}
    jar.rules = dict.fromkeys(ids, "include")
    expected = {
        CATEGORY: f"Hidden category {CATEGORY}",
        HIDDEN: f"Hidden channel {HIDDEN}",
        SEEN: "#lobby",
        SEEN_CATEGORY: "Chat (category)",
        GONE: f"Deleted channel {GONE}",
    }
    for panel, what in ((settings, "/settings"), (jar, "/swearjar settings")):
        container = discord.ui.Container()
        panel._populate_channels_tab(container)
        check(labels(container) == expected, f"the remove menu in {what} names each channel ({labels(container)})")
        check(MADE_UP not in shown(container), f"the channels page in {what} never shows Discord's stand-in name")


def private_world():
    """A server with a category and a channel only administrators see, a hidden channel, and a channel everyone sees. Member 2 is an administrator and member 3 has only Manage Server."""
    private = (overwrite(GUILD, deny=VIEW),)
    return server(
        [
            channel_payload("category", STAFF, name="Staff", overwrites=private),
            channel_payload("text", LOUNGE, name="lounge", parent_id=str(STAFF), overwrites=private),
            channel_payload("text", HIDDEN, hidden=True),
            channel_payload("text", SEEN, name="lobby"),
        ],
        everyone=VIEW,
        roles=[role_payload(301, 2, discord.Permissions(manage_guild=True).value)],
        members=[member_payload(1), member_payload(2, ADMIN_ROLE), member_payload(3, 301)],
    )


class Press:
    """A command or a press by `member`: what it sends goes into `sent`, a private message, which presses then edit."""

    def __init__(self, guild, member, values=()):
        self.guild, self.user, self.sent = guild, member, None
        self.data = {"values": [str(value) for value in values]}
        self.extras, self.answered = {}, False
        self.response = types.SimpleNamespace(is_done=lambda: self.answered, defer=self.defer)
        self.followup = types.SimpleNamespace(send=self.edit_original_response)

    async def defer(self, **_):
        self.answered = True

    async def edit_original_response(self, *, view, **_):
        self.sent = view
        return types.SimpleNamespace(id=1)


async def panels():
    """Both settings menus tell each person the channels Discord shows them, and only those."""
    client, _, guild = private_world()
    ids = {STAFF, LOUNGE, HIDDEN, SEEN}
    client.db = types.SimpleNamespace(
        get_guild_tracking_config=AsyncMock(return_value=(set(ids), set())),
        get_keywords=AsyncMock(return_value=[]),
        get_rules=AsyncMock(return_value=ServerRules()),
        add_watched_channels=AsyncMock(),
        remove_watched_channels=AsyncMock(),
        jar_bundle=AsyncMock(
            return_value={
                "settings": dict(JAR_DEFAULTS),
                "overrides": [],
                "rules": dict.fromkeys(ids, "exclude"),
                "goal": None,
                "watched": set(ids),
                "ignored": set(),
                "analysis": None,
            }
        ),
        jar_set_channel_rule=AsyncMock(),
    )
    jar_cog = types.SimpleNamespace(bot=client, invalidate=lambda guild_id: None)
    client.get_cog = lambda name: jar_cog if name == "SwearJar" else None
    settings_cog = types.SimpleNamespace(bot=client)
    unseen = {STAFF: f"Hidden category {STAFF}", LOUNGE: f"Hidden channel {LOUNGE}"}
    both_see = {HIDDEN: f"Hidden channel {HIDDEN}", SEEN: "#lobby"}
    for who, member, expected in (
        ("an administrator", guild.get_member(2), both_see | {STAFF: "Staff (category)", LOUNGE: "#lounge"}),
        ("a manager without access", guild.get_member(3), both_see | unseen),
    ):
        named = member.id == 2

        async def settings(opened):
            await Counter_Cmds.settings_command.callback(settings_cog, opened)

        async def jar(opened):
            await SwearJar.settings.callback(jar_cog, opened)

        async def jar_from_settings(opened):
            await settings(opened)
            await opened.sent._open_swear_jar(opened)

        for what, start, add, remove in (
            ("/settings", settings, "_on_channels_added", "_on_channels_removed"),
            ("/swearjar settings", jar, None, None),
            ("the swear jar's menu in /settings", jar_from_settings, None, None),
        ):
            opened = Press(guild, member)
            await start(opened)
            menu = opened.sent
            text = shown(menu)
            check(menu.viewer is member, f"{what} knows who opened it before anything is pressed")
            check(MADE_UP not in text and ("Staff" in text) <= named, f"{what} opens for {who} ({named})")
            pressed = Press(guild, member)
            await menu.refresh_and_edit(pressed, active_tab="channels")
            text = shown(pressed.sent)
            check(labels(pressed.sent) == expected, f"{what} names what {who} sees in its menu")
            check(("**Staff**" in text) == named, f"{what} names the private category in its list for {who}: {named}")
            for name in (add, remove) if add else ("include", "exclude", None):
                handler = getattr(menu.current, name) if add else menu.current._on_rule(name)
                pressed = Press(guild, member, [STAFF, LOUNGE])
                await handler(pressed)
                banner = menu.current.status_banner[0]
                check(
                    ("**Staff**" in banner) == named and (str(STAFF) in banner) != named,
                    f"{what} says what it changed by the names {who} sees ({banner!r})",
                )
    opened = Press(guild, guild.get_member(2))
    await settings(opened)
    later = private_world()[2]
    pressed = Press(later, later.get_member(2))
    later.get_member(2)._roles = discord.utils.SnowflakeList([])
    await opened.sent.refresh_and_edit(pressed, active_tab="channels")
    check(
        labels(pressed.sent)[STAFF] == f"Hidden category {STAFF}",
        "a menu goes by what the person may see at the press, not when it was opened",
    )


def on_the_website():
    guild = world()[2]
    owner = guild.get_member(1)
    for channel_id in (CATEGORY, HIDDEN, SEEN, SEEN_CATEGORY, GONE):
        label, in_menus = channel_label(guild, channel_id, owner), components.channel_name(guild, channel_id, owner)
        check(label == in_menus, f"the website names {channel_id} the way the menus do ({label!r}, {in_menus!r})")
        check(MADE_UP not in label, f"and never by the name Discord makes up ({label!r})")
    check(channel_label(guild, 1, owner) == "Entire server", "and a rule for the whole server says so")


async def places():
    """The words /count, the website and the leaderboard use for where they counted."""
    client, _, guild = world()
    for channel_id, ids, label in (
        (CATEGORY, (INSIDE,), "a category WordCounter can't see"),
        (SEEN_CATEGORY, (SEEN_CATEGORY,), "the Chat category"),
        (HIDDEN, (HIDDEN,), f"<#{HIDDEN}>"),
        (None, (), "the whole server"),
    ):
        found = lookup.expand_channels(guild, channel_id)
        check(found == (ids, label), f"a lookup in {channel_id} reads {ids} and is called {label!r} ({found})")
    for channel_id, words in (
        (CATEGORY, "in a category WordCounter can't see"),
        (SEEN_CATEGORY, "in the Chat category"),
        (SEEN, f"in <#{SEEN}>"),
        (None, "in this server"),
    ):
        board = LeaderboardPaginator(client, guild, 1, guild.get_channel(channel_id) if channel_id else None)
        board.pages = [[]]
        text = shown(await board.format_page([]))
        check(words in text and MADE_UP not in text, f"the leaderboard says {words!r} ({text.splitlines()[:2]})")


def mixed_world():
    """A server with a category that holds a channel everyone sees and one only administrators see, a category only administrators see, and a hidden channel. Member 2 is an administrator and member 3 has no role."""
    private = (overwrite(GUILD, deny=VIEW),)
    return server(
        [
            channel_payload("category", SEEN_CATEGORY, name="Chat"),
            channel_payload("text", SEEN, name="lobby", parent_id=str(SEEN_CATEGORY)),
            channel_payload("text", INSIDE, name="mods", parent_id=str(SEEN_CATEGORY), overwrites=private),
            channel_payload("category", STAFF, name="Staff", overwrites=private),
            channel_payload("text", LOUNGE, name="lounge", parent_id=str(STAFF), overwrites=private),
            channel_payload("text", HIDDEN, hidden=True),
        ],
        everyone=VIEW,
        members=[member_payload(1), member_payload(2, ADMIN_ROLE), member_payload(3)],
    )


class Asked:
    """The database and the bot behind one command, and what was looked up and answered."""

    def __init__(self, client, guild, rows=()):
        self.client, self.guild, self.rows = client, guild, list(rows)
        self.queries, self.answers = [], []
        self.db = types.SimpleNamespace(
            get_rules=AsyncMock(return_value=ServerRules()),
            has_tracking_enabled=AsyncMock(return_value=True),
            get_channel_monthly_breakdown=AsyncMock(return_value=[]),
        )
        client.db = self.db

    async def run(self, db, query):
        self.queries.append(query)
        rows = list(self.rows) if query.view == "channels" else []
        return lookup.Result(query, lookup.window("all", 0), total=sum(n for _, n in rows), rows=rows)

    def by(self, member_id, where=SEEN):
        async def answer(*args, view=None, **kwargs):
            self.answers.append((view, kwargs.get("ephemeral", False)))
            return types.SimpleNamespace(id=1)

        channel = self.guild.get_channel(where)
        return types.SimpleNamespace(
            client=self.client,
            guild=self.guild,
            guild_id=self.guild.id,
            channel=channel,
            channel_id=channel.id,
            user=self.guild.get_member(member_id),
            app_permissions=discord.Permissions.all(),
            is_expired=lambda: False,
            edit_original_response=answer,
            original_response=AsyncMock(return_value=types.SimpleNamespace(id=1)),
            response=types.SimpleNamespace(is_done=lambda: False, send_message=answer, defer=AsyncMock()),
            followup=types.SimpleNamespace(send=answer),
        )

    async def count(self, member_id, channel_id=None, *, where=SEEN, **options):
        """Runs /count as it was typed, and returns the words of the answer and its card."""
        self.queries.clear(), self.answers.clear()
        channel = self.guild.get_channel_or_thread(channel_id) if channel_id else None
        with mock.patch.object(lookup, "run", self.run):
            await Count.count.callback(
                types.SimpleNamespace(bot=self.client), self.by(member_id, where), "words", channel=channel, **options
            )
        view, _ = self.answers[-1]
        return shown(view), view

    async def leaderboard(self, member_id, channel_id, **options):
        self.queries.clear(), self.answers.clear()
        boards = []

        async def start(board, interaction):
            boards.append(board)

        with (
            mock.patch.object(lookup, "run", self.run),
            mock.patch.object(LeaderboardPaginator, "start", start),
        ):
            await Counter_Cmds.leaderboard.callback(
                types.SimpleNamespace(bot=self.client),
                self.by(member_id),
                channel=self.guild.get_channel(channel_id),
                **options,
            )
        if not boards:
            return shown(self.answers[-1][0])
        return shown(await boards[0].format_page([]))


async def what_readers_see():
    """/count and /leaderboard read and name only the channels the people who get the answer can see."""
    client, _, guild = mixed_world()
    guild._add_thread(thread_in(guild, SEEN))
    everyone, admin, member = guild.default_role, guild.get_member(2), guild.get_member(3)
    for viewer, who, ids in (
        (everyone, "everyone", (SEEN,)),
        (member, "a member", (SEEN,)),
        (admin, "an administrator", (SEEN, INSIDE)),
    ):
        found = lookup.expand_channels(guild, SEEN_CATEGORY, viewer=viewer)[0]
        check(set(found) == set(ids), f"a category reads the channels {who} can see ({found})")
    found = lookup.expand_channels(guild, STAFF, viewer=everyone)[0]
    check(found == (STAFF,), f"one with none of them reads nothing, never the whole server ({found})")
    found = lookup.expand_channels(guild, SEEN + 1000)
    check(found == ((SEEN,), f"<#{SEEN}>"), f"a thread's ID reads its channel, where its counts are ({found})")

    rows = [(LOUNGE, 40), (SEEN, 30), (INSIDE, 20), (GONE, 5), (HIDDEN, 1)]
    asked = Asked(client, guild, rows)
    text, _ = await asked.count(3, show="channels")
    check(f"<#{SEEN}>: **30" in text, f"a public list of channels names the one everyone sees ({text})")
    check(not any(f"<#{cid}>" in text for cid in (LOUNGE, INSIDE, GONE, HIDDEN)), f"and none of the others ({text})")
    check("Other channels: **66" in text and "not everyone in this server" in text, f"it adds those up ({text})")
    text, _ = await asked.count(2, show="channels", private=True)
    check(
        all(f"<#{cid}>" in text for cid in (LOUNGE, SEEN, INSIDE)) and "Other channels: **6" in text,
        f"an administrator's private list names the staff channels too ({text})",
    )
    check("ones you can't see" in text, f"and says what the others are to them ({text})")
    text, _ = await asked.count(2, where=LOUNGE, show="channels")
    check(
        f"<#{LOUNGE}>: **40" in text and f"<#{INSIDE}>" not in text,
        f"a public list names the channel it is posted in, whose readers can see it ({text})",
    )
    many = [(SEEN, 900), *((SEEN, 800 - n) for n in range(24)), (LOUNGE, 7)]
    asked.rows = many
    text, card = await asked.count(3, show="channels")
    check("Other channels" not in text, "on a list of several pages the others aren't on the first page")
    card.page = 2
    card.build()
    check("Other channels: **7" in shown(card), f"but on the last one ({shown(card)})")
    asked.rows = [(LOUNGE, 7)]
    text, _ = await asked.count(3, show="channels")
    check("Other channels: **7" in text and "Nobody yet" not in text, f"a list with only others shows them ({text})")

    asked.rows = rows
    text, card = await asked.count(2, SEEN_CATEGORY)
    check(asked.queries[-1].channel_ids == (SEEN,), "a public answer for a category counts what everyone can see")
    check("aren't counted here" in text and "`private`" in text, f"and says what it leaves out ({text})")
    with mock.patch.object(lookup, "run", asked.run):
        await card._to_server(asked.by(2))
    check("aren't counted here" not in shown(card), "a note about the category goes when the button leaves it")
    text, _ = await asked.count(2, SEEN_CATEGORY, private=True)
    check(set(asked.queries[-1].channel_ids) == {SEEN, INSIDE}, "a private one counts what the person can see")
    check("aren't counted here" not in text, f"with nothing left out to mention ({text})")
    text, _ = await asked.count(3, SEEN + 1000)
    check(
        asked.queries[-1].channel_ids == (SEEN,) and "Threads count under their channel" in text,
        f"a thread counts its whole channel and says so ({text})",
    )
    for channel_id, what in (
        (LOUNGE, "a channel"),
        (STAFF, "a category"),
        (HIDDEN, "a channel WordCounter can't see"),
    ):
        text, _ = await asked.count(3, channel_id)
        check(
            not asked.queries and text.count("can't see that channel") and asked.answers[-1][1],
            f"/count for {what} the person can't see is turned down, privately ({text})",
        )
        text = await asked.leaderboard(3, channel_id)
        check(not asked.queries and "can't see that channel" in text, f"and so is /leaderboard ({text})")
    await asked.count(2, LOUNGE)
    check(asked.queries[-1].channel_ids == (LOUNGE,), "somebody who can see it may ask")

    text = await asked.leaderboard(2, SEEN_CATEGORY)
    check(asked.queries[-1].channel_ids == (SEEN,), "a public leaderboard of a category ranks what everyone can see")
    check("aren't counted here" in text and "`private`" in text, f"and says what it leaves out ({text})")
    text = await asked.leaderboard(2, SEEN_CATEGORY, private=True)
    check(
        set(asked.queries[-1].channel_ids) == {SEEN, INSIDE} and "aren't counted" not in text,
        f"a private one ranks what the person can see ({text})",
    )


async def access_lost_meanwhile():
    """An answer that is left open goes by what its readers can see at each press, not by what they could when it was sent."""

    def world_of(member_2_is_admin=True, lobby_is_open=True):
        client, _, guild = mixed_world()
        if not lobby_is_open:
            guild.get_channel(SEEN)._overwrites = list(guild.get_channel(INSIDE)._overwrites)
        if not member_2_is_admin:
            guild.get_member(2)._roles = discord.utils.SnowflakeList([])
        return client, guild

    rows = [(LOUNGE, 40), (SEEN, 30), (INSIDE, 20)]

    async def press(asked, view, guild, pressed):
        """One press by member 2, checked by the view first as discord.py does, with the server and the member as they are by then."""
        asked.guild = guild
        asked.queries.clear(), asked.answers.clear()
        interaction = asked.by(2)
        with mock.patch.object(lookup, "run", asked.run):
            if await view.interaction_check(interaction):
                await pressed(interaction)
        return shown(asked.answers[-1][0]) if asked.answers else ""

    def today(card):
        async def picked(interaction):
            interaction.data = {"values": ["today"]}
            await card._on_timeframe(interaction)

        return picked

    client, guild = world_of()
    asked = Asked(client, guild, rows)
    _, card = await asked.count(2, show="channels", private=True)
    check(f"<#{LOUNGE}>" in shown(card), "a private list names the staff channels while the person sees them")
    _, lost = world_of(member_2_is_admin=False)
    text = await press(asked, card, lost, today(card))
    check(
        f"<#{SEEN}>" in text and f"<#{LOUNGE}>" not in text and "Other channels: **60" in text,
        f"and no longer once they lost the role ({text})",
    )

    asked = Asked(client, guild, [(SEEN, 90 - n) for n in range(12)] + rows[:1])
    _, card = await asked.count(2, show="channels", private=True)
    text = await press(asked, card, lost, card._next)
    check(
        f"<#{SEEN}>" in text and f"<#{LOUNGE}>" not in text and "Other channels: **40" in text,
        f"the next page of a list drawn before that doesn't name them either ({text})",
    )

    asked = Asked(client, guild, rows)
    _, card = await asked.count(2, SEEN_CATEGORY, private=True)
    text = await press(asked, card, lost, today(card))
    check(
        [query.channel_ids for query in asked.queries] == [(SEEN,)] and "aren't counted here" in text,
        f"a category then counts only what they still see, and says so ({asked.queries}, {text})",
    )
    _, private_lobby = world_of(lobby_is_open=False)
    asked = Asked(client, guild, rows)
    _, card = await asked.count(2, SEEN_CATEGORY)
    await press(asked, card, private_lobby, today(card))
    check(
        [query.channel_ids for query in asked.queries] == [(SEEN_CATEGORY,)],
        f"a public one leaves out a channel made private meanwhile ({asked.queries})",
    )
    asked = Asked(client, guild, rows)
    _, card = await asked.count(2, LOUNGE, private=True)
    text = await press(asked, card, lost, today(card))
    check(
        not asked.queries and "can't see that channel" in text and asked.answers[-1][1],
        f"the count of one channel stops when they can't see it any more ({asked.queries}, {text})",
    )

    boards = []

    async def start(board, interaction):
        boards.append(board)

    async def board_of(channel_id):
        with mock.patch.object(LeaderboardPaginator, "start", start), mock.patch.object(lookup, "run", asked.run):
            await Counter_Cmds.leaderboard.callback(
                types.SimpleNamespace(bot=asked.client),
                asked.by(2),
                channel=asked.guild.get_channel(channel_id),
                private=True,
            )
        return boards[-1]

    async def read_messages(interaction):
        found = await board.read("messages")
        notes.append(found["note"])

    notes = []
    asked = Asked(client, guild, rows)
    board = await board_of(SEEN_CATEGORY)
    await press(asked, board, lost, read_messages)
    check(
        [query.channel_ids for query in asked.queries] == [(SEEN,)] and "aren't counted here" in notes[-1],
        f"another tab of an open leaderboard ranks what they still see ({asked.queries}, {notes})",
    )
    asked = Asked(client, guild, rows)
    board = await board_of(LOUNGE)
    text = await press(asked, board, lost, read_messages)
    check(
        not asked.queries and "can't see that channel" in text,
        f"and one of a channel they lost isn't read again ({asked.queries}, {text})",
    )

    month = {"year": 2026, "month": 12, "words": 9, "messages": 9, "attachments": 0, "emojis": 0, "keywords": {}}
    month["channels"] = {LOUNGE: {"words": 9, "messages": 9, "attachments": 0, "emojis": 0, "keywords": {}}}
    stats = UserStatsPaginator(guild, guild.get_member(3), 2, (9, 9, 0, 0, []), [month], viewer=guild.get_member(2))
    check(f"<#{LOUNGE}>" in shown(stats.format_page(month)), "member stats name the staff channels too")
    asked = Asked(client, guild)

    async def turn(interaction):
        notes.append(shown(stats.format_page(month)))

    await press(asked, stats, lost, turn)
    check(f"<#{LOUNGE}>" not in notes[-1], f"and stop once the role is gone ({notes[-1]})")


async def error_log():
    client, _, guild = world()
    client.is_owner = lambda _: asyncio.sleep(0, False)
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    Errors.log.addHandler(handler)
    Errors.log.propagate = False

    async def send(*args, **kwargs):
        return None

    for channel in (guild.get_channel(HIDDEN), thread_in(guild, HIDDEN), guild.get_channel(SEEN)):
        used = types.SimpleNamespace(
            client=client,
            guild=guild,
            guild_id=guild.id,
            channel=channel,
            channel_id=channel.id,
            user=guild.me,
            command=None,
            data={"name": "x"},
            type=discord.InteractionType.application_command,
            permissions=discord.Permissions.none(),
            is_expired=lambda: False,
            response=types.SimpleNamespace(is_done=lambda: False, send_message=send),
            followup=types.SimpleNamespace(send=send),
        )
        await Errors.handle_interaction_error(used, RuntimeError("boom"))
    Errors.log.removeHandler(handler)
    logged = [line for line in lines if line.startswith("Error [")]
    check(len(logged) == 3, f"each error is logged ({len(logged)})")
    for line, channel_id, what in zip(logged, (HIDDEN, HIDDEN + 1000), ("a hidden channel", "a thread in one")):
        check(
            MADE_UP not in line and f"hidden channel ({channel_id})" in line,
            f"an error in {what} is logged by its ID ({line.splitlines()[0]})",
        )
    check(f"#lobby ({SEEN})" in logged[-1], "an error in a channel WordCounter sees is logged with its name")


async def main():
    discord_shims.install_channel_obfuscation_shim()
    named_in_text()
    remove_menus()
    await panels()
    on_the_website()
    await places()
    await what_readers_see()
    await access_lost_meanwhile()
    await error_log()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
