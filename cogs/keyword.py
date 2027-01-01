"""The /keyword list command.

Reads a server's tracked keywords and their rules through `bot.db.get_rules` and shows them, up to 30 to a page and fewer when they are long, with the shared paginator, each with badges for what is special about its rule. Staff change the list in /settings (`cogs/counter_cmds.py`).
"""

from __future__ import annotations
import discord
from discord import app_commands
from discord.ext import commands
from cogs.utils import lookup
from cogs.utils.components import (
    BRAND_COLOR,
    SERVER_ONLY_MESSAGE,
    code_span,
    create_v2_container,
    error_view,
    explain_private,
    packed,
    private_followup,
    reply_privately,
)
from cogs.utils.rules import rule_badges
from paginator import ButtonPaginator

KEYWORDS_PER_PAGE = 30
# The characters a page's keywords may take, which leaves the heading and footer theirs in a message.
PAGE_ROOM = 3200


class Keyword(commands.Cog):
    keyword = app_commands.Group(name="keyword", description="Keyword viewing commands")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @keyword.command(
        name="list",
        description="View the keywords watched in the server",
        extras={
            "details": "Lists the keywords this server counts, up to 30 a page, each with what is special about how it is counted (inside words too, exact case, once per message, every channel or only some, only some people, milestones, replies, reactions). Staff add, remove and change them in /settings, /count gives any keyword's count in any channel, and the keywords tab of /leaderboard shows who says each one most. When tracking or keywords are off in the server, the list says that none is counted. Set `private` to see it alone. The server can make the list private or keep it in its command channels.",
        },
    )
    @app_commands.describe(private="Only you see the list")
    async def keyword_list(self, interaction: discord.Interaction, private: bool | None = None) -> None:
        # Also when only the server's ID is known: its private answers and command channels go by the server.
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        hidden, why = await reply_privately(self.bot, interaction, private)
        # Deferring first keeps the database read inside Discord's 3 second window.
        await interaction.response.defer(ephemeral=hidden)
        server = await self.bot.db.get_rules(interaction.guild_id)
        rules = server.keywords
        if not rules:
            await private_followup(
                interaction,
                error_view("No keywords are being tracked here yet. Add some in `/settings`."),
                public_defer=not hidden,
            )
            return

        def line(rule) -> str:
            badges = rule_badges(rule)
            return f"- {code_span(rule.keyword)}" + (f" · {' · '.join(badges)}" if badges else "")

        paused = await lookup.keywords_paused(self.bot.db, interaction.guild_id, server.settings)
        heading = f"{len(rules)} keyword(s) are counted in this server:"
        if paused:
            heading = f"{len(rules)} keyword(s) are on the list, but {paused}, so none is counted right now:"
        pages = [
            create_v2_container(
                title="Tracked keywords",
                description=f"{heading}\n\n" + "\n".join(page),
                footer="Members with Manage Server can change these in /settings",
                color=BRAND_COLOR,
            )
            for page in packed(map(line, rules), KEYWORDS_PER_PAGE, PAGE_ROOM)
        ]
        await ButtonPaginator(pages, author_id=interaction.user.id).start(interaction)
        await explain_private(interaction, why)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Keyword(bot))
