"""Who may use what exists only in the servers listed in ALLOWED_GUILDS in .env (the /owner commands, quicksync and an error's details), and the lock that keeps a sync and a reload from running together.

It is the Administrator permission in one of those servers, and never being the bot's owner by itself. Only `Errors.can_see_details` lets the owner in as well.
"""

from __future__ import annotations
import asyncio
from typing import Any
import discord
from discord import app_commands
from cogs.utils import config
from cogs.utils.components import error_view, is_member_timed_out

REFUSED_TITLE = "Administrators only"
REFUSED_TEXT = "Only active administrators in an allowed server can use this."
# Held while /owner sync, sync_clear, ext or cogs or quicksync works: a sync during a reload would publish a command list with the reloading commands missing. A command that finds it held says so and doesn't wait. It is kept here because reloading an extension replaces its cog.
CHANGING_COMMANDS = asyncio.Lock()
STILL_CHANGING = "A sync, clear or reload is still running. Try again when it has answered."


def is_allowed_admin(member: Any, guild_id: int | None, permissions: discord.Permissions | None = None) -> bool:
    """Whether `member` is an administrator, not timed out, in a server listed in ALLOWED_GUILDS. `permissions` are the ones Discord sent with a press, and without them the ones the member's roles give in the cache. Anything missing (no list, no server, a user who isn't a member) is a no."""
    if guild_id is None or guild_id not in config.ALLOWED_GUILD_IDS or not isinstance(member, discord.Member):
        return False
    if permissions is None:
        permissions = member.guild_permissions
    return permissions.administrator and not is_member_timed_out(member)


def interaction_is_allowed_admin(interaction: discord.Interaction) -> bool:
    """`is_allowed_admin` for whoever made the interaction, where it was made."""
    return is_allowed_admin(interaction.user, interaction.guild_id, interaction.permissions)


class AdministratorsOnly(app_commands.CheckFailure):
    """What a cog's `interaction_check` raises for someone `interaction_is_allowed_admin` turns away. Errors.py answers it with REFUSED_TITLE and REFUSED_TEXT."""


async def admin_or_refuse(interaction: discord.Interaction) -> bool:
    """For a panel: True for whom `interaction_is_allowed_admin` lets in. Everyone else gets a private notice and False, so call it before anything else replies."""
    if interaction_is_allowed_admin(interaction):
        return True
    await interaction.response.send_message(view=error_view(REFUSED_TEXT, title=REFUSED_TITLE), ephemeral=True)
    return False
