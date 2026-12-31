"""`SectionMenu`, the base of the settings menus.

One message with a select to switch between sections, a body that changes with the section, confirmation steps and a Close button. A subclass lists its `sections` and writes a `_populate_<key>_tab` method for each key (see `SettingsMenuView` in `cogs/counter_cmds.py` and `JarSettingsView` in `cogs/swear_jar.py`).
"""

from __future__ import annotations
import asyncio
from collections.abc import Callable, Sequence
import functools
import logging
from typing import Any, Self
import discord
from discord.ext import commands
from cogs.utils.components import (
    ALREADY_ANSWERED,
    BRAND_COLOR,
    ERROR_COLOR,
    NEUTRAL_COLOR,
    WARNING_COLOR,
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
    short_hash,
)
from cogs.utils.expired import expired_view
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

# (key, label, description) of one section, as shown in the section select.
Section = tuple[str, str, str]
Banner = tuple[str, discord.Colour]
CANCELLED: Banner = ("Cancelled.", NEUTRAL_COLOR)
FORM_TOO_LATE: Banner = ("That press was too late to open the form. Press the button again.", WARNING_COLOR)
# How many entries of a longer list a page shows: as many options as Discord takes in one select.
PAGE_SIZE = 25
# Discord's codes for a message that was deleted, and for a press whose 3 seconds are over.
UNKNOWN_MESSAGE = 10008
TOO_LATE = 10062


class _Lineage:
    """What the panels that follow each other on one message share: the turn to change the message, the panel it shows now, the message itself, the last press that could still edit it, and whether the menu has ended."""

    def __init__(self, shown: SectionMenu) -> None:
        self.lock = asyncio.Lock()
        self.shown = shown
        self.message: discord.Message | discord.WebhookMessage | None = None
        self.interaction: discord.Interaction | None = None
        self.closed = False


# Makes the next panel from the one on the message, and the server and member of the press.
type NextPanel = Callable[[SectionMenu, discord.Guild | None, discord.Member | None], SectionMenu | None]


