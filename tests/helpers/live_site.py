"""The real website for a real discord.py bot that never connects: its servers and members are read by discord.py's own ConnectionState, gateway events go through its own parsers, and the database is WordCounter's on SQLite. For checks of who may open what, where a stand-in server would only answer what the check told it to."""

from __future__ import annotations

import asyncio
import os
import sys
import types
from unittest import mock

import discord
from discord.ext import commands

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

from wc_sqlite_db import make_db  # noqa: E402
from web import auth  # noqa: E402

ME = 7
MANAGE_SERVER = discord.Permissions(manage_guild=True).value
ADMINISTRATOR = discord.Permissions(administrator=True).value


def user_payload(user_id: int, name: str | None = None) -> dict:
    return {
        "id": str(user_id),
        "username": name or f"user{user_id}",
        "global_name": None,
        "discriminator": "0",
        "avatar": f"{user_id:032x}",
        "bot": user_id == ME,
    }


def member_payload(user_id: int, *roles: int, name: str | None = None, timed_out_until: str | None = None) -> dict:
    return {
        "user": user_payload(user_id, name),
        "roles": [str(role) for role in roles],
        "joined_at": "2026-01-01T00:00:00+00:00",
        "communication_disabled_until": timed_out_until,
        "deaf": False,
        "mute": False,
        "flags": 0,
    }


def role_payload(role_id: int, permissions: int = 0) -> dict:
    return {
        "id": str(role_id),
        "name": f"role{role_id}",
        "color": 0,
        "hoist": False,
        "managed": False,
        "mentionable": False,
        "flags": 0,
        "position": 0,
        "permissions": str(permissions),
    }


def guild_payload(guild_id: int, members=(), roles=(), *, count: int | None = None) -> dict:
    """What Discord sends for a server with one text channel (its ID is the server's and 01). `count` is Discord's own member count, for a server whose list isn't whole."""
    everyone = [member_payload(ME), *members]
    return {
        "id": str(guild_id),
        "name": f"Server {guild_id}",
        "owner_id": "1",
        "member_count": len(everyone) if count is None else count,
        "roles": [role_payload(guild_id), *roles],
        "members": everyone,
        "channels": [
            {
                "id": f"{guild_id}01",
                "guild_id": str(guild_id),
                "type": 0,
                "name": "general",
                "position": 0,
                "permission_overwrites": [],
                "flags": 0,
            }
        ],
    }


def live_bot(*guilds: dict) -> commands.Bot:
    """A bot in these servers (`guild_payload`), with `bot.conn` as the SQLite connection behind its database and `bot.logins` as the logins `sign_in` made. Call it inside the running loop."""
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.all())
    bot.loop = asyncio.get_running_loop()
    state = bot._connection
    state.user = types.SimpleNamespace(id=ME, name="WordCounter", bot=True)
    state.application_id = 123456
    bot.db, bot.conn = make_db()
    bot.logins = {}
    bot.db.web_session_user = mock.AsyncMock(side_effect=bot.logins.get)
    bot.blacklisted = set()
    bot.is_owner = mock.AsyncMock(return_value=False)
    for payload in guilds:
        add_guild(bot, payload)
    return bot


def add_guild(bot: commands.Bot, payload: dict) -> discord.Guild:
    guild = discord.Guild(state=bot._connection, data=payload)
    bot._connection._add_guild(guild)
    return guild


async def event(bot: commands.Bot, name: str, data: dict) -> None:
    """Gives discord.py a gateway event as Discord sends it, and lets the listeners run."""
    bot._connection.parsers[name](data)
    for _ in range(3):
        await asyncio.sleep(0)


def sign_in(bot: commands.Bot, user_id: int) -> tuple[dict[str, str], str]:
    """Makes a login and returns (the headers that carry its cookie, its form token)."""
    user = {
        "id": str(user_id),
        "username": f"user{user_id}",
        "name": f"User {user_id}",
        "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
    }
    session_id = auth.new_session_id()
    bot.logins[auth.session_hash(session_id)] = user_id
    cookie = auth.sign_session(user, session_id)
    return {"Cookie": f"{auth.SESSION_COOKIE}={cookie}"}, auth.csrf_token({**user, "sid": session_id})
