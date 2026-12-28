"""Rotates the bot's custom Discord status every ROTATE_MINUTES minutes through a list of lines, with live message and word totals from the database added to the list."""

from __future__ import annotations
import logging
import random
import discord
from discord.ext import commands, tasks
from cogs.utils import background, resilience
from cogs.utils.mysql import DatabaseError

log = logging.getLogger(__name__)

ROTATE_MINUTES = 5


class Status(commands.Cog):
    # The status shows as soon as the bot is ready (cogs/utils/background.py).
    loops_at_once = ("cycle",)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # The line that is showing.
        self.last: str | None = None
        self.logged_in = False
        self.cycle.start()

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.cycle)

    def statuses(self, messages: int, words: int) -> list[str]:
        servers = len(self.bot.guilds)
        # Many lines name real slash commands, so update them when a command is renamed or removed.
        lines = [
            f"📊 Counting words in {servers:,} server{'' if servers == 1 else 's'}",
            "🏆 Who talks the most? Try /leaderboard",
            "📈 Anyone's totals, month by month. /stats user",
            "🔑 Count the words your server cares about. /keyword list",
            "⏪ I can count messages from before I joined. /analyze_chat",
            "😀 Emojis count too. So do stickers and links",
            "⚙️ Pick the channels I count in /settings",
            "🖱️ Right-click a message for its word count",
            "🌐 Your stats are on wordcounter.dev",
            "👋 New here? Try /help",
            "🫙 Every swear costs. /swearjar wallet",
            "🧼 Swear debt is only paid off by clean streaks",
            "🤬 Who has the worst potty mouth? /swearjar top",
            "🎯 What's the swear jar saving up for? /swearjar goal",
            "🫢 Somebody owes the swear jar",
            "✍️ Counting every word",
            "🤓 Actually, that was 12 words",
            "🔢 Lost count at a million. Starting over",
            "🐑 Counting sheep. And words",
            "🤐 Shh. I'm counting",
            "📝 This status has five words",
            "💬 Brevity is the soul of wit. Six words",
            "📖 Reading the dictionary for fun",
            "🧪 Specimen 02 from the Botzilla lab",
            "⌛ New status every 5 minutes",
            "🛰️ Archivist on duty at Cradle Station",
            "🗄️ Filing today's messages in the archive",
            "🗂️ Cross-checking who said lol the most",
            "🔍 Double-checking the count. Still right",
            "🔁 Recounting. Just to be sure",
            "🧮 Counting out loud again. Sorry, habit",
            "🧾 Logged that typo. And that one",
            "🗃️ The archive never forgets a keyword",
            "💾 Every word made it into the archive",
            "🌍 Counting chats from orbit",
            "📋 Every word, every step, every mistake",
            "🔢 Zero, one, two. Specimen 02 reporting",
            "🎮 Find me in Botzilla: Specimen 01",
            "🥚 Still writing up the hatchery log",
            "📚 Shelving another million words",
        ]
        if words:
            lines.append(f"🔢 {words:,} words counted so far")
        if messages:
            lines.append(f"💬 {messages:,} messages counted so far")
        return lines

    @tasks.loop(minutes=ROTATE_MINUTES)
    @resilience.keep_running
    async def cycle(self) -> None:
        try:
            messages, words = await self.bot.db.get_global_totals()
        except (DatabaseError, OSError) as error:
            # With the database down the status still rotates, just without the totals lines. An outage is counted on its tracker rather than logged at every turn.
            if resilience.is_transient_error(error):
                resilience.tracker("database").record_failure(error, "the status's totals")
            else:
                log.warning("Could not read totals for the status: %s", error)
            messages, words = 0, 0
        await self.show(random.choice([line for line in self.statuses(messages or 0, words or 0) if line != self.last]))

    async def show(self, line: str) -> None:
        """Sends one line as the status and remembers it once it is out. Without an open gateway connection it does nothing: discord.py is reconnecting, and the next turn tries again."""
        ws = self.bot.ws
        if ws is None or not ws.open:
            return
        try:
            await self.bot.change_presence(activity=discord.CustomActivity(name=line), status=discord.Status.online)
        except (discord.DiscordException, *resilience.NETWORK_ERRORS) as error:
            if resilience.is_transient_error(error):
                resilience.tracker("discord").record_failure(error, "updating the status")
            else:
                log.warning("Could not update presence: %s", error)
            return
        self.last = line
        # Ends the outage a failed turn started. Only a new or resumed session would end it otherwise, and the connection can be fine again without one.
        resilience.tracker("discord").record_recovery()

    @cycle.before_loop
    async def before_cycle(self) -> None:
        # The lines quote the server count and the presence is sent over the gateway, so wait until the bot is ready.
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Runs again for every new gateway session, which starts without a status.
        if not self.logged_in:
            self.logged_in = True
            log.info("Logged in as %s (ID: %s)", self.bot.user, self.bot.user.id)
        if self.last is not None:
            await self.show(self.last)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Status(bot))
