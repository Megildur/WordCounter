"""Who is in a server, for the website's live checks: the member list first, then Discord. Botzilla's Source/Utils/MemberLookup.py does the same job under the same names.

- `find_member` asks Discord about someone the list doesn't have, whatever `guild.chunked` says: that only compares the list's length with Discord's own count, which can agree while somebody is missing. Discord is asked once at a time about each person in each server, and the answer counts for a few seconds (after that it goes at the next lookup, and 2,000 are kept at most), so a page and the requests it makes don't each ask.
- `look_in` asks about one person in several servers, within a time limit.
- `watch` forgets a kept answer the moment an event says it may not hold any more. A member whose roles change is put in the list by discord.py, which is why the list is always asked first, and a kept member reads its roles' permissions from the server, so a permission taken away counts on the very next request.
"""

from __future__ import annotations
import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any, NamedTuple
import discord
from cogs.utils.resilience import NETWORK_ERRORS

log = logging.getLogger("web")
# How long an answer from Discord counts: a member it found, and someone it said isn't in the server.
FOUND_SECONDS = 15.0
NOT_THERE_SECONDS = 20.0
# How many answers are kept; past it the one used longest ago goes first.
KEPT_LIMIT = 2000
# How long Discord may take to say whether someone is in one server.
LOOKUP_SECONDS = 5.0
# How many times one lookup asks, when events keep making its answers old before they can be used.
TRIES = 3
# How many servers `look_in` asks about at once.
AT_ONCE = 4


class Unanswered(Exception):
    """Discord couldn't say whether someone is in a server. It is never kept, so the next request asks again."""


class Kept(NamedTuple):
    at: float
    # A new gateway session makes new objects for every server, and an answer for an old one doesn't count.
    guild: Any
    member: Any


_kept: OrderedDict[tuple[int, int], Kept] = OrderedDict()
_asking: dict[tuple[int, int], tuple[Any, asyncio.Task[Any]]] = {}


async def _ask(guild: Any, user_id: int) -> Any:
    try:
        async with asyncio.timeout(LOOKUP_SECONDS):
            return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    except (discord.HTTPException, *NETWORK_ERRORS, RuntimeError) as error:
        # discord.py raises a dropped connection as it is, and a RuntimeError while its session is closed (before the login and as the bot stops).
        log.warning("Discord didn't answer a server member lookup (%s)", getattr(error, "status", type(error).__name__))
        raise Unanswered from error


def _still_good(key: tuple[int, int], guild: Any) -> Kept | None:
    kept = _kept.get(key)
    if kept is None:
        return None
    seconds = NOT_THERE_SECONDS if kept.member is None else FOUND_SECONDS
    if kept.guild is not guild or time.monotonic() - kept.at >= seconds:
        del _kept[key]
        return None
    _kept.move_to_end(key)
    return kept


def _keep(key: tuple[int, int], guild: Any, member: Any) -> None:
    now = time.monotonic()
    longest = max(FOUND_SECONDS, NOT_THERE_SECONDS)
    for old in [other for other, kept in _kept.items() if now - kept.at >= longest]:
        del _kept[old]
    _kept[key] = Kept(now, guild, member)
    _kept.move_to_end(key)
    while len(_kept) > KEPT_LIMIT:
        _kept.popitem(last=False)


def _start(key: tuple[int, int], guild: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(_ask(guild, key[1]))
    _asking[key] = (guild, task)

    def ended(task: asyncio.Task[Any]) -> None:
        # Read even when nobody waits any more, or asyncio logs the error as one nobody looked at.
        failed = task.cancelled() or task.exception() is not None
        # One that was forgotten while Discord answered may be from before the change, so it isn't kept and whoever waits asks again.
        if _asking.get(key, (None, None))[1] is not task:
            return
        del _asking[key]
        if not failed:
            _keep(key, guild, task.result())

    task.add_done_callback(ended)
    return task


async def find_member(guild: Any, user_id: int) -> Any:
    """Someone's member in `guild` as it is now, or None when they aren't in it. Raises Unanswered when Discord can't say."""
    key = (guild.id, user_id)
    for _ in range(TRIES):
        member = guild.get_member(user_id)
        if member is not None:
            return member
        kept = _still_good(key, guild)
        if kept is not None:
            return kept.member
        asked, task = _asking.get(key, (None, None))
        if task is None or asked is not guild:
            task = _start(key, guild)
        # Someone who closes the page doesn't stop the lookup others wait for. What it found is read at the top of the loop, so an event that came with the answer counts too.
        await asyncio.shield(task)
    raise Unanswered


async def look_in(guilds: Iterable[Any], user_id: int, seconds: float) -> dict[int, Any]:
    """{server ID: the person's member there, or None when they aren't in it} for each of `guilds` that is answered about within `seconds`."""
    answers: dict[int, Any] = {}
    free = asyncio.Semaphore(AT_ONCE)

    async def look(guild: Any) -> None:
        async with free:
            with contextlib.suppress(Unanswered):
                answers[guild.id] = await find_member(guild, user_id)

    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await asyncio.gather(*(look(guild) for guild in guilds))
    return answers


def forget(guild_id: int | None = None, user_id: int | None = None) -> None:
    """Drops what is kept or being asked about one person in one server, about everyone in a server, about a person everywhere, or (with neither) all of it."""
    for held in (_kept, _asking):
        if guild_id is not None and user_id is not None:
            held.pop((guild_id, user_id), None)
            continue
        for key in [k for k in held if guild_id in (None, k[0]) and user_id in (None, k[1])]:
            del held[key]


async def on_raw_member_remove(payload: discord.RawMemberRemoveEvent) -> None:
    # The one event Discord's removal always gives; `on_member_remove` comes only for someone in the list.
    forget(payload.guild_id, payload.user.id)


async def on_member_remove(member: discord.Member) -> None:
    forget(member.guild.id, member.id)


async def on_member_join(member: discord.Member) -> None:
    forget(member.guild.id, member.id)


async def on_member_update(_before: discord.Member, after: discord.Member) -> None:
    forget(after.guild.id, after.id)


async def on_guild_role_update(_before: discord.Role, after: discord.Role) -> None:
    forget(after.guild.id)


async def on_guild_role_delete(role: discord.Role) -> None:
    forget(role.guild.id)


async def on_guild_update(_before: discord.Guild, after: discord.Guild) -> None:
    # The owner may have changed.
    forget(after.id)


async def on_guild_remove(guild: discord.Guild) -> None:
    forget(guild.id)


async def on_guild_unavailable(guild: discord.Guild) -> None:
    forget(guild.id)


async def on_ready() -> None:
    # A new session: what changed while it was away had no events.
    forget()


LISTENERS = (
    on_raw_member_remove,
    on_member_remove,
    on_member_join,
    on_member_update,
    on_guild_role_update,
    on_guild_role_delete,
    on_guild_update,
    on_guild_remove,
    on_guild_unavailable,
    on_ready,
)


def watch(bot: Any) -> None:
    """Starts listening for what makes a kept answer old. The website calls it as it starts, and `unwatch` as it stops. A bot with no events (the website run by itself) has nothing to listen to."""
    if hasattr(bot, "add_listener"):
        for listener in LISTENERS:
            bot.add_listener(listener)


def unwatch(bot: Any) -> None:
    if hasattr(bot, "remove_listener"):
        for listener in LISTENERS:
            bot.remove_listener(listener)
    for _, task in _asking.values():
        task.cancel()
    forget()
