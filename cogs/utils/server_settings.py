"""Constants and small helpers shared by the /settings screens, the swear jar settings and the website dashboard."""

from __future__ import annotations
from typing import NamedTuple

import discord

from cogs.utils.rules import folded

ANALYSIS_BUSY_MESSAGE = "An analysis is running in this server. Try again once it finishes."
# An interrupted one never finishes by waiting: it goes on when WordCounter starts again, or when the same command is run again.
ANALYSIS_SAVED_MESSAGE = "An interrupted analysis is saved in this server. Run the same /analyze_chat command again to finish it, then try again."
# For a change to the tracked or the ignored channels that comes from a page drawn before somebody switched the mode.
MODE_CHANGED = "The tracking mode was changed since this page was opened, so nothing was saved. This is the list that is in use now."

# The choices of "Reset everything" in Discord and on the dashboard: what to reset (the stats and settings, the swear jar) and what to tell the person afterwards.
WIPES = {
    "stats": (
        True,
        False,
        "Stats and settings reset. All counts, analysis history, channels and keywords were cleared. The swear jar was kept.",
    ),
    "jar": (
        False,
        True,
        "Swear jar reset. Its settings, words, rules, goal, balances, fines and counts were cleared. Stats and tracking were kept.",
    ),
    "both": (
        True,
        True,
        "Server reset. All stats, analysis history, channels, keywords and the swear jar were cleared.",
    ),
}

LEADERBOARDS = {
    "words": "Words",
    "messages": "Messages",
    "attachments": "Attachments",
    "emojis": "Emojis",
    "voice": "Voice time",
    # A point per message and per whole minute in voice (lookup.overall).
    "overall": "Overall",
    "keywords": "Keywords",
    "swears": "Swears",
}

# Channel types the channel pickers and the dashboard offer for counting: every kind that messages or voice time are counted in. A media channel is a forum of its own type to Discord.
TRACKABLE_CHANNEL_TYPES = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.forum,
    discord.ChannelType.media,
    discord.ChannelType.voice,
    discord.ChannelType.stage_voice,
)


def parse_keywords(raw: str) -> list[str]:
    """Splits typed input on commas and new lines. Each keyword keeps the spelling it was typed in, which is what a rule with exact case goes by, and of "Foo" and "foo", which are one keyword (`rules.folded`), the first stays."""
    seen: dict[str, str] = {}
    for line in raw.splitlines():
        for part in filter(None, map(str.strip, line.split(","))):
            seen.setdefault(folded(part), part)
    return list(seen.values())


def analysis_running(bot, guild_id: int) -> bool:
    """Whether an analysis of the server is going on in this process."""
    cog = bot.get_cog("AnalyzeChat")
    return cog is not None and guild_id in cog.running_guilds


class AnalysisState(NamedTuple):
    """Whether an analysis of a server is going on in this process and, when none is, the kind of interrupted run that is saved for it ("member", "server" or "swears")."""

    running: bool
    saved: str | None = None

    @property
    def refuses_counts(self) -> bool:
        """Whether resets of counts and re-analyses are refused."""
        return self.running or self.saved is not None

    @property
    def refuses_jar(self) -> bool:
        """Whether swear jar resets are refused: a saved run writes to the jar only when it counts swears."""
        return self.running or self.saved == "swears"


async def analysis_state(bot, guild_id: int) -> AnalysisState:
    """For a page that shows which resets are open right now; the resets themselves ask again (resets.py)."""
    if analysis_running(bot, guild_id):
        return AnalysisState(running=True)
    return AnalysisState(running=False, saved=await bot.db.saved_analysis(guild_id))
