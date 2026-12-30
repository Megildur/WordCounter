"""Checks how /analyze_chat searches, crawls and answers its commands, with the real cog on the real database methods (over SQLite), as wc_analysis_state_check does. Only Discord's answers are made up.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_analyze_chat_check.py
"""

import asyncio
import os
import sys
import traceback
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from hidden_channels import GUILD, member_payload, role_payload  # noqa: E402
from wc_analysis_state_check import ANN, GENERAL, World, ago  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs.utils.rules import KeywordRule  # noqa: E402

FAILS = []
SCENARIOS = []
MUTED, STAFF = 555, 777


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def scenario(method):
    SCENARIOS.append(method)
    return method


def hit(message_id, channel_id, text, user_id=ANN, **marks):
    """A message as Discord's search sends it. `marks` is what it says of the message being a hit, which it can leave out."""
    return {
        "id": str(message_id),
        "channel_id": str(channel_id),
        "author": {"id": str(user_id)},
        "content": text,
        "type": 0,
        "attachments": [],
        **marks,
    }


def searchable(world, groups):
    """Has Discord's search answer with these groups of messages, each found by its hit, newest first. Returns the `max_id` of every request."""
    asked = []

    async def request(_route, *, params):
        asked.append(params["max_id"])
        found = [group for group in groups if int(group[-1]["id"]) < params["max_id"]]
        found.sort(key=lambda group: -int(group[-1]["id"]))
        return {"messages": found[: params["limit"]], "total_results": len(groups)}

    world.bot.http.request = request
    return asked


async def analyze(world, target):
    """Counts one member, given as the command gives them: read from the interaction, whether or not the cache has them."""
    interaction = world.interaction()
    with world.discord():
        await world.cog.run_member(interaction, target)
    return interaction


# WC-C07-01


def not_cached(world, *role_ids):
    """ANN as the interaction brings them, with roles, in a server whose cache doesn't have them."""
    for role_id in (MUTED, STAFF):
        role = discord.Role(guild=world.guild, state=world.state, data=role_payload(role_id, 2))
        world.guild._roles[role_id] = role
    world.guild._members.pop(ANN, None)
    return discord.Member(data=member_payload(ANN, *role_ids), guild=world.guild, state=world.state)


@scenario
async def the_picked_member_keeps_their_roles():
    """The command brings the member with their roles, so the role rules hold for them also when the cache doesn't have them and Discord doesn't send them either."""

    async def no_answer(*_args, **_options):
        raise TimeoutError

    for path in ("search", "history"):
        for role_id, words, keywords in ((MUTED, {}, {}), (STAFF, {ANN: 3}, {"secret": 1})):
            world = World()
            await world.db.enable_whole_server(GUILD)
            await world.db.save_settings(GUILD, {}, ignored_roles=[MUTED])
            await world.db.add_keywords(GUILD, ["secret"])
            await world.db.save_keyword_rule(GUILD, KeywordRule("secret", people_mode="only", roles=frozenset({STAFF})))
            target = not_cached(world, role_id)
            message_id = world.say(GENERAL, ANN, "a secret word", days=2)
            if path == "search":
                searchable(world, [[hit(message_id, GENERAL, "a secret word", hit=True)]])
            with mock.patch.object(discord.Guild, "query_members", no_answer), mock.patch.object(A.log, "warning"):
                interaction = await analyze(world, target)
            found = dict(world.rows("SELECT keyword, count FROM keyword_user WHERE guild_id = ?", GUILD))
            check(
                world.words == words and found == keywords,
                f"{path}: a member with role {role_id} counts by the rules for it ({world.words}, {found})",
            )
            shown = interaction.card.views[-1].walk_children()
            pictures = [item for item in shown if isinstance(item, discord.ui.Thumbnail)]
            check(len(pictures) == 1, f"{path}: and the summary shows their avatar")


@scenario
async def only_the_hits_of_a_search_count():
    """Discord sends a hit with messages from around it. One by the same member that isn't marked would move the search past everything sent between the two."""
    ids = {name: ago(days=days) for name, days in (("around", 9), ("other", 5), ("hit", 2))}
    groups = [
        [hit(ids["around"], GENERAL, "around it"), hit(ids["hit"], GENERAL, "one", hit=True)],
        [hit(ids["other"], 2000, "one two", hit=True)],
    ]
    world = World()
    await world.db.enable_whole_server(GUILD)
    asked = searchable(world, groups)
    await analyze(world, world.guild.get_member(ANN))
    check(world.words == {ANN: 3}, f"what was sent between a hit and the message around it is counted ({world.words})")
    check(ids["around"] not in asked, "and the search never goes on from a message that isn't a hit")

    unmarked = {"messages": [[hit(5, GENERAL, "x")], [hit(4, GENERAL, "y", hit=False), hit(3, GENERAL, "z", hit=True)]]}
    found = A.AnalyzeChat._author_hits(unmarked, ANN, 10)
    check(sorted(found) == [3, 5], f"a group in which nothing is marked is taken whole ({sorted(found)})")


async def main():
    for method in SCENARIOS:
        try:
            await asyncio.wait_for(method(), 10)
        except Exception as error:
            traceback.print_exc()
            check(False, f"{method.__name__} ran to its end ({type(error).__name__}: {error})")
    print(f"\n{len(FAILS)} failed" if FAILS else "\nAll checks passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    # Set before the cog is used, so no check waits for a retry or for the next search.
    A.CRAWL_RETRY_SECONDS = 0.01
    A.SEARCH_INTERVAL = 0.0
    sys.exit(asyncio.run(main()))
