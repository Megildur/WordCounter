"""A server read by discord.py's own ConnectionState, with channels Discord hides from WordCounter in it, for tests of what the cache says about them. Call `discord_shims.install_channel_obfuscation_shim()` first when a test needs the channels' flags, as Main.py does."""

import types

import discord

GUILD, ME, ADMIN_ROLE = 100, 7, 300
HIDDEN = 1 << 17
CHANNEL_TYPES = {"text": 0, "voice": 2, "category": 4, "stage": 13, "forum": 15}


def overwrite(target_id, *, allow=0, deny=0, member=False):
    return {"id": str(target_id), "type": int(member), "allow": str(int(allow)), "deny": str(int(deny))}


def channel_payload(kind, channel_id, *, hidden=False, name=None, flags=None, overwrites=(), **more):
    """What Discord sends for a channel. A hidden one has the made-up name and the one made-up overwrite, whatever else is asked for."""
    data = {
        "id": str(channel_id),
        "guild_id": str(GUILD),
        "type": CHANNEL_TYPES[kind],
        "name": name or ("___hidden___" if hidden else f"a-{kind}"),
        "position": 1,
        "permission_overwrites": [overwrite(GUILD, deny=1 << 10)] if hidden else list(overwrites),
        "flags": HIDDEN if hidden else 0,
    }
    if flags is not None:
        data["flags"] = flags
    if kind in ("voice", "stage"):
        data |= {"bitrate": 64000, "user_limit": 0}
    if kind == "forum":
        data |= {"available_tags": [], "default_forum_layout": 0}
    return data | more


def role_payload(role_id, position, permissions=0, name="x"):
    look = {"color": 0, "hoist": False, "managed": False, "mentionable": False, "flags": 0}
    return look | {"id": str(role_id), "name": name, "position": position, "permissions": str(int(permissions))}


def member_payload(user_id, *role_ids, name="Someone", bot=False):
    return {
        "user": {"id": str(user_id), "username": name, "discriminator": "0", "avatar": None, "bot": bot},
        "roles": [str(role_id) for role_id in role_ids],
        "joined_at": "2026-01-01T00:00:00+00:00",
        "flags": 0,
    }


def server(channels=(), permissions=8, *, everyone=0, roles=(), members=()):
    """discord.py's own ConnectionState with one server in it, where the bot is an administrator as far as the cache knows, or has just `permissions`."""
    client = discord.Client(intents=discord.Intents.all())
    state = client._connection
    state.user = types.SimpleNamespace(id=ME)
    guild = discord.Guild(
        state=state,
        data={
            "id": str(GUILD),
            "name": "Server",
            "owner_id": "1",
            "roles": [
                role_payload(GUILD, 0, everyone),
                role_payload(ADMIN_ROLE, 1, permissions),
                *roles,
            ],
            "members": [member_payload(ME, ADMIN_ROLE, name="WordCounter", bot=True), *members],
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
