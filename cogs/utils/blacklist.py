"""Keeps banned users and servers from using WordCounter.

Gateway events from them are dropped by `screen`, which MyBot.dispatch calls first. Commands, buttons and modals don't go through dispatch, so `install` adds an interaction gate that answers them with a ban notice. The ids live in `bot.blacklisted`, loaded from the blacklist table at startup and kept in line with it by `entry`, `add` and `remove`, which every ban, lifted ban and look at one goes through. A cog with `acts_on_blacklisted` still gets a banned user's events, never a banned server's. The one event of a banned server that every cog gets is WordCounter leaving it, because that is when they drop what they hold for it.
"""

from __future__ import annotations
import asyncio
import logging
from typing import Any
from collections.abc import Iterator, Sequence
import discord
from cogs.utils import discord_shims
from cogs.utils.background import Background
from cogs.utils.components import ERROR_COLOR, create_v2_view
from cogs.utils.config import SUPPORT_EMAIL, SUPPORT_URL
from cogs.utils.mysql import answer_lost
from cogs.utils.resilience import DISCORD_REST_ERRORS
from cogs.utils.stored_data import BlacklistEntry

log = logging.getLogger(__name__)

USER = "user"
SERVER = "server"
# The cog attribute that opts a cog in to a banned user's events.
GUARD = "acts_on_blacklisted"
USER_TYPES = (discord.user.BaseUser, discord.Member)
# WordCounter leaving a server: every cog hears of it, banned server or not, because that is when they forget it.
_LEFT = "guild_remove"
# Never checked: frequent events that no cog acts on, and `_LEFT`.
_SKIP_EVENTS = frozenset(
    {"socket_raw_receive", "socket_response", "socket_event_type", "presence_update", "typing", _LEFT}
)
_background = Background()
# Held from a read or write of one ban until memory follows it, so two at once can't leave memory with the older one.
_changing = asyncio.Lock()


def ids(bot: Any) -> set[int]:
    """Returns the bot's set of banned user and server ids, creating an empty one if the bot doesn't have it yet."""
    found = getattr(bot, "blacklisted", None)
    if found is None:
        found = bot.blacklisted = set()
    return found


def _ids_in(value: Any) -> Iterator[tuple[str, int]]:
    """Yields (kind, id) for each user or server an event argument refers to: itself, its guild or guild_id, its user_id, author or user, and the author and guild of a message it carries."""
    if isinstance(value, discord.Guild):
        yield SERVER, value.id
        return
    if isinstance(value, USER_TYPES):
        yield USER, value.id
    guild = getattr(value, "guild", None)
    if isinstance(guild, discord.Guild):
        yield SERVER, guild.id
    for name, kind in (("guild_id", SERVER), ("user_id", USER)):
        found = getattr(value, name, None)
        if isinstance(found, int):
            yield kind, found
    for name in ("author", "user"):
        found = getattr(value, name, None)
        if isinstance(found, USER_TYPES):
            yield USER, found.id
    message = getattr(value, "message", None)
    if isinstance(message, discord.Message):
        yield USER, message.author.id
        if message.guild is not None:
            yield SERVER, message.guild.id


def blocked_by(bot: Any, args: Sequence[Any]) -> str | None:
    """Returns SERVER or USER if any event argument is banned, otherwise None. A banned server wins over a banned user. If the check itself fails, the event is let through."""
    blocked = ids(bot)
    if not blocked:
        return None
    try:
        kind = None
        for found_kind, found in (pair for value in args for pair in _ids_in(value)):
            if found in blocked:
                if found_kind == SERVER:
                    return SERVER
                kind = USER
        return kind
    except Exception as error:
        log.warning("Couldn't check an event against the blacklist: %s", error)
        return None


def screen(bot: Any, event: str, args: Sequence[Any], kwargs: dict[str, Any]) -> bool:
    """Returns True if the event is blocked, and MyBot.dispatch then drops it. WordCounter leaving a server never is.

    When only a user is banned, the listeners of cogs with `acts_on_blacklisted` still get the event, scheduled directly. Only cog listeners are re-sent, not the bot's own handlers.
    """
    if event in _SKIP_EVENTS:
        return False
    kind = blocked_by(bot, args)
    if kind is None:
        return False
    if kind == USER:
        name = "on_" + event
        for listener in bot.extra_events.get(name, ()):
            if getattr(getattr(listener, "__self__", None), GUARD, False):
                discord_shims.send_event(bot, listener, name, *args, **kwargs)
    return True


