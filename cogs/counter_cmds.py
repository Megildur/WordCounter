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
    acknowledge,
    activity_line,
    create_v2_container,
    error_view,
    format_channel_or_category,
    make_button,
    manager_check_error,
    can_attach,
    code_span,
    private_followup,
    display_names,
    member_names,
    safe_name,
    rank_prefix,
    reply_privately,
    summarize_channels,
    tab_rows,
)
from cogs.utils import cards, lookup
from cogs.utils.menus import SectionMenu
from cogs.utils.rules import TIMEFRAMES, UPDATE_NOTE
from cogs.utils.settings_pages import RulesPages
from cogs.utils.voice_time import forget_voice
from cogs.utils.server_settings import (
    ANALYSIS_BUSY_MESSAGE,
    LEADERBOARDS,
    TRACKABLE_CHANNEL_TYPES,
    WIPES,
    analysis_state,
    parse_keywords,
)
from paginator import ButtonPaginator

log = logging.getLogger(__name__)
OVERVIEW_CHANNEL_LIMIT = 25
CHANNELS_TAB_LIMIT = 40
_summarize_channels = summarize_channels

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


class AddKeywordModal(discord.ui.Modal, title="Add keywords"):
    keywords_input = discord.ui.TextInput(
        label="Keywords",
        placeholder="One keyword, or several separated by commas (hello, gg, nice)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1000,
    )

    def __init__(self, menu_view: SettingsMenuView) -> None:
        super().__init__()
        self.menu_view = menu_view

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # A modal stays open for a while after the button that opened it was pressed, so Manage Server is checked again when it is sent.
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        # Defer first: a modal must be answered within 3 seconds too, and the database work below can take longer.
        await interaction.response.defer()
        keywords = parse_keywords(self.keywords_input.value)
        if not keywords:
            self.menu_view.status_banner = ("No keywords were entered.", WARNING_COLOR)
            await self.menu_view.refresh_and_edit(interaction)
            return

        added, skipped = await self.menu_view.bot.db.add_keywords(interaction.guild_id, keywords)
        lines = []
        if added:
            lines.append(f"Added {len(added)} keyword(s): {code_span(', '.join(added[:10]))}")
        if skipped:
            lines.append(f"Already tracked: {code_span(', '.join(skipped[:10]))}")
        self.menu_view.status_banner = ("\n".join(lines), SUCCESS_COLOR if added else WARNING_COLOR)
        await self.menu_view.refresh_and_edit(interaction)


class BulkEditKeywordsModal(discord.ui.Modal, title="Edit keyword list"):
    keywords_input = discord.ui.TextInput(
        label="All tracked keywords, separated by commas",
        placeholder="Leave empty to remove every keyword",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=2000,
    )

    def __init__(self, menu_view: SettingsMenuView, current_keywords: list[str]) -> None:
        super().__init__()
        self.menu_view = menu_view
        # Cut to the input's 2000 character limit. Saving a list longer than that loses the keywords that were cut off, and a keyword cut in half is saved as a new one.
        self.keywords_input.default = ", ".join(current_keywords)[:2000]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        await interaction.response.defer()
        keywords = parse_keywords(self.keywords_input.value or "")
        await self.menu_view.bot.db.replace_keywords(interaction.guild_id, keywords)
        self.menu_view.status_banner = (f"Keyword list saved. Tracking {len(keywords)} keyword(s).", SUCCESS_COLOR)
        await self.menu_view.refresh_and_edit(interaction)


