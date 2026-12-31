"""The /settings pages for the counting rules: what's counted, how words are counted, who and where, replies and display, presets, and one keyword's rule (how it matches, its channels, its people, its alerts).

`RulesPages` is mixed into `SettingsMenuView` (cogs/counter_cmds.py), which is a `SectionMenu`: each page is a `_populate_<key>_tab` method, every change is saved at once through `bot.db.save_settings` or `save_keyword_rule` (the same calls the website makes) and the menu redraws with a banner saying what changed. A keyword's page sits under Keywords, with a breadcrumb (Settings › Keywords › “bruh” › Channels) and Back. Every page stays inside Discord's 40 components and 4,000 characters.
"""

from __future__ import annotations
from dataclasses import replace
from typing import Any, Self
from collections.abc import Callable, Iterable, Sequence

import discord

from cogs.utils.components import (
    NEUTRAL_COLOR,
    SUCCESS_COLOR,
    WARNING_COLOR,
    Callback,
    ManagerModal,
    acknowledge,
    can_post_in,
    clip_text,
    code_list,
    code_span,
    error_view,
    make_button,
    short_hash,
    summarize_channels,
    summarize_roles,
    toggle_button,
)
from cogs.utils.emoji import qualify_emoji
from cogs.utils.menus import PAGE_SIZE
from cogs.utils.rules import (
    ALERT_MODES,
    CHANNEL_MODES,
    GROUPS,
    MATCH_MODES,
    MAX_RULE_TARGETS,
    PEOPLE_MODES,
    PRESETS,
    SETTING_BY_NAME,
    TIMEFRAMES,
    GuildRules,
    KeywordRule,
    ServerRules,
    format_utc_offset,
    parse_utc_offset,
    preset_changes,
    rule_badges,
)
from cogs.utils.server_settings import TRACKABLE_CHANNEL_TYPES

# The settings on each page, in the order shown.
PAGE_SETTINGS: dict[str, Sequence[str]] = {
    "counted": (
        "track_words",
        "track_messages",
        "track_files",
        "track_stickers",
        "track_links",
        "track_unicode_emojis",
        "track_custom_emojis",
        "track_keywords",
    ),
    "words": ("words_skip_links", "words_skip_mentions", "words_skip_custom_emojis", "words_skip_code"),
    "who": (
        "count_threads",
        "count_forums",
        "count_voice_chats",
        "count_bots",
        "count_webhooks",
        "follow_edits",
        "follow_deletes",
    ),
    "voice": ("track_voice", "voice_count_muted", "voice_count_deafened", "voice_count_alone"),
    "display": ("private_replies", "include_left", "show_global", "contribute_global"),
}
# The most characters of names in the line that says what was just done.
BANNER_LIST = 300
# The parts of one keyword's page.
KEYWORD_PAGES = {"match": "Matching", "channels": "Channels", "people": "People", "alerts": "Alerts"}
PICKABLE_CHANNELS = [*TRACKABLE_CHANNEL_TYPES, discord.ChannelType.category]


# For each of a keyword's modes that go by a list, the two that mean the opposite with the same list.
OPPOSITE_MODES = {"channel_mode": {"only", "exclude"}, "people_mode": {"only", "ignore"}}


def on_off(value: bool) -> str:
    return "On" if value else "Off"


def _switched(changes: dict[str, bool]) -> str:
    """What to say once these settings were turned on or off."""
    if len(changes) == 1:
        ((name, on),) = changes.items()
        return f"{SETTING_BY_NAME[name].label} is {on_off(on).lower()}."
    return "\n".join(
        f"Turned {on_off(on).lower()}: {', '.join(SETTING_BY_NAME[name].label for name in changes if changes[name] is on)}"
        for on in (True, False)
        if on in changes.values()
    )


def setting_line(label: str, value: str, explained: str, button: discord.ui.Button) -> discord.ui.Section:
    """One setting on a line of its own: what it is and what it's set to, with the button that changes it beside it."""
    return discord.ui.Section(discord.ui.TextDisplay(f"**{label}:** {value}\n-# {explained}"), accessory=button)


def _turned_around(rule: KeywordRule, field: str, mode: str) -> bool:
    """Whether `mode` means the opposite of the rule's own, so that the channels or members it leaves out would become the only ones it counts. Its list is never carried over then."""
    return {getattr(rule, field), mode} == OPPOSITE_MODES.get(field)


