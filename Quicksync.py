"""!wcquicksync, a text command for administrators that pushes the /owner commands to every server in ALLOWED_GUILDS, since /owner sync can't be used before they are there."""

from __future__ import annotations
import logging
import discord
from discord.ext import commands
from cogs.utils.allowed_guilds import is_allowed_admin
from cogs.utils.components import SUCCESS_COLOR, WARNING_COLOR, create_v2_view, error_view
from cogs.utils.config import ALLOWED_GUILD_IDS
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)


class QuickSync(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.syncing = False

    @commands.command(name="quicksync", hidden=True)
    async def quicksync(self, ctx: commands.Context, *, extra: str = "") -> None:
        # A hidden command stays quiet unless the member is an active Administrator in an allowed server.
        if ctx.guild is None or not is_allowed_admin(ctx.author, ctx.guild.id):
            return
        if ctx.guild.me is not None:
            perms = ctx.channel.permissions_for(ctx.guild.me)
            if not (perms.send_messages_in_threads if isinstance(ctx.channel, discord.Thread) else perms.send_messages):
                return
        if extra:
            await self._answer(
                ctx,
                error_view(
                    "Quicksync takes no options. It only syncs the /owner commands to the allowed servers; use `/owner sync` for the rest.",
                    title="Nothing was synced",
                ),
            )
            return
        if self.syncing:
            await self._answer(
                ctx, create_v2_view("Syncing commands", "A sync is already running.", color=WARNING_COLOR)
            )
            return
        self.syncing = True
        try:
            await self._sync(ctx)
        finally:
            self.syncing = False

    async def _sync(self, ctx: commands.Context) -> None:
        """Syncs every allowed server, also past one that fails and when the card can't be shown, and says how many worked."""
        count = len(ALLOWED_GUILD_IDS)
        servers = f"{count} allowed server{'' if count == 1 else 's'}"
        status = await self._answer(
            ctx, create_v2_view("Syncing commands", f"Syncing to {servers}.", color=WARNING_COLOR)
        )
        synced = 0
        for guild_id in ALLOWED_GUILD_IDS:
            try:
                # A guild sync only sends the commands registered to that guild, the /owner group. Global commands are synced with /owner sync.
                await self.bot.tree.sync(guild=discord.Object(id=guild_id))
                synced += 1
            except Exception:
                log.exception("Quicksync failed for server %s", guild_id)
        if synced == count:
            view = create_v2_view("Commands synced", f"Synced to {servers}.", color=SUCCESS_COLOR)
        elif synced:
            view = create_v2_view(
                "Some servers failed",
                f"Synced to {synced} of {servers}. The error is in the log.",
                color=WARNING_COLOR,
            )
        else:
            view = error_view("Sync failed. The error is in the log.")
        if status is not None:
            try:
                await status.edit(view=view)
            except DISCORD_REST_ERRORS:
                log.warning("Quicksync could not show its result", exc_info=True)

    async def _answer(self, ctx: commands.Context, view: discord.ui.LayoutView) -> discord.Message | None:
        """Sends a card to the channel. Returns None when it didn't go out."""
        try:
            return await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except DISCORD_REST_ERRORS:
            log.warning("Quicksync could not answer", exc_info=True)
            return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(QuickSync(bot))
