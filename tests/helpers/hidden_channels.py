"""A server read by discord.py's own ConnectionState, with channels Discord hides from WordCounter in it, for tests of what the cache says about them. Call `discord_shims.install_channel_obfuscation_shim()` first when a test needs the channels' flags, as Main.py does."""

import types

import discord

GUILD, ME, ADMIN_ROLE = 100, 7, 300
HIDDEN = 1 << 17
CHANNEL_TYPES = {"text": 0, "voice": 2, "category": 4, "stage": 13, "forum": 15}


def channel_payload(kind, channel_id, *, hidden=False, name=None, flags=None, **more):
    """What Discord sends for a channel. A hidden one has the made-up name and the one made-up overwrite."""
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
    return data | more


def server(channels=(), permissions=8):
    """discord.py's own ConnectionState with one server in it, where the bot is an administrator as far as the cache knows, or has just `permissions`."""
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
                role | {"id": str(ADMIN_ROLE), "position": 1, "permissions": str(permissions)},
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


def thread_in(guild, parent_id):
    return discord.Thread(
        guild=guild,
        state=guild._state,
        data={
            "id": str(parent_id + 1000),
            "guild_id": str(GUILD),
            "parent_id": str(parent_id),
            "owner_id": "1",
            "name": "a-thread",
            "type": 11,
            "message_count": 0,
            "member_count": 0,
            "rate_limit_per_user": 0,
            "thread_metadata": {
                "archived": False,
                "auto_archive_duration": 60,
                "archive_timestamp": "2026-01-01T00:00:00+00:00",
            },
        },
    )
