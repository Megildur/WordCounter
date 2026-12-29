"""Checks that no menu, answer or log passes off the name Discord makes up for a channel WordCounter can't see as the channel's own. The servers are built by discord.py's own ConnectionState.

Run from the WordCounter repo root:
    python tests/wc_hidden_channel_names_check.py
"""

import asyncio
import logging
import os
import sys
import types

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from hidden_channels import channel_payload, member_payload, server, thread_in  # noqa: E402

import Errors  # noqa: E402
from cogs.counter_cmds import LeaderboardPaginator, SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402
from cogs.utils import components, discord_shims, lookup  # noqa: E402
from web.dashboard import channel_label  # noqa: E402

FAILS = []
CATEGORY, HIDDEN, INSIDE, SEEN, SEEN_CATEGORY, GONE = 40, 41, 42, 43, 44, 49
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
    on_the_website()
    await places()
    await error_log()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
