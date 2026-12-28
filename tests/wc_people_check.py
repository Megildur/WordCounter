"""The people and bots counts (cogs/utils/people.py, the same as Botzilla's Source/Utils/People.py): bots are never counted as people, someone in two servers is one person, a server whose member list isn't all loaded adds its missing members as an estimate, a count of None or one that drifted below the cached list never breaks or stays an estimate, an unavailable server is still counted, the one count of everybody is kept for a while (a floor for less long) and leaves banned servers out, and the support server's join and leave card shows people and bots apart. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_people_check.py
"""

import os
import sys
import types
from unittest import mock

import discord

sys.path.insert(0, os.getcwd())
import Server_log  # noqa: E402
from cogs.utils import people  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def server(humans=(), bots=(), member_count=None, unavailable=False):
    members = [types.SimpleNamespace(id=uid, bot=False) for uid in humans]
    members += [types.SimpleNamespace(id=uid, bot=True) for uid in bots]
    return types.SimpleNamespace(members=members, member_count=member_count, unavailable=unavailable)


def counts():
    whole = people.guild_counts(server((1, 2, 3), (90,), member_count=4))
    check(whole == people.GuildCounts(3, 1, True), f"a loaded server splits into people and bots ({whole})")
    unloaded = people.guild_counts(server((1, 2), (90,), member_count=10))
    check(
        unloaded == people.GuildCounts(9, 1, False),
        f"members missing from the cache are added as people, as an estimate ({unloaded})",
    )
    unknown = people.guild_counts(server((1, 2, 3), (90,), member_count=None))
    check(unknown == people.GuildCounts(3, 1, False), f"no member count from Discord doesn't break it ({unknown})")
    drifted = people.guild_counts(server((1, 2, 3, 4), (90,), member_count=4))
    check(
        drifted == people.GuildCounts(4, 1, True),
        f"a count that drifted below the cached list is exact, not an estimate for good ({drifted})",
    )
    gone = people.guild_counts(server((1, 2), (90,), member_count=3, unavailable=True))
    check(gone == people.GuildCounts(2, 1, False), f"an unavailable server is counted as an estimate ({gone})")
    empty = people.guild_counts(types.SimpleNamespace(member_count=None))
    check(empty == people.GuildCounts(0, 0, False), f"a server with nothing known is 0 ({empty})")
    only_bots = people.guild_counts(server((), (90, 91), member_count=2))
    check(only_bots.humans == 0 and only_bots.bots == 2, "bots are never people")
    nameless = types.SimpleNamespace(members=[types.SimpleNamespace(bot=False)] * 3, member_count=3)
    try:
        counted = people.guild_counts(nameless)
    except AttributeError as error:
        counted = error
    check(counted == people.GuildCounts(3, 0, True), f"counting one server never collects its members' IDs ({counted})")


def reach():
    check(people.people_in([]) == people.Reach(0, 0, True), "no servers reach nobody")
    a = server((1, 2, 3), (90,), member_count=4)
    b = server((2, 3, 4), (90, 91), member_count=5)
    both = people.people_in([a, b])
    check(both == people.Reach(4, 6, True), f"someone in two servers is one person, and two across servers ({both})")
    unloaded = server((1,), (92,), member_count=12)
    estimate = people.people_in([a, None, unloaded])
    check(
        # Person 1 is in both servers, and 10 of the second one's 12 members are missing from the cache.
        estimate == people.Reach(3 + 10, 3 + 1 + 10, False),
        f"a server not all loaded adds its missing members to both, as an estimate; None is skipped ({estimate})",
    )
    unknown = people.people_in([a, server((1, 6), (), member_count=None)])
    check(unknown == people.Reach(4, 5, False), f"no member count doesn't break it ({unknown})")
    drifted = people.people_in([server((1, 2, 3), (90,), member_count=2)])
    check(drifted == people.Reach(3, 3, True), f"a count below the cached list is exact ({drifted})")
    gone = people.people_in([a, server((7,), (), member_count=1, unavailable=True)])
    check(gone == people.Reach(4, 4, False), f"an unavailable server stays in the count, as an estimate ({gone})")


class Watched:
    """A server that counts how often its members are read, like discord.py's `Guild.members`, which builds a new list of them each time."""

    def __init__(self, guild_id, humans, member_count=None, unavailable=False, chunked=True):
        self.id = guild_id
        self.member_count = len(humans) if member_count is None else member_count
        self.unavailable = unavailable
        self.chunked = chunked
        self.walks = 0
        self._members = [types.SimpleNamespace(id=uid, bot=False) for uid in humans]

    @property
    def members(self):
        self.walks += 1
        return list(self._members)


