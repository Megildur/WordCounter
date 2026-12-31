"""Counts for the website's analytics pages that no other table has: how often each command is used, which days servers add or remove WordCounter, and how the website answers.

Each is a daily total (cogs/utils/analytics_store.py) and goes to `bot.db.count_events`, which writes it with the waiting message counts. A command counts once for its server, on the day in that server's time zone, and once in the whole bot's totals, which name no server. Nothing here sees who used a command, who visited a page, or any address. The website's answers arrive many at a time, so they are added up in memory and handed over once a minute, before the owner's page is shown and when the module unloads. A server banned from WordCounter isn't counted as joining or leaving after the ban.

Messages per hour, the fourth thing the pages need, are counted by cogs/counter.py with the message itself.
"""

from __future__ import annotations
import asyncio
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils import background, resilience
from cogs.utils.analytics_store import COMMAND, GUILD_JOIN, GUILD_LEAVE, WEB, Event
from cogs.utils.rules import day_number

log = logging.getLogger(__name__)

# How long the look-up of the bot's owner may hold up the loop that hands the website's answers over.
OWNER_WARM_SECONDS = 10.0


def command_name(command: Any) -> str | None:
    """The command as people use it: "/stats user" for a slash command, "User Stats" for a right-click menu. None for /owner, whose use says nothing about the servers."""
    name = getattr(command, "qualified_name", None) or getattr(command, "name", None)
    if not name:
        return None
    if isinstance(command, app_commands.ContextMenu):
        return name
    return None if name.split()[0] == "owner" else f"/{name}"


class Analytics(commands.Cog):
    # Its first run asks for the owner before a stranger can (cogs/utils/background.py).
    loops_at_once = ("hand_over_regularly",)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # The website's answers not handed over yet: (UTC day, "<part of the site> <2xx to 5xx>") -> how many.
        self.answers: dict[tuple[int, str], int] = {}
        # Whether Discord has said who owns the bot. An app of a team without an admin or a developer has nobody, so discord.py would ask again each time.
        self._owner_asked = False

    async def cog_load(self) -> None:
        self.hand_over_regularly.start()

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.hand_over_regularly)
        # The answers join the waiting counts at once; only with ACTIVITY_FLUSH_SECONDS at 0 does this also write them.
        await background.hand_over(self.hand_over(), "website answers")

    def answered(self, part: str, status: int) -> None:
        """Counts one answer of the website, by the part of the site it came from and the kind of status."""
        key = day_number(discord.utils.utcnow()), f"{part} {status // 100}xx"
        self.answers[key] = self.answers.get(key, 0) + 1

    async def hand_over(self) -> None:
        """Gives the website's answers counted so far to the database's waiting counts, which keep them through an outage."""
        if not self.answers:
            return
        answers, self.answers = self.answers, {}
        await self.bot.db.count_events([(None, day, WEB, item, count) for (day, item), count in answers.items()])

    async def _count(self, events: list[Event]) -> None:
        """Counts these. Only with ACTIVITY_FLUSH_SECONDS at 0 are they written here, so only then can that fail, and they wait for the next write."""
        try:
            await self.bot.db.count_events(events)
        except Exception as error:
            log.warning("Couldn't write the analytics counts now, they go with the next write", exc_info=error)

    @tasks.loop(minutes=1)
    @resilience.keep_running
    async def hand_over_regularly(self) -> None:
        await self.hand_over()
        if self._owner_asked or self.bot.user is None or self.bot.owner_id or self.bot.owner_ids:
            return
        # discord.py looks the owner up the first time anyone asks and then remembers. Asked here, as soon as the bot is ready, a stranger who opens the owner's page doesn't wait for it, which would show that the page isn't like an address that doesn't exist.
        try:
            await asyncio.wait_for(self.bot.is_owner(self.bot.user), OWNER_WARM_SECONDS)
        except Exception as error:
            log.info("Couldn't look up the bot's owner yet, trying again in a minute: %s", resilience.describe(error))
        else:
            self._owner_asked = True

    @hand_over_regularly.before_loop
    async def _before_hand_over(self) -> None:
        # The website answers while the start still waits for the database. What it counted meanwhile waits here, so nothing is written before the tables are ready; the first run comes as soon as the bot is.
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command: Any) -> None:
        name = command_name(command)
        if name is None:
            return
        now = discord.utils.utcnow()
        events = [(None, day_number(now), COMMAND, name, 1)]
        guild_id = interaction.guild_id
        if guild_id and self.bot.get_guild(guild_id) is not None:
            version = self.bot.db.counts_version(guild_id)
            try:
                offset = (await self.bot.db.get_rules(guild_id)).settings.utc_offset
            except Exception as error:
                # The day is the UTC one then: off by a day at most, near midnight.
                log.warning("Couldn't read a server's time zone for its command count", exc_info=error)
                offset = 0
            # A server that was banned, left or had its data deleted while its rules were read gets no row again.
            if (
                guild_id not in self.bot.blacklisted
                and self.bot.get_guild(guild_id) is not None
                and self.bot.db.counts_version(guild_id) == version
            ):
                events.append((guild_id, day_number(now, offset), COMMAND, name, 1))
        await self._count(events)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._count([(None, day_number(discord.utils.utcnow()), GUILD_JOIN, "", 1)])

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if guild.id in self.bot.blacklisted:
            return
        await self._count([(None, day_number(discord.utils.utcnow()), GUILD_LEAVE, "", 1)])


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Analytics(bot))