def _snowflake(value: Any) -> int | None:
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def blocked_kind(bot: Any, data: dict) -> str | None:
    """Runs the same check on a raw INTERACTION_CREATE payload, before discord.py builds an Interaction from it. Returns USER, SERVER or None, looking at the user first. If the check itself fails, the interaction is let through: an error raised while a gateway payload is read would end the connection."""
    blocked = ids(bot)
    if not blocked:
        return None
    try:
        user = (data.get("member") or {}).get("user") or data.get("user") or {}
        if _snowflake(user.get("id")) in blocked:
            return USER
        if _snowflake(data.get("guild_id")) in blocked:
            return SERVER
        return None
    except Exception as error:
        log.warning("Couldn't check an interaction against the blacklist: %s", error)
        return None


def banned_view(kind: str) -> discord.ui.LayoutView:
    if kind == SERVER:
        title = "WordCounter is off in this server"
        description = "This server has been banned from using WordCounter, so its commands and buttons don't work here."
    else:
        title = "You can't use WordCounter"
        description = "You've been banned from using WordCounter, so it won't answer your commands or buttons."
    footer = f"If you think this is a mistake, ask in the [support server]({SUPPORT_URL}) or email {SUPPORT_EMAIL}."
    return create_v2_view(title, description, footer=footer, color=ERROR_COLOR)


async def _refuse(interaction: discord.Interaction, kind: str) -> None:
    """Answers an interaction from a banned user, or in a banned server, with the ban notice that only the person who triggered it sees, or with no choices for autocomplete. Errors are only logged."""
    try:
        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        else:
            await interaction.response.send_message(view=banned_view(kind), ephemeral=True)
    except DISCORD_REST_ERRORS as error:
        log.debug("Could not answer a blacklisted interaction: %s", error)
    except Exception:
        log.warning("Couldn't answer a blacklisted interaction", exc_info=True)


def install(bot: discord.Client) -> None:
    """Call from setup_hook. The first of the interaction gates (`discord_shims.INTERACTION_GATE_ORDER`), so commands, autocomplete, buttons, menus and forms from someone banned are answered here and nothing after it sees them. Installing twice does nothing."""

    def gate(press: discord_shims.InteractionPress) -> bool:
        kind = blocked_kind(bot, press.data)
        if kind is None:
            return False
        interaction = press.interaction(log, "Couldn't answer a blacklisted interaction")
        if interaction is not None:
            _background.spawn(_refuse(interaction, kind))
        return True

    discord_shims.add_interaction_gate(bot, "blacklist", gate)


def uninstall(bot: discord.Client) -> None:
    discord_shims.remove_interaction_gate(bot, "blacklist")


async def _saved(bot: Any, target_id: int) -> BlacklistEntry | None:
    """The ban as the database has it, with memory put in line with it. Called with `_changing` held."""
    found = await bot.db.blacklist_entry(target_id)
    if found is None:
        ids(bot).discard(target_id)
    else:
        ids(bot).add(target_id)
    return found


async def entry(bot: Any, target_id: int) -> BlacklistEntry | None:
    """The ban on this ID, or None. Memory follows what is read, so a ban saved or deleted by a try that never heard back from the database takes effect here."""
    async with _changing:
        return await _saved(bot, target_id)


async def add(bot: Any, target_id: int, kind: str, reason: str | None, added_by: int) -> None:
    """Saves a ban and puts it in force. When the database's answer is lost, the list says whether it was saved, and the error is raised if it wasn't."""
    async with _changing:
        try:
            # Saved before it takes effect, so a ban never lives only in memory.
            await bot.db.add_to_blacklist(target_id, kind, reason, added_by)
        except Exception as error:
            if not answer_lost(error) or await _saved(bot, target_id) is None:
                raise
        ids(bot).add(target_id)


async def remove(bot: Any, target_id: int) -> bool:
    """Lifts a ban, and says whether there was one. A lost answer is settled as in `add`."""
    async with _changing:
        try:
            removed = await bot.db.remove_from_blacklist(target_id)
        except Exception as error:
            if not answer_lost(error) or await _saved(bot, target_id) is not None:
                raise
            removed = True
        ids(bot).discard(target_id)
        return removed
