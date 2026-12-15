"""The people and bots counts (cogs/utils/people.py, the same as Botzilla's Source/Utils/People.py): bots are never counted as people, someone in two servers is one person, a server whose member list isn't all loaded adds its missing members as an estimate, a count of None or one that drifted below the cached list never breaks or stays an estimate, an unavailable server is still counted, and the support server's join and leave card shows people and bots apart. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_people_check.py
"""

import os
import sys
import types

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
words()
server_log_card()
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
