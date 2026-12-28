"""The shared paged-menu helpers, `ButtonPaginator` and, for a list with tabs, `TabbedPaginator`.

Shows pages as Components v2 containers with a Previous, page counter and Next row at the bottom when there is more than one page, and only `author_id` can press the buttons. Cogs subclass it and override `format_page`, `extra_rows` or `get_page_kwargs`, and one that can show other pages names what else it shows in `SHOWN` and changes it through `show_other`, which is what `TabbedPaginator` does for the tabs of /leaderboard and /swearjar top. /help, /stats user, /leaderboard, /swearjar top, /keyword list, the swear jar's word list and the owner blacklist list all use it.
"""

from __future__ import annotations
import logging
from typing import (
    Any,
    ClassVar,
    Generic,
    TYPE_CHECKING,
    TypeVar,
)
from collections.abc import Awaitable, Callable, Sequence

import discord
from discord.abc import Messageable
from discord.ext import commands
from cogs.utils.components import (
    BRAND_COLOR,
    ERROR_COLOR,
    PANEL_TIMEOUT,
    AuthorOnlyView,
    Callback,
    acknowledge,
    control_rows,
    create_v2_view,
    edit_shown,
    fit_container_text,
    listen_before_edit,
    make_button,
    send_ephemeral,
    tab_rows,
)
from cogs.utils.expired import expired_view
from cogs.utils.menus import UNKNOWN_MESSAGE
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    Interaction = discord.Interaction[Any]
    Context = commands.Context[Any]

Page = (
    discord.ui.Container
    | Sequence[discord.ui.Container]
    | str
    | Sequence[str]
    | discord.File
    | Sequence[discord.File]
    | discord.Attachment
    | Sequence[discord.Attachment]
)

PageT_co = TypeVar("PageT_co", bound=Page, covariant=True)


