"""The developer's profile card on the home page.

Fetches the developer's Discord user, cached for an hour (a failed fetch is tried again after a minute), and reads their status and activity from a server the bot shares with them. It falls back to fixed text when Discord has nothing, and the page to an avatar of its own.
"""

from __future__ import annotations
import asyncio
import logging
import time
from typing import Any
import discord
from cogs.utils.config import DEVELOPER_ID, DEVELOPER_INVITE_URL

log = logging.getLogger("web.developer")

DEFAULT_STATUS = "Creator of WordCounter and Botzilla. Building custom Discord bots."
DEFAULT_TAG = "BMTH"
STATUS_LABELS = {"online": "Online", "idle": "Idle", "dnd": "Do not disturb", "offline": "Offline"}
PROFILE_TTL = 60 * 60
# How soon a fetch that failed or found nobody is tried again, so a start during a Discord outage doesn't leave the card on its fallback for an hour.
FAILURE_TTL = 60
FETCH_TIMEOUT = 3

# The last fetched user, the monotonic time of the last attempt (-inf means never, so the first page view fetches) and whether that attempt found the user.
_cache: dict[str, Any] = {"user": None, "at": float("-inf"), "found": False}


async def _profile_user(bot) -> discord.User | None:
    """Returns the developer's Discord user, fetched at most once per PROFILE_TTL after a fetch that worked and once per FAILURE_TTL after one that didn't, or None until a fetch has worked (a failed fetch keeps the user found before).

    The time is stamped before the fetch, so a slow or failing Discord isn't tried again on every page view. The fetch gets FETCH_TIMEOUT seconds, so the home page never waits long.
    """
    fetch_user = getattr(bot, "fetch_user", None)
    wait = PROFILE_TTL if _cache["found"] else FAILURE_TTL
    if fetch_user is None or time.monotonic() - _cache["at"] < wait:
        return _cache["user"]
    before = _cache["at"], _cache["found"]
    _cache["at"], _cache["found"] = time.monotonic(), False
    try:
        user = await asyncio.wait_for(fetch_user(DEVELOPER_ID), FETCH_TIMEOUT)
    except asyncio.CancelledError:
        # The visitor left, which says nothing about Discord, so the next page view asks again.
        _cache["at"], _cache["found"] = before
        raise
    # Whatever goes wrong here, the card has its fixed text and the page must not fail for it. discord.py raises a RuntimeError while its HTTP session is closed, between two tries of the login.
    except Exception as error:
        log.debug("Couldn't fetch the developer's profile: %r", error)
        user = None
    if user is not None:
        _cache["user"], _cache["found"] = user, True
    return _cache["user"]


def _member(bot) -> discord.Member | None:
    """Finds the developer as a member of any server the bot is in. Status and activities come from a member, not from a fetched user."""
    return next((member for guild in bot.guilds if (member := guild.get_member(DEVELOPER_ID)) is not None), None)


def _activities(member: discord.Member | None) -> tuple[str | None, str | None]:
    if member is None:
        return None, None
    custom = next((a for a in member.activities if isinstance(a, discord.CustomActivity)), None)
    spotify = next((a for a in member.activities if isinstance(a, discord.Spotify)), None)
    text = (custom.name or custom.state) if custom else None
    # A podcast or a local file can come without an artist, or even without a title.
    title, artist = (spotify.title, spotify.artist) if spotify else (None, None)
    return text, f"{title} by {artist}" if title and artist else title or None


def _tag(person) -> str:
    """The server tag the person wears on Discord, or DEFAULT_TAG when they wear none."""
    worn = getattr(person, "primary_guild", None)
    return (worn.tag if worn is not None and worn.identity_enabled else None) or DEFAULT_TAG


async def developer_profile(bot) -> dict[str, Any]:
    """Returns the fields the home page shows for the developer, using fixed defaults for the name, tag and status text when Discord data isn't available. `avatar_url` is None then, and the page shows its own picture."""
    member = _member(bot)
    user = await _profile_user(bot)
    person = user or member
    status = str(member.status) if member is not None else None
    custom_status, listening = _activities(member)
    decoration = getattr(person, "avatar_decoration", None)
    # The banner is only on a user fetched from Discord, not on a cached member.
    banner = getattr(user, "banner", None)
    # The avatar shown everywhere, as a member's display_avatar can be one set for that server only.
    avatar = (person.avatar or person.default_avatar) if person is not None else None
    return {
        "name": getattr(person, "global_name", None) or "Brandon",
        "username": getattr(person, "name", None) or "megildur272",
        "tag": _tag(person),
        "status": status if status in STATUS_LABELS else None,
        "status_label": STATUS_LABELS.get(status),
        "custom_status": custom_status or DEFAULT_STATUS,
        "listening": listening,
        "avatar_url": avatar.with_size(256).url if avatar is not None else None,
        "decoration_url": decoration.url if decoration else None,
        "banner_url": banner.with_size(1024).url if banner else None,
        "invite_url": DEVELOPER_INVITE_URL,
    }
