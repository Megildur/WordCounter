"""Answers commands and buttons with a private "still starting up" notice until the bot has loaded its servers and members.

Discord sends interactions as soon as the bot connects, before the caches are filled, and a reconnect that opens a new session empties them and fills them again. `install` adds an interaction gate, after the blacklist's, so nothing reaches the commands meanwhile (`loading`).
"""

from __future__ import annotations
import logging
import discord
from cogs.utils import discord_shims
from cogs.utils.background import Background
from cogs.utils.components import WARNING_COLOR, create_v2_view
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

_background = Background()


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
    """Whether the bot's servers and members are still being loaded: at start-up, and again when a reconnect opens a new session, which empties them first while `is_ready()` stays True."""
    return not bot.is_ready() or discord_shims.session_loading(bot)


def install(bot: discord.Client) -> None:
    """Call from setup_hook. One of the interaction gates (`discord_shims.INTERACTION_GATE_ORDER`), after the blacklist's, so someone banned is told of the ban instead. Installing twice does nothing."""

    def gate(press: discord_shims.InteractionPress) -> bool:
        if not loading(bot):
            return False
        interaction = press.interaction(log, "Couldn't answer an interaction during startup")
        if interaction is not None:
            _background.spawn(_answer(interaction))
        return True

    discord_shims.add_interaction_gate(bot, "startup", gate)


def uninstall(bot: discord.Client) -> None:
    discord_shims.remove_interaction_gate(bot, "startup")
