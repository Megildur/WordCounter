"""Stand-ins for the checks that ask the real website (web.create_app) for pages: a bot with one server and one manager, signed-in cookies, and a raw request for what an HTTP client would tidy up first."""

from __future__ import annotations

import asyncio
import os
import sys
import types
from unittest import mock

from discord import AppCommandOptionType, AppCommandType
from multidict import MultiDict

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

from web import auth, swearjar  # noqa: E402

MANAGER, GUILD = 42, 1


class Guild:
    def __init__(self, guild_id: int = GUILD):
        self.id, self.name, self.icon, self.chunked = guild_id, "Test server", None, True
        self.member = types.SimpleNamespace(
            id=MANAGER,
            display_name="Manager",
            name="manager",
            bot=False,
            roles=[],
            guild_permissions=types.SimpleNamespace(manage_guild=True),
            is_timed_out=lambda: False,
        )
        self.members = [self.member]

    def get_member(self, user_id: int):
        return self.member if user_id == MANAGER else None


def commands(*slash: str, menus: tuple[str, ...] = ()) -> types.SimpleNamespace:
    """A command tree with these slash commands, each with one option, and these right-click menus, in this order."""
    option = types.SimpleNamespace(
        display_name="timeframe", type=AppCommandOptionType.string, required=False, description="How far back to look."
    )
    made = [
        types.SimpleNamespace(
            name=name,
            qualified_name=name,
            description=f"About {name}.",
            root_parent=None,
            default_permissions=None,
            parameters=[option],
        )
        for name in slash
    ]
    apps = [types.SimpleNamespace(name=name) for name in menus]
    return types.SimpleNamespace(
        walk_commands=lambda: made, get_commands=lambda type: apps if type is AppCommandType.user else []
    )


def make_bot():
    """A bot that is ready, in one server, with a database that knows the logins `sign_in` made."""
    guild = Guild()
    sessions: dict[str, int] = {}
    db = types.SimpleNamespace(
        sessions=sessions,
        web_session_user=mock.AsyncMock(side_effect=sessions.get),
        web_servers=lambda _: [],
        forget_web_servers=mock.Mock(),
        revoke_web_session=mock.AsyncMock(),
        revoke_web_sessions=mock.AsyncMock(),
        get_global_totals=mock.AsyncMock(return_value=(10, 50)),
        get_guild_tracking_config=mock.AsyncMock(return_value=([1], [])),
        waiting_at_start=False,
    )
    return types.SimpleNamespace(
        db=db,
        guilds=[guild],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        tree=types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: []),
        get_guild=lambda guild_id: guild if guild_id == guild.id else None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
        is_ready=lambda: True,
        ws=types.SimpleNamespace(open=True),
        _connection=types.SimpleNamespace(_ready_task=None),
    )


def sign_in(bot, user_id: int = MANAGER) -> tuple[dict[str, str], str]:
    """Makes a login and returns (the headers that carry its cookie, its form token)."""
    user = {
        "id": str(user_id),
        "username": "manager",
        "name": "Manager Name",
        "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
    }
    session_id = auth.new_session_id()
    bot.db.sessions[auth.session_hash(session_id)] = user_id
    cookie = auth.sign_session(user, session_id)
    return {"Cookie": f"{auth.SESSION_COOKIE}={cookie}"}, auth.csrf_token({**user, "sid": session_id})


async def jar_form(db, guild, member, action: str, **fields):
    """Hands a form straight to what carries it out on the swear jar page, for a check with a database or a server of its own, and returns what that says. A field with several values is given as a list."""
    sent = MultiDict(action=action)
    for name, value in fields.items():
        sent.extend((name, one) for one in (value if isinstance(value, list) else [value]))
    request = types.SimpleNamespace(app={"bot": types.SimpleNamespace(db=db, get_cog=lambda _: None)})
    act, _ = swearjar.ACTIONS[action]
    return await act(swearjar.Sent(request, guild, member, sent))


async def raw_request(port: int, *lines: str, body: bytes = b"", times: int = 1) -> bytes:
    """Sends the request `times` times on one connection, exactly as written, and returns every byte that comes back within a second of the last."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") * times + body)
    await writer.drain()
    data = b""
    try:
        while part := await asyncio.wait_for(reader.read(65536), 1):
            data += part
    except TimeoutError:
        pass
    writer.close()
    return data