class ButtonPaginator(Generic[PageT_co], AuthorOnlyView):
    """A message that pages through `pages`, with `per_page` of them shown at a time.

    A page can be a container, a string, a file or attachment, or a list of those. `format_page` turns a page into what is shown, and `extra_rows` adds rows such as a select or link buttons under the navigation row. Build it, then call `start` with the interaction or channel to send to.

    What the message shows is kept in the attributes `SHOWN` names. After `start` they change only through `show_other`, which puts them back if the new page couldn't be read, drawn or sent, so they always say what is on the screen.
    """

    SHOWN: ClassVar[tuple[str, ...]] = ("pages", "current_page")
    message: discord.Message | discord.WebhookMessage | None = None
    previous_label = "Previous"
    next_label = "Next"

    def __init__(
        self,
        pages: Sequence[PageT_co],
        *,
        author_id: int | None = None,
        timeout: float | None = PANEL_TIMEOUT,
        per_page: int = 1,
        loop: bool = False,
        custom_buttons: Sequence[discord.ui.Button | discord.ui.Select] | None = None,
    ) -> None:
        if per_page < 1:
            raise ValueError(f"A page shows at least one entry, not {per_page}")
        super().__init__(
            author_id=author_id,
            denied_message="Only the person who opened this can use these buttons.",
            timeout=timeout,
        )
        self.current_page: int = 0
        self.per_page: int = per_page
        self.loop: bool = loop
        self.custom_buttons = custom_buttons
        # Whether the page on the message came with files of its own, which the next page has to take off again. Files passed to `start` stay on every page.
        self._page_has_files = False
        self.pages: Any = pages

    @property
    def max_pages(self) -> int:
        total_pages, left_over = divmod(len(self.pages), self.per_page)
        # There is always at least one page, so an empty list still shows a "Nothing to show" message.
        return max(1, total_pages + bool(left_over))

    def _set_shown(self, shown: dict[str, Any]) -> None:
        """Sets what the next page is drawn from. A page past either end becomes the first or last one."""
        for name, value in shown.items():
            if name not in self.SHOWN:
                raise AttributeError(f"{type(self).__name__} shows nothing named {name!r}")
            setattr(self, name, value)
        self.current_page = max(0, min(self.max_pages - 1, self.current_page))

    def extra_rows(self) -> list[discord.ui.ActionRow]:
        return control_rows(self.custom_buttons or ())

    def _navigation_row(self) -> discord.ui.ActionRow:
        at_start = not self.loop and self.current_page == 0
        at_end = not self.loop and self.current_page >= self.max_pages - 1
        counter = make_button(f"{self.current_page + 1}/{self.max_pages}", disabled=True)
        # Its label changes on every page, so the ID can't be made from it.
        counter.custom_id = "page_counter"
        return discord.ui.ActionRow(
            make_button(self.previous_label, callback=self._previous_callback, disabled=at_start),
            counter,
            make_button(self.next_label, callback=self._next_callback, disabled=at_end),
        )

    async def _previous_callback(self, interaction: Interaction) -> None:
        await self._move(interaction, -1)

    async def _next_callback(self, interaction: Interaction) -> None:
        await self._move(interaction, 1)

    async def _move(self, interaction: Interaction, step: int) -> None:
        """Turns one page from the page shown when its turn comes, so two quick presses turn two pages."""

        async def turned() -> dict[str, Any]:
            page = self.current_page + step
            return {"current_page": page % self.max_pages if self.loop else page}

        await self.show_other(interaction, turned)

    async def go_to(self, interaction: Interaction, page: int) -> None:
        """Shows `page` (a month picked in a select, for example), like the Previous and Next buttons."""

        async def picked() -> dict[str, Any]:
            return {"current_page": page}

        await self.show_other(interaction, picked)

    async def show_other(self, interaction: Interaction, read: Callable[[], Awaitable[dict[str, Any] | None]]) -> bool:
        """Shows what `read` returns: new values for attributes named in `SHOWN`, or None to leave the message as it is. Returns whether the message shows them now.

        The press is answered first, because reading and drawing can take longer than the 3 seconds Discord gives, and then waits its turn. `read` changes nothing itself, so if it fails the message and the attributes still agree.
        """
        await acknowledge(interaction, f"a press in {type(self).__name__}")
        # Held while a page is read, drawn and sent, because drawing awaits (names, the podium) and reads the attributes in `SHOWN` as it goes.
        async with self._update_lock:
            if self.is_finished():
                await send_ephemeral(interaction, expired_view())
                return False
            found = await read()
            return found is not None and await self._put_up(interaction, found)

    async def _put_up(self, interaction: Interaction, shown: dict[str, Any]) -> bool:
        """Draws the page for `shown` and edits the message, or goes back to the page the message shows and tells the person. Called with the page lock held."""
        if self.message is None:
            self.message = interaction.message
        before = {name: getattr(self, name) for name in self.SHOWN}
        drawn = list(self.children)
        try:
            self._set_shown(shown)
            kwargs = await self.get_page_kwargs(self.get_page(self.current_page))
            self.reset_files(kwargs)
            files = kwargs.get("files", [])
            # An edit takes new files as `attachments`, and without it the message keeps the files it has.
            changed_files = {"attachments": files} if files or self._page_has_files else {}
            listen_before_edit(interaction, self, self.message)
            await edit_shown(interaction, self, self.message, **changed_files)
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
            log.warning("Couldn't change the page of %s: %r", type(self).__name__, error)
            text = "Discord didn't accept the change. Try again in a moment."
            await send_ephemeral(interaction, create_v2_view("Couldn't change the page", text, color=ERROR_COLOR))
            return False
        self._page_has_files = bool(files)
        if not getattr(interaction, "extras", {}).get("answered_too_late"):
            self.interaction = interaction
        return True

    def stop(self) -> None:
        self.message = self.interaction = None
        super().stop()

    def get_page(self, page_number: int) -> PageT_co | Sequence[PageT_co]:
        if not self.pages:
            return []
        if self.per_page == 1:
            return self.pages[page_number]
        base = page_number * self.per_page
        return self.pages[base : base + self.per_page]

    def format_page(self, page: PageT_co | Sequence[PageT_co]) -> PageT_co | Sequence[PageT_co]:
        return page

    def _clone_container(self, container: discord.ui.Container) -> discord.ui.Container:
        """Copies a page, because the navigation row is added to the copy and the stored page must stay clean to be shown again."""
        cloned = discord.ui.Container(accent_colour=container.accent_colour, spoiler=container.spoiler)
        for child in container.children:
            cloned.add_item(child.copy())
        return cloned

    async def _extract_containers_and_files(
        self, page_item: Any, containers: list[discord.ui.Container], files: list[discord.File]
    ) -> None:
        if isinstance(page_item, discord.ui.Container):
            containers.append(self._clone_container(page_item))
        elif isinstance(page_item, str):
            containers.append(discord.ui.Container(discord.ui.TextDisplay(page_item), accent_colour=BRAND_COLOR))
        elif isinstance(page_item, (discord.File, discord.Attachment)):
            if isinstance(page_item, discord.Attachment):
                page_item = await page_item.to_file()
            files.append(page_item)
        elif isinstance(page_item, (tuple, list)):
            for sub in page_item:
                await self._extract_containers_and_files(sub, containers, files)
        else:
            raise TypeError(
                f"Page content must be a discord.ui.Container, str, or sequence of Containers, got {type(page_item)!r}"
            )

    async def get_page_kwargs(
        self, page: PageT_co | Sequence[PageT_co], skip_formatting: bool = False
    ) -> dict[str, Any]:
        """Builds the keyword arguments to send or edit with: this view, rebuilt around the page, plus any files.

        The navigation row and `extra_rows` go at the bottom of the last container, and a page with more text than a message holds is cut to fit. The view's own items are swapped at the very end with no await in between, so the page on the message answers presses while the next one is drawn, and stays whole if drawing fails.
        """
        formatted_page = page if skip_formatting else await discord.utils.maybe_coroutine(self.format_page, page)
        containers: list[discord.ui.Container] = []
        files: list[discord.File] = []
        await self._extract_containers_and_files(formatted_page, containers, files)
        if not containers:
            containers.append(
                discord.ui.Container(discord.ui.TextDisplay("Nothing to show."), accent_colour=BRAND_COLOR)
            )

        rows = [self._navigation_row()] if self.max_pages > 1 else []
        rows.extend(self.extra_rows())
        target_container = containers[-1]
        if rows:
            target_container.add_item(discord.ui.Separator())
            for row in rows:
                target_container.add_item(row)

        self._put_items(containers)
        fit_container_text(self)
        self._assign_steady_ids()

        kwargs: dict[str, Any] = {"view": self}
        if files:
            kwargs["files"] = files
        return kwargs

    def _put_items(self, items: Sequence[discord.ui.Item]) -> None:
        self.clear_items()
        for item in items:
            self.add_item(item)

    def reset_files(self, page_kwargs: dict[str, Any]) -> None:
        """Rewinds the files in the arguments, because a discord.File is used up once it has been sent."""
        for file in page_kwargs.get("files", []):
            file.reset()

    async def start(
        self, obj: Interaction | Messageable, **send_kwargs: Any
    ) -> discord.Message | discord.WebhookMessage | None:
        kwargs = await self.get_page_kwargs(self.get_page(self.current_page))
        # With nothing on it that sends the bot a press, which link buttons don't, stop listening now instead of waiting for the timeout.
        if not self.is_dispatchable():
            self.stop()

        self.reset_files(kwargs)
        self._page_has_files = bool(kwargs.get("files"))
        if isinstance(obj, discord.Interaction):
            # A deferred or already answered interaction can only be followed up, and wait=True returns the message.
            if obj.response.is_done():
                self.message = await obj.followup.send(**kwargs, **send_kwargs, wait=True)
            else:
                await obj.response.send_message(**kwargs, **send_kwargs)
                if not self.is_finished():
                    self.message = await obj.original_response()
        elif isinstance(obj, Messageable):
            self.message = await obj.send(**kwargs, **send_kwargs)
        else:
            raise TypeError(f"Expected Interaction or Messageable, got {obj.__class__.__name__}")

        return self.message