class TextModal(ManagerModal):
    """A one-field modal that hands what was typed to `on_value(interaction, text)`."""

    def __init__(self, title: str, label: str, default: str, placeholder: str, on_value, max_length: int = 100) -> None:
        super().__init__(title)
        self.on_value = on_value
        self.field = discord.ui.TextInput(
            label=label, default=default, placeholder=placeholder, required=False, max_length=max_length
        )
        self.add_item(self.field)

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        await self.on_value(interaction, self.field.value or "")


class AlertModal(ManagerModal, title="Alert details"):
    def __init__(self, menu: RulesPages, rule: KeywordRule) -> None:
        super().__init__()
        self.menu, self.rule = menu, rule
        # Room for the most each may be, with commas as the page writes it, and a space or two.
        self.step = discord.ui.TextInput(
            label="Milestone every (times said)", default=str(rule.alert_step), max_length=12
        )
        self.cooldown = discord.ui.TextInput(
            label="Reply at most once every (seconds)", default=str(rule.alert_cooldown), max_length=8
        )
        self.reaction = discord.ui.TextInput(
            label="React with (an emoji, or empty for none)", default=rule.alert_reaction, required=False, max_length=64
        )
        for item in (self.step, self.cooldown, self.reaction):
            self.add_item(item)

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        try:
            changes = {
                "alert_step": int(self.step.value.replace(",", "").strip()),
                "alert_cooldown": int(self.cooldown.value.replace(",", "").strip()),
                "alert_reaction": qualify_emoji(self.reaction.value.strip()),
            }
        except ValueError:
            await self.menu.refresh_and_edit(
                interaction,
                status_banner=("The milestone and the cooldown must be whole numbers.", WARNING_COLOR),
            )
            return
        await self.menu._save_rule(interaction, replace(self.rule, **changes))


