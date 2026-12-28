"""Answers a press on a menu, or a form sent from one, that nobody is listening for, instead of leaving Discord's "This interaction failed" on screen. Botzilla's Source/Utils/Expired.py does the same.

A menu stops listening when its view times out, when the bot restarts, or when a new menu replaces it on the same message (a menu that redraws itself keeps its control IDs through `SteadyIds`), but its message keeps its old buttons. discord.py drops a press on such a button without answering. `install` adds an interaction gate, after the blacklist's and the start-up one, and when `discord_shims.listening_for` finds no view, form or button class for a press, even a moment later, answers privately that the menu or the form has expired, or lets the press go quietly when its menu is still up and only that button has gone.
"""

from __future__ import annotations
import asyncio
import logging
import discord
from cogs.utils import discord_shims
from cogs.utils.background import Background
from cogs.utils.components import NEUTRAL_COLOR, create_v2_view
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

_background = Background()

# discord.py starts listening for a menu's buttons, or for a form, only once Discord has answered the request that sent it, and someone quick can press before that. The wait and the answer have to fit the limit main.py gives the last notices at shutdown (GATE_ANSWERS_SECONDS).
WAIT_SECONDS = 0.25


def expired_view(is_modal: bool = False) -> discord.ui.LayoutView:
    """The notice for a menu that has ended, or for a form (`is_modal`) that nothing was waiting for when it was sent."""
    if is_modal:
        return create_v2_view(
            "This form has expired",
            "It was open for too long, or WordCounter restarted meanwhile, so what you typed wasn't saved. Open the form again, or run the command again to get a fresh menu.",
            color=NEUTRAL_COLOR,
        )
    # A different menu that replaces an old one on the same message gives its controls new IDs, so a press on the old one that was already on its way lands here too, which is why the text doesn't only say it timed out.
    return create_v2_view(
        "This menu has expired",
        "It timed out, or a newer version of it replaced it. Use the newest one, or run the command again to get a fresh one.",
        color=NEUTRAL_COLOR,
    )


async def _answer(interaction: discord.Interaction) -> None:
    is_modal = interaction.type is discord.InteractionType.modal_submit
    try:
        await interaction.response.send_message(view=expired_view(is_modal), ephemeral=True)
    except DISCORD_REST_ERRORS as error:
        log.debug("Could not tell someone their menu expired: %s", error)
    except Exception:
        log.warning("Couldn't tell someone their menu expired", exc_info=True)


async def _let_go(interaction: discord.Interaction) -> None:
    try:
        await interaction.response.defer()
    except DISCORD_REST_ERRORS as error:
        log.debug("Could not answer a second click: %s", error)
    except Exception:
        log.warning("Couldn't answer a second click", exc_info=True)


async def _look_again(press: discord_shims.InteractionPress) -> None:
    """Sends the press on once something listens for it, or answers it when nothing does within `WAIT_SECONDS`: without a word when the menu is still up and only this button has gone from it (the second click of a double click on "Turn on"), as expired otherwise."""
    loop = asyncio.get_running_loop()
    until = loop.time() + WAIT_SECONDS
    while press.look_again() is False and loop.time() < until:  # noqa: ASYNC110 - discord.py's view store has no event to wait on, so it is polled
        await asyncio.sleep(0.03)
    expired = press.listening is False
    answer = _let_go if discord_shims.panel_moved_on(press.state, press.data) else _answer
    # discord.py drops an expired press, but on_interaction listeners see it like any other.
    press.go_on()
    if expired:
        interaction = press.interaction(log, "Couldn't answer a press on an expired menu")
        if interaction is not None:
            await answer(interaction)


def _gate(press: discord_shims.InteractionPress) -> bool:
    if press.data.get("type") in (discord_shims.COMPONENT, discord_shims.MODAL_SUBMIT) and press.listening is False:
        _background.spawn(_look_again(press))
        return True
    return False


def install(bot: discord.Client) -> None:
    """Call from setup_hook. One of the interaction gates (`discord_shims.INTERACTION_GATE_ORDER`), after the ones that turn a press away. Does nothing a second time, or when `discord_shims.knows_who_listens` says no."""
    if discord_shims.has_interaction_gate(bot, "expired"):
        return
    if not discord_shims.knows_who_listens(bot):
        log.warning(
            "This discord.py keeps its views differently than expected, so presses on expired menus are left to Discord"
        )
        return
    discord_shims.add_interaction_gate(bot, "expired", _gate)


def uninstall(bot: discord.Client) -> None:
    discord_shims.remove_interaction_gate(bot, "expired")
