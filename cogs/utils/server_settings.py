"""Constants and small helpers shared by the /settings screens, the swear jar settings and the website dashboard."""

from __future__ import annotations
import discord

ANALYSIS_BUSY_MESSAGE = "An analysis is running in this server. Try again once it finishes."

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

# Channel types the channel pickers and the dashboard offer for counting.
TRACKABLE_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.forum,
    discord.ChannelType.voice,
]


def parse_keywords(raw: str) -> list[str]:
    """Splits typed input on commas and new lines, lowercases it and drops repeats, so "Foo" and "foo" are one keyword even though the tables compare text case-sensitively."""
    parts = [part.strip().lower() for line in raw.splitlines() for part in line.split(",") if part.strip()]
    return list(dict.fromkeys(parts))


def analysis_running(bot, guild_id: int) -> bool:
    """Whether an analysis of the server is going on in this process."""
    cog = bot.get_cog("AnalyzeChat")
    return cog is not None and guild_id in cog.running_guilds


async def analysis_state(bot, guild_id: int) -> tuple[bool, bool]:
    """Returns (running, busy) for a server's analysis, for a page that shows which resets are open right now; the resets themselves ask again (resets.py).

    `running` is true while an analysis is going in this process. `busy` is also true when an interrupted run is saved and waits to resume.
    """
    running = analysis_running(bot, guild_id)
    return running, running or await bot.db.has_analysis_run(guild_id)
