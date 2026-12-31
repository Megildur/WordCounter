r"""Checks the /help guide, /ad and the welcome message (`cogs/help.py`): what they say when Discord fails, where they post, and that the guide's text matches the commands the bot really has.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_help_check.py
"""

import asyncio
import datetime
import logging
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402
import discord  # noqa: E402

from cogs import help as H  # noqa: E402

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


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    for part in (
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