class TabbedPaginator(ButtonPaginator[PageT_co]):
    """A paged list with a row of tabs under it, each a list of its own that is read when it is opened.

    A subclass names its `tabs` as {key: label} and writes `read`. `await load(tab)` reads the first one, then `start` sends it.
    """

    SHOWN = (*ButtonPaginator.SHOWN, "active_tab")
    tabs: ClassVar[dict[str, str]] = {}

    def __init__(self, *, author_id: int | None = None) -> None:
        super().__init__([], author_id=author_id)
        self.active_tab: str = next(iter(self.tabs))

    async def read(self, tab: str) -> dict[str, Any]:
        """Reads one tab: its `pages`, and whatever else `SHOWN` names. Changes nothing itself, because the message goes on showing the old tab until the new one is on it."""
        raise NotImplementedError

    async def _open(self, tab: str) -> dict[str, Any]:
        return {"active_tab": tab, "current_page": 0, **await self.read(tab)}

    async def load(self, tab: str) -> None:
        self._set_shown(await self._open(tab))

    def extra_rows(self) -> list[discord.ui.ActionRow]:
        return tab_rows(self.tabs, self.active_tab, self._switch_to)

    def _switch_to(self, tab: str) -> Callback:
        async def callback(interaction: Interaction) -> None:
            await self.show_other(interaction, lambda: self._open(tab))

        return callback
