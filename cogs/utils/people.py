"""The one count of how many people WordCounter reaches: every person in a server with it, once, bots and banned servers left out.

The home page, the start-up log and the live stats panel all use this, so the number never differs between them. A bot is never counted as a person here or anywhere else WordCounter reports its reach.

`guild_counts` splits one server into people and bots, for the server banner's member total and the support server's join and leave notices. `people_in` counts the people across a set of servers, and `reach` does so for all of them, for the owner's analytics page. The counts are made the same way as in Botzilla's `Source/Utils/People.py`.
"""

from __future__ import annotations
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from cogs.utils import blacklist

# The count walks every cached member, which is slow with a very large cache, and a busy home page asks for it on every visit. So it is kept for a while, and a count that is still growing for less long.
CACHE_SECONDS = 60
FLOOR_CACHE_SECONDS = 15


def unique_users(bot: Any) -> tuple[int, bool]:
    """(people, complete): how many different non-bot members share a server with WordCounter, and whether every server's member list is fully loaded. While one isn't, or a server is in an outage, the count is a floor. Banned servers are left out. What was counted is kept on the bot itself, for `reach` too."""
    known, everywhere = _everyone(bot)
    return known, everywhere.exact


def reach(bot: Any) -> Reach:
    """`people_in` for every server with WordCounter but the banned ones, from the same kept count as `unique_users`. Members not loaded yet are added here, and left out there."""
    return _everyone(bot)[1]


def _everyone(bot: Any) -> tuple[int, Reach]:
    """(different people in the member cache, the reach) over all the bot's servers, counted again once what the bot keeps is too old."""
    guilds = list(getattr(bot, "guilds", None) or ())
    if not guilds:
        if bot is not None:
            bot.people_counted = None
        return 0, Reach(0, 0, True)
    kept = getattr(bot, "people_counted", None)
    if kept is not None and time.monotonic() < kept[0]:
        return kept[1], kept[2]
    banned = blacklist.ids(bot)
    known, everywhere = _count(guild for guild in guilds if getattr(guild, "id", None) not in banned)
    seconds = CACHE_SECONDS if everywhere.exact else FLOOR_CACHE_SECONDS
    bot.people_counted = (time.monotonic() + seconds, known, everywhere)
    return known, everywhere


@dataclass(frozen=True)
class GuildCounts:
    humans: int
    bots: int
    exact: bool  # false while the server's member list isn't all loaded, so `humans` is an estimate


@dataclass(frozen=True)
class Reach:
    unique: int  # different people across the servers, each counted once
    across_servers: int  # the same people summed server by server, so someone in three servers counts three times
    exact: bool


def _tally(guild: Any, into: set[int] | None = None) -> tuple[int, int, int, bool]:
    """(the people in the member cache, the bots in it, the members missing from it, exact). The people's IDs are added to `into` when it is given. Missing members are counted as people, because Discord's count doesn't say how many of them are bots. That count can stay off from the cached list for good, and discord.py's `guild.chunked` only says yes when the two are equal, so it isn't asked: a count at or below the cached list means every member is there."""
    members = getattr(guild, "members", None) or ()
    people = 0
    for member in members:
        if not member.bot:
            people += 1
            if into is not None:
                into.add(member.id)
    total = getattr(guild, "member_count", None)
    missing = max(0, (total or 0) - len(members))
    exact = total is not None and not missing and not getattr(guild, "unavailable", False)
    return people, len(members) - people, missing, exact


def guild_counts(guild: Any) -> GuildCounts:
    """People and bots in one server. Members not in the cache yet are added as people from Discord's member count, which makes the result an estimate (`exact` false)."""
    people, bots, missing, exact = _tally(guild)
    return GuildCounts(people + missing, bots, exact)


def people_in(guilds: Iterable[Any]) -> Reach:
    """Different people across these servers, bots left out, and the same people summed server by server. A server whose member list isn't all loaded adds its missing members to both, as people in no other server, and makes the result an estimate. The caller leaves out banned servers."""
    return _count(guilds)[1]


def _count(guilds: Iterable[Any]) -> tuple[int, Reach]:
    """(different people in these servers' member cache, `people_in` of them), from one walk over the members."""
    people: set[int] = set()
    missing = across = 0
    exact = True
    for guild in guilds:
        if guild is None:
            continue
        here, _, extra, known = _tally(guild, people)
        missing += extra
        across += here + extra
        exact = exact and known
    return len(people), Reach(len(people) + missing, across, exact)


def people_and_bots(counts: GuildCounts) -> str:
    """A server's members as "12 people, 3 bots", with "about" in front while its member list isn't all loaded."""
    people = f"{counts.humans:,} {'person' if counts.humans == 1 else 'people'}"
    bots = f"{counts.bots:,} bot{'' if counts.bots == 1 else 's'}"
    return f"{'' if counts.exact else 'about '}{people}, {bots}"