class SettingsMenuView(RulesPages, SectionMenu):
    """The /settings menu, only usable by the admin who opened it.

    `load_state` reads the server's `channels` rows into `watched_ids`, its `ignore` rows into `ignored_ids`, its keywords and its counting rules (`rules`) on every redraw. The counting-rule pages and each keyword's own page come from `RulesPages` (cogs/utils/settings_pages.py). Channel id 1 in the watched set means the whole server is tracked, and then the channel list manages the ignore list instead of the watch list. An empty watched set means tracking is off.
    """

    sections = SECTIONS
    title = "Settings"
    closed_hint = "Run /settings to open them again."

    def __init__(self, bot: commands.Bot, guild: discord.Guild, author_id: int) -> None:
        super().__init__(bot, guild, author_id, denied_message="Only the admin who opened these settings can use them.")
        self.selected_reset_user_id: int | None = None
        self.selected_reset_channel_id: int | None = None
        self.watched_ids: set[int] = set()
        self.ignored_ids: set[int] = set()
        self.keywords: list[str] = []

    async def load_state(self) -> None:
        self.watched_ids, self.ignored_ids = await self.bot.db.get_guild_tracking_config(self.guild.id)
        self.keywords = await self.bot.db.get_keywords(self.guild.id)
        self.rules = await self.bot.db.get_rules(self.guild.id)

    @property
    def is_whole_server(self) -> bool:
        return 1 in self.watched_ids

    @property
    def is_enabled(self) -> bool:
        return bool(self.watched_ids)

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
            scope_value = _summarize_channels(
                self.guild, self.ignored_ids, limit=OVERVIEW_CHANNEL_LIMIT, sep=", ", empty="Nothing ignored"
            )
        else:
            mode = "Specific channels. Only the channels and categories you pick are counted."
            scope_title = "Tracked channels and categories"
            specific_ids = [cid for cid in self.watched_ids if cid != 1]
            scope_value = _summarize_channels(
                self.guild, specific_ids, limit=OVERVIEW_CHANNEL_LIMIT, sep=", ", empty="None picked yet"
            )

        keyword_preview = ", ".join(code_span(k) for k in self.keywords[:20]) or "None"
        if len(self.keywords) > 20:
            keyword_preview += f" and {len(self.keywords) - 20} more"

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
                    make_button("Data & resets", discord.ButtonStyle.secondary, self._goto("reset")),
                    make_button("Got it, hide this", discord.ButtonStyle.secondary, self._dismiss_update_notice),
                )
            )
            container.add_item(discord.ui.Separator())

        if self.pending_confirmation == "whole_server":
            self._confirmation(
                container,
                "**Switch to whole server?**\nThis replaces your list of specific channels with server-wide tracking.",
                "Switch",
                discord.ButtonStyle.success,
                self._confirm_whole_server,
            )
            return
        if self.pending_confirmation == "disable_server":
            self._confirmation(
                container,
                "**Turn off tracking?**\nNew messages won't be counted. Existing stats stay.",
                "Turn off",
                discord.ButtonStyle.danger,
                self._confirm_disable_server,
            )
            return

        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Track whole server",
                    discord.ButtonStyle.secondary if self.is_whole_server else discord.ButtonStyle.success,
                    self._btn_enable_whole_server,
                    disabled=self.is_whole_server,
                ),
                make_button("Channels", discord.ButtonStyle.primary, self._goto("channels")),
                make_button("Keywords", discord.ButtonStyle.primary, self._goto("keywords")),
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                make_button("What's counted", discord.ButtonStyle.primary, self._goto("counted")),
                make_button("Who & where", discord.ButtonStyle.primary, self._goto("who")),
                make_button("Voice time", discord.ButtonStyle.primary, self._goto("voice")),
                make_button("Replies & display", discord.ButtonStyle.primary, self._goto("display")),
                make_button("Quick setups", discord.ButtonStyle.primary, self._goto("presets")),
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                make_button("Data & resets", discord.ButtonStyle.primary, self._goto("reset")),
                make_button("Swear jar", discord.ButtonStyle.secondary, self._open_swear_jar),
                make_button(
                    "Turn off tracking",
                    discord.ButtonStyle.danger,
                    self._prompt("disable_server"),
                    disabled=not self.is_enabled,
                ),
            )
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

        listed = _summarize_channels(
            self.guild, active_list, limit=CHANNELS_TAB_LIMIT, sep="\n", prefix="- ", empty="None yet."
        )
        container.add_item(discord.ui.TextDisplay(f"{header}\n\n**{list_label} ({len(active_list)}):**\n{listed}"))

        channel_select = discord.ui.ChannelSelect(
            placeholder=add_placeholder,
            channel_types=[*TRACKABLE_CHANNEL_TYPES, discord.ChannelType.category],
            min_values=1,
            max_values=10,
        )
        channel_select.callback = self._on_channels_added
        container.add_item(discord.ui.ActionRow(channel_select))

        if active_list:
            options = []
            # A select holds at most 25 options, so only the first 25 can be removed one by one. Clear list covers the rest.
            for cid in active_list[:25]:
                channel = self.guild.get_channel(cid)
                if isinstance(channel, discord.CategoryChannel):
                    label = f"{channel.name} (category)"
                elif channel is not None:
                    label = f"#{channel.name}"
                else:
                    label = f"Deleted channel {cid}"
                options.append(discord.SelectOption(label=label[:100], value=str(cid)))
            remove_select = discord.ui.Select(
                placeholder=remove_placeholder, options=options, min_values=1, max_values=len(options)
            )
            remove_select.callback = self._on_channels_removed
            container.add_item(discord.ui.ActionRow(remove_select))

        if self.is_whole_server:
            switch = make_button(
                "Switch to specific channels", discord.ButtonStyle.primary, self._switch_to_specific_mode
            )
        else:
            switch = make_button("Switch to whole server", discord.ButtonStyle.success, self._confirm_whole_server)
        container.add_item(
            discord.ui.ActionRow(
                switch,
                make_button(
                    "Clear list", discord.ButtonStyle.danger, self._clear_all_channels, disabled=not active_list
                ),
            )
        )

    def _populate_keywords_tab(self, container: discord.ui.Container) -> None:
        listed = "\n".join(f"- {code_span(kw)}" for kw in self.keywords[:30]) or "None yet."
        if len(self.keywords) > 30:
            listed += f"\n…and {len(self.keywords) - 30} more"
        too_long_for_modal = len(", ".join(self.keywords)) > 2000
        note = ""
        if too_long_for_modal:
            note = "\n-# Your keyword list is over 2,000 characters, so **Edit list** is disabled here to avoid cutting it short. Use Add, Remove, or the web dashboard."
        container.add_item(
            discord.ui.TextDisplay(
                "### Keywords\nA keyword is counted every time someone says it in a tracked channel, unless its own rule says otherwise: pick one below to change how it matches, where and whose messages it counts, and its alerts.\n\n"
                f"**Tracked ({len(self.keywords)}):**\n{listed}{note}"
            )
        )

        if self.keywords:
            # The same page of keywords as the rule picker (25 at a time). A label or value is cut at 100 characters, so a longer keyword is left out here: its cut-off value would match nothing when removed. Edit list and Remove all handle those.
            start, end = self.keyword_window()
            options = [discord.SelectOption(label=kw, value=kw) for kw in self.keywords[start:end] if len(kw) <= 100]
            if options:
                remove_select = discord.ui.Select(
                    placeholder="Remove keywords", options=options, min_values=1, max_values=len(options)
                )
                remove_select.callback = self._on_keywords_removed
                container.add_item(discord.ui.ActionRow(remove_select))
            picker = self.keyword_picker()
            if picker is not None:
                container.add_item(picker)
            pages = self.keyword_pages()
            if pages is not None:
                container.add_item(pages)

        container.add_item(
            discord.ui.ActionRow(
                make_button("Add", discord.ButtonStyle.success, self._open_add_keyword_modal),
                make_button(
                    "Edit list", discord.ButtonStyle.primary, self._open_bulk_keyword_modal, disabled=too_long_for_modal
                ),
                make_button(
                    "Remove all", discord.ButtonStyle.danger, self._clear_all_keywords, disabled=not self.keywords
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
                "- **Stats and settings:** every member's counts (words, messages, attachments, emojis, keywords and voice time), who has been analyzed, the tracked and ignored channels and the keyword list. The swear jar stays.\n"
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

        # min_values=0 lets the admin clear a pick, which falls back to everyone for the member and the whole server for the channel.
        user_select = discord.ui.UserSelect(placeholder="Pick a member", min_values=0, max_values=1)
        user_select.callback = self._on_reset_user_selected
        container.add_item(discord.ui.ActionRow(user_select))

        channel_select = discord.ui.ChannelSelect(
            placeholder="Pick a channel (optional)",
            channel_types=TRACKABLE_CHANNEL_TYPES,
            min_values=0,
            max_values=1,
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
        await interaction.response.defer()
        await self.bot.db.dismiss_update_notice(self.guild.id)
        self.status_banner = ("Hidden. The update note won't show again, here or on the website.", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction)

    async def _btn_enable_whole_server(self, interaction: discord.Interaction) -> None:
        # Whole server replaces a list of picked channels, so ask first. With no picked channels there is nothing to lose.
        if any(cid != 1 for cid in self.watched_ids):
            await self._prompt("whole_server")(interaction)
        else:
            await self._confirm_whole_server(interaction)

    def _invalidate_jar(self) -> None:
        swear_jar = self.bot.get_cog("SwearJar")
        if swear_jar is not None:
            swear_jar.invalidate(self.guild.id)

    async def _confirm_whole_server(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.bot.db.enable_whole_server(self.guild.id)
        self._invalidate_jar()
        self.pending_confirmation = None
        self.status_banner = ("Whole server mode is on. Every channel is counted now.", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction)

    async def _switch_to_specific_mode(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        # This only removes the whole-server row, so with no channels picked yet nothing is counted until some are added.
        await self.bot.db.switch_to_specific_mode(self.guild.id)
        self._invalidate_jar()
        self.status_banner = ("Switched to specific channels. Pick what to track below.", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction)

    async def _confirm_disable_server(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.bot.db.disable_server_tracking(self.guild.id)
        self._invalidate_jar()
        self.pending_confirmation = None
        self.status_banner = ("Tracking is off.", WARNING_COLOR)
        await self.refresh_and_edit(interaction)

    async def _on_channels_added(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        selected = self._selected_ids(interaction)
        listed = ", ".join(format_channel_or_category(self.guild, cid) for cid in selected)
        # In whole server mode the picked channels go on the ignore list, otherwise on the watch list.
        if self.is_whole_server:
            await self.bot.db.add_ignored_channels(self.guild.id, selected)
            self.status_banner = (f"Now ignoring: {listed}", SUCCESS_COLOR)
        else:
            await self.bot.db.add_watched_channels(self.guild.id, selected)
            self.status_banner = (f"Now tracking: {listed}", SUCCESS_COLOR)
        self._invalidate_jar()
        await self.refresh_and_edit(interaction)

    async def _on_channels_removed(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        selected = self._selected_ids(interaction)
        listed = ", ".join(format_channel_or_category(self.guild, cid) for cid in selected)
        if self.is_whole_server:
            await self.bot.db.remove_ignored_channels(self.guild.id, selected)
            self.status_banner = (f"No longer ignoring: {listed}", SUCCESS_COLOR)
        else:
            await self.bot.db.remove_watched_channels(self.guild.id, selected)
            self.status_banner = (f"No longer tracking: {listed}", SUCCESS_COLOR)
        self._invalidate_jar()
        await self.refresh_and_edit(interaction)

    async def _clear_all_channels(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.is_whole_server:
            await self.bot.db.clear_ignored_channels(self.guild.id)
            self.status_banner = ("Ignore list cleared.", SUCCESS_COLOR)
        else:
            await self.bot.db.clear_watched_channels(self.guild.id)
            self.status_banner = ("Tracked list cleared.", WARNING_COLOR)
        self._invalidate_jar()
        await self.refresh_and_edit(interaction)

    async def _open_add_keyword_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AddKeywordModal(self))

    async def _open_bulk_keyword_modal(self, interaction: discord.Interaction) -> None:
        if len(", ".join(self.keywords)) > 2000:
            await interaction.response.defer()
            self.status_banner = (
                "Your keyword list is over 2,000 characters, so it can't be edited in a Discord modal. Use Add, Remove, or the web dashboard.",
                WARNING_COLOR,
            )
            await self.refresh_and_edit(interaction)
            return
        await interaction.response.send_modal(BulkEditKeywordsModal(self, self.keywords))

    async def _on_keywords_removed(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        removed = interaction.data.get("values", [])
        await self.bot.db.remove_keywords(self.guild.id, removed)
        self.status_banner = (f"Removed {len(removed)} keyword(s): {code_span(', '.join(removed))}", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction)

    async def _clear_all_keywords(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.bot.db.clear_keywords(self.guild.id)
        self.status_banner = ("All keywords removed.", WARNING_COLOR)
        await self.refresh_and_edit(interaction)

    async def _on_reset_user_selected(self, interaction: discord.Interaction) -> None:
        selected = self._selected_ids(interaction)
        self.selected_reset_user_id = selected[0] if selected else None
        self.status_banner = None
        await self.refresh_and_edit(interaction)

    async def _on_reset_channel_selected(self, interaction: discord.Interaction) -> None:
        selected = self._selected_ids(interaction)
        self.selected_reset_channel_id = selected[0] if selected else None
        self.status_banner = None
        await self.refresh_and_edit(interaction)

    def _reset_scope_text(self) -> str:
        uid, cid = self.selected_reset_user_id, self.selected_reset_channel_id
        if uid is not None and cid is not None:
            return f"<@{uid}> in <#{cid}>"
        if uid is not None:
            return f"<@{uid}> across the server"
        return f"everyone in <#{cid}>"

    async def _execute_scoped_reset(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.pending_confirmation = None
        # Busy means an analysis is running or a saved run exists, and the reset is refused while either holds.
        _, busy = await analysis_state(self.bot, self.guild.id)
        if busy:
            self.status_banner = (ANALYSIS_BUSY_MESSAGE, WARNING_COLOR)
        elif self.selected_reset_user_id is not None or self.selected_reset_channel_id is not None:
            forget_voice(self.bot, self.guild.id, self.selected_reset_user_id, self.selected_reset_channel_id)
            await self.bot.db.reset_counts(self.guild.id, self.selected_reset_user_id, self.selected_reset_channel_id)
            forget_voice(self.bot, self.guild.id, self.selected_reset_user_id, self.selected_reset_channel_id)
            self.status_banner = (f"Reset all counts for {self._reset_scope_text()}.", SUCCESS_COLOR)
        await self.refresh_and_edit(interaction)

    async def _execute_reanalysis(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.pending_confirmation = None
        uid = self.selected_reset_user_id
        _, busy = await analysis_state(self.bot, self.guild.id)
        if busy:
            self.status_banner = (ANALYSIS_BUSY_MESSAGE, WARNING_COLOR)
        else:
            await self.bot.db.allow_reanalysis(self.guild.id, uid)
            if uid is not None:
                self.status_banner = (
                    f"Cleared <@{uid}>'s counts. Run `/analyze_chat single_user` to rebuild them.",
                    SUCCESS_COLOR,
                )
            else:
                self.status_banner = (
                    "Cleared every member's counts. Run `/analyze_chat whole_server` to rebuild them.",
                    SUCCESS_COLOR,
                )
        await self.refresh_and_edit(interaction)

    def _confirm_wipe_server(self, what: str) -> Callback:
        """Returns the button callback for one choice of `WIPES`: reset the stats and settings, the swear jar or both."""
        counts, jar, result = WIPES[what]

        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            self.pending_confirmation = None
            # Unlike the other resets, only a run going right now blocks this one, because it also deletes an interrupted run's saved progress (a swears run when the jar is reset, any other run when the stats are).
            running, _ = await analysis_state(self.bot, self.guild.id)
            if running:
                self.status_banner = (ANALYSIS_BUSY_MESSAGE, WARNING_COLOR)
                await self.refresh_and_edit(interaction)
                return
            swear_jar = self.bot.get_cog("SwearJar") if jar else None
            if swear_jar is not None:
                # Forgotten before the delete, so a flush that starts while it waits leaves these counts out (one already waiting for the database flush lock is ahead of the delete, which removes what it wrote), and again after it for counts that came in meanwhile.
                swear_jar.forget(self.guild.id)
            if counts:
                forget_voice(self.bot, self.guild.id)
            await self.bot.db.reset_entire_server(self.guild.id, counts=counts, jar=jar)
            if counts:
                forget_voice(self.bot, self.guild.id)
            if swear_jar is not None:
                swear_jar.forget(self.guild.id)
            elif counts:
                self._invalidate_jar()
            if counts:
                self.selected_reset_user_id = None
                self.selected_reset_channel_id = None
                self.active_tab = "overview"
            self.status_banner = (result, SUCCESS_COLOR)
            await self.refresh_and_edit(interaction)

        return callback


class LeaderboardPaginator(ButtonPaginator):
    """Pages of ranked members for one metric, with a podium picture on the first page and a row of buttons to switch metric.

    Build it, `await load(category)` to query the database and set the pages, then `start`. Switching metric calls `load` again. All time for the server or one channel reads the running totals directly; a category or a time frame goes through the lookups (cogs/utils/lookup.py), the same numbers /count gives. Swears are kept all time only, so their tab ignores the time frame and says so.
    """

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
        | None = None,
        timeframe: str = "all",
        utc_offset: int = 0,
        include_left: bool = True,
    ) -> None:
        super().__init__([], author_id=author_id)
        self.denied_message = "Only the person who ran /leaderboard can use these buttons."
        self.bot = bot
        self.guild = guild
        self.channel = channel
        self.is_category = isinstance(channel, discord.CategoryChannel)
        self.channel_ids, _ = lookup.expand_channels(guild, channel.id if channel else None)
        self.window = lookup.window(timeframe, utc_offset)
        self.timeframe = timeframe
        self.utc_offset = utc_offset
        self.include_left = include_left
        self.note = ""
        self.category = "words"
        self.entry_count = 0
        self.podium: bytes | None = None
        self.history: list[tuple[str, str]] = []
        self._history_loaded = False
        self._history_channel_id: int | None = None

    async def load(self, category: str) -> None:
        self.category = category
        self.current_page = 0
        channel_id = self.channel.id if self.channel else None

        if not self._history_loaded or self._history_channel_id != channel_id:
            self.history = []
            if self.channel is not None and not self.is_category:
                rows = await self.bot.db.get_channel_monthly_breakdown(self.guild.id, self.channel.id)
                if rows:
                    shown_rows = rows[:24]
                    lines = [
                        f"**{calendar.month_name[month]} {year}**: {activity_line(words, messages, attachments, emojis, bold=False)}"
                        for year, month, words, messages, attachments, emojis in shown_rows
                    ]
                    if len(rows) > 24:
                        lines.append(f"…and {len(rows) - 24} more month(s)")
                    self.history = [("Monthly history, newest first", "\n".join(lines))]
            self._history_loaded = True
            self._history_channel_id = channel_id

        simple = self.window.kind == "all" and not self.is_category
        self.note = ""
        if category == lookup.OVERALL:
            result = await lookup.overall(
                self.bot.db,
                lookup.Query(
                    self.guild.id, "messages", self.channel_ids, timeframe=self.timeframe, utc_offset=self.utc_offset
                ),
            )
            entries = result.rows
            self.note = result.note
            size = 10
        elif category == "keywords":
            entries: list = (
                await self.bot.db.get_keyword_leaders(self.guild.id, channel_id)
                if simple
                else await lookup.keyword_leaders(self.bot.db, self.guild.id, self.channel_ids, self.window)
            )
            size = 5
        elif simple or (category == "swears" and not self.is_category):
            entries = await self.bot.db.get_leaderboard(category, self.guild.id, channel_id)
            size = 10
            if not simple:
                self.note = "Swears are counted all time only."
        else:
            timeframe = "all" if category == "swears" else self.timeframe
            if category == "swears" and self.window.kind != "all":
                self.note = "Swears are counted all time only."
            result = await lookup.run(
                self.bot.db,
                lookup.Query(
                    self.guild.id,
                    category,
                    self.channel_ids,
                    timeframe=timeframe,
                    view="members",
                    utc_offset=self.utc_offset,
                ),
            )
            entries = result.rows
            self.note = " ".join(part for part in (self.note, result.note) if part)
            size = 10
        if not self.include_left:
            if category == "keywords":
                entries = [
                    (keyword, [(uid, n) for uid, n in users if self.guild.get_member(uid) is not None])
                    for keyword, users in entries
                ]
                entries = [(keyword, users) for keyword, users in entries if users]
            else:
                entries = [(uid, n) for uid, n in entries if self.guild.get_member(uid) is not None]
        self.entry_count = len(entries)
        self.set_pages([entries[i : i + size] for i in range(0, len(entries), size)] or [[]])
        self.podium = await self._draw_podium(entries[:3]) if category != "keywords" and entries else None

    async def _draw_podium(self, top: list[tuple[int, int]]) -> bytes:
        names = await display_names(self.bot, self.guild, [uid for uid, _ in top])
        people = [self.guild.get_member(uid) or self.bot.get_user(uid) for uid, _ in top]
        faces = await asyncio.gather(*(cards.avatar(person) for person in people))
        entries = [(names[uid], face, lookup.amount(self.category, count)) for (uid, count), face in zip(top, faces)]
        # Pillow is synchronous, so the picture is drawn in a thread.
        return await asyncio.to_thread(cards.podium, entries)

    async def get_page_kwargs(self, page: Any, skip_formatting: bool = False) -> dict[str, Any]:
        kwargs = await super().get_page_kwargs(page, skip_formatting)
        # A new File for every send or edit, because a File can only be sent once. Only the first page carries the picture.
        if self.podium and self.current_page == 0:
            kwargs["files"] = [cards.picture_file(self.podium, cards.PODIUM_FILE)]
        return kwargs

    async def acknowledge_press(self, interaction: discord.Interaction) -> None:
        # Name lookups and the podium can run past 3 seconds, so answer the click first and edit the message afterwards.
        if not interaction.response.is_done():
            await acknowledge(interaction, "a leaderboard button press")

    async def format_page(self, chunk: list) -> discord.ui.Container:
        where = (
            (f"the {self.channel.name} category" if self.is_category else self.channel.mention)
            if self.channel
            else "this server"
        )
        fields: list[tuple[str, str]] = []
        if self.category == "keywords":
            description = f"Who says each keyword most in {where}"
            if not chunk:
                description += "\n\nNo keyword use recorded yet."
            names = await member_names(self.bot, self.guild, [uid for _, users in chunk for uid, _ in users[:10]])
            for keyword, users in chunk:
                top = users[:10]
                fields.append(
                    (
                        code_span(keyword),
                        "\n".join(
                            f"{rank_prefix(rank)} **{names[uid]}** · {count:,}"
                            for rank, (uid, count) in enumerate(top, start=1)
                        ),
                    )
                )
            footer = f"{self.entry_count} keyword(s)"
        else:
            start = self.current_page * 10 + 1
            names = await member_names(self.bot, self.guild, [uid for uid, _ in chunk])
            lines = [
                f"{rank_prefix(rank)} **{names[uid]}** · {lookup.amount(self.category, count)}"
                for rank, (uid, count) in enumerate(chunk, start=start)
            ]
            description = f"Top members in {where}\n\n" + ("\n".join(lines) or "Nothing recorded yet.")
            footer = f"{self.entry_count} member(s)"

        if self.note:
            footer += f" · {self.note}"
        title = f"{LEADERBOARDS[self.category]} leaderboard"
        if self.window.kind != "all" and not (self.category == "swears"):
            title += f" · {self.window.label}"
        container = create_v2_container(
            title=title,
            description=description,
            fields=(fields + self.history) or None,
            footer=footer,
            color=BRAND_COLOR,
        )
        if not (self.podium and self.current_page == 0):
            return container
        picture = cards.gallery(
            cards.PODIUM_FILE,
            f"The top three for {self.category} on podium blocks on Cradle Station's observation deck",
        )
        return discord.ui.Container(picture, *container.children, accent_colour=container.accent_colour)

    def extra_rows(self) -> list[discord.ui.ActionRow]:
        return tab_rows(LEADERBOARDS, self.category, self._switch_to)

    def _switch_to(self, category: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a leaderboard tab press")
            async with self._update_lock:
                await self.load(category)
                await self._apply_page(interaction)

        return callback


class UpdateNoteView(discord.ui.LayoutView):
    """The update note (rules.UPDATE_NOTE), sent privately after a command, with a button that hides it for the whole server."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.draw()

    def draw(self, done: str | None = None) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        if done:
            container.add_item(discord.ui.TextDisplay(done))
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

    async def _hide(self, interaction: discord.Interaction) -> None:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        await interaction.response.defer()
        await self.bot.db.dismiss_update_notice(interaction.guild.id)
        self.draw("Hidden. The update note won't show again in this server, here, in /settings or on the website.")
        self.stop()
        await interaction.edit_original_response(view=self)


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
                try:
                    await interaction.followup.send(view=UpdateNoteView(self.bot), ephemeral=True)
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
        menu = SettingsMenuView(self.bot, interaction.guild, interaction.user.id)
        await menu.load_state()
        menu.build_ui()
        menu.message = await interaction.followup.send(view=menu, ephemeral=True, wait=True)

    @app_commands.command(
        name="leaderboard",
        description="Leaderboards for words, messages, attachments, emojis, voice time, overall, keywords and swears",
        extras={
            "details": "Shows who leads the server: the top three on a pixel-art podium on Cradle Station's observation deck, with their pictures, then ten members a page. Buttons switch between words, messages, attachments (files, stickers and links), emojis, voice time (once the server counts it in /settings), overall (a point per message and per minute in voice), keywords and swears, and Previous and Next page through. Start on any of them with `metric`. The keywords tab shows who says each tracked keyword most. Pick a channel to rank only what was said there, with that channel's month-by-month history under the list, or a category to rank every channel in it. Pick a time frame (today, the last 7 or 30 days, this or last month, this year) to rank only that stretch; swears are always all time. Members who left show by name unless the server hides them. Only the person who ran it can press its buttons, and nobody is pinged. Set `private` to see it alone. It works once tracking is on in /settings.",
            "bot_perms": ("Attach Files, for the podium"),
        },
    )
    @app_commands.describe(
        channel="Only count activity in this channel, or in every channel of this category",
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
        | None = None,
        metric: str | None = None,
        timeframe: str | None = None,
        private: bool | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        # can_attach answers the interaction itself when it fails, so it comes before the defer.
        if not await can_attach(interaction, "Can't show the leaderboard here"):
            return
        hidden, why = await reply_privately(self.bot, interaction, private)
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
        )
        await paginator.load(metric or "words")
        await paginator.start(interaction)
        await explain_private(interaction, why)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Counter_Cmds(bot))