def everyone():
    """The one count of people, which every visit to the home page asks for."""
    now = 1_000.0
    with mock.patch.object(people.time, "monotonic", lambda: now):
        # Discord's count stays below the cached list, so guild.chunked never says yes again.
        drifted = Watched(1, (1, 2, 3, 4), member_count=3, chunked=False)
        bot = types.SimpleNamespace(guilds=[drifted])
        answers = [people.unique_users(bot) for _ in range(5)]
        check(answers == [(4, True)] * 5, f"a count that drifted below the list is a full one ({answers})")
        check(drifted.walks == 1, f"and it is kept: the members are walked once for five visits ({drifted.walks})")
        now += 61
        people.unique_users(bot)
        check(drifted.walks == 2, "after a minute it is counted again")

        loading = Watched(2, (1, 2), member_count=50, chunked=False)
        bot = types.SimpleNamespace(guilds=[loading])
        answers = [people.unique_users(bot) for _ in range(5)]
        check(answers == [(2, False)] * 5, f"a list still loading gives a floor ({answers})")
        check(loading.walks == 1, f"which is kept too, or every visit would walk every member ({loading.walks})")
        now += 16
        loading.member_count = 2
        check(people.unique_users(bot) == (2, True), "but only for some seconds, because it grows")

        outage = types.SimpleNamespace(guilds=[Watched(3, (1,), unavailable=True)])
        check(people.unique_users(outage) == (1, False), "a server in an outage makes it a floor")

        other = types.SimpleNamespace(guilds=[Watched(4, (7, 8, 9))])
        check(people.unique_users(other) == (3, True), "another bot's count is its own")
        check(people.unique_users(bot) == (2, True), "and doesn't take the first one's place")
        servers, other.guilds = other.guilds, []
        check(people.unique_users(other) == (0, True), "with no servers there is nobody")
        other.guilds = [*servers, Watched(5, (10,))]
        check(people.unique_users(other) == (4, True), "and what was kept from before is forgotten")

        banned = Watched(6, (20, 21), member_count=90, chunked=False)
        bot = types.SimpleNamespace(guilds=[Watched(7, (1, 20)), banned], blacklisted={6})
        check(people.unique_users(bot) == (2, True), "a banned server's members aren't people WordCounter reaches")
        check(people.unique_users(None) == (0, True), "no bot reaches nobody")

        # The owner's analytics page and the home page share one walk.
        whole, part = Watched(8, (1, 2, 3)), Watched(9, (3, 4), member_count=12, chunked=False)
        banned = Watched(10, (30,))
        bot = types.SimpleNamespace(guilds=[whole, part, banned], blacklisted={10})
        found = people.reach(bot)
        check(found == people.Reach(4 + 10, 3 + 12, False), f"the reach adds the members not loaded yet ({found})")
        check(people.unique_users(bot) == (4, False), "while the count of everybody stays a floor")
        check(people.reach(bot) == found, "asked again, the reach is the same")
        check((whole.walks, part.walks, banned.walks) == (1, 1, 0), "and the members were walked once for all of it")
        now += 16
        people.unique_users(bot)
        people.reach(bot)
        check((whole.walks, part.walks) == (2, 2), "an estimate is made again after some seconds, once for both")
        bot.guilds = []
        check(people.reach(bot) == people.Reach(0, 0, True), "with no servers it reaches nobody")


def words():
    said = people.people_and_bots(people.GuildCounts(1_234, 3, True))
    check(said == "1,234 people, 3 bots", f"people and bots ({said})")
    said = people.people_and_bots(people.GuildCounts(1, 1, True))
    check(said == "1 person, 1 bot", f"one of each ({said})")
    said = people.people_and_bots(people.GuildCounts(12, 0, False))
    check(said == "about 12 people, 0 bots", f"an estimate says so ({said})")


def server_log_card():
    guild = server((1, 2), (90, 91, 92), member_count=5)
    guild.name, guild.icon = "Kaiju Club", None
    bot = types.SimpleNamespace(guilds=[1, 2, 3])
    view = Server_log.guild_log_view(bot, guild, "Dee", joined=True)
    said = "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))
    check("2 people, 3 bots" in said, f"the join card shows people and bots apart ({said!r})")
    guild.member_count = 40
    view = Server_log.guild_log_view(bot, guild, "Dee", joined=False)
    said = "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))
    check("about 37 people, 3 bots" in said, f"and an estimate while the list isn't all loaded ({said!r})")


counts()
reach()
everyone()
words()
server_log_card()
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
