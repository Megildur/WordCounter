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

    def __init__(self, channel=None, guild_id=G, user_id=2, member=CAN_POST, bot=CAN_POST, at=0.0, lose=()):
        self.type = discord.InteractionType.application_command
        self.user = mock.MagicMock(spec=discord.Member, id=user_id, is_timed_out=lambda: False)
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
        press = Press(room)
        raised = await ad(press)
        room.fail = None
        retry = Press(room, at=1)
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


async def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    for part in (ad_failures, join_failures):
        try:
            await part()
        except Exception as error:
            check(False, f"{part.__name__} broke off: {error!r}")
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
