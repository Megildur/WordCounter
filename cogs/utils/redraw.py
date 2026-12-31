"""`RedrawnView`, the base of a message that changes in place when its buttons and menus are used: the paged menus (paginator.py), the /count card, Keyword Counts, Track a Word, the update note and the /banner settings."""

from __future__ import annotations
import logging
from typing import Any, ClassVar
from collections.abc import Awaitable, Callable, Sequence
import discord
from cogs.utils.components import (
    ERROR_COLOR,
    AuthorOnlyView,
    acknowledge,
    create_v2_view,
    edit_shown,
    listen_before_edit,
    send_ephemeral,
)
from cogs.utils.expired import expired_view
from cogs.utils.menus import UNKNOWN_MESSAGE
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)


class RedrawnView(AuthorOnlyView):
    """A message whose buttons and menus change what it shows.

    What it shows is kept in the attributes `SHOWN` names, and `draw` makes the view's items from them. Once the message is up they change only through `show_other`, which puts them back if the new state couldn't be read, drawn or sent, so they always say what is on the screen.
    """

    SHOWN: ClassVar[tuple[str, ...]] = ()
    # Whether a press ended it (`end_with`), and not its timeout.
    _ended = False

    def build(self) -> None:
        """Swaps the view's items for the ones that show what `SHOWN` says."""
        raise NotImplementedError

    async def draw(self) -> dict[str, Any]:
        """Makes the message for what `SHOWN` says and returns what else the edit takes, such as attachments. Anything that has to be waited for (names, a picture) is fetched before the items are swapped, so what is on the message answers presses meanwhile and stays whole if that fails."""
        self.build()
        return {}

    def not_shown(self, shown: dict[str, Any]) -> discord.ui.LayoutView:
        """What the person is told when Discord refused the edit that would have shown `shown`."""
        text = "Discord didn't accept the change. Try again in a moment."
        return create_v2_view("Couldn't change the page", text, color=ERROR_COLOR)

    def _set_shown(self, shown: dict[str, Any]) -> None:
        for name, value in shown.items():
            if name not in self.SHOWN:
                raise AttributeError(f"{type(self).__name__} shows nothing named {name!r}")
            setattr(self, name, value)

    def _put_items(self, items: Sequence[discord.ui.Item]) -> None:
        self.clear_items()
        for item in items:
            self.add_item(item)

    async def show_other(
        self, interaction: discord.Interaction[Any], read: Callable[[], Awaitable[dict[str, Any] | None]]
    ) -> bool:
        """Shows what `read` returns: new values for attributes named in `SHOWN`, or None to leave the message as it is. Returns whether the message shows them now.

        The press is answered first, because reading and drawing can take longer than the 3 seconds Discord gives, and then waits its turn. `read` goes by what is shown when that turn comes and changes nothing itself, so if it fails the message and the attributes still agree.
        """
        await acknowledge(interaction, f"a press in {type(self).__name__}")
        # Held while the new state is read, drawn and sent, because drawing awaits (names, the podium) and reads the attributes in `SHOWN` as it goes.
        async with self._update_lock:
            if self.is_finished():
                # The second click of a double click on what ended it is let go without a word.
                if not self._ended:
                    await send_ephemeral(interaction, expired_view())
                return False
            found = await read()
            return found is not None and await self._put_up(interaction, found)

    async def end_with(
        self, interaction: discord.Interaction[Any], read: Callable[[], Awaitable[dict[str, Any] | None]]
    ) -> bool:
        """`show_other` for the change after which there is nothing left to press: the view stops once the message shows it, and goes on listening when it couldn't."""
        shown = await self.show_other(interaction, read)
        if shown:
            self._ended = True
            self.stop()
        return shown

    async def _put_up(self, interaction: discord.Interaction[Any], shown: dict[str, Any]) -> bool:
        """Draws the message for `shown` and edits it, or goes back to what it shows and tells the person. Called with the lock held."""
        if self.message is None:
            self.message = interaction.message
        before = {name: getattr(self, name) for name in self.SHOWN}
        drawn = list(self.children)
        try:
            self._set_shown(shown)
            kwargs = await self.draw()
            self._assign_steady_ids()
            listen_before_edit(interaction, self, self.message)
            await edit_shown(interaction, self, self.message, **kwargs)
        except BaseException as error:
            for name, value in before.items():
                setattr(self, name, value)
            self._put_items(drawn)
            listen_before_edit(interaction, self, self.message)
            if not isinstance(error, DISCORD_REST_ERRORS):
                raise
            if getattr(error, "code", None) == UNKNOWN_MESSAGE:
                self.stop()
                return False
            log.warning("Couldn't change what %s shows: %r", type(self).__name__, error)
            await send_ephemeral(interaction, self.not_shown(shown))
            return False
        if not getattr(interaction, "extras", {}).get("answered_too_late"):
            self.interaction = interaction
        return True

    def stop(self) -> None:
        self.message = self.interaction = None
        super().stop()
