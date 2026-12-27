"""Answers commands and buttons with a private "still starting up" notice until the bot has loaded its servers and members.

Discord sends interactions as soon as the bot connects, before the caches are filled, and a reconnect that opens a new session empties them and fills them again. `install` wraps discord.py's INTERACTION_CREATE parser so nothing reaches the commands meanwhile (`loading`).
"""

from __future__ import annotations
import asyncio
import logging
import discord
from cogs.utils.components import WARNING_COLOR, create_v2_view
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

# asyncio only keeps weak references to tasks, so the answers are held here until they finish.
_TASKS: set[asyncio.Task] = set()


def starting_up_view() -> discord.ui.LayoutView:
    return create_v2_view(
        "Still starting up",
        "WordCounter is still loading its servers and members. Try again in a few seconds.",
        color=WARNING_COLOR,
    )


async def _answer(interaction: discord.Interaction) -> None:
    try:
        # Autocomplete can only be answered with choices, so it gets an empty list instead of a message.
        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        else:
            await interaction.response.send_message(view=starting_up_view(), ephemeral=True)
    except DISCORD_REST_ERRORS as error:
        log.debug("Could not answer an interaction during startup: %s", error)
    except Exception:
        log.warning("Couldn't answer an interaction during startup", exc_info=True)


def loading(bot: discord.Client) -> bool:
    """Whether the bot's servers and members are still being loaded: at start-up, and again when a reconnect opens a new session, which empties them first while `is_ready()` stays True. discord.py keeps the task that loads them in `_ready_task` until it ends."""
    return not bot.is_ready() or getattr(bot._connection, "_ready_task", None) is not None


def install(bot: discord.Client) -> None:
    """Wraps the gateway's INTERACTION_CREATE parser, which is private discord.py state. Safe to call more than once."""
    state = bot._connection
    original = state.parsers["INTERACTION_CREATE"]
    if getattr(original, "startup_gate", False):
        return

    def parse(data: dict) -> None:
        if not loading(bot):
            original(data)
            return
        try:
            interaction = discord.Interaction(data=data, state=state)
        except Exception as error:
            log.warning("Couldn't answer an interaction during startup: %s", error)
            return
        # The parser is a plain function, so the reply is sent from a task.
        task = asyncio.get_running_loop().create_task(_answer(interaction))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)

    parse.startup_gate = True
    # Carries the marker of the blacklist's wrapper when that one is underneath, for blacklist.install to see.
    parse.blacklist_gate = getattr(original, "blacklist_gate", False)
    state.parsers["INTERACTION_CREATE"] = parse
