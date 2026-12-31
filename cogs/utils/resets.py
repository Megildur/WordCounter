"""Every reset of counts and of the swear jar that Discord and the website offer, so each one clears the database and the bot's memory in the same order. Deleting everything about a person or a server is `stored_data.delete`, which goes through every cog's `forget_target` instead.

A reset is refused while an /analyze_chat run would write what it deletes back. What the cogs hold of the counts is dropped twice: once the reset is sure to go ahead but before it queues for the database's flush lock, so a save that gets that lock after the delete has none of those counts left to write (the delete removes what one ahead of it wrote), and again after it for counts that came in meanwhile. The second time comes even when the reset failed, because a commit whose answer was lost may have been saved.

Each function returns None once the reset is done, or the sentence that tells the person why nothing was reset. Which member and which channel are separate arguments by name, and one member's jar has a function of its own, so a pick that was cleared can't quietly turn into "everyone".
"""

from __future__ import annotations
from typing import Any
from collections.abc import Awaitable, Callable

from cogs.utils.database import AnalysisBusy
from cogs.utils.server_settings import ANALYSIS_BUSY_MESSAGE, ANALYSIS_SAVED_MESSAGE, analysis_running
from cogs.utils.voice_time import forget_voice


async def _reset(
    bot: Any,
    guild_id: int,
    delete: Callable[[Callable[[], None]], Awaitable[None]],
    forget: Callable[[], None],
    refresh: Callable[[], None] | None = None,
) -> str | None:
    """Runs one reset. `delete` is the database's part and takes the function it calls once nothing can refuse the reset any more, `forget` drops what the cogs hold, and `refresh` has what shows the old numbers read again."""
    began = False

    def before() -> None:
        nonlocal began
        if analysis_running(bot, guild_id):
            raise AnalysisBusy(f"an analysis is running in server {guild_id}")
        began = True
        forget()

    # Asked here too, so that a person who presses during an analysis is told at once, without waiting for the server's lock.
    if analysis_running(bot, guild_id):
        return ANALYSIS_BUSY_MESSAGE
    try:
        await delete(before)
    except AnalysisBusy:
        # A running analysis has its run saved too, so what is going on in this process decides which one it is.
        return ANALYSIS_BUSY_MESSAGE if analysis_running(bot, guild_id) else ANALYSIS_SAVED_MESSAGE
    finally:
        if began:
            forget()
            if refresh is not None:
                refresh()
    return None


def _refresh_banner(bot: Any, guild_id: int) -> None:
    """Has the server banner, which shows the top members, looked at on its next pass."""
    cog = bot.get_cog("ServerBanner")
    if cog is not None:
        cog.refresh_soon(guild_id)


async def reset_counts(
    bot: Any, guild_id: int, *, user_id: int | None = None, channel_id: int | None = None
) -> str | None:
    """Clears the counts of one member, one channel, one member in one channel or, with neither, the whole server (`reset_counts` in database.py). Refused while an analysis is running or saved."""
    return await _reset(
        bot,
        guild_id,
        lambda before: bot.db.reset_counts(guild_id, user_id, channel_id, before=before),
        lambda: forget_voice(bot, guild_id, user_id, channel_id),
        lambda: _refresh_banner(bot, guild_id),
    )


async def allow_reanalysis(bot: Any, guild_id: int, *, user_id: int | None = None) -> str | None:
    """Clears the counts and the analyzed flags of one member or, without one, of the whole server, so /analyze_chat can read their messages again. Voice time stays. Refused while an analysis is running or saved."""
    return await _reset(
        bot,
        guild_id,
        lambda before: bot.db.allow_reanalysis(guild_id, user_id, before=before),
        lambda: None,
        lambda: _refresh_banner(bot, guild_id),
    )


async def reset_jar_member(bot: Any, guild_id: int, user_id: int) -> str | None:
    """Deletes one member's jar: balance, streaks, fines and swear counts, and takes the clean streak role from them. Refused while an analysis is running, or one that counts swears is saved."""
    if user_id is None:
        raise ValueError("a member's jar reset needs the member; reset_jar_all resets everyone's")
    jar = bot.get_cog("SwearJar")
    refused = await _reset(
        bot,
        guild_id,
        lambda before: bot.db.jar_reset_members(guild_id, user_id, before=before),
        lambda: jar.forget_member(guild_id, user_id) if jar is not None else None,
        lambda: jar.invalidate(guild_id) if jar is not None else None,
    )
    if refused is None and jar is not None:
        await jar.take_clean_role(guild_id, user_id)
    return refused


async def reset_jar_all(bot: Any, guild_id: int) -> str | None:
    """Deletes every member's jar and starts a running goal and the fines total over; the jar's settings and a goal that was reached stay, whoever has the clean streak role keeps it until they swear, and the Potty Mouth role stays where it is until it moves on Monday. Refused as `reset_jar_member` is."""
    jar = bot.get_cog("SwearJar")
    return await _reset(
        bot,
        guild_id,
        lambda before: bot.db.jar_reset_members(guild_id, before=before),
        lambda: jar.forget(guild_id) if jar is not None else None,
    )


async def wipe_server(bot: Any, guild_id: int, *, counts: bool, jar: bool) -> str | None:
    """Deletes a server's stats and settings, its swear jar, or both (`reset_entire_server` in database.py). Only an analysis that is running refuses it: a saved one that belongs to what is reset is deleted with it."""
    swear_jar = bot.get_cog("SwearJar")

    def forget() -> None:
        if counts:
            forget_voice(bot, guild_id)
        if jar and swear_jar is not None:
            swear_jar.forget(guild_id)

    def refresh() -> None:
        if counts:
            _refresh_banner(bot, guild_id)
            if swear_jar is not None:
                # The jar keeps a copy of the channels the server tracks.
                swear_jar.invalidate(guild_id)

    return await _reset(
        bot,
        guild_id,
        lambda before: bot.db.reset_entire_server(guild_id, counts=counts, jar=jar, before=before),
        forget,
        refresh,
    )
