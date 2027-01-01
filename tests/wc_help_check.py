r"""Checks the /help guide, /ad and the welcome message (`cogs/help.py`): what they say when Discord fails, where they post, and that the guide's text matches the commands the bot really has.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_help_check.py
"""

import asyncio
import contextlib
import datetime
import logging
import os
import re
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402

# Imported before the cogs, because it sets the owner servers that /owner needs to register.
from wc_docs_contract_check import load_bot  # noqa: E402, I001

from cogs import help as H  # noqa: E402
from cogs.analyze_chat import NOTHING_COUNTED_MESSAGE  # noqa: E402
from cogs.counter_cmds import SECTIONS  # noqa: E402
from cogs.swear_jar import earning_footer  # noqa: E402
from cogs.utils import jar  # noqa: E402
from cogs.utils.components import TEXT_BUDGET, TRACKING_OFF_MESSAGE  # noqa: E402
from cogs.utils.jar import JAR_OFF_MESSAGE  # noqa: E402
from cogs.utils.swear_store import JAR_DEFAULTS  # noqa: E402

FAILS = []
G = 700000000000000001
START = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
CAN_POST = discord.Permissions(view_channel=True, send_messages=True, attach_files=True)


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def refusal(status, code=0):
    """What discord.py raises for this answer from Discord."""
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(SimpleNamespace(status=status, reason="x", headers={}), {"code": code, "message": "refused"})


