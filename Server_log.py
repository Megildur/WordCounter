"""Records the servers the bot joins or leaves (but not a banned one), in bot_server_joins.log and, when BOT_WEBHOOK_URL is set, as a card posted to that Discord webhook."""

from __future__ import annotations
import asyncio
import logging
import logging.handlers
import queue
import discord
from discord.ext import commands
from cogs.utils import background, people
from cogs.utils.components import NEUTRAL_COLOR, SUCCESS_COLOR, create_v2_view, one_line, safe_name
from cogs.utils.config import WEBHOOK_URL, daily_log_handler
from cogs.utils.http import get_session
from cogs.utils.redact import RedactingFormatter
from cogs.utils.resilience import DISCORD_REST_ERRORS, describe, is_transient_error, tracker

log = logging.getLogger(__name__)


async def owner_display_name(bot: commands.Bot, guild: discord.Guild) -> str:
    """Returns the server owner's name, fetching the user when it isn't cached, or "Unknown" when that fails."""
    owner = guild.owner or bot.get_user(guild.owner_id or 0)
    if owner is None and guild.owner_id:
        try:
            owner = await bot.fetch_user(guild.owner_id)
        except DISCORD_REST_ERRORS:
            return "Unknown"
    return (owner.global_name or owner.name) if owner else "Unknown"


def guild_log_view(bot: commands.Bot, guild: discord.Guild, owner: str, joined: bool) -> discord.ui.LayoutView:
    """The card for the support server's public channel, so it never holds the server's or the owner's ID (the Privacy Policy says they aren't shown there)."""
    servers = len(bot.guilds)
    return create_v2_view(
        "Joined server" if joined else "Left server",
        f"**{safe_name(one_line(guild.name) or 'Unnamed server')}**",
        fields=[("Owner", safe_name(owner)), ("Members", people.people_and_bots(people.guild_counts(guild)))],
        footer=f"Now in {servers:,} server{'' if servers == 1 else 's'}",
        thumbnail_url=guild.icon.url if guild.icon else None,
        color=SUCCESS_COLOR if joined else NEUTRAL_COLOR,
    )


class ServerJoinLogger(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.logger = logging.getLogger("bot_server_joins")
        self.listener: logging.handlers.QueueListener | None = None

    async def cog_load(self) -> None:
        # Not in __init__: a cog that was built but never added is never unloaded, which would leave its file open and its thread running.
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.file_handler = daily_log_handler("bot_server_joins.log")
        self.file_handler.setFormatter(RedactingFormatter("%(asctime)s - %(message)s"))
        self._log_queue: queue.SimpleQueue = queue.SimpleQueue()
        self.handler = logging.handlers.QueueHandler(self._log_queue)
        self.logger.addHandler(self.handler)
        self.listener = logging.handlers.QueueListener(self._log_queue, self.file_handler, respect_handler_level=True)
        self.listener.start()

    async def cog_unload(self) -> None:
        if self.listener is None:
            return
        # The named logger outlives the cog, so the handler must come off or a reload would write every line twice.
        self.logger.removeHandler(self.handler)
        self.handler.close()
        # Stopping the listener joins its thread, which may be waiting for the disk, so it happens off the event loop. The file stays open while a write is still under way.
        stopping = asyncio.create_task(asyncio.to_thread(self.listener.stop))
        await background.wait_ended([stopping], "join log")
        if stopping.done():
            self.file_handler.close()

    async def send_webhook_message(self, view: discord.ui.LayoutView) -> None:
        if not WEBHOOK_URL:
            return
        # A post that fails is swallowed, so it doesn't break the join and leave handlers: counted when Discord can't be reached, and one line when it said no or the address is wrong. aiohttp quotes the address, token included, so only `describe` and the outage's own line, which hide it, write the error's text.
        try:
            await discord.Webhook.from_url(WEBHOOK_URL, session=get_session()).send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (*DISCORD_REST_ERRORS, ValueError) as error:
            if is_transient_error(error):
                tracker("network").record_failure(error, "posting a join or leave notice")
            else:
                log.warning("Could not post a join or leave notice: %s", describe(error))

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        self.logger.info("Guild join: %s (%s), owner %s (%s)", guild.name, guild.id, guild.owner, guild.owner_id)
        await self.send_webhook_message(
            guild_log_view(self.bot, guild, await owner_display_name(self.bot, guild), joined=True)
        )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if guild.id in self.bot.blacklisted:
            return
        self.logger.info("Guild remove: %s (%s), owner %s (%s)", guild.name, guild.id, guild.owner, guild.owner_id)
        await self.send_webhook_message(
            guild_log_view(self.bot, guild, await owner_display_name(self.bot, guild), joined=False)
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerJoinLogger(bot))
