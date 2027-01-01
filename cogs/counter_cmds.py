"""The /settings menu and /leaderboard.

/settings (Manage Server only) opens `SettingsMenuView`, a section menu for the tracking mode, tracked or ignored channels, keywords and count resets. Each change goes through `bot.db` (the `channels`, `ignore` and `keyword` tables and the count tables), then the menu redraws. /leaderboard ranks members for one metric with a podium picture and a tab for each metric.
"""

from __future__ import annotations
import asyncio
import calendar
import logging
from typing import Any
import discord
from discord import app_commands
from discord.ext import commands
from cogs.utils.components import (
    explain_private,
    BRAND_COLOR,
    SERVER_ONLY_MESSAGE,
    SUCCESS_COLOR,
    TRACKING_OFF_MESSAGE,
    WARNING_COLOR,
    Callback,
    ManagerModal,
    activity_line,
    channel_option_label,
    create_v2_container,
    create_v2_view,
    error_view,
    format_channel_or_category,
    make_button,
    manager_check_error,
    acknowledge,
    can_attach,
    clip_text,
    code_list,
    code_span,
    private_followup,
    display_names,
    member_names,
    safe_name,
    rank_prefix,
    send_ephemeral,
    summarize_channels,
    you,
)
from cogs.utils import cards, lookup, resets
from cogs.utils.config import SITE_URL
from cogs.utils.menus import PAGE_SIZE, Banner, SectionMenu
from cogs.utils.redraw import RedrawnView
from cogs.utils.rules import TIMEFRAMES, UPDATE_NOTE
from cogs.utils.settings_pages import BANNER_LIST, RulesPages
from cogs.utils.server_settings import (
    ANALYSIS_BUSY_MESSAGE,
    LEADERBOARDS,
    MODE_CHANGED,
    TRACKABLE_CHANNEL_TYPES,
    WIPES,
    analysis_running,
    parse_keywords,
)
from paginator import TabbedPaginator

log = logging.getLogger(__name__)
OVERVIEW_CHANNEL_LIMIT = 25
# The most characters of keywords on the overview, and of one keyword in the list on the Keywords page.
OVERVIEW_KEYWORDS = 600
KEYWORD_SHOWN = 100
# The most characters Discord takes in a form's field, so the longest keyword list that Edit list can hold.
EDIT_LIST_LIMIT = 4000

# (key, label, description) per section. Each key has a _populate_<key>_tab method on SettingsMenuView.
SECTIONS = (
    ("overview", "Overview", "Turn tracking on or off and pick a mode"),
    ("channels", "Channels & Categories", "Choose what to track or ignore"),
    ("keywords", "Keywords", "Add keywords and set how each is counted"),
    ("counted", "What's Counted", "Words, messages, attachments, emojis, keywords"),
    ("words", "How Words Are Counted", "Skip links, mentions, emojis, code, short words"),
    ("who", "Who & Where", "Threads, forums, voice chats, bots, ignored people"),
    ("voice", "Voice Time", "Time in voice channels, and whether muted, deafened or alone counts"),
    ("display", "Replies & Display", "Private replies, command channels, time zone, global"),
    ("presets", "Quick Setups", "Keyword tracker, full analytics, silent tracking"),
    ("reset", "Data & Reset Tools", "Reset counts or allow re-analysis"),
)


class AddKeywordModal(ManagerModal, title="Add keywords"):
    keywords_input = discord.ui.TextInput(
        label="Keywords",
        placeholder="One keyword, or several separated by commas (hello, gg, nice)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=2000,
    )

    def __init__(self, menu_view: SettingsMenuView) -> None:
        super().__init__()
        self.menu_view = menu_view

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        keywords = parse_keywords(self.keywords_input.value)
        if not keywords:
            await self.menu_view.refresh_and_edit(
                interaction, status_banner=("No keywords were entered.", WARNING_COLOR)
            )
            return

        change = await self.menu_view.bot.db.add_keywords(interaction.guild_id, keywords)
        lines = []
        if change.added:
            lines.append(f"Added {len(change.added)} keyword(s): {code_list(change.added, BANNER_LIST)}")
        if change.known:
            lines.append(f"Already tracked: {code_list(change.known, BANNER_LIST)}")
        if left_out := change.left_out():
            lines.append(left_out)
        await self.menu_view.refresh_and_edit(
            interaction,
            just_added=change.added[0] if len(change.added) == 1 else None,
            status_banner=("\n".join(lines), SUCCESS_COLOR if change.added else WARNING_COLOR),
        )


class BulkEditKeywordsModal(ManagerModal, title="Edit keyword list"):
    keywords_input = discord.ui.TextInput(
        label="All tracked keywords, separated by commas",
        placeholder="Leave empty to remove every keyword",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=EDIT_LIST_LIMIT,
    )

    def __init__(self, menu_view: SettingsMenuView, current_keywords: list[str]) -> None:
        super().__init__()
        self.menu_view = menu_view
        # A list longer than the input takes never gets here (`_open_bulk_keyword_modal`).
        self.shown = ", ".join(current_keywords)
        self.keywords_input.default = self.shown

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        keywords = parse_keywords(self.keywords_input.value or "")
        change = await self.menu_view.bot.db.replace_keywords(
            interaction.guild_id, keywords, parse_keywords(self.shown)
        )
        left_out = change.left_out()
        done = " ".join(
            filter(
                None,
                (f"Keyword list saved. Tracking {change.total()} keyword(s).", change.meanwhile(), left_out),
            )
        )
        await self.menu_view.refresh_and_edit(
            interaction, status_banner=(done, WARNING_COLOR if left_out else SUCCESS_COLOR)
        )