def words(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


class Room(discord.TextChannel):
    """A text channel that keeps what is posted in it, or raises `fail`."""

    def __init__(self, channel_id=9, fail=None):
        self.id, self.fail, self.posted, self.category_id = channel_id, fail, [], None

    async def send(self, **options):
        if self.fail:
            raise self.fail
        self.posted.append(options)


class Press:
    """A slash command's interaction. `answers` holds every reply and follow-up, and `lose` the errors the next ones raise instead."""

    def __init__(
        self, channel=None, guild_id=G, user_id=2, member=CAN_POST, bot=CAN_POST, at=0.0, lose=(), manager=False
    ):
        self.type = discord.InteractionType.application_command
        self.user = mock.MagicMock(spec=discord.Member, id=user_id, is_timed_out=lambda: False)
        self.user.guild_permissions = discord.Permissions(manage_guild=manager)
        self.guild_id = guild_id
        self.guild = SimpleNamespace(id=guild_id) if guild_id else None
        self.channel, self.channel_id = channel, getattr(channel, "id", None)
        self.permissions, self.app_permissions = member, bot
        self.created_at = START + datetime.timedelta(seconds=at)
        self.answers, self.deferred, self.lose = [], [], list(lose)
        self.response = SimpleNamespace(
            defer=self._defer, send_message=self._answer, is_done=lambda: bool(self.deferred or self.answers)
        )
        self.followup = SimpleNamespace(send=self._answer)

    async def _defer(self, ephemeral=False):
        self.deferred.append(ephemeral)

    async def _answer(self, **options):
        if self.lose:
            raise self.lose.pop(0)
        self.answers.append(options)

    async def original_response(self):
        return None

    @property
    def said(self):
        return "\n".join(words(answer["view"]) for answer in self.answers)


def bot_in(*guild_ids, **parts):
    return SimpleNamespace(
        user=SimpleNamespace(id=99), get_guild=lambda guild_id: object() if guild_id in guild_ids else None, **parts
    )


async def ad(press, bot=None):
    """Runs /ad, and returns what it raised, or None."""
    try:
        await H.HelpCog.ad_command.callback(H.HelpCog(bot or bot_in(G)), press)
    except Exception as error:
        return error
    return None


async def ad_failures():
    """/ad answers in its own words whatever Discord does, and gives the turn back when the card didn't go out."""
    for number, (error, said) in enumerate(
        (
            (aiohttp.ServerDisconnectedError(), "Discord didn't answer"),
            (TimeoutError(), "Discord didn't answer"),
            (refusal(503), "Discord didn't take the post"),
            (refusal(403, 50013), "doesn't have permission"),
        )
    ):
        room = Room(100 + number, error)
        press = Press(room, user_id=10 + number)
        raised = await ad(press)
        room.fail = None
        retry = Press(room, user_id=10 + number, at=1)
        again = await ad(retry)
        check(
            raised is None
            and said in press.said
            and press.answers[0].get("ephemeral") is True
            and again is None
            and len(room.posted) == 1,
            f"/ad that fails with {type(error).__name__} says {said!r} and can be tried again ({raised!r}, {press.said!r}, {again!r})",
        )

    room = Room(110)
    press = Press(room, lose=[refusal(404, 10062)])
    raised = await ad(press)
    again = await ad(Press(room, at=2))
    check(
        raised is None
        and len(room.posted) == 1
        and not press.answers
        and isinstance(again, discord.app_commands.CommandOnCooldown),
        f"a confirmation Discord doesn't take is no error, and the posted card keeps its turn ({raised!r}, {again!r})",
    )

    # A server WordCounter isn't in: nobody is told to give it permissions there.
    nothing = discord.Permissions.none()
    press = Press(Room(111), member=nothing, bot=nothing)
    raised = await ad(press, bot_in())
    check(
        raised is None
        and "WordCounter needs" not in press.said
        and "You need **Attach Files**" in press.said
        and press.answers[0].get("ephemeral") is True,
        f"in a server without WordCounter, the missing Attach Files is the member's ({raised!r}, {press.said!r})",
    )
    press = Press(None, guild_id=None, bot=nothing)
    raised = await ad(press, bot_in())
    check(
        raised is None and "admin" not in press.said and "Attach Files" in press.said,
        f"in a DM, nobody is sent to a server's admin ({press.said!r})",
    )

    # A server WordCounter is in, but Discord didn't say which channel.
    press = Press(None)
    raised = await ad(press)
    check(
        raised is None
        and len(press.answers) == 1
        and press.answers[0].get("ephemeral") is True
        and "file" not in press.answers[0],
        f"in its own server without a channel it can post in, /ad is refused privately ({raised!r}, {press.said!r})",
    )


def on_cooldown(raised):
    return isinstance(raised, discord.app_commands.CommandOnCooldown)


async def ad_limits():
    """One person can have three cards posted in five minutes, wherever, and only cards that went out count."""

    async def post(channel_id, user_id, at, **parts):
        return await ad(Press(Room(channel_id, parts.pop("fail", None)), user_id=user_id, at=at, **parts))

    failed = [await post(200 + number, 50, number, fail=refusal(500)) for number in range(4)]
    refused = [await post(210 + number, 50, number, member=discord.Permissions.none()) for number in range(4)]
    posted = [await post(220 + number, 50, 10 + number) for number in range(3)]
    fourth = await post(230, 50, 20)
    another = await post(230, 51, 21)
    check(
        not any((*failed, *refused, *posted)) and on_cooldown(fourth) and another is None,
        f"the fourth card within five minutes is refused, whichever channel it's for, and leaves that channel its turn ({posted}, {fourth!r}, {another!r})",
    )
    check(
        on_cooldown(fourth) and 280 < fourth.retry_after <= 290,
        f"and says when the first of the three is five minutes old ({getattr(fourth, 'retry_after', None)})",
    )
    later = await post(231, 50, 311)
    kept = getattr(H, "AD_POSTS", None)
    check(later is None and list(kept or ()) == [50, 51], f"after which the next one is posted ({later!r}, {kept})")
    await post(232, 52, 1000)
    check(list(kept or ()) == [52], f"and nobody is remembered for longer than that ({kept})")

    # Discord may leave the channel out: two people's DMs aren't one channel.
    first = await ad(Press(None, guild_id=None, user_id=60, at=2000), bot_in())
    second = await ad(Press(None, guild_id=None, user_id=61, at=2001), bot_in())
    again = await ad(Press(None, guild_id=None, user_id=60, at=2002), bot_in())
    check(
        first is None and second is None and on_cooldown(again),
        f"without a channel the minute is the person's own ({first!r}, {second!r}, {again!r})",
    )


def with_rules(private=False, places=(), error=None):
    """WordCounter in a server with these settings, whose reads are counted in `reads`."""
    reads = []

    async def get_rules(guild_id):
        reads.append(guild_id)
        if error:
            raise error
        return SimpleNamespace(settings=SimpleNamespace(private_replies=private, command_channels=frozenset(places)))

    return bot_in(G, db=SimpleNamespace(get_rules=get_rules), application_id=99, reads=reads)


async def ad_in_command_channels():
    """In a server that keeps public answers in its command channels, only its managers can have the card posted elsewhere."""
    for number, (label, manager, places, error, posts) in enumerate(
        (
            ("a member outside the command channels", False, (1, 2), None, False),
            ("a member in one of them", False, (302,), None, True),
            ("a manager outside them", True, (1, 2), None, True),
            ("a member while the database is down", False, (1, 2), OSError("gone"), True),
        ),
        start=301,
    ):
        room = Room(302 if places == (302,) else number + 100)
        press = Press(room, user_id=number, manager=manager, at=3000)
        raised = await ad(press, with_rules(places=places, error=error))
        named = "<#1>" in press.said and "<#2>" in press.said and press.answers[0].get("ephemeral") is True
        check(
            raised is None and bool(room.posted) == posts and named == (not posts),
            f"/ad from {label} is {'posted' if posts else 'refused, naming them'} ({raised!r}, {press.said!r})",
        )
        if not posts:
            after = await ad(Press(room, user_id=number, manager=True, at=3001), with_rules(places=places))
            check(after is None and room.posted, f"and a refused one uses up no turn ({after!r})")


async def help_goes_where_answers_go():
    """/help is answered like a lookup: privately where the server wants that, or publicly when the person asks for it, but never publicly outside the command channels."""
    room = Room(400)
    with mock.patch.object(discord, "Interaction", (discord.Interaction, Press)):
        for label, bot, choice, manager, private, why in (
            ("in a server without such a setting", with_rules(), None, False, False, False),
            ("where replies are private", with_rules(private=True), None, False, True, False),
            ("where they are, but public is asked for", with_rules(private=True), False, False, False, False),
            ("with private asked for", with_rules(), True, False, True, False),
            ("outside the command channels", with_rules(places=(1,)), None, False, True, True),
            ("outside them with public asked for", with_rules(places=(1,)), False, False, True, True),
            ("outside them for a manager", with_rules(places=(1,)), None, True, False, False),
            ("in a command channel", with_rules(places=(400,)), None, False, False, False),
            ("while the database is down", with_rules(error=OSError("gone")), None, False, False, False),
        ):
            press = Press(room, manager=manager)
            options = {} if choice is None else {"ephemeral": choice}
            await H.HelpCog.help_command.callback(H.HelpCog(bot), press, **options)
            shown, told = press.answers[0].get("ephemeral"), "<#1>" in press.said
            check(
                shown is private and told == why and len(press.answers) == 1 + why,
                f"/help {label} is {'private' if private else 'public'}{', and says why' if why else ''} ({shown}, {len(press.answers)} answers)",
            )
        bot = with_rules(private=True)
        press = Press(room, guild_id=G + 5)
        await H.HelpCog.help_command.callback(H.HelpCog(bot), press)
        check(
            press.answers[0].get("ephemeral") is False and not bot.reads,
            f"/help in a server without WordCounter asks the database nothing ({press.answers[0].get('ephemeral')}, {bot.reads})",
        )


async def forgotten():
    """A deletion of someone's data takes along what /ad and the welcome remember of them."""
    cog = H.HelpCog(bot_in(G, blacklisted=set()))
    await ad(Press(Room(500), user_id=70, at=5000))
    await cog.on_guild_join(Guild((1, 0, False, CAN_POST)))
    before = 70 in H.AD_POSTS, G in cog._welcomed
    await cog.forget_target(70, "user")
    await cog.forget_target(G, "server")
    after = 70 in H.AD_POSTS, G in cog._welcomed
    check((before, after) == ((True, True), (False, False)), f"a deletion drops both ({before}, {after})")


class Guild(SimpleNamespace):
    """A server with these text channels, given as (id, position, age-restricted, WordCounter's permissions)."""

    def __init__(self, *channels, system=None, guild_id=G):
        rooms = []
        for channel_id, position, nsfw, permissions in channels:
            room = mock.MagicMock(spec=discord.TextChannel, id=channel_id, position=position)
            room.is_nsfw.return_value = nsfw
            room.permissions_for.return_value = permissions
            room.flags = discord.ChannelFlags()
            rooms.append(room)
        by_id = {room.id: room for room in rooms}
        super().__init__(id=guild_id, me=object(), text_channels=rooms, system_channel=by_id.get(system))


async def join(guild, bot=None):
    """Lets WordCounter join a server. Returns the channels the welcome went to, and what was raised."""
    cog = H.HelpCog(bot or bot_in(G, blacklisted=set()))
    raised = None
    try:
        await cog.on_guild_join(guild)
    except Exception as error:
        raised = error
    return [room.id for room in guild.text_channels if room.send.await_count], raised


async def join_failures():
    for error in (TimeoutError(), aiohttp.ServerDisconnectedError(), refusal(500), refusal(403, 50013)):
        guild = Guild((1, 0, False, discord.Permissions.all()))
        guild.text_channels[0].send.side_effect = error
        with mock.patch.object(H.log, "info") as logged:
            _, raised = await join(guild)
        check(
            raised is None and logged.call_count == 1 and not logged.call_args.kwargs.get("exc_info"),
            f"a welcome that fails with {type(error).__name__} is one line in the log ({raised!r}, {logged.call_args})",
        )


async def welcome_places():
    """The welcome goes to the system channel, or else the first channel by position that takes it, and to an age-restricted one only when there is no other."""
    without_files = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    for label, guild, expected in (
        ("the system channel, with link previews off there", Guild((1, 5, False, CAN_POST), (2, 0, True, CAN_POST), system=1), [1]),
        ("the first channel, when there is no system channel", Guild((1, 1, False, CAN_POST), (2, 0, False, CAN_POST)), [2]),
        ("the first one that isn't age-restricted", Guild((1, 0, True, CAN_POST), (2, 3, False, CAN_POST)), [2]),
        ("an age-restricted one, when that's all there is", Guild((1, 0, False, without_files), (2, 3, True, CAN_POST)), [2]),
        ("nowhere, without a channel that takes a picture", Guild((1, 0, False, without_files), system=1), []),
    ):  # fmt: skip
        posted, raised = await join(guild)
        check(posted == expected and raised is None, f"the welcome goes to {label} ({posted}, {raised!r})")

    guild = Guild((1, 0, False, CAN_POST))
    guild.me = None
    posted, raised = await join(guild)
    check(
        posted == [] and raised is None, f"a server whose own member isn't in memory gets none ({posted}, {raised!r})"
    )
    posted, raised = await join(Guild((1, 0, False, discord.Permissions.all())), bot_in(G, blacklisted={G}))
    check(posted == [] and raised is None, f"a banned server gets none ({posted}, {raised!r})")


async def welcome_once():
    """A server that removes WordCounter and adds it again right away is greeted once, and again after a while. A welcome that didn't go out doesn't count."""
    now = [1000.0]
    bot = bot_in(G, blacklisted=set())
    everything = discord.Permissions.all()
    cog = H.HelpCog(bot)
    guild, other = Guild((1, 0, False, everything)), Guild((2, 0, False, everything), guild_id=G + 1)
    post = guild.text_channels[0].send
    with mock.patch.object(H, "clock", lambda: now[0], create=True):
        post.side_effect = refusal(500)
        await cog.on_guild_join(guild)
        post.side_effect = None
        await cog.on_guild_join(guild)
        first = post.await_count
        now[0] += 60
        await cog.on_guild_join(guild)
        await cog.on_guild_join(other)
        soon = post.await_count
        now[0] += 600
        await cog.on_guild_join(guild)
        check(
            (first, soon, post.await_count) == (2, 2, 3) and other.text_channels[0].send.await_count == 1,
            f"a server that adds WordCounter again within ten minutes isn't greeted twice ({first}, {soon}, {post.await_count})",
        )
        check(list(cog._welcomed) == [G], f"and only the last ten minutes are remembered ({cog._welcomed})")


def usages(bot):
    """Every slash command people use, by its full name, with the way the guide and the README write it: `<required>` and `[optional]` options in their order."""
    return {
        c.qualified_name: " ".join(
            [f"/{c.qualified_name}"]
            + [f"<{p.display_name}>" if p.required else f"[{p.display_name}]" for p in c.parameters]
        )
        for c in bot.tree.walk_commands()
        if not isinstance(c, discord.app_commands.Group)
    }


def wrong_usages(shown, right):
    """The entries of `shown` that start with a command's name and aren't written the way it is used."""
    wrong = []
    for text in shown:
        name = max((n for n in right if f"{text} ".startswith(f"/{n} ")), key=len, default=None)
        if name is None or text != right[name]:
            wrong.append(text)
    return wrong


def unknown_commands(text, bot):
    """The commands quoted in `text` that WordCounter doesn't have, or that are quoted with an option they don't have."""
    known = {c.qualified_name: c for c in bot.tree.walk_commands()}
    unknown = []
    for quoted in re.findall(r"`/([^`]+)`", text):
        name = max((n for n in known if f"{quoted} ".startswith(f"{n} ")), key=len, default="")
        options = {p.display_name for p in getattr(known.get(name), "parameters", ())}
        rest = quoted[len(name) :].split()
        if not name or any(word.partition(":")[0] not in options for word in rest):
            unknown.append(f"/{quoted}")
    return unknown


async def guide_matches_commands():
    bot = await load_bot()
    right = usages(bot)
    fields = [field for _, _, page in H.HELP_PAGES for field in page]
    headings = [name for name, _ in fields if name.startswith("/")]
    guide = "\n".join(f"{t}\n{d}\n" + "\n".join(f"{n}\n{v}" for n, v in f) for t, d, f in H.HELP_PAGES)
    welcome = words(H.welcome_page({})) + "\n" + words(H.welcome_view(bot, {}))
    details = bot.tree.get_command("help").extras["details"]
    everything = "\n".join((guide, welcome, H.AD_FEATURES, details))

    wrong = wrong_usages(headings, right)
    check(not wrong, f"the guide writes every command with the options it has ({wrong})")
    with open("README.md", encoding="utf-8") as readme:
        rows = [line.split("`")[1] for line in readme if line.startswith("| `/") and "/owner" not in line]
    wrong = wrong_usages(rows, right)
    check(len(rows) == len(right) and not wrong, f"and so does the README, one row each ({len(rows)}, {wrong})")
    check(
        wrong_usages(["/count <what>", "/stats user [member] [private]", "/nothing"], right)
        == ["/count <what>", "/stats user [member] [private]", "/nothing"],
        "mutation: a missing option, a renamed option and an unknown command are caught",
    )
    unknown = unknown_commands(everything, bot)
    check(not unknown, f"every command quoted in a text exists, with that option ({unknown})")
    check(
        unknown_commands("`/count wat:words` `/analyze_chat` `/setings`", bot) == ["/count wat:words", "/setings"],
        "mutation: a misspelled option or command is caught, and a group's name isn't",
    )

    unnamed = [name for name in right if name != "help" and f"/{name}" not in guide]
    menus = [
        menu
        for kind in (discord.AppCommandType.message, discord.AppCommandType.user)
        for menu in bot.tree.get_commands(type=kind)
    ]
    unnamed += [menu.name for menu in menus if menu.name not in guide]
    check(menus and not unnamed, f"the guide names every command and right-click menu ({unnamed})")

    needs = {c.qualified_name for c in bot.tree.walk_commands() if (c.root_parent or c).default_permissions}
    needs = {name for name in needs if name in right} | {"swearjar settings"}
    unsaid = []
    for name in sorted(needs):
        places = [f"{d}\n{n}\n{v}" for _, d, page in H.HELP_PAGES for n, v in page if f"/{name}" in f"{n}\n{v}"]
        if not any("Manage Server" in place for place in places):
            unsaid.append(name)
    check(len(needs) == 6 and not unsaid, f"the guide says which commands need Manage Server ({needs}, {unsaid})")
    untagged = [
        item.name
        for item in [*bot.tree.walk_commands(), *menus]
        if not isinstance(item, discord.app_commands.Group)
        and item.default_permissions
        and "Manage Server" not in str(item.extras.get("user_perms"))
    ]
    check(not untagged, f"and the /commands page has them as what you need ({untagged})")
    track = next(value for name, value in fields if "Track a Word" in value)
    check("Manage Server" in track, "Track a Word's line says it needs Manage Server")
    banner = next(value for name, value in fields if name == "/banner")
    check("both" in banner and "Manage Server" in banner, f"/banner needs it from you and WordCounter ({banner})")

    vague = re.findall(r"[^\n.]*\b(?:admins?|staff)\b[^\n.]*", everything, re.I)
    check(not vague, f"nothing sends people to an admin or staff where Manage Server is what counts ({vague})")
    for off in (TRACKING_OFF_MESSAGE, JAR_OFF_MESSAGE, NOTHING_COUNTED_MESSAGE):
        check("Manage Server" in off and "dmin" not in off, f"nor does this one ({off})")

    tabs = [label for key, label, _ in SECTIONS if key != "overview"]
    lost = [label for label in tabs if label not in [name for name, _ in fields]]
    check(not lost, f"the guide has a part for every page of /settings, by its name ({lost})")
    voice = next(value for name, value in fields if name.lower() == "voice time")
    check("tage" in voice, "voice time counts in stage channels too")

    paying = next(value for name, value in fields if name == "Paying it off")
    said = [f"{jar.CLEAN_DAY_CREDIT + bonus} units on day {day}" for day, bonus in jar.STREAK_BONUSES.items()]
    said.append(f"every {jar.REPEAT_BONUS_EVERY} days after that")
    check(all(part in paying for part in said), f"the guide has every streak bonus ({said}, {paying})")
    with open("web/templates/_macros.html", encoding="utf-8") as page:
        card = next(line for line in page if "A clean active day" in line)
    footer = earning_footer(JAR_DEFAULTS)
    again = f"then every {jar.REPEAT_BONUS_EVERY} days"
    check(again in card and again in footer, f"and so do /swearjar wallet and the website's jar ({footer}, {card})")

    website = next(value for name, value in fields if name == "Website")
    check(
        all(word in website for word in ("nalytics", "lookup", "banner")),
        f"the website's part names its charts, its lookup and the banner ({website})",
    )
    missing = [word for word in ("`/count`", "`/banner`", "voice", "nalytics") if word not in H.AD_FEATURES]
    check(not missing, f"/ad's card names what WordCounter does now ({missing})")
    check(
        "same banner" not in details and "age-restricted" in details,
        "/help's own text says which picture the welcome has and where it goes",
    )


def menu_of(paginator):
    """The select on the page a guide shows now, or None."""
    return next((item for item in paginator.walk_children() if isinstance(item, discord.ui.Select)), None)


async def guide_menu():
    """The guide has a menu that goes straight to any page, and no page is a wall of text."""
    guide = H.help_paginator(bot_in(), 2)
    titles = ["Welcome", *(title for title, _, _ in H.HELP_PAGES)]
    await guide.get_page_kwargs(guide.get_page(0))
    menu = menu_of(guide)
    options = menu.options if menu else []
    check(
        [option.label for option in options] == titles and [o.label for o in options if o.default] == ["Welcome"],
        f"the menu lists every page and marks the one shown ({[option.label for option in options]})",
    )
    if menu:
        went = []
        guide.go_to = mock.AsyncMock(side_effect=lambda interaction, page: went.append(page))
        for index, option in enumerate(options):
            menu._values = [option.value]
            with mock.patch.object(discord.ui.Select, "values", [option.value]):
                await menu.callback(Press())
            check(went[-1] == index, f"picking {option.label} goes to its page ({went[-1]})")
    longest = max((sum(len(n) + len(v) for n, v in fields), title) for title, _, fields in H.HELP_PAGES)
    check(longest[0] <= 1600, f"no page is longer than 1,600 characters ({longest})")


async def clickable_commands():
    """Command names in the guide and the welcome are mentions people can press, as soon as Discord has said what their IDs are, and plain names until then."""

    def fetched(name, number, *subcommands, kind=discord.AppCommandType.chat_input):
        return discord.app_commands.AppCommand(
            data={
                "id": str(number),
                "application_id": "1",
                "name": name,
                "description": "x",
                "type": kind.value,
                "options": [{"type": 1, "name": sub, "description": "x", "options": []} for sub in subcommands]
                or [{"type": 3, "name": "what", "description": "x"}],
            },
            state=None,
        )

    answers = [
        [
            fetched("count", 5),
            fetched("settings", 6),
            fetched("help", 7),
            fetched("analyze_chat", 8, "whole_server", "swears"),
            fetched("Track a Word", 9, kind=discord.AppCommandType.message),
        ]
    ]
    bot = bot_in(G, tree=SimpleNamespace(fetch_commands=mock.AsyncMock(side_effect=answers)))
    cog = H.HelpCog(bot)

    async def opened():
        press = Press(Room(600))
        with (
            mock.patch.object(discord, "Interaction", (discord.Interaction, Press)),
            mock.patch.object(H, "reply_privately", mock.AsyncMock(return_value=(False, ""))),
        ):
            await H.HelpCog.help_command.callback(cog, press)
        guide = press.answers[0]["view"]
        return "\n".join(words(SimpleNamespace(walk_children=page.walk_children)) for page in guide.pages)

    plain = await opened()
    check(
        "</" not in plain and "**/count <what>" in plain and not bot.tree.fetch_commands.await_count,
        "/help doesn't wait for the IDs, and shows plain names while it has none",
    )
    await H.HelpCog.read_mentions.coro(cog)
    text = await opened()
    check(
        "**</count:5> <what> [channel]" in text and "**</analyze_chat whole_server:8>**" in text,
        "a command's part starts with its mention",
    )
    check("</settings:6>" in text and "`/settings`" not in text, "and so do the names inside a text")
    check(
        "`/analyze_chat`" in text and "`/leaderboard`" in text and "`/count what:bruh channel:#general`" in text,
        "a group, a command Discord doesn't list and an example with options stay as they are",
    )
    check("Track a Word:" not in text and "</Track" not in text, "a right-click menu isn't a mention")

    guild = Guild((1, 0, False, CAN_POST))
    bot.blacklisted = set()
    await cog.on_guild_join(guild)
    welcome = words(guild.text_channels[0].send.await_args.kwargs["view"])
    check("</help:7>" in welcome and "</settings:6>" in welcome, "the welcome's commands can be pressed too")
    check(f"{H.SITE_URL}/dashboard" in welcome, "and it links the dashboard beside /settings")

    bot.tree.fetch_commands = mock.AsyncMock(side_effect=TimeoutError())
    # A timeout is discord.py's own to try again.
    with contextlib.suppress(TimeoutError):
        await H.HelpCog.read_mentions.coro(cog)
    check("</count:5>" in await opened(), "a failed read keeps the ones there are")

    cog = H.HelpCog(bot_in())
    with (
        mock.patch.object(H.tasks.Loop, "start") as start,
        mock.patch.object(H.background, "cancel_loop", mock.AsyncMock()) as stop,
    ):
        await cog.cog_load()
        await cog.cog_unload()
    check(start.call_count == 1 and stop.await_count == 1, "the read starts with the cog and stops with it")


def past_limits(view):
    """What of a message breaks Discord's limits, or was cut to fit them: 4,000 characters of text, 40 components, 1,024 characters of alt text and 512 of a link."""
    items = list(view.walk_children())
    text = sum(len(item.content) for item in items if isinstance(item, discord.ui.TextDisplay))
    problems = []
    if text >= TEXT_BUDGET:
        problems.append(f"{text} characters")
    if len(items) > 40:
        problems.append(f"{len(items)} components")
    for item in items:
        if isinstance(item, discord.ui.MediaGallery):
            problems += [
                f"alt text {len(m.description or '')}" for m in item.items if not 1 <= len(m.description) <= 1024
            ]
        url = getattr(item, "url", None)
        if url is not None and not (url.startswith("https://") and len(url) <= 512):
            problems.append(f"link {url}")
    return problems


async def everything_fits():
    """Every page of the guide, the welcome and the /ad card fit in a message whole, with IDs as long as Discord's get."""
    bot = await load_bot()
    bot._connection.user = SimpleNamespace(id=2**63)
    mentions = {name: f"</{name}:{2**63}>" for name in usages(bot)}
    guide = H.help_paginator(bot, 2, mentions)
    guide.pages = [*guide.pages]
    for number, title in enumerate(["Welcome", *(title for title, _, _ in H.HELP_PAGES)]):
        guide.current_page = number
        await guide.get_page_kwargs(guide.get_page(number))
        problems = past_limits(guide)
        check(not problems and "</" in words(guide), f"the guide's page {title} fits whole ({problems})")
    for name, view in (("welcome", H.welcome_view(bot, mentions)), ("card", H.AdvertisementView(bot))):
        problems = past_limits(view)
        check(not problems, f"the {name} fits whole ({problems})")
        links = [item.url for item in view.walk_children() if isinstance(item, discord.ui.Button)]
        check(
            any(f"client_id={2**63}" in url for url in links) and all(links),
            f"the {name}'s buttons are links, one of them its own invite ({len(links)})",
        )
    too_long = discord.ui.LayoutView()
    too_long.add_item(
        discord.ui.Container(discord.ui.TextDisplay("x" * TEXT_BUDGET), H.gallery(("a", "b", "y" * 1025)))
    )
    check(past_limits(too_long) == [f"{TEXT_BUDGET} characters"], "mutation: a page that fills its room is noticed")


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    for part in (
        everything_fits,
        guide_matches_commands,
        guide_menu,
        clickable_commands,
        ad_failures,
        ad_limits,
        ad_in_command_channels,
        help_goes_where_answers_go,
        forgotten,
        join_failures,
        welcome_places,
        welcome_once,
    ):
        try:
            await part()
        except Exception as error:
            check(False, f"{part.__name__} broke off: {error!r}")
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