class RulesPages:
    """The counting-rule pages of /settings. The class using it is a SectionMenu with `bot`, `guild`, `status_banner`, `pending_confirmation`, `active_tab` and `refresh_and_edit`, and loads `self.rules` in its `load_state`."""

    # The defaults until `load_state` reads the server's own, so a menu drawn before its first load still shows.
    rules: ServerRules = ServerRules()
    keyword_name: str | None = None
    # The first keyword of the page the keyword selects show (PAGE_SIZE at a time).
    keyword_offset: int = 0
    keyword_page: str = "match"
    # A channel or people mode picked before its list, waiting for the list to be saved with it.
    waiting_mode: dict[str, str] | None = None
    # The keyword that was just added, when it was only one, which the Keywords page offers to set up until the next change.
    just_added: str | None = None

    def _next_panel(self, guild: discord.Guild | None, viewer: discord.Member | None, changes: dict[str, Any]) -> Self:
        return super()._next_panel(guild, viewer, {"just_added": None, **changes})

    def breadcrumb(self) -> str:
        names = {key: label for key, label, _ in self.sections}
        if self.active_tab == "keyword" and self.keyword_name is not None:
            return f"Settings › Keywords › {code_span(self.keyword_name)} › {KEYWORD_PAGES[self.keyword_page]}"
        return f"Settings › {names.get(self.active_tab, 'Overview')}"

    def way_back(self) -> tuple[str, str]:
        if self.active_tab == "keyword":
            return "Back to keywords", "keywords"
        return super().way_back()

    def _goto(self, tab: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self.refresh_and_edit(
                interaction, active_tab=tab, pending_confirmation=None, waiting_mode=None, status_banner=None
            )

        return callback

    def _add_switches(self, container: discord.ui.Container, page: str) -> None:
        """One line for each setting of a page, with its button beside it. Each takes 3 of Discord's 40 components, so a page with more settings than about five uses `_tick_menu`."""
        for name in PAGE_SETTINGS[page]:
            setting, on = SETTING_BY_NAME[name], getattr(self.rules.settings, name)
            container.add_item(
                setting_line(
                    setting.label, on_off(on), setting.help, toggle_button(on, self._switch(name, not on), key=name)
                )
            )

    def _switch(self, name: str, value: bool) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self._save(interaction, {name: value}, _switched({name: value}))

        return callback

    def _ticked(self, page: str) -> str:
        """Which of a page's settings are on and which are off, for the text above its `_tick_menu`."""
        now = {name: getattr(self.rules.settings, name) for name in PAGE_SETTINGS[page]}
        return "\n".join(
            f"**{way}:** {', '.join(SETTING_BY_NAME[name].label for name in now if now[name] is on) or 'nothing'}"
            for way, on in (("On", True), ("Off", False))
        )

    def _tick_menu(self, page: str, placeholder: str) -> discord.ui.ActionRow:
        """One menu with all the settings of a page, ticked while they are on. Only what was ticked or unticked is saved, so a setting that was changed elsewhere since this page was drawn stays."""
        names = PAGE_SETTINGS[page]
        on = {name for name in names if getattr(self.rules.settings, name)}
        select = discord.ui.Select(
            placeholder=placeholder,
            min_values=0,
            max_values=len(names),
            options=[
                discord.SelectOption(
                    label=SETTING_BY_NAME[name].label,
                    value=name,
                    description=clip_text(SETTING_BY_NAME[name].help, 100),
                    default=name in on,
                )
                for name in names
            ],
        )

        async def on_pick(interaction: discord.Interaction) -> None:
            picked = set(interaction.data.get("values") or ())
            changes = {name: name in picked for name in names if (name in picked) != (name in on)}
            if changes:
                await self._save(interaction, changes, _switched(changes))
            else:
                await self.refresh_and_edit(interaction, status_banner=None)

        select.callback = on_pick
        return discord.ui.ActionRow(select)

    def _list_menu(self, name: str) -> list[int]:
        """The entries of a settings list that its menu shows: the first MAX_RULE_TARGETS, the most a menu can hold."""
        return sorted(getattr(self.rules.settings, name))[:MAX_RULE_TARGETS]

    def _picks(self, name: str, done: Callable[[int], str]) -> Callback:
        """Saves what is picked in a settings list's menu, with whatever is saved that the menu had no room for. `done` says how many are saved then."""

        async def callback(interaction: discord.Interaction) -> None:
            unseen = getattr(self.rules.settings, name) - set(self._list_menu(name))
            await self._save(
                interaction,
                {},
                lambda settings: done(len(getattr(settings, name))),
                **{name: unseen | set(self._selected_ids(interaction))},
            )

        return callback

    async def _save(
        self,
        interaction: discord.Interaction,
        changes: dict[str, Any],
        done: str | Callable[[GuildRules], str],
        **lists: Iterable[int],
    ) -> None:
        """Saves and redraws. `done` is what to say then, or what to make of the settings as they were saved."""
        await acknowledge(interaction, "a press in /settings")
        try:
            # The settings as this menu last showed them, so a list keeps what was changed on it meanwhile elsewhere.
            saved = await self.bot.db.save_settings(self.guild.id, changes, base=self.rules.settings, **lists)
            banner = (done if isinstance(done, str) else done(saved), SUCCESS_COLOR)
        except ValueError as error:
            banner = (str(error), WARNING_COLOR)
        await self.refresh_and_edit(interaction, status_banner=banner)

    def _populate_counted_tab(self, container: discord.ui.Container) -> None:
        container.add_item(
            discord.ui.TextDisplay(
                f"### {GROUPS['counted']}\nTick what to count in the menu below. What you untick isn't counted from now on; what was already counted stays.\n\n{self._ticked('counted')}"
            )
        )
        container.add_item(self._tick_menu("counted", "What to count"))
        if not self.rules.settings.counts_anything():
            voice = " Voice time is still counted." if self.rules.settings.track_voice else ""
            container.add_item(
                discord.ui.TextDisplay(
                    f"-# Everything here is off, so nothing in messages is counted even though tracking is on.{voice}"
                )
            )

    def _populate_voice_tab(self, container: discord.ui.Container) -> None:
        container.add_item(
            discord.ui.TextDisplay(
                f"### {GROUPS['voice']}\nCount how long members spend in voice channels: only the time, never what is said. The AFK channel, bots, and the channels, categories and roles the server doesn't track are left out."
            )
        )
        self._add_switches(container, "voice")

    def _populate_words_tab(self, container: discord.ui.Container) -> None:
        container.add_item(
            discord.ui.TextDisplay(
                f"### {GROUPS['words']}\nA word is anything between spaces. Leave out what shouldn't count."
            )
        )
        self._add_switches(container, "words")
        current = self.rules.settings.min_word_length
        shortest = SETTING_BY_NAME["min_word_length"]
        container.add_item(discord.ui.TextDisplay(f"**{shortest.label}:** {current}\n-# {shortest.help}"))
        select = discord.ui.Select(
            placeholder="Shortest word that counts",
            options=[
                discord.SelectOption(
                    label="Every word" if n == 1 else f"{n} letters or more", value=str(n), default=n == current
                )
                for n in range(1, 21)
            ],
        )

        async def on_pick(interaction: discord.Interaction) -> None:
            n = int(interaction.data["values"][0])
            await self._save(
                interaction,
                {"min_word_length": n},
                "Every word counts now." if n == 1 else f"Words need {n} letters or more now.",
            )

        select.callback = on_pick
        container.add_item(discord.ui.ActionRow(select))

    def _populate_who_tab(self, container: discord.ui.Container) -> None:
        settings = self.rules.settings
        prefixes = " ".join(code_span(p) for p in settings.prefixes()) or "none"
        everyone = (
            "**Nobody is counted now**, because @everyone is one of the ignored roles. Take it off in the menu below.\n"
            if self.guild.id in settings.ignored_roles
            else ""
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"### Who and where\nWhich messages count at all, before any keyword rule. Tick what counts in the first menu below.\n\n{self._ticked('who')}\n\n"
                f"**Ignored roles:** {summarize_roles(self.guild, settings.ignored_roles)}\n**Ignored members:** {len(settings.ignored_users)}\n**Command prefixes:** {prefixes}\n"
                f"{everyone}-# An ignored member stays ignored if they ask WordCounter to delete their data, so they aren't counted again; they can see it with `/kept_data`."
            )
        )
        container.add_item(self._tick_menu("who", "Which messages count"))
        roles = discord.ui.RoleSelect(
            placeholder="Roles whose messages don't count",
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=r) for r in self._list_menu("ignored_roles")],
        )
        roles.callback = self._picks("ignored_roles", "Ignoring {} role(s).".format)
        container.add_item(discord.ui.ActionRow(roles))
        users = discord.ui.UserSelect(
            placeholder="Members whose messages don't count",
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=u) for u in self._list_menu("ignored_users")],
        )
        users.callback = self._picks("ignored_users", "Ignoring {} member(s).".format)
        container.add_item(discord.ui.ActionRow(users))
        container.add_item(
            discord.ui.ActionRow(make_button("Command prefixes…", discord.ButtonStyle.primary, self._open_prefixes))
        )

    async def _open_prefixes(self, interaction: discord.Interaction) -> None:
        async def on_value(inner: discord.Interaction, text: str) -> None:
            await self._save(
                inner,
                {"ignore_prefixes": text},
                "Command prefixes saved." if text.strip() else "No command prefixes are skipped now.",
            )

        await self.open_form(
            interaction,
            TextModal(
                "Command prefixes",
                "Prefixes, separated by spaces",
                self.rules.settings.ignore_prefixes,
                "! ? . $",
                on_value,
                max_length=40,
            ),
        )

    def _populate_display_tab(self, container: discord.ui.Container) -> None:
        settings = self.rules.settings
        places = summarize_channels(
            self.guild, settings.command_channels, self.viewer, limit=MAX_RULE_TARGETS, sep=", ", empty="anywhere"
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"### {GROUPS['display']}\nHow lookups answer, where, and what they show. Counting isn't affected."
            )
        )
        self._add_switches(container, "display")
        zone = SETTING_BY_NAME["utc_offset"]
        container.add_item(
            setting_line(
                zone.label,
                format_utc_offset(settings.utc_offset),
                zone.help,
                make_button("Change…", discord.ButtonStyle.primary, self._open_time_zone, key="time_zone"),
            )
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"**Default time frame:** {TIMEFRAMES[settings.default_timeframe]}\n**Command channels:** {places}\n-# Outside these, answers go only to the person who asked (staff are never limited). Counting still happens everywhere tracking is on."
            )
        )
        timeframe = discord.ui.Select(
            placeholder="Default time frame",
            options=[
                discord.SelectOption(label=label, value=key, default=key == settings.default_timeframe)
                for key, label in TIMEFRAMES.items()
            ],
        )

        async def on_timeframe(interaction: discord.Interaction) -> None:
            key = interaction.data["values"][0]
            await self._save(
                interaction, {"default_timeframe": key}, f"Lookups default to {TIMEFRAMES[key].lower()} now."
            )

        timeframe.callback = on_timeframe
        container.add_item(discord.ui.ActionRow(timeframe))
        channels = discord.ui.ChannelSelect(
            placeholder="Command channels (none = anywhere)",
            channel_types=list(TRACKABLE_CHANNEL_TYPES),
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=c) for c in self._list_menu("command_channels")],
        )
        channels.callback = self._picks(
            "command_channels",
            lambda count: (
                f"Public answers only in {count} channel(s) now." if count else "Answers can be public anywhere now."
            ),
        )
        container.add_item(discord.ui.ActionRow(channels))

    async def _open_time_zone(self, interaction: discord.Interaction) -> None:
        async def on_value(inner: discord.Interaction, text: str) -> None:
            try:
                minutes = parse_utc_offset(text)
            except ValueError as error:
                await self.refresh_and_edit(inner, status_banner=(str(error), WARNING_COLOR))
                return
            await self._save(inner, {"utc_offset": minutes}, f"Time zone set to {format_utc_offset(minutes)}.")

        await self.open_form(
            interaction,
            TextModal(
                "Time zone",
                "Hours from UTC, like +1, -5 or +5:30",
                format_utc_offset(self.rules.settings.utc_offset)[3:] or "+0",
                "+0",
                on_value,
                max_length=16,
            ),
        )

    def _populate_presets_tab(self, container: discord.ui.Container) -> None:
        if self.pending_confirmation and self.pending_confirmation.startswith("preset:"):
            key = self.pending_confirmation.split(":", 1)[1]
            title, text, _, _ = PRESETS[key]
            self._confirmation(
                container,
                f"**Use {title}?**\n{text}\nCounts already kept stay as they are.\n\n{self._preset_preview(key)}",
                "Use it",
                discord.ButtonStyle.success,
                self._apply_preset(key),
            )
            return
        lines = "\n\n".join(f"**{title}**\n{text}" for title, text, _, _ in PRESETS.values())
        container.add_item(
            discord.ui.TextDisplay(
                f"### Quick setups\nOne press sets several settings at once. You can change any of them afterwards.\n\n{lines}"
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                *(
                    make_button(title, discord.ButtonStyle.primary, self._prompt(f"preset:{key}"))
                    for key, (title, _, _, _) in PRESETS.items()
                )
            )
        )

    def _preset_preview(self, key: str) -> str:
        """What a quick setup changes from where the server is now. Every setting in one is a switch."""
        changes, keywords = preset_changes(self.rules, key)
        lines = [
            f"**{way}:** {', '.join(SETTING_BY_NAME[name].label for name, value in changes.items() if value is on)}"
            for way, on in (("Turns on", True), ("Turns off", False))
            if on in changes.values()
        ]
        if keywords:
            lines.append(keywords)
        return "\n".join(lines) or "Everything is already set this way."

    def _apply_preset(self, key: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in /settings")
            await self.bot.db.apply_preset(self.guild.id, key)
            banner = (f"{PRESETS[key][0]} is set.", SUCCESS_COLOR)
            if key == "silent":
                hint = "Pick command channels in Replies and display to keep answers in one place."
                banner = (f"{banner[0]} {hint}", SUCCESS_COLOR)
            # Read again by the redraw, which then finds it kept.
            elif not (await self.bot.db.get_guild_tracking_config(self.guild.id))[0]:
                banner = (
                    f"{banner[0]} Tracking is off, so nothing is counted until you track the whole server or pick channels.",
                    WARNING_COLOR,
                )
            await self.refresh_and_edit(interaction, pending_confirmation=None, status_banner=banner)

        return callback

    def keyword_window(self) -> tuple[int, int]:
        """The page of keywords the selects show, as (start, end) indexes."""
        start = self._page_start("keyword_offset", len(self.rules.keywords))
        return start, start + PAGE_SIZE

    def keyword_pages(self) -> discord.ui.ActionRow | None:
        """Previous and Next for the keyword selects, when the server has more keywords than one select holds."""
        return self._pager("keyword_offset", len(self.rules.keywords), "keywords")

    def _keyword_options(self, *, describe: bool = False) -> tuple[list[discord.SelectOption], dict[str, str]]:
        """The keywords on the current page as options for a select, and each option's value with the keyword it stands for. Discord allows 25 options and 100 characters a value (which must be unique), so a keyword over 100 characters gets a unique short key. With `describe` an option says what is special about its rule."""
        start, end = self.keyword_window()
        page = self.rules.keywords[start:end]
        used_exact = {rule.keyword for rule in page if len(rule.keyword) <= 100}
        by_value: dict[str, str] = {}
        options: list[discord.SelectOption] = []
        for index, rule in enumerate(page, start=start):
            candidate = rule.keyword[:100]
            if candidate not in by_value and (len(rule.keyword) <= 100 or candidate not in used_exact):
                value = candidate
            else:
                value = f"idx:{index}"
                while value in used_exact or value in by_value:
                    value = f"_{value}"
            by_value[value] = rule.keyword
            description = (", ".join(_badges(rule))[:100] or "Default rule") if describe else None
            options.append(discord.SelectOption(label=rule.keyword[:100], value=value, description=description))
        return options, by_value

    def keyword_remover(self) -> discord.ui.ActionRow | None:
        """A select of the keywords on the current page to stop counting."""
        options, by_value = self._keyword_options()
        if not options:
            return None
        select = discord.ui.Select(
            placeholder="Remove keywords", options=options, min_values=1, max_values=len(options)
        )

        async def on_pick(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in /settings")
            removed = [by_value.get(value, value) for value in interaction.data.get("values", [])]
            await self.bot.db.remove_keywords(self.guild.id, removed)
            done = f"Removed {len(removed)} keyword(s): {code_list(removed, BANNER_LIST)}"
            await self.refresh_and_edit(interaction, status_banner=(done, SUCCESS_COLOR))

        select.callback = on_pick
        return discord.ui.ActionRow(select)

    def keyword_picker(self) -> discord.ui.ActionRow | None:
        """A select of the keywords on the current page whose rule can be opened."""
        options, by_value = self._keyword_options(describe=True)
        if not options:
            return None
        select = discord.ui.Select(placeholder="Change how a keyword is counted", options=options)

        async def on_pick(interaction: discord.Interaction) -> None:
            picked = interaction.data["values"][0]
            await self._open_keyword(by_value.get(picked, picked))(interaction)

        select.callback = on_pick
        return discord.ui.ActionRow(select)

    def keyword_shortcut(self) -> discord.ui.ActionRow | None:
        """A button to the rule of the keyword that was just added."""
        keyword = self.just_added
        if keyword is None or self.rules.keyword(keyword) is None:
            return None
        return discord.ui.ActionRow(
            make_button(
                f"Set up “{clip_text(keyword, 60)}”",
                discord.ButtonStyle.primary,
                self._open_keyword(keyword),
                key=f"set_up_{short_hash(keyword)}",
            )
        )

    def _open_keyword(self, keyword: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self.refresh_and_edit(
                interaction,
                keyword_name=keyword,
                keyword_page="match",
                waiting_mode=None,
                active_tab="keyword",
                status_banner=None,
            )

        return callback

    def _populate_keyword_tab(self, container: discord.ui.Container) -> None:
        rule = self.rules.keyword(self.keyword_name or "")
        if rule is None:
            container.add_item(discord.ui.TextDisplay("This keyword isn't tracked any more."))
            return
        tabs = [
            make_button(
                label,
                discord.ButtonStyle.primary if key == self.keyword_page else discord.ButtonStyle.secondary,
                self._keyword_page(key),
                disabled=key == self.keyword_page,
            )
            for key, label in KEYWORD_PAGES.items()
        ]
        container.add_item(discord.ui.ActionRow(*tabs))
        getattr(self, f"_keyword_{self.keyword_page}")(container, rule)

    def _keyword_page(self, page: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self.refresh_and_edit(interaction, keyword_page=page, waiting_mode=None, status_banner=None)

        return callback

    def _mode_shown(self, rule: KeywordRule, field: str) -> tuple[str, str]:
        """The mode a keyword's page shows, and what to add to its name while it waits for its list."""
        mode = (self.waiting_mode or {}).get(field, getattr(rule, field))
        return mode, "" if mode == getattr(rule, field) else " (not saved yet, pick below)"

    def _mode_select(
        self,
        placeholder: str,
        modes: dict[str, str],
        current: str,
        field: str,
        rule: KeywordRule,
        needs_list: Sequence[str] = (),
    ) -> discord.ui.ActionRow:
        select = discord.ui.Select(
            placeholder=placeholder,
            options=[
                discord.SelectOption(label=label[:100], value=key, default=key == current)
                for key, label in modes.items()
            ],
        )

        async def on_pick(interaction: discord.Interaction) -> None:
            value = interaction.data["values"][0]
            if value == getattr(rule, field):
                # Already saved, so this only takes back a mode that was waiting for its list.
                await self.refresh_and_edit(interaction, waiting_mode=None, status_banner=None)
                return
            lists = {"channel_mode": rule.channels, "people_mode": rule.roles | rule.users}
            opposite = _turned_around(rule, field, value)
            if opposite or (value in needs_list and not lists.get(field)):
                # Saved together with the first pick below, since the rule isn't valid without one.
                hint = (
                    "Switching to the opposite clears the previous list. Now pick below who or where this applies to, and it is saved with this choice."
                    if opposite
                    else "Now pick below who or where, and it is saved with this choice."
                )
                await self.refresh_and_edit(
                    interaction, waiting_mode={field: value}, status_banner=(hint, NEUTRAL_COLOR)
                )
                return
            await self._save_rule(interaction, replace(rule, **{field: value}))

        select.callback = on_pick
        return discord.ui.ActionRow(select)

    def _keyword_match(self, container: discord.ui.Container, rule: KeywordRule) -> None:
        container.add_item(
            discord.ui.TextDisplay(
                f"### {code_span(rule.keyword)}: matching\n**Match:** {MATCH_MODES[rule.match_mode]}\n-# For a language written without spaces, like Chinese, Japanese or Thai, pick “{MATCH_MODES['contains']}”."
            )
        )
        container.add_item(self._mode_select("How it matches", MATCH_MODES, rule.match_mode, "match_mode", rule))
        for label, field, explained in (
            ("Exact case", "case_sensitive", "On, it only counts when its capitals are the same as here."),
            (
                "Once per message",
                "once_per_message",
                "On, a message counts once however many times it says the keyword.",
            ),
        ):
            on = getattr(rule, field)
            container.add_item(
                setting_line(label, on_off(on), explained, toggle_button(on, self._rule_flip(rule, field), key=field))
            )

    def _rule_flip(self, rule: KeywordRule, field: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await self._save_rule(interaction, replace(rule, **{field: not getattr(rule, field)}))

        return callback

    def _keyword_channels(self, container: discord.ui.Container, rule: KeywordRule) -> None:
        mode, waiting = self._mode_shown(rule, "channel_mode")
        channels = frozenset() if _turned_around(rule, "channel_mode", mode) else rule.channels
        listed = summarize_channels(
            self.guild, channels, self.viewer, limit=MAX_RULE_TARGETS, sep=", ", empty="none picked"
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"### {code_span(rule.keyword)}: channels\n**Counted:** {CHANNEL_MODES[mode]}{waiting}\n**Picked:** {listed}\n"
                "-# “Every channel” and “Only the channels picked” count the keyword even where the server counts nothing else, as long as tracking is on."
            )
        )
        container.add_item(
            self._mode_select(
                "Where it is counted", CHANNEL_MODES, mode, "channel_mode", rule, needs_list=("only", "exclude")
            )
        )
        if mode in ("only", "exclude"):
            picker = discord.ui.ChannelSelect(
                placeholder="Channels and categories",
                channel_types=PICKABLE_CHANNELS,
                min_values=0,
                max_values=25,
                default_values=[discord.Object(id=c) for c in sorted(channels)[:25]],
            )

            async def on_pick(interaction: discord.Interaction) -> None:
                picked = frozenset(self._selected_ids(interaction))
                await self._save_rule(interaction, replace(rule, channel_mode=mode, channels=picked))

            picker.callback = on_pick
            container.add_item(discord.ui.ActionRow(picker))

    def _keyword_people(self, container: discord.ui.Container, rule: KeywordRule) -> None:
        mode, waiting = self._mode_shown(rule, "people_mode")
        switching = _turned_around(rule, "people_mode", mode)
        shown_roles = frozenset() if switching else rule.roles
        shown_users = frozenset() if switching else rule.users
        container.add_item(
            discord.ui.TextDisplay(
                f"### {code_span(rule.keyword)}: people\n**Counts:** {PEOPLE_MODES[mode]}{waiting}\n**Roles:** {summarize_roles(self.guild, shown_roles)}\n**Members:** {len(shown_users)}\n"
                "-# Members the server ignores are never counted, whatever this says. Members a keyword leaves out stay left out if they ask WordCounter to delete their data; members it only counts are taken off its list."
            )
        )
        container.add_item(
            self._mode_select(
                "Whose messages count", PEOPLE_MODES, mode, "people_mode", rule, needs_list=("only", "ignore")
            )
        )
        if mode != "everyone":
            roles = discord.ui.RoleSelect(
                placeholder="Roles",
                min_values=0,
                max_values=25,
                default_values=[discord.Object(id=r) for r in sorted(shown_roles)[:25]],
            )
            users = discord.ui.UserSelect(
                placeholder="Members",
                min_values=0,
                max_values=25,
                default_values=[discord.Object(id=u) for u in sorted(shown_users)[:25]],
            )

            async def on_roles(interaction: discord.Interaction) -> None:
                await self._save_rule(
                    interaction,
                    replace(
                        rule, people_mode=mode, roles=frozenset(self._selected_ids(interaction)), users=shown_users
                    ),
                )

            async def on_users(interaction: discord.Interaction) -> None:
                await self._save_rule(
                    interaction,
                    replace(
                        rule, people_mode=mode, roles=shown_roles, users=frozenset(self._selected_ids(interaction))
                    ),
                )

            roles.callback, users.callback = on_roles, on_users
            container.add_item(discord.ui.ActionRow(roles))
            container.add_item(discord.ui.ActionRow(users))

    def _keyword_alerts(self, container: discord.ui.Container, rule: KeywordRule) -> None:
        where = f"<#{rule.alert_channel_id}>" if rule.alert_channel_id else "the channel it was said in"
        refused = ""
        if rule.alert_channel_id and rule.alert_mode != "off":
            channel = self.guild.get_channel_or_thread(rule.alert_channel_id)
            if not can_post_in(channel, self.guild.me):
                refused = f"\n**WordCounter can't post in {where}, so these alerts aren't sent.** Give it View Channel and Send Messages there, or pick another channel below."
        container.add_item(
            discord.ui.TextDisplay(
                f"### {code_span(rule.keyword)}: alerts\n**When said:** {ALERT_MODES[rule.alert_mode]}\n**Milestone every:** {rule.alert_step:,} · **Cooldown:** {rule.alert_cooldown:,}s\n"
                f"**Posts in:** {where} · **Reaction:** {rule.alert_reaction or 'none'}{refused}\n-# Alerts never ping anyone."
            )
        )
        container.add_item(
            self._mode_select("What happens when it's said", ALERT_MODES, rule.alert_mode, "alert_mode", rule)
        )
        channel = discord.ui.ChannelSelect(
            placeholder="Post alerts in (none = where it was said)",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.voice],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=rule.alert_channel_id)] if rule.alert_channel_id else [],
        )

        async def on_channel(interaction: discord.Interaction) -> None:
            picked = self._selected_ids(interaction)
            await self._save_rule(interaction, replace(rule, alert_channel_id=picked[0] if picked else 0))

        channel.callback = on_channel
        container.add_item(discord.ui.ActionRow(channel))

        async def open_details(interaction: discord.Interaction) -> None:
            await self.open_form(interaction, AlertModal(self, rule))

        container.add_item(
            discord.ui.ActionRow(
                make_button("Milestone, cooldown and reaction…", discord.ButtonStyle.primary, open_details)
            )
        )

    async def _save_rule(self, interaction: discord.Interaction, rule: KeywordRule) -> None:
        await acknowledge(interaction, "a press in /settings")
        # The rule as this menu last showed it, so only what was changed here is saved and a change made meanwhile on the website stays.
        problem = await self.bot.db.save_keyword_rule(self.guild.id, rule, base=self.rules.keyword(rule.keyword))
        if problem:
            await self.refresh_and_edit(interaction, status_banner=(problem, WARNING_COLOR))
            return
        await self.refresh_and_edit(
            interaction,
            waiting_mode=None,
            status_banner=(f"Saved how {code_span(rule.keyword)} is counted.", SUCCESS_COLOR),
        )

    async def _open_swear_jar(self, interaction: discord.Interaction) -> None:
        """Opens the swear jar's own settings in a new private message, as /swearjar settings does, leaving this menu where it is."""
        from cogs.swear_jar import JarSettingsView

        cog = self.bot.get_cog("SwearJar")
        if cog is None:
            await interaction.response.send_message(
                view=error_view("The swear jar isn't loaded right now. Try again in a minute."), ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        menu = JarSettingsView(cog, self.guild, interaction.user.id, viewer=interaction.user)
        await menu.load_state()
        menu.build_ui()
        menu.message = await interaction.followup.send(view=menu, ephemeral=True, wait=True)

    def rules_summary(self) -> str:
        """One line each for the overview: what's counted, keywords' special rules, replies."""
        settings = self.rules.settings
        off = [SETTING_BY_NAME[name].label for name in PAGE_SETTINGS["counted"] if not getattr(settings, name)]
        if not off:
            counted = "Everything"
        elif settings.counts_anything():
            counted = f"Everything but {', '.join(off)}"
        else:
            counted = "Only voice time" if settings.track_voice else "Nothing"
        special = sum(1 for rule in self.rules.keywords if _badges(rule))
        if settings.private_replies:
            replies = "Private everywhere"
        elif settings.command_channels:
            places = summarize_channels(self.guild, settings.command_channels, self.viewer, limit=3, sep=", ", empty="")
            replies = f"Public in {places}, private elsewhere"
        else:
            replies = "Public, anywhere"
        return f"**What's counted:** {counted}\n**Keyword rules:** {special} of {len(self.rules.keywords)} keyword(s) have their own\n**Replies:** {replies}"


_badges = rule_badges