class SectionMenu(AuthorOnlyView):
    """A menu in one message that puts up a new panel on every change.

    `build_ui` draws the header, an optional status banner, the section select, the active section and the bottom buttons. A handler passes what changes (`active_tab`, `pending_confirmation`, `status_banner` or anything else the menu keeps) to `refresh_and_edit` and never sets it on the panel, because the panel stays as it was drawn: it goes on answering until the next one is up, and stays if Discord refuses the next one. Only `author_id` can use it.

    `viewer` is the member who opened the menu, and after a press the one the press came from, with the roles they have by then. Every channel or category a panel names goes through `components.channel_name` and its siblings with it, so a manager isn't told the name of one they can't see. Without a viewer only what everyone in the server sees is named.
    """

    sections: Sequence[Section] = ()
    title = ""
    closed_hint = ""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        author_id: int,
        *,
        denied_message: str,
        viewer: discord.Member | None = None,
    ) -> None:
        if not self.sections:
            raise ValueError(f"{type(self).__name__} lists no sections")
        super().__init__(author_id=author_id, denied_message=denied_message, needs_manager=True)
        self.bot = bot
        self.guild = guild
        self.viewer = viewer
        self.active_tab = self.sections[0][0]
        self.pending_confirmation: str | None = None
        self.status_banner: Banner | None = None
        # Whether one of the buttons under this panel's question was pressed.
        self._answered = False
        # What the button back to the menu this one was opened from says, and that menu's last panel.
        self.came_from: tuple[str, SectionMenu] | None = None
        self._lineage = _Lineage(self)

    @property
    def message(self) -> discord.Message | discord.WebhookMessage | None:
        """The message the menu is on, the same for every panel that follows this one. Whoever sends the menu sets it."""
        return self._lineage.message

    @message.setter
    def message(self, message: discord.Message | discord.WebhookMessage | None) -> None:
        self._lineage.message = message

    @property
    def current(self) -> Self:
        """The panel the message shows now, which is another one than this after a redraw."""
        return self._lineage.shown

    async def load_state(self) -> None:
        return None

    def description(self) -> str:
        return ""

    def way_back(self) -> tuple[str, str]:
        """What the Back button at the bottom says, and the section it goes to. The first section has no such button, only the one that goes back to the menu this one was opened from (`open_menu`)."""
        return "Back to overview", self.sections[0][0]

    def build_ui(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_colour=self.status_banner[1] if self.status_banner else BRAND_COLOR)

        header = discord.ui.TextDisplay(f"### {self.title}\n{self.description()}")
        if self.guild.icon:
            container.add_item(discord.ui.Section(header, accessory=discord.ui.Thumbnail(self.guild.icon.url)))
        else:
            container.add_item(header)

        if self.status_banner:
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(self.status_banner[0]))

        navigation = discord.ui.Select(
            placeholder="Go to a section",
            options=[
                discord.SelectOption(
                    label=label, value=value, description=description, default=self.active_tab == value
                )
                for value, label, description in self.sections
            ],
        )
        navigation.callback = self._on_tab_select
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(navigation))
        container.add_item(discord.ui.Separator())

        # Each section key needs a matching _populate_<key>_tab method on the subclass.
        getattr(self, f"_populate_{self.active_tab}_tab")(container)

        bottom = []
        if self.active_tab != self.sections[0][0]:
            label, section = self.way_back()
            bottom.append(make_button(label, discord.ButtonStyle.primary, self._goto(section)))
        elif self.came_from is not None:
            bottom.append(make_button(self.came_from[0], discord.ButtonStyle.primary, self._reopen_first))
        bottom.append(make_button("Close", discord.ButtonStyle.secondary, self._on_close_menu))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(*bottom))
        fit_container_text(container)
        self.add_item(container)
        self._assign_steady_ids()

    def _confirmation(
        self,
        container: discord.ui.Container,
        text: str,
        confirm_label: str,
        style: discord.ButtonStyle,
        on_confirm: Callback,
        *,
        more: Sequence[tuple[str, discord.ButtonStyle, Callback]] = (),
    ) -> None:
        """Adds a question with a confirm button and a Cancel button, and one more confirm button for each (label, style, callback) in `more`, for a question that asks which of several things to do. The first of them that is pressed counts. Callers return straight after it, so the section's normal buttons stay hidden while the question is open."""
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(text))
        answers = (
            (confirm_label, style, on_confirm),
            *more,
            ("Cancel", discord.ButtonStyle.secondary, self._cancel_confirmation),
        )
        # Named after the question, so a late click never answers one it wasn't meant for: neither the second click on the button that asked, which often has the same words, nor one meant for another question.
        question = short_hash(text)
        for row in control_rows(
            make_button(label, answer_style, self._once(callback), key=f"{question}_{label}")
            for label, answer_style, callback in answers
        ):
            container.add_item(row)

    def _once(self, callback: Callback) -> Callback:
        """Lets only the first press on this panel's question through. A question that stays up because its answer didn't work out can be answered again."""

        @functools.wraps(callback)
        async def first_answer(interaction: discord.Interaction) -> None:
            if self._answered:
                await acknowledge(interaction, "a second answer to a question")
                return
            self._answered = True
            try:
                await callback(interaction)
            finally:
                if self.current is self:
                    self._answered = False

        return first_answer

    def _goto(self, tab: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self.refresh_and_edit(interaction, active_tab=tab, pending_confirmation=None, status_banner=None)

        return callback

    def _prompt(self, confirmation: str, *, reload: bool = True) -> Callback:
        """Returns a button callback that sets the pending confirmation and redraws, so the section shows that question. `reload` is as in `refresh_and_edit`."""

        async def callback(interaction: discord.Interaction) -> None:
            await self.refresh_and_edit(
                interaction,
                reload=reload,
                active_tab=self.active_tab,
                pending_confirmation=confirmation,
                status_banner=None,
            )

        return callback

    async def _on_tab_select(self, interaction: discord.Interaction) -> None:
        picked = next(iter(interaction.data.get("values") or ()), None)
        # A section this menu doesn't have leaves it where it is.
        known = any(picked == key for key, _, _ in self.sections)
        await self._goto(picked if known else self.active_tab)(interaction)

    async def _cancel_confirmation(self, interaction: discord.Interaction) -> None:
        await self.refresh_and_edit(interaction, reload=False, pending_confirmation=None, status_banner=CANCELLED)

    def _selected_ids(self, interaction: discord.Interaction) -> list[int]:
        """Returns the ids picked in a channel, user or role select, taken from the raw interaction data because the select itself is out of reach of the view's callbacks."""
        return [int(value) for value in interaction.data.get("values", [])]

    def _page_start(self, offset: str, total: int) -> int:
        """The first entry on the page of a list of `total` that the menu shows, PAGE_SIZE at a time. `offset` is the attribute that keeps it. A list that got shorter shows its last page."""
        last_page = max(0, total - 1) // PAGE_SIZE * PAGE_SIZE
        return min(getattr(self, offset), last_page)

    def _pager(self, offset: str, total: int, what: str) -> discord.ui.ActionRow | None:
        """Previous and Next for a list that is longer than one select holds, with which of `what` ("channels", say) are shown between them, or None for a shorter one."""
        if total <= PAGE_SIZE:
            return None
        start = self._page_start(offset, total)
        end = min(start + PAGE_SIZE, total)

        def move(to: int) -> Callback:
            async def callback(interaction: discord.Interaction) -> None:
                await self.refresh_and_edit(interaction, **{offset: to}, status_banner=None)

            return callback

        plain = discord.ButtonStyle.secondary
        shown = f"{what.capitalize()} {start + 1}–{end} of {total}"
        return discord.ui.ActionRow(
            make_button(
                f"Previous {what}", plain, move(start - PAGE_SIZE), disabled=start == 0, key=f"{offset}_previous"
            ),
            make_button(shown, plain, disabled=True, key=f"{offset}_shown"),
            make_button(f"Next {what}", plain, move(end), disabled=end == total, key=f"{offset}_next"),
        )

    async def open_form(self, interaction: discord.Interaction, form: discord.ui.Modal) -> None:
        """Opens a form. Only the first answer to a press can, within Discord's 3 seconds, so after one that came too late the menu asks for another press."""
        try:
            await interaction.response.send_modal(form)
            return
        except discord.InteractionResponded:
            pass
        except discord.HTTPException as error:
            if error.code not in (ALREADY_ANSWERED, TOO_LATE):
                raise
        log.warning("%s couldn't open %r, because its press was too late", self.title or "A settings menu", form.title)
        await self.refresh_and_edit(interaction, reload=False, status_banner=FORM_TOO_LATE)

    def _next_panel(self, guild: discord.Guild | None, viewer: discord.Member | None, changes: dict[str, Any]) -> Self:
        """A new panel that has everything this one keeps, with `changes` made. It isn't built with the subclass's constructor, so a subclass can take whatever arguments it likes."""
        panel = type(self).__new__(type(self))
        discord.ui.LayoutView.__init__(panel, timeout=self.timeout)
        # What discord.py keeps about a view (its items, its timer, whether it ended) belongs to that one view.
        of_discord_py = set(vars(panel))
        for name, value in vars(self).items():
            if name not in of_discord_py:
                setattr(panel, name, value)
        panel._answered = False
        # A new gateway session replaces every Guild object, so the one from the press is the newest. The member comes from the press for the roles they have now.
        panel.guild = guild or self.guild
        panel.viewer = viewer or self.viewer
        for name, value in changes.items():
            if not hasattr(panel, name):
                raise AttributeError(f"{type(self).__name__} keeps nothing named {name!r}")
            setattr(panel, name, value)
        return panel

    async def refresh_and_edit(self, interaction: discord.Interaction, *, reload: bool = True, **changes: Any) -> None:
        """Puts up a new panel with `changes` made: answers the press if the handler hasn't, reloads the state from the database, builds the panel and edits the message.

        `reload=False` leaves the state as the panel on the message has it, which saves a trip to the database for a press that neither saved anything nor asks for something the panel hasn't read: a question, its Cancel, a refusal of what was typed.

        Handlers that write to the database call `acknowledge` first themselves, because the write can take longer than the 3 seconds Discord gives for a reply. A press that arrives while another redraw is running is answered at once and waits its turn, then starts from the panel that redraw put up. When that is another menu (`open_menu`), it stays as it is, and only shows the banner of something that was saved.
        """
        banner = changes.get("status_banner")

        def next_panel(old: SectionMenu, guild: discord.Guild | None, viewer: discord.Member | None) -> Any:
            if type(old) is type(self):
                return old._next_panel(guild, viewer, changes)
            if banner in (None, CANCELLED, FORM_TOO_LATE):
                return None
            return old._next_panel(guild, viewer, {"status_banner": banner})

        await self._replace(interaction, next_panel, banner, reload=reload)

    async def open_menu(self, interaction: discord.Interaction, menu: SectionMenu, *, back: str) -> None:
        """Puts `menu`, a new menu of another class, in this one's place on the same message. `back` is the label of the button on its first section that brings this one back."""

        def opened(old: SectionMenu, guild: discord.Guild | None, viewer: discord.Member | None) -> SectionMenu | None:
            # A second click on the button that opens it.
            if type(old) is not type(self):
                return None
            menu.guild, menu.viewer = guild or old.guild, viewer or old.viewer
            menu.came_from = (back, old)
            menu._lineage = self._lineage
            menu.steady_ids_from(old)
            return menu

        await self._replace(interaction, opened)

    async def _reopen_first(self, interaction: discord.Interaction) -> None:
        """Puts the menu this one was opened from back on the message, on the section it was on."""

        def first(old: SectionMenu, guild: discord.Guild | None, viewer: discord.Member | None) -> SectionMenu | None:
            if type(old) is not type(self) or old.came_from is None:
                return None
            return old.came_from[1]._next_panel(guild, viewer, {"pending_confirmation": None, "status_banner": None})

        await self._replace(interaction, first)

    async def _replace(
        self,
        interaction: discord.Interaction,
        next_panel: NextPanel,
        banner: Banner | None = None,
        *,
        reload: bool = True,
    ) -> None:
        """Puts up the panel that `next_panel` makes from the one on the message and the press's server and member, or leaves the message alone when it returns None. `banner` is what the press did, for the person to be told if the panel can't be shown. `reload` says whether the panel reads its state from the database first.

        The panel on the message answers presses until the new one is there. If Discord refuses the new one, the old one stays as it was and the person is told.
        """
        await acknowledge(interaction, f"a press on {self.title or 'a settings menu'}")
        lineage = self._lineage
        async with lineage.lock:
            if lineage.closed:
                await self._tell_ended(interaction, banner)
                return
            old = lineage.shown
            panel = next_panel(old, getattr(interaction, "guild", None), getattr(interaction, "user", None))
            if panel is None:
                return
            try:
                if reload:
                    await panel.load_state()
                panel.build_ui()
                listen_before_edit(interaction, panel, lineage.message)
                shown = await self._put_up(interaction, panel, banner)
            except BaseException:
                self._keep(old, panel, interaction)
                raise
            if not shown:
                self._keep(old, panel, interaction)
                return
            # Stopping a panel makes discord.py forget every ID the panel had, also the ones the new panel uses, so the new one is registered again. No await may come between the two.
            old.stop()
            listen_before_edit(interaction, panel, lineage.message)
            lineage.shown = panel

    def _keep(self, old: SectionMenu, panel: SectionMenu, interaction: discord.Interaction) -> None:
        """Goes back to `old`, the panel the message still shows, after `panel` couldn't be put up."""
        panel.stop()
        if not self._lineage.closed:
            listen_before_edit(interaction, old, self._lineage.message)

    async def _put_up(
        self, interaction: discord.Interaction, view: discord.ui.LayoutView, banner: Banner | None = None
    ) -> bool:
        """Edits the menu's message to show `view`. Returns False after telling the person that Discord refused it, with what `banner` would have said, or that the menu is gone. Called with the lineage's lock held."""
        lineage = self._lineage
        try:
            await edit_shown(interaction, view, lineage.message)
        except DISCORD_REST_ERRORS as error:
            if getattr(error, "code", None) == UNKNOWN_MESSAGE:
                self._end()
                if banner is not None:
                    await self._tell_ended(interaction, banner)
                return False
            log.warning("Discord refused a change of %s: %s", self.title or "a settings menu", error)
            text = "Discord didn't accept the change. Try again in a moment."
            if banner is not None and banner is not CANCELLED:
                text = f"{banner[0]}\n\nDiscord didn't accept the new page, so the menu still shows the old one."
            await send_ephemeral(interaction, create_v2_view("Couldn't change the page", text, color=ERROR_COLOR))
            return False
        if not getattr(interaction, "extras", {}).get("answered_too_late"):
            lineage.interaction = interaction
        return True

    async def _tell_ended(self, interaction: discord.Interaction, banner: Banner | None) -> None:
        """Answers a press or a form whose menu was closed, timed out or deleted meanwhile, with what it did if it did something."""
        if banner is None or banner is CANCELLED:
            await send_ephemeral(interaction, expired_view())
        else:
            await send_ephemeral(interaction, create_v2_view(self.title, banner[0], color=banner[1]))

    def _end(self) -> None:
        lineage = self._lineage
        lineage.closed = True
        lineage.message = None
        lineage.shown.stop()

    async def on_timeout(self) -> None:
        lineage = self._lineage
        async with lineage.lock:
            if lineage.closed or lineage.shown is not self:
                return
            message = lineage.message
            self._end()
            await self.grey_out(message, lineage.interaction)

    async def _on_close_menu(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, f"a press on Close in {self.title or 'a settings menu'}")
        async with self._lineage.lock:
            if self._lineage.closed:
                return
            closed = create_v2_view(f"{self.title} closed", self.closed_hint, color=NEUTRAL_COLOR)
            if await self._put_up(interaction, closed):
                self._end()
