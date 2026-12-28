"""The /kept_data command: what WordCounter keeps about the person who asks, which stays even after a deletion request.

Anyone can use it, anywhere, and it always answers privately. It reads the kept exclusions that name them (`stored_data.KEPT_ROWS`: a server's "don't count this member" list and the keywords that leave them out) through `bot.db.kept_entries`. For the server it is used in, it says which lists they are on, by keyword; every other server is only counted, so no server's name or keywords show outside it. Then it quotes the Privacy Policy's "What we keep after a deletion request" (`stored_data.KEPT_POLICY`) word for word.
"""

from __future__ import annotations
import discord
from discord import app_commands
from discord.ext import commands
from cogs.utils import stored_data
from cogs.utils.components import BRAND_COLOR, clip_text, code_span
from cogs.utils.config import PRIVACY_URL

# The keywords named for the server the command is used in are cut to this many characters, so the reply and the whole quoted policy always fit in one message.
KEYWORDS_TEXT = 500
# How long each person waits between uses: anyone can use the command anywhere, and each use reads the database.
COOLDOWN_SECONDS = 10.0
HOW_TO_CHANGE = "These are the server's settings, not yours: a manager of the server can take you off a list in `/settings` (Who & where, or a keyword's People page) or on the website. Until then they stay, even if you ask us to delete your data, so a server that chose not to count you still doesn't. None of your counts stay with them."


def _servers(count: int, other: bool) -> str:
    return f"{count:,} {'other ' if other else ''}server{'' if count == 1 else 's'}"


def kept_data_view(entries: list[stored_data.KeptEntry], guild_id: int | None) -> discord.ui.LayoutView:
    """The private reply of /kept_data for `entries` (from `kept_entries`), used in the server `guild_id` (None in DMs)."""
    here = [entry for entry in entries if guild_id is not None and entry.guild_id == guild_id]
    elsewhere = [entry for entry in entries if entry not in here]
    lines = []
    if guild_id is not None:
        if here:
            if any(entry.table == "count_ignored_users" for entry in here):
                lines.append(
                    "- **This server** doesn't count your messages: you're on its \"don't count this member\" list."
                )
            keywords = [code_span(entry.keyword) for entry in here if entry.table == "keyword_users" and entry.keyword]
            if keywords:
                lines.append(
                    clip_text(f"- **This server's keywords that leave you out:** {', '.join(keywords)}", KEYWORDS_TEXT)
                )
        else:
            lines.append("- **This server:** nothing here names you.")
    if elsewhere:
        servers = len({entry.guild_id for entry in elsewhere})
        ignored = sum(1 for entry in elsewhere if entry.table == "count_ignored_users")
        keywords = sum(1 for entry in elsewhere if entry.table == "keyword_users")
        parts = []
        if ignored:
            parts.append(f'{ignored:,} "don\'t count this member" list{"" if ignored == 1 else "s"}')
        if keywords:
            parts.append(f"{keywords:,} keyword{' that leaves' if keywords == 1 else 's that leave'} you out")
        lines.append(
            f"- **{_servers(servers, guild_id is not None)}:** {' and '.join(parts)}. Their names and keywords show only there: use `/kept_data` in a server to see its own."
        )
    if entries:
        intro = "WordCounter keeps these entries about you. They are servers' choices not to count you, kept even after a deletion request:"
    else:
        intro = "WordCounter keeps nothing about you that would stay after a deletion request: no server has put you on a list of members it doesn't count."
    view = discord.ui.LayoutView()
    container = discord.ui.Container(
        discord.ui.TextDisplay(
            f"### What WordCounter keeps about you\n{intro}" + "".join(f"\n{line}" for line in lines)
        ),
        accent_colour=BRAND_COLOR,
    )
    if entries:
        container.add_item(discord.ui.TextDisplay(f"-# {HOW_TO_CHANGE}"))
    container.add_item(discord.ui.Separator())
    container.add_item(
        discord.ui.TextDisplay(
            "**From WordCounter's Privacy Policy, section 09: What we keep after a deletion request**"
        )
    )
    container.add_item(discord.ui.TextDisplay(">>> " + "\n\n".join(stored_data.KEPT_POLICY)))
    container.add_item(discord.ui.TextDisplay(f"-# The whole policy: [Privacy Policy](<{PRIVACY_URL}#kept>)"))
    view.add_item(container)
    view.stop()
    return view


class KeptData(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="kept_data",
        description="See what WordCounter keeps about you, even after a deletion request",
        extras={
            "details": "Shows you, privately, what WordCounter keeps about you that stays even if you ask for your data to be deleted: a server's choice not to count you (its \"don't count this member\" list, or a keyword that leaves you out). In a server it names that server's lists; other servers are only counted, never named. It quotes the Privacy Policy's \"What we keep after a deletion request\", and a server's managers can take you off its lists in /settings or on the website. Works anywhere, in DMs too.",
        },
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.checks.cooldown(1, COOLDOWN_SECONDS)
    async def kept_data(self, interaction: discord.Interaction) -> None:
        # Private whatever the server's reply settings: it is about the person who asks, and names lists only they should see.
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.kept_entries(interaction.user.id)
        await interaction.followup.send(view=kept_data_view(entries, interaction.guild_id), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(KeptData(bot))