class SettingsMenuView(RulesPages, SectionMenu):
    """The /settings menu, only usable by the person who opened it.

    `load_state` reads the server's `channels` rows into `watched_ids`, its `ignore` rows into `ignored_ids`, and its counting rules (`rules`) with their `keywords` on every redraw. The counting-rule pages and each keyword's own page come from `RulesPages` (cogs/utils/settings_pages.py). Channel id 1 in the watched set means the whole server is tracked, and then the channel list manages the ignore list instead of the watch list. An empty watched set means tracking is off.
    """

    sections = SECTIONS
    title = "Settings"
    closed_hint = "Run /settings to open them again."

    def __init__(
        self, bot: commands.Bot, guild: discord.Guild, author_id: int, *, viewer: discord.Member | None = None
    ) -> None:
        super().__init__(
            bot,
            guild,
            author_id,
            denied_message="Only the person who opened these settings can use them.",
            viewer=viewer,
        )
        self.selected_reset_user_id: int | None = None
        self.selected_reset_channel_id: int | None = None
        self.watched_ids: set[int] = set()
        self.ignored_ids: set[int] = set()
        # The first channel of the page the channel list shows.
        self.channel_offset = 0
        self.keywords: list[str] = []

    async def load_state(self) -> None:
        # One round trip: the first read keeps the rules too, and they hold the keywords.
        self.watched_ids, self.ignored_ids = await self.bot.db.get_guild_tracking_config(self.guild.id)
        self.rules = await self.bot.db.get_rules(self.guild.id)
        self.keywords = [rule.keyword for rule in self.rules.keywords]

    @property
    def is_whole_server(self) -> bool:
        return 1 in self.watched_ids

    @property
    def is_enabled(self) -> bool:
        return bool(self.watched_ids)

    @property
    def website(self) -> str:
        """The address of this server's settings on the website."""
        return f"{SITE_URL}/dashboard/{self.guild.id}/settings"

    def description(self) -> str:
        if self.active_tab == "overview":
            return f"Tracking, channels, keywords, counting rules and resets for **{safe_name(self.guild.name)}**."
        return self.breadcrumb()

    def _populate_overview_tab(self, container: discord.ui.Container) -> None:
        if not self.is_enabled:
            mode = "Off. Nothing is being counted."
            scope_title, scope_value = "Tracked channels and categories", "None"
        elif self.is_whole_server:
            mode = "Whole server. Every channel is counted except ignored ones."
            scope_title = "Ignored"
            scope_value = summarize_channels(
                self.guild,
                self.ignored_ids,
                self.viewer,
                limit=OVERVIEW_CHANNEL_LIMIT,
                sep=", ",
                empty="Nothing ignored",
            )
        else:
            mode = "Specific channels. Only the channels and categories you pick are counted."
            scope_title = "Tracked channels and categories"
            specific_ids = [cid for cid in self.watched_ids if cid != 1]
            scope_value = summarize_channels(
                self.guild,
                specific_ids,
                self.viewer,
                limit=OVERVIEW_CHANNEL_LIMIT,
                sep=", ",
                empty="None picked yet",
            )

        keyword_preview = code_list(self.keywords, OVERVIEW_KEYWORDS) or "None"
        container.add_item(
            discord.ui.TextDisplay(
                f"**Mode:** {mode}\n\n**{scope_title}:** {scope_value}\n\n"
                f"**Keywords ({len(self.keywords)}):** {keyword_preview}\n\n{self.rules_summary()}"
            )
        )
        if self.rules.settings.update_notice and self.pending_confirmation is None:
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(UPDATE_NOTE))
            container.add_item(
                discord.ui.ActionRow(
                    make_button("Got it, hide this", discord.ButtonStyle.secondary, self._dismiss_update_notice)
                )
            )
            container.add_item(discord.ui.Separator())

        if self.pending_confirmation == "whole_server":
            self._whole_server_question(container)
            return
        if self.pending_confirmation == "disable_server":
            self._confirmation(
                container,
                "**Turn off tracking?**\nNew messages won't be counted, and the lists of tracked and ignored channels are cleared. Existing stats, keywords and settings stay.",
                "Turn off",
                discord.ButtonStyle.danger,
                self._confirm_disable_server,
            )
            return

        # Only what no section does: the sections are all in the menu right above.
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Track whole server",
                    discord.ButtonStyle.secondary if self.is_whole_server else discord.ButtonStyle.success,
                    self._btn_enable_whole_server,
                    disabled=self.is_whole_server,
                ),
                make_button(
                    "Turn off tracking",
                    discord.ButtonStyle.danger,
                    self._prompt("disable_server"),
                    disabled=not self.is_enabled,
                ),
                make_button("Swear jar", discord.ButtonStyle.secondary, self._open_swear_jar),
                make_button("Open dashboard", url=self.website),
            )
        )

    def _whole_server_question(self, container: discord.ui.Container) -> None:
        still_ignored = (
            f" Your ignore list from before is used again, with {len(self.ignored_ids)} on it."
            if self.ignored_ids
            else ""
        )
        self._confirmation(
            container,
            f"**Switch to whole server?**\nThis replaces your list of specific channels with server-wide tracking.{still_ignored}",
            "Switch",
            discord.ButtonStyle.success,
            self._confirm_whole_server,
        )

    def _populate_channels_tab(self, container: discord.ui.Container) -> None:
        if self.is_whole_server:
            header = (
                "### Ignored channels\n"
                "Whole server mode is on, so everything is counted unless you ignore it here. Ignoring a category ignores every channel in it."
            )
            active_list = sorted(self.ignored_ids)
            list_label = "Ignored"
            add_placeholder = "Add channels or categories to ignore"
            remove_placeholder = "Remove from the ignore list"
        else:
            header = (
                "### Tracked channels\n"
                "Only these channels and categories are counted. Picking a category includes every channel and thread inside it."
            )
            active_list = [cid for cid in sorted(self.watched_ids) if cid != 1]
            list_label = "Tracked"
            add_placeholder = "Add channels or categories to track"
            remove_placeholder = "Remove from the tracked list"

        # The same page of channels as in the menu that takes them off.
        total = len(active_list)
        start = self._page_start("channel_offset", total)
        page = active_list[start : start + PAGE_SIZE]
        listed = summarize_channels(
            self.guild, page, self.viewer, limit=PAGE_SIZE, sep="\n", prefix="- ", empty="None yet."
        )
        shown = f"{total}, showing {start + 1}–{start + len(page)}" if total > len(page) else total
        container.add_item(discord.ui.TextDisplay(f"{header}\n\n**{list_label} ({shown}):**\n{listed}"))

        if self.pending_confirmation == "whole_server":
            self._whole_server_question(container)
            return
        if self.pending_confirmation == "clear_channels" and active_list:
            self._confirmation(
                container,
                "**Clear the ignore list?**\nEvery channel is counted again from then on."
                if self.is_whole_server
                else "**Clear the tracked list?**\nThat turns tracking off, so nothing is counted until you pick channels again. Existing stats stay.",
                "Clear the list",
                discord.ButtonStyle.danger,
                self._clear_all_channels,
            )
            return

        channel_select = discord.ui.ChannelSelect(
            placeholder=add_placeholder,
            channel_types=[*TRACKABLE_CHANNEL_TYPES, discord.ChannelType.category],
            min_values=1,
            max_values=10,
        )
        channel_select.callback = self._on_channels_added
        container.add_item(discord.ui.ActionRow(channel_select))

        if active_list:
            options = [
                discord.SelectOption(label=channel_option_label(self.guild, cid, self.viewer), value=str(cid))
                for cid in page
            ]
            remove_select = discord.ui.Select(
                placeholder=remove_placeholder, options=options, min_values=1, max_values=len(options)
            )
            remove_select.callback = self._on_channels_removed
            container.add_item(discord.ui.ActionRow(remove_select))
        if pages := self._pager("channel_offset", total, "channels"):
            container.add_item(pages)

        if self.is_whole_server:
            switch = make_button(
                "Switch to specific channels", discord.ButtonStyle.primary, self._switch_to_specific_mode
            )
        else:
            switch = make_button("Switch to whole server", discord.ButtonStyle.success, self._btn_enable_whole_server)
        container.add_item(
            discord.ui.ActionRow(
                switch,
                # An ID for each list, so a press on one never clears the other when the mode is changing.
                make_button(
                    "Clear list",
                    discord.ButtonStyle.danger,
                    self._prompt("clear_channels"),
                    disabled=not active_list,
                    key="clear_ignored" if self.is_whole_server else "clear_tracked",
                ),
            )
        )

    def _populate_keywords_tab(self, container: discord.ui.Container) -> None:
        # The same page of keywords as in the two menus below.
        start, end = self.keyword_window()
        page = self.keywords[start:end]
        listed = "\n".join(f"- {code_span(clip_text(kw, KEYWORD_SHOWN))}" for kw in page) or "None yet."
        total = len(self.keywords)
        shown = f"{total}, showing {start + 1}–{start + len(page)}" if total > len(page) else total
        too_long_for_modal = len(", ".join(self.keywords)) > EDIT_LIST_LIMIT
        note = (
            f"\n-# Your keyword list is over {EDIT_LIST_LIMIT:,} characters, so **Edit list** is off here. Use Add and Remove, or edit it on [the website]({self.website})."
            if too_long_for_modal
            else ""
        )
        container.add_item(
            discord.ui.TextDisplay(
                "### Keywords\nA keyword is counted every time someone says it in a tracked channel, unless its own rule says otherwise: pick one below to change how it matches, where and whose messages it counts, and its alerts.\n\n"
                f"**Tracked ({shown}):**\n{listed}{note}"
            )
        )

        if self.pending_confirmation == "clear_keywords" and self.keywords:
            self._confirmation(
                container,
                f"**Remove all {len(self.keywords)} keyword(s)?**\nTheir rules and alerts are deleted, and nothing counts them from then on. What they counted so far stays, and shows again if you add them back.",
                "Remove them",
                discord.ButtonStyle.danger,
                self._clear_all_keywords,
            )
            return

        for row in (self.keyword_shortcut(), self.keyword_remover(), self.keyword_picker(), self.keyword_pages()):
            if row is not None:
                container.add_item(row)

        container.add_item(
            discord.ui.ActionRow(
                make_button("Add", discord.ButtonStyle.success, self._open_add_keyword_modal),
                make_button(
                    "Edit list", discord.ButtonStyle.primary, self._open_bulk_keyword_modal, disabled=too_long_for_modal
                ),
                make_button(
                    "Remove all",
                    discord.ButtonStyle.danger,
                    self._prompt("clear_keywords"),
                    disabled=not self.keywords,
                ),
            )
        )

    def _populate_reset_tab(self, container: discord.ui.Container) -> None:
        member = f"<@{self.selected_reset_user_id}>" if self.selected_reset_user_id else "Everyone"
        channel = f"<#{self.selected_reset_channel_id}>" if self.selected_reset_channel_id else "Whole server"
        container.add_item(
            discord.ui.TextDisplay(
                "### Data & resets\nPick a member, a channel, or both, then choose what to do.\n\n"
                f"**Member:** {member}\n**Channel:** {channel}"
            )
        )

        if self.pending_confirmation == "wipe_server":
            self._confirmation(
                container,
                "**Reset everything?** Pick what to delete. It can't be undone.\n"
                "- **Stats and settings:** every member's counts (words, messages, attachments, emojis, keywords and voice time), who has been analyzed, the tracked and ignored channels, the keyword list and its rules, every other counting and display setting, the server banner's settings and the numbers on the website's Analytics page. The swear jar stays.\n"
                "- **Swear jar:** its settings, word list, channel rules, goal, balances, fines and swear counts. Stats and tracking stay.\n"
                "- **Both:** everything above.",
                "Reset stats and settings",
                discord.ButtonStyle.danger,
                self._confirm_wipe_server("stats"),
                more=(
                    ("Reset swear jar", discord.ButtonStyle.danger, self._confirm_wipe_server("jar")),
                    ("Reset both", discord.ButtonStyle.danger, self._confirm_wipe_server("both")),
                ),
            )
            return
        if self.pending_confirmation == "scoped_reset":
            self._confirmation(
                container,
                f"**Reset all counts for {self._reset_scope_text()}?**\n"
                "Words, messages, attachments, emojis, keywords, voice time and monthly history are deleted for this scope. It can't be undone.",
                "Reset all counts",
                discord.ButtonStyle.danger,
                self._execute_scoped_reset,
            )
            return
        if self.pending_confirmation == "reanalysis":
            if self.selected_reset_user_id is not None:
                question = (
                    f"**Re-analyze <@{self.selected_reset_user_id}> from scratch?**\n"
                    "Their counts are cleared now (their voice time stays, since messages can't rebuild it), and the website's busiest hours lose the days they wrote in. The next `/analyze_chat single_user` rebuilds their full history, so nothing is counted twice."
                )
            else:
                question = (
                    "**Re-analyze everyone from scratch?**\n"
                    "Every member's counts are cleared now (settings, keywords and voice time stay), and the website's busiest hours start again from new messages. The next `/analyze_chat whole_server` rebuilds the full history, so nothing is counted twice."
                )
            self._confirmation(
                container, question, "Clear and allow re-analysis", discord.ButtonStyle.danger, self._execute_reanalysis
            )
            return

        # min_values=0 lets the admin take a pick off, which falls back to everyone for the member and the whole server for the channel. Discord only offers that for a pick that is shown.
        user_select = discord.ui.UserSelect(
            placeholder="Pick a member",
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=self.selected_reset_user_id)] if self.selected_reset_user_id else [],
        )
        user_select.callback = self._on_reset_user_selected
        container.add_item(discord.ui.ActionRow(user_select))

        channel_select = discord.ui.ChannelSelect(
            placeholder="Pick a channel (optional)",
            channel_types=list(TRACKABLE_CHANNEL_TYPES),
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=self.selected_reset_channel_id)]
            if self.selected_reset_channel_id
            else [],
        )
        channel_select.callback = self._on_reset_channel_selected
        container.add_item(discord.ui.ActionRow(channel_select))

        nothing_selected = self.selected_reset_user_id is None and self.selected_reset_channel_id is None
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Reset all counts",
                    discord.ButtonStyle.primary,
                    self._prompt("scoped_reset"),
                    disabled=nothing_selected,
                ),
                make_button(
                    "Allow re-analysis" if self.selected_reset_user_id else "Allow re-analysis for everyone",
                    discord.ButtonStyle.secondary,
                    self._prompt("reanalysis"),
                ),
                make_button("Reset everything", discord.ButtonStyle.danger, self._prompt("wipe_server")),
            )
        )

    async def _dismiss_update_notice(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        await self.bot.db.dismiss_update_notice(self.guild.id)
        await self.refresh_and_edit(
            interaction,
            status_banner=("Hidden. The update note won't show again, here or on the website.", SUCCESS_COLOR),
        )

    async def _open_swear_jar(self, interaction: discord.Interaction) -> None:
        """Puts the swear jar's settings (/swearjar settings) on this message, with a button back to these."""
        # Imported at the press, so it is the class of the swear jar extension that is loaded then.
        from cogs.swear_jar import JarSettingsView

        cog = self.bot.get_cog("SwearJar")
        if cog is None:
            text = "The swear jar isn't loaded right now. Try again in a minute."
            await send_ephemeral(interaction, error_view(text))
            return
        jar = JarSettingsView(cog, self.guild, self.author_id, viewer=self.viewer)
        await self.open_menu(interaction, jar, back="Back to /settings")

    async def _btn_enable_whole_server(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        # Whole server replaces a list of picked channels, so ask first. With no picked channels there is nothing to lose. The list is read now, because channels may have been picked elsewhere since this page was drawn.
        watched_ids, _ = await self.bot.db.get_guild_tracking_config(self.guild.id)
        if any(cid != 1 for cid in watched_ids):
            await self._prompt("whole_server")(interaction)
        else:
            await self._confirm_whole_server(interaction)

    def _invalidate_jar(self) -> None:
        swear_jar = self.bot.get_cog("SwearJar")
        if swear_jar is not None:
            swear_jar.invalidate(self.guild.id)

    async def _confirm_whole_server(self, interaction: discord.Interaction) -> None:
        # Already answered when it comes straight from `_btn_enable_whole_server`.
        await acknowledge(interaction, "a press on Switch to whole server")
        await self.bot.db.enable_whole_server(self.guild.id)
        self._invalidate_jar()
        # Read again by the redraw, which then finds it kept.
        _, ignored = await self.bot.db.get_guild_tracking_config(self.guild.id)
        but = f", except the {len(ignored)} on the ignore list" if ignored else ""
        await self.refresh_and_edit(
            interaction,
            pending_confirmation=None,
            status_banner=(f"Whole server mode is on. Every channel is counted now{but}.", SUCCESS_COLOR),
        )

    async def _switch_to_specific_mode(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        await self.bot.db.switch_to_specific_mode(self.guild.id)
        self._invalidate_jar()
        # Read again by the redraw, which then finds it kept.
        watched_ids, _ = await self.bot.db.get_guild_tracking_config(self.guild.id)
        if watched_ids:
            banner = ("Specific channels are tracked now, the ones below.", SUCCESS_COLOR)
        else:
            banner = ("Switched to specific channels. Nothing is counted until you pick some below.", WARNING_COLOR)
        await self.refresh_and_edit(interaction, channel_offset=0, status_banner=banner)

    async def _confirm_disable_server(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        # As on the website, only an analysis that is running now refuses this.
        if analysis_running(self.bot, self.guild.id):
            said = ANALYSIS_BUSY_MESSAGE
        else:
            await self.bot.db.disable_server_tracking(self.guild.id)
            self._invalidate_jar()
            said = "Tracking is off."
        await self.refresh_and_edit(interaction, pending_confirmation=None, status_banner=(said, WARNING_COLOR))

    async def _on_channels_added(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        selected = self._selected_ids(interaction)
        listed = ", ".join(format_channel_or_category(self.guild, cid, interaction.user) for cid in selected)
        # In whole server mode the picked channels go on the ignore list, otherwise on the watch list.
        if self.is_whole_server:
            saved = await self.bot.db.add_ignored_channels(self.guild.id, selected)
            done = f"Now ignoring: {listed}"
        else:
            saved = await self.bot.db.add_watched_channels(self.guild.id, selected)
            done = f"Now tracking: {listed}"
        await self._list_changed(interaction, saved, (done, SUCCESS_COLOR))

    async def _list_changed(self, interaction: discord.Interaction, saved: bool, done: Banner) -> None:
        """Redraws after a change to the tracked or the ignored channels. `saved` is False when the mode was switched elsewhere since this page was drawn, so the change was for a list that isn't in use now."""
        self._invalidate_jar()
        # A change to the list drops a question about it that was still on its way to the screen.
        await self.refresh_and_edit(
            interaction, pending_confirmation=None, status_banner=done if saved else (MODE_CHANGED, WARNING_COLOR)
        )

    async def _on_channels_removed(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        selected = self._selected_ids(interaction)
        listed = ", ".join(format_channel_or_category(self.guild, cid, interaction.user) for cid in selected)
        if self.is_whole_server:
            saved = await self.bot.db.remove_ignored_channels(self.guild.id, selected)
            done = f"No longer ignoring: {listed}"
        else:
            saved = await self.bot.db.remove_watched_channels(self.guild.id, selected)
            done = f"No longer tracking: {listed}"
            # Read again by the redraw, which then finds it kept.
            watched_ids, _ = await self.bot.db.get_guild_tracking_config(self.guild.id)
            if not watched_ids:
                gone = f"{done}\nThat was the last one, so tracking is off now and nothing is counted."
                await self._list_changed(interaction, saved, (gone, WARNING_COLOR))
                return
        await self._list_changed(interaction, saved, (done, SUCCESS_COLOR))

    async def _clear_all_channels(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        if self.is_whole_server:
            saved = await self.bot.db.clear_ignored_channels(self.guild.id)
            banner = ("Ignore list cleared. Every channel is counted now.", SUCCESS_COLOR)
        else:
            saved = await self.bot.db.clear_watched_channels(self.guild.id)
            banner = ("Tracked list cleared, so nothing is counted now.", WARNING_COLOR)
        await self._list_changed(interaction, saved, banner)

    async def _open_add_keyword_modal(self, interaction: discord.Interaction) -> None:
        await self.open_form(interaction, AddKeywordModal(self))

    async def _open_bulk_keyword_modal(self, interaction: discord.Interaction) -> None:
        # Read now, because keywords may have been added elsewhere since this page was drawn.
        keywords = await self.bot.db.get_keywords(self.guild.id)
        if len(", ".join(keywords)) > EDIT_LIST_LIMIT:
            too_long = f"Your keyword list is over {EDIT_LIST_LIMIT:,} characters, more than a form in Discord takes. Use Add and Remove, or edit it on the website."
            await self.refresh_and_edit(interaction, status_banner=(too_long, WARNING_COLOR))
            return
        await self.open_form(interaction, BulkEditKeywordsModal(self, keywords))

    async def _clear_all_keywords(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        await self.bot.db.clear_keywords(self.guild.id)
        await self.refresh_and_edit(
            interaction, pending_confirmation=None, status_banner=("All keywords removed.", WARNING_COLOR)
        )

    async def _on_reset_user_selected(self, interaction: discord.Interaction) -> None:
        selected = self._selected_ids(interaction)
        await self.refresh_and_edit(
            interaction, selected_reset_user_id=selected[0] if selected else None, status_banner=None
        )

    async def _on_reset_channel_selected(self, interaction: discord.Interaction) -> None:
        selected = self._selected_ids(interaction)
        await self.refresh_and_edit(
            interaction, selected_reset_channel_id=selected[0] if selected else None, status_banner=None
        )

    def _reset_scope_text(self) -> str:
        uid, cid = self.selected_reset_user_id, self.selected_reset_channel_id
        if uid is not None and cid is not None:
            return f"<@{uid}> in <#{cid}>"
        if uid is not None:
            return f"<@{uid}> across the server"
        return f"everyone in <#{cid}>"

    async def _execute_scoped_reset(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        uid, cid = self.selected_reset_user_id, self.selected_reset_channel_id
        if uid is None and cid is None:
            # The picks can be cleared just before the question is asked.
            refused = "Pick a member or a channel first."
        else:
            refused = await resets.reset_counts(self.bot, self.guild.id, user_id=uid, channel_id=cid)
        if refused:
            banner = (refused, WARNING_COLOR)
        else:
            banner = (f"Reset all counts for {self._reset_scope_text()}.", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction, pending_confirmation=None, status_banner=banner)

    async def _execute_reanalysis(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in /settings")
        uid = self.selected_reset_user_id
        refused = await resets.allow_reanalysis(self.bot, self.guild.id, user_id=uid)
        if refused:
            banner = (refused, WARNING_COLOR)
        else:
            banner = (
                f"Cleared <@{uid}>'s counts. Run `/analyze_chat single_user` to rebuild them."
                if uid is not None
                else "Cleared every member's counts. Run `/analyze_chat whole_server` to rebuild them.",
                SUCCESS_COLOR,
            )
        await self.refresh_and_edit(interaction, pending_confirmation=None, status_banner=banner)

    def _confirm_wipe_server(self, what: str) -> Callback:
        """Returns the button callback for one choice of `WIPES`: reset the stats and settings, the swear jar or both."""
        counts, jar, result = WIPES[what]

        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in /settings")
            refused = await resets.wipe_server(self.bot, self.guild.id, counts=counts, jar=jar)
            if refused:
                await self.refresh_and_edit(
                    interaction, pending_confirmation=None, status_banner=(refused, WARNING_COLOR)
                )
                return
            start_over = (
                {
                    "selected_reset_user_id": None,
                    "selected_reset_channel_id": None,
                    "keyword_name": None,
                    "keyword_offset": 0,
                    "waiting_mode": None,
                    "active_tab": "overview",
                }
                if counts
                else {}
            )
            await self.refresh_and_edit(
                interaction, pending_confirmation=None, status_banner=(result, SUCCESS_COLOR), **start_over
            )

        return callback


class LeaderboardPaginator(lookup.SeenAtEachPress, TabbedPaginator):
    """Pages of ranked members for one metric, with a podium picture on the first page and a row of buttons to switch metric.

    Build it, `await load(category)` to query the database and set the pages, then `start`. Switching metric reads the other board first and shows it only once all of it is there. The numbers come from the lookups (cogs/utils/lookup.py), the same as /count gives, and are read again for every switch; only pictures are kept while the board is open. Swears are kept all time only, so their tab ignores the time frame and says so.
    """

    SHOWN = (*TabbedPaginator.SHOWN, "entry_count", "note", "podium", "window", "names", "off")
    tabs = LEADERBOARDS
    # The characters a page of the keywords tab may use for its keywords and members, which leaves the heading and footer theirs in a message.
    KEYWORDS_ROOM = 3000

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        author_id: int,
        channel: discord.TextChannel
        | discord.ForumChannel
        | discord.VoiceChannel
        | discord.StageChannel
        | discord.CategoryChannel
        | discord.Thread
        | None = None,
        timeframe: str = "all",
        utc_offset: int = 0,
        include_left: bool = True,
        viewer: discord.Member | None = None,
    ) -> None:
        """`viewer` is the member who alone sees the board, or None when everybody can. A category ranks the channels the readers can see when a board is read, and a thread stands for its channel."""
        super().__init__(author_id=author_id)
        self.denied_message = "Only the person who ran /leaderboard can use these buttons."
        self.bot = bot
        self.guild = guild
        self.channel = channel
        self.is_category = isinstance(channel, discord.CategoryChannel)
        self.viewer = viewer
        self.picked_id, self.place_note = lookup.picked_channel(channel)
        self.channel_ids, self.place_label = lookup.expand_channels(guild, self.picked_id)
        self.window = lookup.window(timeframe, utc_offset)
        self.timeframe = timeframe
        self.utc_offset = utc_offset
        self.include_left = include_left
        self.note = ""
        # On an empty board whose metric the server doesn't count, what to say about it.
        self.off = ""
        self.entry_count = 0
        self.podium: bytes | None = None
        # The names of the first page's members, as they are written in Discord.
        self.names: dict[int, str] = {}
        # The channel's months as a field for the first page, or None until they are read.
        self.history: list[tuple[str, str]] | None = None
        # What a podium needs again when its tab is opened again: the avatars that arrived, and each tab's last podium with what is on it.
        self._faces: dict[int, bytes] = {}
        self._podiums: dict[str, tuple[list[tuple[str, bytes | None, str]], bytes]] = {}

    def _history_field(self, months: list[tuple[int, ...]]) -> list[tuple[str, str]]:
        lines = [
            f"**{calendar.month_name[month]} {year}**: {activity_line(*counts, bold=False)}"
            + (f" · {lookup.amount('voice', seconds)} in voice" if seconds else "")
            for year, month, *counts, seconds in months[:24]
        ]
        if len(months) > 24:
            lines.append(f"…and {len(months) - 24} more month(s)")
        return [("Monthly history, newest first", "\n".join(lines))] if lines else []

    async def read(self, category: str) -> dict[str, Any]:
        """Reads one board and draws its podium. The channel's history comes with the first board that shows it, and is kept for the others, since it is the same for each."""
        channel_ids, left_out = self.channels_now(self.channel_ids)
        # Worked out for every read, because a board can stay open past midnight.
        win = lookup.window(self.timeframe, self.utc_offset)
        notes = []
        if category == "keywords":
            board = await lookup.keyword_leaders(self.bot.db, self.guild.id, channel_ids, win)
            entries: list = [(ranking.keyword, ranking.rows) for ranking in board.rankings]
            notes.append(board.note)
            size = 5
        else:
            swears = category == "swears"
            query = lookup.Query(
                self.guild.id,
                "messages" if category == lookup.OVERALL else category,
                channel_ids,
                timeframe="all" if swears else self.timeframe,
                view="members",
                utc_offset=self.utc_offset,
                history_of=None if self.history is not None or self.is_category else self.picked_id,
            )
            result = await (lookup.overall if category == lookup.OVERALL else lookup.run)(self.bot.db, query)
            if self.history is None:
                self.history = self._history_field(result.history)
            entries = result.rows
            if swears and win.kind != "all":
                notes.append("Swears are counted all time only.")
            notes.append(result.note)
            notes.append(lookup.cut_note(entries))
            size = 10
        if not self.include_left:
            if category == "keywords":
                entries = [(keyword, lookup.still_here(self.guild, users)) for keyword, users in entries]
                entries = [(keyword, users) for keyword, users in entries if users]
            else:
                entries = lookup.still_here(self.guild, entries)
        off = ""
        if not entries:
            off = lookup.turned_off(category, (await self.bot.db.get_rules(self.guild.id)).settings)
        names, podium = {}, None
        if category != "keywords" and entries:
            # Names and pictures can each keep Discord busy for over a second, so they are fetched side by side.
            names, *_ = await asyncio.gather(
                display_names(self.bot, self.guild, [uid for uid, _ in entries[:size]]),
                *(self._fetch_face(uid) for uid, _ in entries[:3]),
            )
            podium = await self._draw_podium(category, entries[:3], names)
        return {
            "pages": [entries[i : i + size] for i in range(0, len(entries), size)] or [[]],
            "entry_count": len(entries),
            "note": " ".join(part for part in (*notes, self.place_note, left_out) if part),
            "podium": podium,
            "window": win,
            "names": names,
            "off": off,
        }

    async def _fetch_face(self, user_id: int) -> None:
        """Keeps a member's avatar for the podiums. One that didn't arrive is asked for again with the next board they lead."""
        if user_id not in self._faces:
            face = await cards.avatar(self.guild.get_member(user_id) or self.bot.get_user(user_id))
            if face is not None:
                self._faces[user_id] = face

    async def _draw_podium(self, category: str, top: list[tuple[int, int]], names: dict[int, str]) -> bytes:
        entries = [(names[uid], self._faces.get(uid), lookup.amount(category, count)) for uid, count in top]
        drawn = self._podiums.get(category)
        if drawn is None or drawn[0] != entries:
            # Pillow is synchronous, so the picture is drawn in a thread.
            drawn = self._podiums[category] = (entries, await asyncio.to_thread(cards.podium, entries))
        return drawn[1]

    async def get_page_kwargs(self, page: Any, skip_formatting: bool = False) -> dict[str, Any]:
        kwargs = await super().get_page_kwargs(page, skip_formatting)
        # A new File for every send or edit, because a File can only be sent once. Only the first page carries the picture.
        if self.podium and self.current_page == 0:
            kwargs["files"] = [cards.picture_file(self.podium, cards.PODIUM_FILE)]
        return kwargs

    async def format_page(self, chunk: list) -> discord.ui.Container:
        where = self.place_label if self.channel else "this server"
        fields: list[tuple[str, str]] = []
        if self.active_tab == "keywords":
            description = f"Who says each keyword most in {where}"
            if not chunk:
                description += f"\n\nNo keyword use recorded yet. {self.off}".rstrip()
            names = await member_names(self.bot, self.guild, [uid for _, users in chunk for uid, _ in users[:10]])
            # Ten members for each keyword, or as many as leave every keyword of the page whole.
            for most in range(10, 0, -1):
                fields = [
                    (
                        code_span(keyword),
                        "\n".join(
                            f"{rank_prefix(rank)} **{names[uid]}** · {count:,}{you(uid, self.author_id)}"
                            for rank, (uid, count) in enumerate(users[:most], start=1)
                        ),
                    )
                    for keyword, users in chunk
                ]
                if sum(len(part) for field in fields for part in field) <= self.KEYWORDS_ROOM:
                    break
            footer = f"{self.entry_count} keyword(s)"
        else:
            start = self.current_page * 10 + 1
            unnamed = [uid for uid, _ in chunk if uid not in self.names]
            names = self.names | await display_names(self.bot, self.guild, unnamed)
            lines = [
                f"{rank_prefix(rank)} **{safe_name(names[uid])}** · {lookup.amount(self.active_tab, count)}{you(uid, self.author_id)}"
                for rank, (uid, count) in enumerate(chunk, start=start)
            ]
            nothing = f"Nothing recorded yet. {self.off}".rstrip()
            description = f"Top members in {where}\n\n" + ("\n".join(lines) or nothing)
            footer = f"{self.entry_count} member(s)"
            ranked = (row for page in self.pages for row in page)
            if place := lookup.own_place(ranked, self.author_id, chunk):
                footer += f" · {place}"
            if self.current_page == 0:
                fields = self.history or []

        if self.note:
            footer += f" · {self.note}"
        title = f"{LEADERBOARDS[self.active_tab]} leaderboard"
        if self.window.kind != "all" and self.active_tab != "swears":
            title += f" · {self.window.label}"
        container = create_v2_container(
            title=title,
            description=description,
            fields=fields or None,
            footer=footer,
            color=BRAND_COLOR,
        )
        if not (self.podium and self.current_page == 0):
            return container
        picture = cards.gallery(
            cards.PODIUM_FILE,
            f"The top three for {LEADERBOARDS[self.active_tab].lower()} on podium blocks on Cradle Station's observation deck",
        )
        return discord.ui.Container(picture, *container.children, accent_colour=container.accent_colour)


class UpdateNoteView(RedrawnView):
    """The update note (rules.UPDATE_NOTE), sent privately after a command, with a button that hides it for the whole server."""

    SHOWN = ("hidden",)
    HIDDEN = "Hidden. The update note won't show again in this server, here, in /settings or on the website."

    def __init__(self, bot: commands.Bot, author_id: int) -> None:
        super().__init__(author_id=author_id, needs_manager=True)
        self.bot, self.hidden = bot, False
        self.build()

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        if self.hidden:
            container.add_item(discord.ui.TextDisplay(self.HIDDEN))
        else:
            container.add_item(discord.ui.TextDisplay(UPDATE_NOTE))
            container.add_item(
                discord.ui.TextDisplay(
                    "-# Only you can see this. It shows once to each member who can manage this server, until someone hides it or a whole-server re-analysis after a reset finishes."
                )
            )
            container.add_item(
                discord.ui.ActionRow(make_button("Got it, hide this", discord.ButtonStyle.secondary, self._hide))
            )
        self.add_item(container)

    def not_shown(self, shown: dict[str, Any]) -> discord.ui.LayoutView:
        # It is hidden by then, whatever this message still shows.
        return create_v2_view("Update note", self.HIDDEN, color=SUCCESS_COLOR)

    async def _hide(self, interaction: discord.Interaction) -> None:
        async def dismissed() -> dict[str, Any]:
            await self.bot.db.dismiss_update_notice(interaction.guild.id)
            return {"hidden": True}

        await self.end_with(interaction, dismissed)


class Counter_Cmds(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # (server, member) pairs whose update note is being sent right now, so two commands finishing together send it once. Who has seen it is saved in the database (`update_notice_seen`).
        self.update_note_sending: set[tuple[int, int]] = set()

    @commands.Cog.listener()
    async def on_app_command_completion(
        self, interaction: discord.Interaction, command: app_commands.Command | app_commands.ContextMenu
    ) -> None:
        """After any command finishes, sends the update note privately to a member who can manage the server (and so run /analyze_chat), once, while the server still has it. It is saved as seen only once it was sent, so a member it couldn't reach gets it after their next command, and a restart never shows it again to one it reached. /settings shows the note itself, so using it counts as seen."""
        if interaction.guild is None or manager_check_error(interaction):
            return
        key = (interaction.guild.id, interaction.user.id)
        if key in self.update_note_sending:
            return
        self.update_note_sending.add(key)
        try:
            try:
                rules = await self.bot.db.get_rules(interaction.guild.id)
                if not rules.settings.update_notice or await self.bot.db.update_notice_seen(*key):
                    return
            except Exception:
                return
            if command.qualified_name != "settings":
                response = getattr(interaction, "response", None)
                if response is not None and not response.is_done():
                    return
                note = UpdateNoteView(self.bot, interaction.user.id)
                try:
                    note.message = await interaction.followup.send(view=note, ephemeral=True, wait=True)
                except Exception:
                    # A command answered with a form, or whose answer expired, can't take a follow-up; the member gets the note after their next command instead.
                    return
            try:
                await self.bot.db.mark_update_notice_seen(*key)
            except Exception as error:
                log.warning("Couldn't save that a member saw the update note: %s", type(error).__name__)
        finally:
            self.update_note_sending.discard(key)

    @app_commands.command(
        name="settings",
        description="Choose what gets counted and how, manage keywords and their rules, and reset data",
        extras={
            "details": "Opens WordCounter's settings privately. Choose how tracking works: the whole server with an ignore list, only the channels and categories you pick, or off. Tracking or ignoring a category covers every channel in it. Add and remove keywords and open any keyword to set its own rule: how it matches, which channels and whose messages it counts, and its alerts. Turn each kind of count on or off, choose how words are counted, who and where is counted, whether time in voice channels is counted, and how lookups reply (privately, in command channels, the default time frame, the time zone, global numbers), or use a quick setup. Use the Data & Reset Tools to reset counts for a member, a channel or both, let a member be re-analyzed from scratch, or reset the whole server. Nothing is counted until you pick channels or turn on whole server mode. Only the person who opened it can press its buttons.",
            "user_perms": ("Manage Server"),
            "bot_perms": "Send Messages in the alert channel for a keyword's milestone posts and replies, and Add Reactions for a keyword's reaction",
        },
    )
    @app_commands.default_permissions(manage_guild=True)
    async def settings_command(self, interaction: discord.Interaction) -> None:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return

        # Reading the settings can take longer than the 3 seconds Discord gives a first reply, so defer first. The menu is private either way.
        await interaction.response.defer(ephemeral=True)
        menu = SettingsMenuView(self.bot, interaction.guild, interaction.user.id, viewer=interaction.user)
        await menu.load_state()
        menu.build_ui()
        menu.message = await interaction.followup.send(view=menu, ephemeral=True, wait=True)

    @app_commands.command(
        name="leaderboard",
        description="Leaderboards for words, messages, attachments, emojis, voice time, overall, keywords and swears",
        extras={
            "details": "Shows who leads the server: the top three on a pixel-art podium on Cradle Station's observation deck, with their pictures, then ten members a page. Buttons switch between words, messages, attachments (files, stickers and links), emojis, voice time (once the server counts it in /settings), overall (a point per message and per minute in voice), keywords and swears, and Previous and Next page through. Start on any of them with `metric`. The keywords tab shows who says each tracked keyword most. Pick a channel to rank only what was said there, with that channel's month-by-month history under the first ten, or a category to rank the channels in it that whoever reads the answer can see. A thread counts under its channel, so picking one ranks the whole channel. Your own line is marked, and your place is under a page you aren't on. Pick a time frame (today, the last 7 or 30 days, this or last month, this year) to rank only that stretch (days in the server's time zone, months in UTC); swears are always all time. A board ranks the first 1,000 members. Members who left show by name unless the server hides them. Only the person who ran it can press its buttons, and nobody is pinged. Set `private` to see it alone; one about a channel not everyone in the server can see is always private, unless it is asked for where the same people read it. It works once tracking is on in /settings.",
            "bot_perms": ("Attach Files, for the podium"),
        },
    )
    @app_commands.describe(
        channel="Only count activity in this channel, or in the channels of this category",
        metric="The leaderboard to open on",
        timeframe="Only count this stretch of time (all time if left out, or the server's default)",
        private="Only you see the leaderboard",
    )
    @app_commands.choices(
        metric=[app_commands.Choice(name=label, value=key) for key, label in LEADERBOARDS.items()],
        timeframe=[app_commands.Choice(name=label, value=key) for key, label in TIMEFRAMES.items()],
    )
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel
        | discord.ForumChannel
        | discord.VoiceChannel
        | discord.StageChannel
        | discord.CategoryChannel
        | discord.Thread
        | None = None,
        metric: str | None = None,
        timeframe: str | None = None,
        private: bool | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        if channel is not None and not lookup.can_ask_about(interaction.user, channel):
            await interaction.response.send_message(view=error_view(lookup.CANT_ASK), ephemeral=True)
            return
        # can_attach answers the interaction itself when it fails, so it comes before the defer.
        if not await can_attach(interaction, "Can't show the leaderboard here"):
            return
        hidden, why = await lookup.answer_privately(self.bot, interaction, private, channel)
        # The tracking check, loading the rankings and drawing the podium can take longer than the 3 seconds a slash command gets, so defer before any of them.
        await interaction.response.defer(ephemeral=hidden)
        if not await self.bot.db.has_tracking_enabled(interaction.guild.id):
            await private_followup(interaction, error_view(TRACKING_OFF_MESSAGE), public_defer=not hidden)
            return
        settings = (await self.bot.db.get_rules(interaction.guild.id)).settings
        paginator = LeaderboardPaginator(
            self.bot,
            interaction.guild,
            interaction.user.id,
            channel,
            timeframe=timeframe or settings.default_timeframe,
            utc_offset=settings.utc_offset,
            include_left=settings.include_left,
            viewer=interaction.user if hidden else None,
        )
        await paginator.load(metric or "words")
        await paginator.start(interaction)
        await explain_private(interaction, why)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Counter_Cmds(bot))
