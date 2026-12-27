"""Contract tests for cogs/utils/discord_shims.py, one per shim: the private parts of discord.py (and of asyncmy) that WordCounter leans on still look and work the way it expects, so an upgrade that changes one fails here instead of on the live bot.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_private_hooks_check.py
"""

import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())

import discord  # noqa: E402

from cogs import stats_panel  # noqa: E402
from cogs.utils import discord_shims  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


GUILD, ME, ADMIN_ROLE = 100, 7, 300
HIDDEN = 1 << 17
CHANNEL_TYPES = {"text": 0, "voice": 2, "category": 4, "stage": 13, "forum": 15}


def channel_payload(kind, channel_id, *, hidden=False, name=None, flags=None):
    data = {
        "id": str(channel_id),
        "guild_id": str(GUILD),
        "type": CHANNEL_TYPES[kind],
        "name": name or ("___hidden___" if hidden else f"a-{kind}"),
        "position": 1,
        "permission_overwrites": [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(1 << 10)}] if hidden else [],
        "flags": HIDDEN if hidden else 0,
    }
    if flags is not None:
        data["flags"] = flags
    if kind in ("voice", "stage"):
        data |= {"bitrate": 64000, "user_limit": 0}
    if kind == "forum":
        data |= {"available_tags": [], "default_forum_layout": 0}
    return data


def server(channels=()):
    """discord.py's own ConnectionState with one server in it, where the bot is an administrator as far as the cache knows."""
    client = discord.Client(intents=discord.Intents.all())
    state = client._connection
    state.user = types.SimpleNamespace(id=ME)
    role = {"name": "x", "color": 0, "hoist": False, "managed": False, "mentionable": False, "flags": 0}
    guild = discord.Guild(
        state=state,
        data={
            "id": str(GUILD),
            "name": "Server",
            "owner_id": "1",
            "roles": [
                role | {"id": str(GUILD), "position": 0, "permissions": "0"},
                role | {"id": str(ADMIN_ROLE), "position": 1, "permissions": "8"},
            ],
            "members": [
                {
                    "user": {
                        "id": str(ME),
                        "username": "WordCounter",
                        "discriminator": "0",
                        "avatar": None,
                        "bot": True,
                    },
                    "roles": [str(ADMIN_ROLE)],
                    "joined_at": "2026-01-01T00:00:00+00:00",
                    "flags": 0,
                }
            ],
            "channels": list(channels),
        },
    )
    state._add_guild(guild)
    return client, state, guild


def obfuscated_channels():
    """channel-obfuscated-flag"""
    before_install = server(
        [channel_payload("text", 900, hidden=True), channel_payload("text", 901, name="___hidden___")]
    )
    discord_shims.install_channel_obfuscation_shim()
    installed = discord.abc.GuildChannel._fill_overwrites
    discord_shims.install_channel_obfuscation_shim()
    check(
        discord.abc.GuildChannel._fill_overwrites is installed,
        "the channel flags are kept by one wrapper, however often it's installed",
    )

    for number, kind in enumerate(CHANNEL_TYPES):
        hidden_id, seen_id = 10 + number, 20 + number
        client, state, guild = server([channel_payload(kind, hidden_id, hidden=True), channel_payload(kind, seen_id)])
        hidden, seen = guild.get_channel(hidden_id), guild.get_channel(seen_id)
        check(
            discord_shims.is_obfuscated_channel(hidden) and not discord_shims.is_obfuscated_channel(seen),
            f"a {kind} channel Discord hides is told apart from one it doesn't",
        )
        updates = []
        state.dispatch = lambda name, *args, into=updates: into.append((name, args))
        state.parse_channel_update(channel_payload(kind, hidden_id))
        state.parse_channel_update(channel_payload(kind, hidden_id, hidden=True))
        changes = [
            tuple(discord_shims.is_obfuscated_channel(channel) for channel in args)
            for name, args in updates
            if name == "guild_channel_update"
        ]
        # The second update's channels are the ones held by the first event too, so only the copies from before each update are frozen.
        check(
            [change[0] for change in changes] == [True, False] and changes[-1][1] is True,
            f"a {kind} channel's update keeps whether it was hidden before and after ({changes})",
        )
        check(
            stats_panel.missing_in(hidden) == ("View Channel", "Send Messages", "Attach Files")
            and stats_panel.missing_in(seen) == (),
            f"a hidden {kind} channel can't hold the stats panel, even while the cache still says the bot is an administrator",
        )

    look_alike = channel_payload("text", 30, hidden=True, flags=0)
    guild = server([look_alike])[2]
    check(
        not discord_shims.is_obfuscated_channel(guild.get_channel(30)),
        "a real channel someone named ___hidden___ isn't taken for a hidden one",
    )
    guild = before_install[2]
    check(
        discord_shims.is_obfuscated_channel(guild.get_channel(900))
        and not discord_shims.is_obfuscated_channel(guild.get_channel(901)),
        "a channel whose flags weren't kept is told by its name and its one overwrite together",
    )
    check(
        not discord_shims.is_obfuscated_channel(None)
        and not discord_shims.is_obfuscated_channel(mock.MagicMock())
        and discord_shims.is_obfuscated_channel(types.SimpleNamespace(is_obfuscated=lambda: True)),
        "no channel is not hidden, and a discord.py that can tell by itself is believed",
    )


def main():
    obfuscated_channels()
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
