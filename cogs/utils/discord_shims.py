"""The one place that touches discord.py's private parts, and that fills in what discord.py doesn't have yet.

Each piece is a shim: a `# DPY-SHIM: <id>` comment above it names it, links what it waits for upstream and says when it can go. Everything else in WordCounter asks this module, so an upgrade of discord.py is checked by searching for `DPY-SHIM` and running `tests/wc_private_hooks_check.py`, which has a contract test per shim and fails on a private discord.py name used anywhere else. Botzilla's `Source/Utils/DiscordShims.py` has the same names.
"""

from __future__ import annotations
import logging
from collections.abc import Iterable
from typing import Any
import discord

log = logging.getLogger(__name__)


# DPY-SHIM: channel-obfuscated-flag
# Upstream: https://github.com/Rapptz/discord.py/pull/10473
# Retire when: the pinned discord.py has `GuildChannel.is_obfuscated()` and keeps `flags` on every channel class.
# Discord sends a channel WordCounter can't see with this flag, the name below and one overwrite, instead of leaving it out. discord.py 2.7 keeps a channel's flags only on forums and threads.
OBFUSCATED_CHANNEL_FLAG = 1 << 17
OBFUSCATED_CHANNEL_NAME = "___hidden___"
_VIEW_CHANNEL = discord.Permissions(view_channel=True).value


class _TrackedOverwrites(list):
    """A channel's overwrites with the flags of the payload they came in. Channel classes have only `__slots__`, so the flags ride on a list the channel already keeps, and the copy discord.py makes before an update keeps the flags from before it."""

    __slots__ = ("channel_flags",)

    def __init__(self, items: Iterable[Any] = (), channel_flags: int = 0) -> None:
        super().__init__(items)
        self.channel_flags = channel_flags


def install_channel_obfuscation_shim() -> None:
    """Has every server channel remember its payload's flags. Call it before the gateway connects, because a channel read earlier has none. Installing twice does nothing."""
    channel_class = discord.abc.GuildChannel
    original = channel_class._fill_overwrites
    if hasattr(channel_class, "is_obfuscated") or getattr(original, "keeps_channel_flags", False):
        return

    def fill_overwrites(self: Any, data: Any) -> None:
        original(self, data)
        self._overwrites = _TrackedOverwrites(self._overwrites, int(data.get("flags") or 0))

    fill_overwrites.keeps_channel_flags = True
    channel_class._fill_overwrites = fill_overwrites


def channel_flags_value(channel: Any) -> int | None:
    """The channel's flags as Discord sent them, or None when they weren't kept."""
    flags = getattr(channel, "flags", None)
    value = getattr(flags, "value", flags)
    if isinstance(value, int):
        return value
    overwrites = getattr(channel, "_overwrites", None)
    return overwrites.channel_flags if isinstance(overwrites, _TrackedOverwrites) else None


def is_obfuscated_channel(channel: Any) -> bool:
    """Whether Discord sent this channel only as a stand-in for one WordCounter can't see, so its name, topic and overwrites aren't the real ones.

    Goes by the flag, since anyone can name a channel `___hidden___`. The name decides only for a channel whose flags weren't kept, and only with the one overwrite Discord gives a stand-in.
    """
    if channel is None:
        return False
    native = getattr(channel, "is_obfuscated", None)
    if callable(native) and isinstance(answer := native(), bool):
        return answer
    flags = channel_flags_value(channel)
    if flags is not None:
        return bool(flags & OBFUSCATED_CHANNEL_FLAG)
    guild = getattr(channel, "guild", None)
    if guild is None or getattr(channel, "name", None) != OBFUSCATED_CHANNEL_NAME:
        return False
    overwrites = getattr(channel, "overwrites", None)
    if not isinstance(overwrites, dict) or len(overwrites) != 1:
        return False
    ((target, overwrite),) = overwrites.items()
    allow, deny = overwrite.pair()
    return target.id == guild.id and allow.value == 0 and deny.value == _VIEW_CHANNEL
