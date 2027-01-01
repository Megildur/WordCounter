"""The swear jar: members are fined for swearing in the channels it listens in, and pay it back with clean days.

on_message and on_message_edit look for swears with the server's word list (swear_filter.py), charge a fine in units and keep each member's balance, streak and the server's goal. A one-minute background loop saves message counts, credits finished clean days and moves the weekly Potty Mouth role. The /swearjar commands (wallet, top, goal, settings) and the Swear Jar message menu read the same data.

The data lives in the jar_* tables and the swears_users and swears_channels counts, all read and written through swear_store.py, and a server's settings and word matcher are cached for a short time. The cog sets acts_on_blacklisted, so a banned user's swearing is still removed in delete mode, but they are never fined, counted or saved.
"""

from __future__ import annotations
import asyncio
import contextlib
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Sequence
import discord
from discord import app_commands
from discord.ext import commands, tasks
from cogs.utils.components import (
    BRAND_COLOR,
    NEUTRAL_COLOR,
    SERVER_ONLY_MESSAGE,
    SUCCESS_COLOR,
    TEXT_BUDGET,
    WARNING_COLOR,
    Callback,
    ManagerModal,
    acknowledge,
    can_attach,
    can_post_in,
    channel_option_label,
    control_rows,
    create_v2_container,
    create_v2_view,
    error_view,
    explain_private,
    find_channel,
    fitting,
    make_button,
    manager_check_error,
    member_names,
    own_permissions,
    packed,
    posted_by_discord,
    private_followup,
    rank_prefix,
    reply_privately,
    safe_name,
    summarize_channels,
    toggle_button,
    you,
)
from cogs.utils.jar import (
    ACTIVE_DAY_MESSAGES,
    CLEAN_ROLE_STREAK,
    DAY_SECONDS,
    AMOUNT_LENGTH,
    BAD_GOAL,
    GOAL_LABEL_LIMIT,
    JAR_OFF_MESSAGE,
    NO_GOAL,
    POTTY_ROLE_MAX_HOLDERS,
    REPEAT_BONUS_EVERY,
    SAME_ROLE,
    SPAM_LIMIT,
    SPAM_MULTIPLIER,
    SPAM_NOTE,
    SPAM_PENALTY,
    SPAM_WINDOW,
    WORDS_FULL,
    WORDS_LENGTH,
    YOURS,
    WordEdit,
    can_announce,
    can_ping_everyone,
    credit_for,
    days_to_clear,
    default_counts,
    goal_channel_fits,
    goal_input,
    goal_percent,
    goal_problem,
    is_replaced,
    jar_checks,
    left_alone,
    listed_words,
    listens_in,
    money,
    moved_words,
    picked_changes,
    parse_amount,
    parse_prices,
    parse_tier,
    parse_tokens,
    parse_unit_cents,
    prices,
    removed_words,
    role_problem,
    same_roles,
    saved_role_problem,
    shown_word,
    staff_powers,
    tab_counts,
    tab_name,
    typed_name,
    unit_label,
    utc_day,
    week_index,
    week_start,
    word_changes,
    words_in_use,
)
from cogs.utils import background, blacklist, cards, member_lookup, resets, resilience
from cogs.utils.database import MAX_KEPT_GUILDS
from cogs.utils.lookup import own_place
from cogs.utils.menus import PAGE_SIZE, SectionMenu
from cogs.utils.rules import on_off
from cogs.utils.server_settings import (
    ANALYSIS_BUSY_MESSAGE,
    ANALYSIS_SAVED_MESSAGE,
    TRACKABLE_CHANNEL_TYPES,
    AnalysisState,
    analysis_running,
    parse_keywords,
)
from cogs.utils.swear_filter import (
    DEFAULT_KEYS,
    DEFAULT_LANGUAGE,
    MAX_FINED_PER_MESSAGE,
    WORD_LIMIT,
    SwearMatcher,
    fine_for,
    languages_for,
    matcher_for,
)
from cogs.utils.swear_store import DAY_HISTORY_DAYS, FINE_HISTORY_DAYS, ROLE_COLUMNS, DueJar
from cogs.utils.swear_words import LANGUAGE_COLUMNS, LANGUAGES, TIER_NAMES
from cogs.utils.resilience import DISCORD_REST_ERRORS
from cogs.utils.stored_data import Kind
from paginator import ButtonPaginator, TabbedPaginator

log = logging.getLogger(__name__)

JAR_EMOJI = "🫙"
SPAM_EMOJI = "🚫"
# How long the "message removed" notice stays up in delete mode.
NOTICE_SECONDS = 5
# Seconds a server's cached JarState is reused before it is rebuilt from the database.
STATE_TTL = 300.0
# How long unloading waits for the last day counts to be saved; part of main.py's shutdown budget. A save is a round trip or two once the database's flush lock is free, so a database that stopped answering reaches it, and so can a very slow one. The day counts are then lost and the log says how many.
UNLOAD_SAVE_SECONDS = 1.5
# Seconds between two runs of the upkeep loop, and of what a longer daily pass does in between (`_every_minute`).
MINUTE = 60.0
# Seconds between daily credit checks.
DAILY_INTERVAL = 600.0
# How long a server whose part of the daily pass fails by itself waits before its next try, doubled at each failure in a row up to the longest.
FIRST_DAILY_WAIT = 600.0
MAX_DAILY_WAIT = 21_600.0
# How many role changes in a row may fail because Discord can't be reached before the rest are left.
MAX_ROLE_FAILURES = 3
# The most (server, member, day) message counts kept in memory while they can't be saved (the database is down). Past it the oldest day's counts are dropped first, with a warning, so a long outage can't take the bot's memory.
MAX_DAY_COUNTS = 50_000
WORDS_PER_PAGE = 60
# About how many characters of words one page of a word list holds, which leaves room for its title and footer.
WORDS_PAGE_ROOM = 3000
# How many characters of the settings page one list takes: each of the three on the Words tab, each of the two on the Channels tab, and one in the notice at the top. Together with the text around them they stay under TEXT_BUDGET, so the page is never cut in the middle of them.
WORDS_ROOM = 600
EXCEPTIONS_ROOM = 1000
NOTICE_ROOM = 400
# Offload swear matching to a worker thread when a message is long enough to tie up the event loop.
OFFLOAD_LENGTH = 1000


async def _find_swears(matcher: SwearMatcher, text: str) -> list[int]:
    if len(text) > OFFLOAD_LENGTH:
        return await asyncio.to_thread(matcher.find, text)
    return matcher.find(text)


TOP_TABS = {"swears": "Swears", "debt": "Debt", "wallet": "Wallet", "streak": "Streak"}
TOP_DESCRIPTIONS = {
    "swears": "Who swears the most",
    "debt": "Who owes the jar the most",
    "wallet": "Who has saved up the most by not swearing",
    "streak": "Longest clean streaks right now",
}

SECTIONS = (
    ("overview", "Overview", "Turn the jar on or off and pick a mode"),
    ("fines", "Fines", "Money or tokens, and what each tier costs"),
    ("words", "Words", "Add, remove or move swear words"),
    ("channels", "Channels", "Where the jar listens"),
    ("roles", "Roles", "Potty Mouth and clean streak roles"),
    ("goal", "Goal", "What the jar is saving up for"),
    ("reset", "Resets", "Reset a member's jar or the whole jar"),
)
# The sections that have a button on the Overview.
SHORTCUTS = ("fines", "words", "channels", "goal")


@dataclass
class JarState:
    """A server's jar settings and what the listeners need to act on them, cached by SwearJar.state.

    `matcher` is None while the jar is off. `rules` maps channel ids to "include" or "exclude", `watched` and `ignored` come from the tracking settings, and `live_since` is a snowflake for when the jar was last turned on, to compare with message ids. `loaded_at` is a monotonic time.
    """

    settings: dict[str, Any]
    matcher: SwearMatcher | None = None
    rules: dict[int, str] = field(default_factory=dict)
    watched: set[int] = field(default_factory=set)
    ignored: set[int] = field(default_factory=set)
    live_since: int = 0
    loaded_at: float = field(default_factory=time.monotonic)


@dataclass(eq=False)
class MessageWork:
    """A message the jar is working on. `dropped` is set when its member's or server's data is reset or deleted meanwhile (`SwearJar.forget`), and nothing about it is counted or saved from then on."""

    guild_id: int
    user_id: int
    dropped: bool = False


@dataclass(eq=False)
class PayDay:
    """The server the daily pay is at, and who lost their streak since it began there: anyone fined, reset, deleted or banned meanwhile doesn't get the clean streak role the pay worked out for them. `dropped` is set when it's the whole server's data that went."""

    guild_id: int
    lost: set[int] = field(default_factory=set)
    dropped: bool = False

    def lost_by(self, user_id: int) -> bool:
        return self.dropped or user_id in self.lost


def role_mention(role_id: int | None, empty: str) -> str:
    return f"<@&{role_id}>" if role_id else empty


def safe_money(settings: dict[str, Any], units: int) -> str:
    """Formats a jar amount for Discord text with any masked links or markdown in custom token names escaped."""
    return safe_name(money(settings, units))


def past_its_record(message: discord.Message) -> bool:
    """Whether a message is so old that the record of its fine may be deleted (FINE_HISTORY_DAYS), so nobody can tell any more what it was fined."""
    return time.time() - message.created_at.timestamp() >= FINE_HISTORY_DAYS * DAY_SECONDS


def word_list(words: Sequence[str], limit: int = 25, room: int = TEXT_BUDGET) -> str:
    """The first `limit` words as typed, or as many of them as fit in `room` characters, then how many more there are."""
    shown = fitting([safe_name(word) for word in words[:limit]], room)
    more = len(words) - len(shown)
    return (", ".join(shown) + (f" and {more} more" if more else "")) or "None"


def wallet_fields(settings: dict[str, Any], data: dict[str, Any]) -> list[tuple[str, str]]:
    balance = data["balance"]
    fields = [
        ("Debt" if balance < 0 else "Wallet", f"**{safe_money(settings, abs(balance))}**"),
        ("Clean streak", f"{data['streak']:,} day(s) · best {data['best_streak']:,}"),
        ("Swears", f"{data['swears']:,} counted · {safe_money(settings, data['week_fines'])} fined this week"),
    ]
    if balance < 0:
        fields.append(("Paying it off", f"About {days_to_clear(-balance, data['streak'])} more clean active day(s)."))
    if data["spam_until"] > time.time():
        fields.append(("Spam penalty", f"Fines are doubled until <t:{int(data['spam_until'])}:t>. {SPAM_NOTE}"))
    return fields


def earning_footer(settings: dict[str, Any]) -> str:
    return f"A clean active day ({ACTIVE_DAY_MESSAGES}+ messages, no swears) pays back {safe_name(unit_label(settings))}. Streak bonuses at 7 and 30 days, then every {REPEAT_BONUS_EVERY} days."


class FormModal(ManagerModal):
    """A settings form built from (label, default, placeholder, max length) tuples, each cut to what Discord takes, because it refuses the whole form for one text that is too long. On submit it hands the stripped answers to `handler` in order. Fields that allow more than 200 characters become paragraph boxes."""

    def __init__(
        self,
        title: str,
        fields: Sequence[tuple[str, str, str, int]],
        handler: Callable[[discord.Interaction, list[str]], Awaitable[None]],
    ) -> None:
        super().__init__(title)
        self.inputs: list[discord.ui.TextInput] = []
        for label, default, placeholder, max_length in fields:
            item = discord.ui.TextInput(
                label=label[:45],
                default=default[:max_length] or None,
                placeholder=placeholder[:100] or None,
                max_length=max_length,
                style=discord.TextStyle.paragraph if max_length > 200 else discord.TextStyle.short,
            )
            self.add_item(item)
            self.inputs.append(item)
        self.handler = handler

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        await self.handler(interaction, [item.value.strip() for item in self.inputs])


class JarTopPaginator(TabbedPaginator):
    SHOWN = (*TabbedPaginator.SHOWN, "entry_count")
    tabs = TOP_TABS

    def __init__(self, bot: commands.Bot, guild: discord.Guild, author_id: int, settings: dict[str, Any]) -> None:
        super().__init__(author_id=author_id)
        self.denied_message = "Only the person who ran /swearjar top can use these buttons."
        self.bot = bot
        self.guild = guild
        self.settings = settings
        self.entry_count = 0

    async def read(self, tab: str) -> dict[str, Any]:
        rows, total = await self.bot.db.jar_leaderboard(self.guild.id, tab)
        return {
            "pages": [rows[i : i + 10] for i in range(0, len(rows), 10)] or [[]],
            "entry_count": total,
        }

    def _value(self, value: int) -> str:
        if self.active_tab == "swears":
            return f"{value:,} swear{'' if value == 1 else 's'}"
        if self.active_tab == "streak":
            return f"{value:,} day(s)"
        return safe_money(self.settings, value)

    async def format_page(self, chunk: list[tuple[int, int]]) -> discord.ui.Container:
        names = await member_names(self.bot, self.guild, [uid for uid, _ in chunk])
        lines = [
            f"{rank_prefix(rank)} **{names[uid]}** · {self._value(value)}{you(uid, self.author_id)}"
            for rank, (uid, value) in enumerate(chunk, start=self.current_page * 10 + 1)
        ]
        listed = sum(len(page) for page in self.pages)
        footer = f"{self.entry_count:,} member(s)"
        if listed < self.entry_count:
            footer += f", the first {listed:,} listed"
        if place := own_place((row for page in self.pages for row in page), self.author_id, chunk):
            footer += f" · {place}"
        return create_v2_container(
            title=f"Swear jar: {TOP_TABS[self.active_tab]}",
            description=f"{TOP_DESCRIPTIONS[self.active_tab]}\n\n" + ("\n".join(lines) or "Nobody here yet."),
            footer=footer,
            color=BRAND_COLOR,
        )


class JarSettingsView(SectionMenu):
    sections = SECTIONS
    title = "Swear jar settings"
    closed_hint = "Run /swearjar settings to open them again."

    def __init__(
        self, cog: SwearJar, guild: discord.Guild, author_id: int, *, viewer: discord.Member | None = None
    ) -> None:
        super().__init__(
            cog.bot,
            guild,
            author_id,
            denied_message="Only the person who opened these settings can use them.",
            viewer=viewer,
        )
        self.cog = cog
        self.settings: dict[str, Any] = {}
        self.overrides: list[tuple[str, int, bool]] = []
        self.rules: dict[int, str] = {}
        self.goal: dict[str, Any] | None = None
        # The channels the server tracks and ignores, with id 1 among the tracked ones for the whole server.
        self.watched: set[int] = set()
        self.ignored: set[int] = set()
        self.analysis = AnalysisState(running=False)
        # The name and amount typed for a goal, while the panel asks whether it may replace the running one.
        self.new_goal: tuple[str, int] | None = None
        # The first channel exception in the menu that removes them, and the first word in the one that puts default words back.
        self.exception_offset = 0
        self.removed_offset = 0
        self.reset_user_id: int | None = None

    async def load_state(self) -> None:
        bundle = await self.bot.db.jar_bundle(
            self.guild.id, include_goal=True, include_tracking=True, include_analysis=True
        )
        self.settings = bundle["settings"]
        self.overrides = bundle["overrides"]
        self.rules = bundle["rules"]
        self.goal = bundle["goal"]
        self.watched, self.ignored = bundle["watched"], bundle["ignored"]
        self.analysis = AnalysisState(analysis_running(self.bot, self.guild.id), bundle["analysis"])

    async def _saving(self, change: Awaitable[Any]) -> Any:
        """Waits for a change of what the listeners go by, and has them read it again straight away, also when it failed: one whose answer was lost may have been saved. The goal isn't part of that, and a reset drops the cached state itself (resets.py)."""
        try:
            return await change
        finally:
            self.cog.invalidate(self.guild.id)

    def description(self) -> str:
        return f"Fines for swearing in **{safe_name(self.guild.name)}**, paid back with clean streaks."

    def _money(self, units: int) -> str:
        return safe_money(self.settings, units)

    def _rule_ids(self, rule: str) -> list[int]:
        return sorted(cid for cid, value in self.rules.items() if value == rule)

    def _listens(self) -> str:
        """Where the jar listens before its own exceptions, by the server's tracking settings."""
        where = listens_in(self.watched, self.ignored, self.rules)
        if not self.watched:
            return f"{where}. Turn it on in `/settings`, or pick channels to listen in under Channels."
        return f"{where} (see `/settings`)."

    def _goal_line(self) -> str:
        goal = self.goal
        if goal is None:
            return "None"
        label = safe_name(goal["label"])
        if goal["completed_at"]:
            return f"{label}, reached <t:{int(goal['completed_at'])}:D>"
        return f"{label}: {self._money(goal['progress'])} of {self._money(goal['target'])}"

    def _populate_overview_tab(self, container: discord.ui.Container) -> None:
        s = self.settings
        mode = "Delete the message and fine it" if s["delete_mode"] else f"Fine it and react with {JAR_EMOJI}"
        fines = " · ".join(f"{TIER_NAMES[tier]} {self._money(price)}" for tier, price in prices(s).items())
        channels = self._listens()
        if self.rules:
            channels += f" {len(self.rules)} exception(s) under Channels."
        if s["skip_age_restricted"]:
            channels += " Age-restricted channels are skipped."
        me = self.guild.me
        cant_delete = me is not None and not me.guild_permissions.manage_messages
        if s["delete_mode"] and cant_delete:
            mode += ". WordCounter can't delete it now, because it doesn't have the Manage Messages permission"
        roles = f"Potty Mouth {role_mention(s['potty_role_id'], 'not set')} · Clean streak {role_mention(s['clean_role_id'], 'not set')}"
        container.add_item(
            discord.ui.TextDisplay(
                f"**Status:** {on_off(s['enabled'])}\n"
                f"**When someone swears:** {mode}\n"
                f"**Fines:** {fines}\n"
                f"**Channels:** {channels}\n"
                f"**Roles:** {roles}\n"
                f"**Goal:** {self._goal_line()}\n\n"
                f"-# {SPAM_NOTE}\n"
                "-# Run `/analyze_chat swears` to add past swears to the Swears leaderboard. Past swears aren't fined."
            )
        )
        if self.pending_confirmation == "turn_off":
            self._confirmation(
                container,
                "**Turn off the swear jar?**\nNothing is fined or paid back while it's off. Wallets, streaks and counts stay.",
                "Turn off",
                discord.ButtonStyle.danger,
                self._turn_off,
            )
            return
        container.add_item(
            discord.ui.ActionRow(
                make_button("Turn off", discord.ButtonStyle.danger, self._ask("turn_off"))
                if s["enabled"]
                else make_button("Turn on", discord.ButtonStyle.success, self._turn_on),
                make_button(
                    "Switch to react and fine" if s["delete_mode"] else "Switch to delete and fine",
                    discord.ButtonStyle.secondary,
                    self._toggle_delete_mode,
                ),
            )
        )
        if cant_delete and not s["delete_mode"]:
            container.add_item(
                discord.ui.TextDisplay(
                    "-# WordCounter needs the Manage Messages permission before it can delete messages."
                )
            )
        container.add_item(
            discord.ui.ActionRow(
                *(
                    make_button(label, discord.ButtonStyle.secondary, self._goto(section))
                    for section, label, _ in SECTIONS
                    if section in SHORTCUTS
                )
            )
        )

    def _populate_fines_tab(self, container: discord.ui.Container) -> None:
        s = self.settings
        if s["currency"] == "money":
            currency = f"Money, {self._money(1)} per unit"
        else:
            currency = f"Tokens called {safe_name(s['token_name'])} / {safe_name(s['token_plural'])}, {s['tokens_per_unit']:,} per unit"
        tiers = "\n".join(
            f"- **{TIER_NAMES[tier]}:** {price:,} unit(s) = {self._money(price)}" for tier, price in prices(s).items()
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"### Fines\n**Currency:** {currency}\n\n**What each swear costs:**\n{tiers}\n\n"
                f"-# A message is fined for at most its {MAX_FINED_PER_MESSAGE} priciest swears. A clean active day pays back 1 unit."
            )
        )
        currency_select = discord.ui.Select(
            placeholder="Show fines as",
            options=[
                discord.SelectOption(
                    label="Money", value="money", description="Like $0.25 per unit", default=s["currency"] == "money"
                ),
                discord.SelectOption(
                    label="Tokens",
                    value="tokens",
                    description="Your own server currency",
                    default=s["currency"] == "tokens",
                ),
            ],
        )
        currency_select.callback = self._on_currency
        container.add_item(discord.ui.ActionRow(currency_select))
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Set money value" if s["currency"] == "money" else "Set token names",
                    discord.ButtonStyle.primary,
                    self._open_currency_modal,
                ),
                make_button("Set tier prices", discord.ButtonStyle.primary, self._open_prices_modal),
            )
        )

    def _populate_words_tab(self, container: discord.ui.Container) -> None:
        gone_words = removed_words(self.overrides)
        removed = [f"{word}{self._off_note(key)}" for key, word, _ in gone_words]
        moved = [
            f"{shown_word(key)} → {TIER_NAMES[tier]}{self._off_note(key)}"
            for key, tier in moved_words(self.overrides).items()
        ]
        custom = [
            f"{shown_word(key)} ({TIER_NAMES[tier]})"
            for key, tier, gone in self.overrides
            if not gone and key not in DEFAULT_KEYS
        ]
        counts = default_counts()
        sizes = " and ".join(f"**{counts[code]}** {name}" for code, (name, _) in LANGUAGES.items())
        container.add_item(
            discord.ui.TextDisplay(
                f"### Words\nThe default list has {sizes} swear words and slurs in three tiers. Turn on the languages your server speaks: words in a language that's off aren't fined. Matching ignores case and accents, and catches leetspeak like `sh!t`, stretched letters and spacing like `f u c k`."
            )
        )
        for code, (name, _) in LANGUAGES.items():
            on = bool(self.settings.get(LANGUAGE_COLUMNS[code]))
            note = "" if on or code == "en" else "\n-# Off unless you turn it on"
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(f"**{name} swears:** {on_off(on)}{note}"),
                    accessory=toggle_button(on, self._toggle_language(code), key=f"language_{code}"),
                )
            )
        container.add_item(
            discord.ui.TextDisplay(
                f"The jar fines **{words_in_use(self.settings, tab_counts(self.overrides))}** words {'now' if self.settings['enabled'] else 'when it is on'}.\n"
                f"**Your words ({len(custom)}):** {word_list(custom, room=WORDS_ROOM)}\n"
                f"**Removed from the default list ({len(removed)}):** {word_list(removed, room=WORDS_ROOM)}\n"
                f"**Moved to another tier ({len(moved)}):** {word_list(moved, room=WORDS_ROOM)}"
            )
        )
        if self.pending_confirmation == "restore_words":
            self._confirmation(
                container,
                "**Restore the default list?**\nYour own words are deleted, and removed or moved words go back to normal.",
                "Restore defaults",
                discord.ButtonStyle.danger,
                self._restore_words,
            )
            return
        container.add_item(
            discord.ui.ActionRow(
                make_button("Add words", discord.ButtonStyle.success, self._open_words_modal("add")),
                make_button("Remove words", discord.ButtonStyle.secondary, self._open_words_modal("remove")),
                make_button("Change tier", discord.ButtonStyle.secondary, self._open_words_modal("tier")),
            )
        )
        if gone_words:
            start = self._page_start("removed_offset", len(gone_words))
            options = [
                discord.SelectOption(
                    label=word, value=key, description=f"{LANGUAGES[DEFAULT_LANGUAGE[key]][0]}, {tier_name}"
                )
                for key, word, tier_name in gone_words[start : start + PAGE_SIZE]
            ]
            back_select = discord.ui.Select(
                placeholder="Put default words back", options=options, max_values=len(options)
            )
            back_select.callback = self._put_back
            container.add_item(discord.ui.ActionRow(back_select))
        if pages := self._pager("removed_offset", len(gone_words), "words"):
            container.add_item(pages)
        views = [
            make_button(f"View {name} words", discord.ButtonStyle.primary, self._view_list(code))
            for code, (name, _) in LANGUAGES.items()
        ]
        views.append(make_button("View your words", discord.ButtonStyle.primary, self._view_list(YOURS)))
        views.append(
            make_button(
                "Restore defaults",
                discord.ButtonStyle.danger,
                self._ask("restore_words"),
                disabled=not self.overrides,
            )
        )
        for row in control_rows(views):
            container.add_item(row)

    def _off_note(self, key: str) -> str:
        """Says that a default word is of a language that's off, and so isn't fined whatever the list says about it."""
        code = DEFAULT_LANGUAGE[key]
        return "" if self.settings.get(LANGUAGE_COLUMNS[code]) else f" ({LANGUAGES[code][0]}, off)"

    def _populate_channels_tab(self, container: discord.ui.Container) -> None:
        includes, excludes = self._rule_ids("include"), self._rule_ids("exclude")

        def listed(ids: list[int]) -> str:
            return summarize_channels(
                self.guild, ids, self.viewer, limit=40, sep=", ", empty="None", room=EXCEPTIONS_ROOM
            )

        container.add_item(
            discord.ui.TextDisplay(
                f"### Channels\n{self._listens()} The exceptions below come first.\n\n"
                f"**Also listens in ({len(includes)}):** {listed(includes)}\n"
                f"**Never listens in ({len(excludes)}):** {listed(excludes)}\n"
                f"**Age-restricted channels:** {'skipped' if self.settings['skip_age_restricted'] else 'checked'}"
            )
        )
        if self.pending_confirmation == "clear_exceptions":
            self._confirmation(
                container,
                "**Clear all exceptions?**\nThe jar then listens only where WordCounter tracks messages.",
                "Clear all exceptions",
                discord.ButtonStyle.danger,
                self._clear_exceptions,
            )
            return
        channel_types = [*TRACKABLE_CHANNEL_TYPES, discord.ChannelType.category]
        include_select = discord.ui.ChannelSelect(
            placeholder="Also listen here, even if tracking skips it", channel_types=channel_types, max_values=10
        )
        include_select.callback = self._on_rule("include")
        exclude_select = discord.ui.ChannelSelect(
            placeholder="Never listen here", channel_types=channel_types, max_values=10
        )
        exclude_select.callback = self._on_rule("exclude")
        container.add_item(discord.ui.ActionRow(include_select))
        container.add_item(discord.ui.ActionRow(exclude_select))
        if self.rules:
            start = self._page_start("exception_offset", len(self.rules))
            options = [
                discord.SelectOption(
                    label=channel_option_label(self.guild, cid, self.viewer),
                    value=str(cid),
                    description="Also listens" if self.rules[cid] == "include" else "Never listens",
                )
                for cid in sorted(self.rules)[start : start + PAGE_SIZE]
            ]
            remove_select = discord.ui.Select(placeholder="Remove exceptions", options=options, max_values=len(options))
            remove_select.callback = self._on_rule(None)
            container.add_item(discord.ui.ActionRow(remove_select))
        if pages := self._pager("exception_offset", len(self.rules), "exceptions"):
            container.add_item(pages)
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Check age-restricted channels"
                    if self.settings["skip_age_restricted"]
                    else "Skip age-restricted channels",
                    discord.ButtonStyle.secondary,
                    self._toggle_age_restricted,
                ),
                make_button(
                    "Clear all exceptions",
                    discord.ButtonStyle.danger,
                    self._ask("clear_exceptions"),
                    disabled=not self.rules,
                ),
            )
        )

    def _populate_roles_tab(self, container: discord.ui.Container) -> None:
        s = self.settings
        # A role that was fine when it was picked can have been given a permission since, or be one WordCounter no longer gives out.
        problems = {
            column: f"{problem}\n" for column in ROLE_COLUMNS if (problem := saved_role_problem(self.guild, s, column))
        }
        me = self.guild.me
        needs = (
            "WordCounter needs Manage Roles"
            if problems or me is None or me.guild_permissions.manage_roles
            else "WordCounter doesn't have the Manage Roles permission, so it can't hand out any role yet"
        )
        container.add_item(
            discord.ui.TextDisplay(
                "### Roles\n"
                f"**Potty Mouth:** {role_mention(s['potty_role_id'], 'Not set')}\n{problems.get('potty_role_id', '')}"
                "-# Goes to the member fined the most each week. It moves every Monday (UTC).\n"
                f"**Clean streak:** {role_mention(s['clean_role_id'], 'Not set')}\n{problems.get('clean_role_id', '')}"
                f"-# Given at a {CLEAN_ROLE_STREAK}-day clean streak and taken away when they swear.\n\n"
                f"{needs}. The two roles have to be different ones, below both WordCounter's and your highest role and with no moderator permissions. Pinging everyone, muting in voice and seeing the audit log count as some, unless @everyone has them too."
            )
        )
        for name, column in (("Potty Mouth", "potty_role_id"), ("clean streak", "clean_role_id")):
            role = self.guild.get_role(s[column] or 0)
            select = discord.ui.RoleSelect(
                placeholder=f"Pick the {name} role",
                min_values=0,
                max_values=1,
                default_values=[discord.SelectDefaultValue(id=role.id, type=discord.SelectDefaultValueType.role)]
                if role
                else [],
            )
            select.callback = self._on_role(column)
            container.add_item(discord.ui.ActionRow(select))
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Clear Potty Mouth role",
                    discord.ButtonStyle.secondary,
                    self._clear_role("potty_role_id"),
                    disabled=not s["potty_role_id"],
                ),
                make_button(
                    "Clear clean streak role",
                    discord.ButtonStyle.secondary,
                    self._clear_role("clean_role_id"),
                    disabled=not s["clean_role_id"],
                ),
            )
        )

    def _populate_goal_tab(self, container: discord.ui.Container) -> None:
        goal = self.goal
        if goal is None or goal["completed_at"]:
            text = "### Goal\nNo goal right now. Set one, like **$50 for a movie night**, and the jar posts once when it's reached."
            if goal is not None:
                text += f"\n\n**Last goal:** {safe_name(goal['label'])}, reached <t:{int(goal['completed_at'])}:D>."
            container.add_item(discord.ui.TextDisplay(text))
            container.add_item(
                discord.ui.ActionRow(make_button("Set a goal", discord.ButtonStyle.success, self._open_goal_modal))
            )
            return
        percent = goal_percent(goal)
        channel = f"<#{goal['channel_id']}>" if goal["channel_id"] else "Nowhere yet. Pick a channel below."
        problem = goal_problem(self.guild, goal)
        container.add_item(
            discord.ui.TextDisplay(
                f"### Goal\n**Saving up for:** {safe_name(goal['label'])}\n"
                f"**Progress:** {self._money(goal['progress'])} of {self._money(goal['target'])} ({percent}%)\n"
                f"**Announced in:** {channel}\n{f'{problem}\n' if problem else ''}"
                f"**Pings @everyone:** {'Yes' if goal['ping'] else 'No'}\n\n"
                "-# Fines fill the jar. Paying debt back with clean days doesn't take money out of it. Changing the goal starts it from zero; its channel and ping can be changed without that."
            )
        )
        if self.pending_confirmation == "end_goal":
            self._confirmation(
                container,
                f"**End this goal?**\nThe {self._money(goal['progress'])} collected so far for {safe_name(goal['label'])} is gone.",
                "End goal",
                discord.ButtonStyle.danger,
                self._end_goal,
            )
            return
        if self.pending_confirmation == "replace_goal" and self.new_goal:
            label, target = self.new_goal
            self._confirmation(
                container,
                f"**Replace this goal?**\n{safe_name(label)}, for {self._money(target)}, starts from zero. The {self._money(goal['progress'])} collected so far for {safe_name(goal['label'])} is gone.",
                "Replace goal",
                discord.ButtonStyle.danger,
                self._replace_goal,
            )
            return
        channel_select = discord.ui.ChannelSelect(
            placeholder="Channel to announce it in",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            max_values=1,
            # Discord refuses a page whose select shows a channel that is gone.
            default_values=[
                discord.SelectDefaultValue(id=goal["channel_id"], type=discord.SelectDefaultValueType.channel)
            ]
            if goal["channel_id"] and self.guild.get_channel(goal["channel_id"])
            else [],
        )
        channel_select.callback = self._on_goal_channel
        container.add_item(discord.ui.ActionRow(channel_select))
        container.add_item(
            discord.ui.ActionRow(
                make_button("Change goal", discord.ButtonStyle.primary, self._open_goal_modal),
                make_button(
                    "Stop pinging @everyone" if goal["ping"] else "Ping @everyone",
                    discord.ButtonStyle.secondary,
                    self._toggle_goal_ping,
                ),
                make_button("End goal", discord.ButtonStyle.danger, self._ask("end_goal")),
            )
        )

    def _populate_reset_tab(self, container: discord.ui.Container) -> None:
        member = f"<@{self.reset_user_id}>" if self.reset_user_id else "Nobody picked"
        container.add_item(
            discord.ui.TextDisplay(
                f"### Resets\nResetting deletes swear counts, fines, wallets and streaks. Settings and words stay, and past swears aren't counted again after a reset. Resetting one member leaves the goal as it is, and resetting the whole jar starts a running goal from zero.\nA member whose jar is reset loses the clean streak role; after a reset of the whole jar everyone keeps it until they swear. The Potty Mouth role stays where it is until it moves on Monday (UTC).\n\n**Member:** {member}"
            )
        )
        if self.pending_confirmation == "reset_member":
            self._confirmation(
                container,
                f"**Reset <@{self.reset_user_id}>'s jar?**\nIt can't be undone.",
                "Reset member",
                discord.ButtonStyle.danger,
                self._reset(True),
            )
            return
        if self.pending_confirmation == "reset_all":
            self._confirmation(
                container,
                "**Reset the whole jar?**\nEvery member's swear counts, fines, wallet and streak are deleted, and a running goal starts again from zero. It can't be undone.",
                "Reset the whole jar",
                discord.ButtonStyle.danger,
                self._reset(False),
            )
            return
        # min_values=0 lets the admin take the pick off, which Discord only offers for one that is shown.
        user_select = discord.ui.UserSelect(
            placeholder="Pick a member",
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=self.reset_user_id)] if self.reset_user_id else [],
        )
        user_select.callback = self._on_reset_user
        container.add_item(discord.ui.ActionRow(user_select))
        # The reset itself asks again (resets.py), so this only saves a press that would be refused.
        refused = self.analysis.refuses_jar
        if refused:
            container.add_item(
                discord.ui.TextDisplay(ANALYSIS_BUSY_MESSAGE if self.analysis.running else ANALYSIS_SAVED_MESSAGE)
            )
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Reset this member",
                    discord.ButtonStyle.primary,
                    self._ask("reset_member"),
                    disabled=refused or self.reset_user_id is None,
                ),
                make_button(
                    "Reset the whole jar", discord.ButtonStyle.danger, self._ask("reset_all"), disabled=refused
                ),
            )
        )

    @staticmethod
    def _done(text: str, color: discord.Colour = SUCCESS_COLOR) -> dict[str, Any]:
        """What the next panel changes once something is done: the question that was open is gone, and the banner says `text`."""
        return {"pending_confirmation": None, "status_banner": (text, color)}

    def _ask(self, question: str) -> Callback:
        """`_prompt` for a question of this panel's. None of them says anything the panel doesn't show already."""
        return self._prompt(question, reload=False)

    async def _refuse(self, interaction: discord.Interaction, text: str) -> None:
        """Says why nothing was saved, or tried."""
        await self.refresh_and_edit(interaction, reload=False, **self._done(text, WARNING_COLOR))

    async def _turn_on(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        today = utc_day()
        await self._saving(self.bot.db.jar_set_enabled(self.guild.id, True, today, week_index(today)))
        await self.refresh_and_edit(interaction, **self._done("The swear jar is on. Swears are fined from now on."))

    async def _turn_off(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        await self._saving(self.bot.db.jar_set_enabled(self.guild.id, False, utc_day(), 0))
        await self.refresh_and_edit(interaction, **self._done("The swear jar is off.", WARNING_COLOR))

    async def _toggle_delete_mode(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        turning_on = not self.settings["delete_mode"]
        me = self.guild.me
        if turning_on and (me is None or not me.guild_permissions.manage_messages):
            await self._refuse(interaction, "WordCounter needs the Manage Messages permission to delete messages.")
            return
        await self._saving(self.bot.db.jar_update(self.guild.id, delete_mode=int(turning_on)))
        done = self._done(
            f"While the jar is on, swearing messages are deleted, with a notice that disappears after {NOTICE_SECONDS} seconds."
            if turning_on
            else f"While the jar is on, swearing messages stay up and get a {JAR_EMOJI} reaction."
        )
        await self.refresh_and_edit(interaction, **done)

    async def _on_currency(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        value = next(iter(interaction.data.get("values") or ()), None)
        if value not in ("money", "tokens"):
            await self.refresh_and_edit(interaction, reload=False, status_banner=None)
            return
        await self._saving(self.bot.db.jar_update(self.guild.id, currency=value))
        await self.refresh_and_edit(interaction, **self._done(f"Fines now show as {value}."))

    async def _open_currency_modal(self, interaction: discord.Interaction) -> None:
        s = self.settings
        mode = s["currency"]
        if mode == "money":
            fields = [("Value of one unit, in dollars", f"{s['unit_cents'] / 100:.2f}", "0.25", 10)]
        else:
            fields = [
                ("Token name, for one", s["token_name"], "Jar Dime", 30),
                ("Token name, for more than one", s["token_plural"], "Jar Dimes", 30),
                ("Tokens per unit", str(s["tokens_per_unit"]), "5", 6),
            ]
        await self.open_form(
            interaction,
            FormModal(
                "Fine currency",
                fields,
                lambda inter, values, expected=mode: self._save_currency(inter, values, expected),
            ),
        )

    async def _save_currency(self, interaction: discord.Interaction, values: list[str], mode: str) -> None:
        """Saves the form for the money value or the token names. Which of the two fines show as may have been changed since it was opened, so what it says is true of either."""
        if mode == "money":
            cents = parse_unit_cents(values[0]) if values else None
            if cents is None:
                await self._refuse(interaction, "Enter a value from 0.01 to 1000, like 0.25.")
                return
            fields = {"unit_cents": cents}
            said = f"Money value saved: ${cents / 100:,.2f} per unit."
        else:
            fields = parse_tokens(*values[:3]) if len(values) >= 3 else None
            if fields is None:
                await self._refuse(interaction, "Give both names and a whole number of tokens from 1 to 10000.")
                return
            said = f"Token names saved: {safe_name(fields['token_name'])} / {safe_name(fields['token_plural'])}, {fields['tokens_per_unit']:,} per unit."
        await self._saving(self.bot.db.jar_update(self.guild.id, **fields))
        await self.refresh_and_edit(interaction, **self._done(said))

    async def _open_prices_modal(self, interaction: discord.Interaction) -> None:
        fields = [(f"{TIER_NAMES[tier]} (units)", str(price), "", 6) for tier, price in prices(self.settings).items()]
        await self.open_form(interaction, FormModal("Tier prices", fields, self._save_prices))

    async def _save_prices(self, interaction: discord.Interaction, values: list[str]) -> None:
        new_prices = parse_prices(values)
        if new_prices is None:
            await self._refuse(interaction, "Each price has to be a whole number of units from 1 to 1000.")
            return
        # Only what was changed in the form, so a price somebody else set since it was opened stays.
        changed = {column: price for column, price in new_prices.items() if price != self.settings[column]}
        await self._saving(self.bot.db.jar_update(self.guild.id, **changed))
        await self.refresh_and_edit(interaction, **self._done("Tier prices saved."))

    def _open_words_modal(self, action: str) -> Callback:
        titles = {"add": "Add swear words", "remove": "Remove swear words", "tier": "Change tier"}

        async def callback(interaction: discord.Interaction) -> None:
            fields = [
                ("Words, separated by commas", "", "pog, yeet, end a word with * to match its endings", WORDS_LENGTH)
            ]
            if action != "remove":
                fields.append(("Tier: 1 mild, 2 explicit, 3 slurs and custom", "3" if action == "add" else "", "3", 10))
            await self.open_form(interaction, FormModal(titles[action], fields, self._words_handler(action)))

        return callback

    def _words_handler(self, action: str) -> Callable[[discord.Interaction, list[str]], Awaitable[None]]:
        async def handler(interaction: discord.Interaction, values: list[str]) -> None:
            tier = parse_tier(values[1]) if action != "remove" else None
            if action != "remove" and tier is None:
                await self._refuse(interaction, "The tier has to be 1, 2 or 3.")
                return
            words = parse_keywords(values[0])
            if not words:
                await self._refuse(interaction, "Nothing changed, because no word was typed.")
                return
            await self.refresh_and_edit(interaction, **await self._apply_words(action, words, tier))

        return handler

    async def _apply_words(self, action: str, words: list[str], tier: int | None) -> dict[str, Any]:
        """Saves what was typed in one of the word forms over the list the server has by then, and returns what the next panel says about it (`_done`)."""
        edit = await self._saving(
            self.bot.db.jar_edit_words(
                self.guild.id,
                lambda overrides, settings: word_changes(action, words, tier, overrides, languages_for(settings)),
            )
        )
        return self._words_done(edit, tier, "not a word the jar can match" if action == "add" else "not on the list")

    async def _put_back(self, interaction: discord.Interaction) -> None:
        """Puts the picked default words back at their own tiers."""
        await acknowledge(interaction, "a press in the swear jar settings")
        keys = [key for key in interaction.data.get("values") or () if key in DEFAULT_KEYS]
        if not keys:
            await self._refuse(interaction, "Nothing changed, because no word was picked.")
            return
        edit = await self._saving(
            self.bot.db.jar_edit_words(
                self.guild.id, lambda overrides, settings: picked_changes("back", keys, None, overrides)
            )
        )
        edit = edit._replace(skipped=[shown_word(key) for key in edit.skipped])
        await self.refresh_and_edit(interaction, **self._words_done(edit, None, "on the list already"))

    def _words_done(self, edit: WordEdit, tier: int | None, reason: str) -> dict[str, Any]:
        """What the next panel says about an edit of the word list. `reason` is why words of it were skipped. Words that are put back have no `tier`: each goes to its own."""
        if edit.full:
            return self._done(WORDS_FULL, WARNING_COLOR)
        said = []
        if edit.added:
            count = len(edit.added)
            said.append(f"Put {count} word(s) back." if tier is None else f"Added {count} word(s).")
        if edit.removed:
            said.append(f"Removed {len(edit.removed)} word(s).")
        if edit.moved:
            said.append(f"Moved {len(edit.moved)} word(s) to {TIER_NAMES[tier]}.")
        changed = bool(said)
        if not changed:
            said.append("Nothing changed." if edit.skipped else "Nothing changed, because the list says so already.")
        if edit.skipped:
            # What was typed can be one long word.
            skipped = [f"{word[:WORD_LIMIT]}…" if len(word) > WORD_LIMIT else word for word in edit.skipped]
            said.append(f"Skipped ({reason}): {word_list(skipped, 10, NOTICE_ROOM)}")
        return self._done(" ".join(said), SUCCESS_COLOR if changed else WARNING_COLOR)

    async def _restore_words(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        await self._saving(self.bot.db.jar_reset_words(self.guild.id))
        await self.refresh_and_edit(interaction, **self._done("The default word list is back."))

    def _toggle_language(self, code: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in the swear jar settings")
            column = LANGUAGE_COLUMNS[code]
            turning_on = not self.settings.get(column)
            name = LANGUAGES[code][0]
            changed = await self._saving(self.bot.db.jar_set_language(self.guild.id, column, turning_on))
            if not changed:
                done = self._done(
                    f"Keep at least one language on. Turn the other one on before turning {name} off.", WARNING_COLOR
                )
            else:
                done = self._done(
                    f"{name} swears are fined while the jar is on."
                    if turning_on
                    else f"{name} swears aren't fined any more."
                )
            await self.refresh_and_edit(interaction, **done)

        return callback

    def _view_list(self, tab: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            name = tab_name(tab)
            off = tab in LANGUAGE_COLUMNS and not self.settings.get(LANGUAGE_COLUMNS[tab])
            pages = []
            for tier, words in listed_words(self.overrides, tab).items():
                shown = (safe_name(f"{word} ({note})" if note else word) for _, word, note in words)
                for chunk in packed(shown, WORDS_PER_PAGE, WORDS_PAGE_ROOM):
                    footer = f"{len(words)} word(s) in this tier · a * at the end means endings count too"
                    if tab != YOURS:
                        footer += ", and a default word between stars also counts inside longer words"
                    if off:
                        footer = f"{name} is off, so these aren't fined · " + footer
                    pages.append(
                        create_v2_container(
                            title=f"{name}, {TIER_NAMES[tier]}: {self._money(prices(self.settings)[tier])} each",
                            description=", ".join(chunk) or "No words in this tier.",
                            footer=footer,
                            color=NEUTRAL_COLOR if off else BRAND_COLOR,
                        )
                    )
            await ButtonPaginator(pages, author_id=interaction.user.id).start(interaction, ephemeral=True)

        return callback

    def _on_rule(self, rule: str | None) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in the swear jar settings")
            picked = self._selected_ids(interaction)
            # A channel can be deleted while it is being picked. An exception for one that is gone can still be removed.
            ids = [cid for cid in picked if rule is None or self.guild.get_channel(cid) is not None]
            gone = f"{len(picked) - len(ids)} channel(s) couldn't be used, because they don't exist any more."
            if not ids:
                await self._refuse(interaction, gone if picked else "Nothing changed, because no channel was picked.")
                return
            await self._saving(self.bot.db.jar_set_channel_rule(self.guild.id, ids, rule))
            listed = summarize_channels(
                self.guild, ids, interaction.user, limit=PAGE_SIZE, sep=", ", empty="", room=NOTICE_ROOM
            )
            said = {
                "include": f"Also listening in {listed}.",
                "exclude": f"Never listening in {listed}.",
                None: f"Removed exceptions for {listed}.",
            }[rule]
            await self.refresh_and_edit(interaction, **self._done(said if ids == picked else f"{said} {gone}"))

        return callback

    async def _clear_exceptions(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        await self._saving(self.bot.db.jar_clear_channel_rules(self.guild.id))
        await self.refresh_and_edit(interaction, **self._done("Cleared all channel exceptions."))

    async def _toggle_age_restricted(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        skip = not self.settings["skip_age_restricted"]
        await self._saving(self.bot.db.jar_update(self.guild.id, skip_age_restricted=int(skip)))
        done = self._done(
            "Age-restricted channels are skipped." if skip else "Age-restricted channels are checked too."
        )
        await self.refresh_and_edit(interaction, **done)

    def _on_role(self, column: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in the swear jar settings")
            ids = self._selected_ids(interaction)
            role = self.guild.get_role(ids[0]) if ids else None
            if ids and (
                problem := role_problem(self.guild, role, interaction.user, single_holder=(column == "potty_role_id"))
            ):
                await self._refuse(interaction, problem)
                return
            await self.refresh_and_edit(interaction, **await self._save_role(column, role))

        return callback

    def _clear_role(self, column: str) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in the swear jar settings")
            await self.refresh_and_edit(interaction, **await self._save_role(column, None))

        return callback

    async def _save_role(self, column: str, role: discord.Role | None) -> dict[str, Any]:
        """Saves a role the jar hands out, or that there is none, and returns what the next panel says about it (`_done`)."""
        saved = await self._saving(self.bot.db.jar_set_roles(self.guild.id, **{column: role.id if role else None}))
        if saved is None:
            return self._done(SAME_ROLE, WARNING_COLOR)
        text = f"{role.mention} saved." if role else "Role cleared."
        # The jar takes back only the role it hands out now.
        before = self.guild.get_role(saved[column] or 0)
        if before is not None and before != role:
            text += f" Members who have {before.mention} keep it until somebody takes it from them."
        return self._done(text)

    async def _open_goal_modal(self, interaction: discord.Interaction) -> None:
        goal = self.goal if self.goal and not self.goal["completed_at"] else None
        fields = [
            ("What the jar is saving up for", goal["label"] if goal else "", "Movie night", GOAL_LABEL_LIMIT),
            (
                "Amount to reach",
                goal_input(self.settings, goal) if goal else "",
                "50" if self.settings["currency"] == "money" else "500",
                AMOUNT_LENGTH,
            ),
        ]
        await self.open_form(interaction, FormModal("Swear jar goal", fields, self._save_goal))

    def _default_goal_channel_id(self, channel: Any) -> int | None:
        """Returns an announcement text channel ID for `channel` (or its parent text channel when invoked in a thread) if the bot can view and send there."""
        candidate = channel.parent if isinstance(channel, discord.Thread) else channel
        return candidate.id if can_announce(self.guild, candidate) else None

    async def _save_goal(self, interaction: discord.Interaction, values: list[str]) -> None:
        """Sets the goal typed in the form, or asks first when the running one has collected something."""
        label = typed_name(values[0], GOAL_LABEL_LIMIT)
        if not label or parse_amount(self.settings, values[1]) is None:
            await self._refuse(interaction, BAD_GOAL)
            return
        # Read now, because what this panel loaded can be out of date by the time its form is sent. The amount is worth what a unit is worth by then.
        bundle = await self.bot.db.jar_bundle(self.guild.id, include_goal=True)
        settings, goal = bundle["settings"], bundle["goal"]
        target = parse_amount(settings, values[1])
        if settings["currency"] != self.settings["currency"] or target is None:
            await self._currency_changed(interaction)
        elif is_replaced(goal):
            await self._ask_to_replace(interaction, label, target)
        else:
            await self._set_goal(interaction, settings, goal, label, target)

    async def _currency_changed(self, interaction: discord.Interaction) -> None:
        """Says that an amount typed or agreed to isn't worth the same any more, so no goal was set with it."""
        done = self._done("The jar's currency changed meanwhile, so no goal was set. Set it again.", WARNING_COLOR)
        await self.refresh_and_edit(interaction, new_goal=None, **done)

    async def _replace_goal(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        bundle = await self.bot.db.jar_bundle(self.guild.id, include_goal=True)
        settings, goal = bundle["settings"], bundle["goal"]
        label, target = self.new_goal
        if safe_money(settings, target) != self._money(target):
            await self._currency_changed(interaction)
        elif is_replaced(goal) and not (self.goal and self.goal["started_at"] == goal["started_at"]):
            # The yes was to replacing another goal than the one that runs by now, so the question is asked about this one.
            await self._ask_to_replace(interaction, label, target)
        else:
            await self._set_goal(interaction, settings, goal, label, target)

    async def _ask_to_replace(self, interaction: discord.Interaction, label: str, target: int) -> None:
        await self.refresh_and_edit(
            interaction, new_goal=(label, target), pending_confirmation="replace_goal", status_banner=None
        )

    async def _set_goal(
        self,
        interaction: discord.Interaction,
        settings: dict[str, Any],
        goal: dict[str, Any] | None,
        label: str,
        target: int,
    ) -> None:
        """Saves a goal in place of `goal`, the one the server has, whose jar has these `settings`. It starts from zero, even when an admin only changes one that is running, and keeps the channel and the ping of a running one as long as WordCounter can still use them. Any other goal is announced in the channel the settings are open in, or in its parent when that is a thread."""
        current = goal if goal and not goal["completed_at"] else None
        channel_id, ping = (current["channel_id"], bool(current["ping"])) if current else (None, False)
        said = [f"Goal set: {safe_name(label)}, {safe_money(settings, target)}."]
        loaded = self.guild.me is not None
        if channel_id and loaded and not can_announce(self.guild, self.guild.get_channel(channel_id)):
            channel_id = None
            said.append("WordCounter can't post in the channel it had any more.")
        channel_id = channel_id or self._default_goal_channel_id(interaction.channel)
        said.append(
            f"It's announced in <#{channel_id}>." if channel_id else "Pick a text channel below for its announcement."
        )
        if ping and loaded and not can_ping_everyone(self.guild, self.guild.get_channel(channel_id or 0)):
            ping = False
            said.append(
                "It won't ping @everyone, because WordCounter doesn't have the Mention Everyone permission there."
            )
        over = goal["started_at"] if is_replaced(goal) else None
        if await self.bot.db.jar_set_goal(self.guild.id, label, target, channel_id, ping, over=over):
            await self.refresh_and_edit(interaction, new_goal=None, **self._done(" ".join(said)))
        else:
            # A goal nobody was asked about has collected something since `goal` was read.
            await self._ask_to_replace(interaction, label, target)

    async def _on_goal_channel(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        ids = self._selected_ids(interaction)
        channel = self.guild.get_channel(ids[0]) if ids else None
        goal = await self.bot.db.jar_goal(self.guild.id)
        if goal is None or goal["completed_at"]:
            done = self._done(NO_GOAL, WARNING_COLOR)
        elif not goal_channel_fits(self.guild, interaction.user, goal, channel):
            done = self._done(
                "That channel can't be used. Pick a text channel that you can see and WordCounter can send messages in.",
                WARNING_COLOR,
            )
        elif goal["ping"] and not can_ping_everyone(self.guild, channel):
            done = self._done(
                f"This goal pings @everyone, and WordCounter doesn't have the Mention Everyone permission in {channel.mention}. Give it that permission, or turn the ping off first.",
                WARNING_COLOR,
            )
        elif not await self.bot.db.jar_update_goal(self.guild.id, goal["started_at"], channel_id=channel.id):
            done = self._done(NO_GOAL, WARNING_COLOR)
        # The channel the goal has already can be picked again when WordCounter can't post in it.
        elif problem := goal_problem(self.guild, {**goal, "channel_id": channel.id}):
            done = self._done(problem, WARNING_COLOR)
        else:
            done = self._done(f"The goal is announced in {channel.mention}.")
        await self.refresh_and_edit(interaction, **done)

    async def _toggle_goal_ping(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        # What was asked for is what the button said, and where it would ping is where the goal is announced by now.
        ping = not (self.goal and self.goal["ping"])
        goal = await self.bot.db.jar_goal(self.guild.id) if ping else None
        channel = self.guild.get_channel(goal["channel_id"]) if goal and goal["channel_id"] else None
        if ping and not can_ping_everyone(self.guild, channel):
            done = self._done("WordCounter needs the Mention Everyone permission to ping @everyone.", WARNING_COLOR)
        elif not await self.bot.db.jar_update_goal(self.guild.id, goal["started_at"] if goal else None, ping=ping):
            done = self._done(NO_GOAL, WARNING_COLOR)
        else:
            done = self._done("The announcement pings @everyone." if ping else "The announcement won't ping anyone.")
        await self.refresh_and_edit(interaction, **done)

    async def _end_goal(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press in the swear jar settings")
        if self.goal and await self.bot.db.jar_end_goal(self.guild.id, self.goal["started_at"]):
            await self.refresh_and_edit(interaction, **self._done("Goal ended.", WARNING_COLOR))
            return
        goal = await self.bot.db.jar_goal(self.guild.id)
        if goal and not goal["completed_at"]:
            # The yes was to ending another goal than the one that runs by now, so the question is asked about this one.
            await self.refresh_and_edit(interaction, pending_confirmation="end_goal", status_banner=None)
        else:
            await self.refresh_and_edit(interaction, **self._done(NO_GOAL, WARNING_COLOR))

    async def _on_reset_user(self, interaction: discord.Interaction) -> None:
        ids = self._selected_ids(interaction)
        # Discord sends what was picked with the press, so this also knows a bot that has left.
        users = interaction.data.get("resolved", {}).get("users", {})
        if ids and users.get(str(ids[0]), {}).get("bot"):
            picked, banner = None, ("Bots are never fined, so they have no jar to reset.", WARNING_COLOR)
        else:
            picked, banner = ids[0] if ids else None, None
        await self.refresh_and_edit(interaction, reload=False, reset_user_id=picked, status_banner=banner)

    def _reset(self, member_only: bool) -> Callback:
        async def callback(interaction: discord.Interaction) -> None:
            await acknowledge(interaction, "a press in the swear jar settings")
            uid = self.reset_user_id
            result = f"<@{uid}>'s jar was reset." if member_only else "The whole jar was reset."
            if not member_only:
                refused = await resets.reset_jar_all(self.bot, self.guild.id)
            elif uid is None:
                # The pick can be cleared just before its question is asked, and no member must never come to mean everyone.
                refused = "Pick a member first."
            else:
                refused = await resets.reset_jar_member(self.bot, self.guild.id, uid)
            # A refused reset keeps the pick, so it can be tried again.
            done = self._done(refused, WARNING_COLOR) if refused else {**self._done(result), "reset_user_id": None}
            await self.refresh_and_edit(interaction, **done)

        return callback


class SwearJar(commands.Cog):
    jar = app_commands.Group(name="swearjar", description="Fines for swearing, paid back with clean streaks")
    # Lets this cog keep getting a banned user's events (see blacklist.py). In delete mode it removes their swearing, and it never fines, counts or saves them.
    acts_on_blacklisted = True

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # At most MAX_KEPT_GUILDS servers, the ones read longest ago first.
        self.states: dict[int, JarState] = {}
        # A state being built, per server: every message that arrives meanwhile waits for it instead of building its own (`state`).
        self._building: dict[int, asyncio.Future[JarState]] = {}
        # Times of each member's recent fined messages, for the spam rule. In memory only.
        self.recent: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        # When each member's doubled fines end. In memory only, so a restart clears it: the spam rule reads this, and jar_members.spam_until is a copy for the wallet display.
        self.spam_until: dict[tuple[int, int], float] = {}
        # The messages being worked on right now, so a reset or deletion reaches one that already passed every check and waits for the database.
        self._working: set[MessageWork] = set()
        # Messages per (guild, user, UTC day) that aren't saved yet. upkeep writes them to jar_days every minute, so counting a message doesn't touch the database.
        self.day_counts: dict[tuple[int, int, int], int] = defaultdict(int)
        # The day counts being saved right now, which a reset or deletion takes its counts out of as well (`_flush_days`).
        self._saving: dict[tuple[int, int, int], int] = {}
        # The oldest day in `day_counts`, looked up once it's full and kept while no new count is added.
        self._oldest_day: int | None = None
        # When the daily pass last finished (time.monotonic()); -inf, so the first upkeep runs it.
        self.last_daily = float("-inf")
        # When `_every_minute` last finished (time.monotonic()).
        self._minute_done = float("-inf")
        self._pruned_day = 0
        # Servers an earlier daily pass ended at (the keys, the latest at the end), which the next one takes last.
        self._daily_last: dict[int, None] = {}
        # Servers whose own part of the daily pass failed for a reason that isn't an outage, and when each is tried again.
        self._daily_waits = resilience.GuildBackoff(FIRST_DAILY_WAIT, MAX_DAILY_WAIT)
        # The server the daily pass is paying right now.
        self._payday: PayDay | None = None
        # (guild_id, user_id, role_id) of the roles given since the daily pass began, because a member's own `roles` show a new one only once Discord's event has come.
        self._given: set[tuple[int, int, int]] = set()
        # The Swear Jar message menu, which cog_load adds to the command tree and cog_unload removes again.
        self.fine_menu = app_commands.ContextMenu(
            name="Swear Jar",
            callback=self.message_fine,
            extras={
                "details": "Right-click a message, then Apps > Swear Jar, to see what it was fined and for how many swears.",
            },
        )

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.fine_menu)
        self.upkeep.start()

    async def cog_unload(self) -> None:
        # Waited for: a flush that is cancelled in the middle of its write puts its counts back, and that has to happen before the last flush below takes them.
        await background.cancel_loop(self.upkeep)
        self.bot.tree.remove_command(self.fine_menu.name, type=self.fine_menu.type)
        try:
            await background.save_within(self._flush_days(), "day counts", UNLOAD_SAVE_SECONDS)
        except Exception as error:
            log.error(
                "The swear jar's last day counts (%s) couldn't be saved on unload and may be lost: %s",
                f"{len(self.day_counts):,}",
                f"not done in {UNLOAD_SAVE_SECONDS:.1f} s" if isinstance(error, TimeoutError) else type(error).__name__,
                exc_info=None if isinstance(error, TimeoutError) else error,
            )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        self._leave({guild.id})

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # A new gateway session says nothing about the servers that removed WordCounter while it was away: they are only missing from its list.
        here = {guild.id for guild in self.bot.guilds}
        kept = {*self.states, *self._building, *self._daily_last, *self._daily_waits.waits}
        kept.update(guild_id for store in (self.recent, self.spam_until) for guild_id, _ in store)
        self._leave(kept - here)

    def _leave(self, guild_ids: Collection[int]) -> None:
        """Drops what is held in memory for servers WordCounter is no longer in. Their unsaved day counts still go in with the next flush."""
        if not guild_ids:
            return
        for guild_id in guild_ids:
            self.invalidate(guild_id)
            self._daily_last.pop(guild_id, None)
        for store in (self.recent, self.spam_until):
            for key in [key for key in store if key[0] in guild_ids]:
                del store[key]

    def invalidate(self, guild_id: int) -> None:
        """Drops a server's cached state so the next message rebuilds it from the database, and has a daily pass that keeps failing there tried again. Called after settings change, including from the dashboard."""
        self.states.pop(guild_id, None)
        self._daily_waits.clear(guild_id)
        # A build that began before the change mustn't be kept or shared: the next message starts a new one.
        self._building.pop(guild_id, None)

    def forget(self, target_id: int) -> None:
        """Drops everything held in memory for a user or server id: its cached state, spam tracking and unsaved day counts. The whole-jar and whole-server resets (resets.py) and the data deletions (through `forget_target`) call it before their delete and again after: a save reads its counts once it has the database's flush lock, which the delete takes too, so one that gets it after the delete finds the ID's counts gone, and the delete removes what an earlier one wrote. The second call drops counts that came in while the delete waited. A caller that only forgot after its delete would let a save that got the lock right after it write the counts back."""
        self.invalidate(target_id)
        for work in self._working:
            if target_id in (work.guild_id, work.user_id):
                work.dropped = True
        if self._payday is not None:
            self._payday.lost.add(target_id)
            self._payday.dropped |= self._payday.guild_id == target_id
        self._given = {given for given in self._given if target_id not in given[:2]}
        for store in (self.recent, self.spam_until):
            for key in [key for key in store if target_id in key]:
                del store[key]
        for counts in (self.day_counts, self._saving):
            for key in [key for key in counts if target_id in key[:2]]:
                del counts[key]

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """`forget`, for a data deletion (`stored_data.delete`)."""
        self.forget(target_id)

    def forget_member(self, guild_id: int, user_id: int) -> None:
        """Drops unsaved spam tracking and day counts for one member in one server. A member's jar reset (resets.py) calls it before its delete and again after, for the same reason `forget` is called both sides of a delete."""
        pair = (guild_id, user_id)
        for work in self._working:
            if (work.guild_id, work.user_id) == pair:
                work.dropped = True
        self._lose_streak(guild_id, user_id)
        self.recent.pop(pair, None)
        self.spam_until.pop(pair, None)
        for counts in (self.day_counts, self._saving):
            for key in [key for key in counts if key[:2] == pair]:
                del counts[key]

    def _lose_streak(self, guild_id: int, user_id: int) -> None:
        """Tells a daily pay under way in the server that this member's streak is over."""
        if self._payday is not None and self._payday.guild_id == guild_id:
            self._payday.lost.add(user_id)

    async def take_clean_role(self, guild_id: int, user_id: int) -> None:
        """Takes the clean streak role from a member whose jar was reset (resets.py). The reset is done either way, so a failure is only logged."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        try:
            role_id = (await self.state(guild_id)).settings["clean_role_id"]
            member = await member_lookup.find_member(guild, user_id) if role_id else None
            if member is not None:
                await self._set_role(guild, role_id, remove=[member])
        except Exception as error:
            log.warning("Couldn't take the clean streak role after a jar reset in guild %s", guild_id, exc_info=error)

    async def state(self, guild_id: int) -> JarState:
        """Returns the server's JarState, reused for STATE_TTL seconds and built once for every message that asks while it is built. With the jar off the state has no matcher, which tells the listeners to stop early. While the database can't be reached, the expired state is used instead (resilience.kept_while_down), so swears are still filtered and counted."""
        state = self.states.get(guild_id)
        if state is not None and time.monotonic() - state.loaded_at < STATE_TTL:
            return state
        return await resilience.kept_while_down(
            lambda: self._shared_build(guild_id), state, "a server's swear jar settings"
        )

    async def _shared_build(self, guild_id: int) -> JarState:
        """Builds the server's state once for everyone who asks while it is built."""
        building = self._building.get(guild_id)
        if building is None:
            building = asyncio.ensure_future(self._build_state(guild_id))
            self._building[guild_id] = building

            def done(
                finished: asyncio.Future[JarState],
                guild_id: int = guild_id,
                building: asyncio.Future[JarState] = building,
            ) -> None:
                if self._building.get(guild_id) is building:
                    del self._building[guild_id]
                # Fetched here so an error that every message stopped waiting for isn't reported as never retrieved.
                if not finished.cancelled():
                    finished.exception()

            building.add_done_callback(done)
        # A message that is cancelled doesn't cancel the build for the others.
        return await asyncio.shield(building)

    async def _build_state(self, guild_id: int) -> JarState:
        """Reads the server's state from the database. Run as the task `_shared_build` lists in `_building`."""
        bundle = await self.bot.db.jar_bundle(guild_id, include_tracking=True, include_coverage=True)
        settings = bundle["settings"]
        if not settings["enabled"]:
            state = JarState(settings)
        else:
            # live_since is the start of the open coverage period, which is when the jar was last turned on.
            live = [start for start, end in bundle["coverage"] if end is None]
            state = JarState(
                settings,
                # Building a matcher compiles regexes, so it runs in a thread to keep the event loop free. matcher_for caches the result.
                await asyncio.to_thread(matcher_for, tuple(bundle["overrides"]), languages_for(settings)),
                bundle["rules"],
                bundle["watched"],
                bundle["ignored"],
                min(live) if live else 0,
            )
        # Kept only while this very build is still the one listed: `invalidate` takes it off the list when the settings change, also before it took its first step. It is still the answer for the messages that waited.
        if self._building.get(guild_id) is asyncio.current_task():
            # The newest goes to the end, so the ones past the limit are those read longest ago.
            self.states.pop(guild_id, None)
            self.states[guild_id] = state
            while len(self.states) > MAX_KEPT_GUILDS:
                del self.states[next(iter(self.states))]
        return state

    def _checks(self, guild: discord.Guild, channel: Any, state: JarState) -> tuple[bool, int]:
        return jar_checks(
            guild, channel, state.watched, state.ignored, state.rules, bool(state.settings["skip_age_restricted"])
        )

    @contextlib.contextmanager
    def _working_on(self, message: discord.Message) -> Iterator[MessageWork]:
        """Lists the message in `_working` for as long as the block runs."""
        work = MessageWork(message.guild.id, message.author.id)
        self._working.add(work)
        try:
            yield work
        finally:
            self._working.discard(work)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or posted_by_discord(message):
            return
        with self._working_on(message) as work:
            await self._handle_message(message, work)

    async def _handle_message(self, message: discord.Message, work: MessageWork) -> None:
        state = await self.state(message.guild.id)
        if state.matcher is None or not await find_channel(message):
            return
        allowed, channel_id = self._checks(message.guild, message.channel, state)
        # Banned users are dropped here, after the channel check, so only their swearing where the jar listens is removed.
        if not allowed or await self._banned(message, state):
            return
        # Every message that gets this far counts toward the member's active day, whether or not it is fined.
        if not work.dropped:
            self._count_day((message.guild.id, message.author.id, utc_day(message.created_at.timestamp())))
        tiers = await _find_swears(state.matcher, message.content)
        if tiers:
            # The day the message was sent, which its count above went to as well, also when midnight passed since.
            await self._fine(message, channel_id, state, tiers, work, utc_day(message.created_at.timestamp()))

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        # discord.py only sends this event for messages it still has cached, so edits to older messages aren't fined.
        if after.guild is None or after.author.bot or posted_by_discord(after) or before.content == after.content:
            return
        # Without the record of what it was fined, an edit would be charged for the whole message again.
        if past_its_record(after):
            return
        with self._working_on(after) as work:
            await self._handle_edit(after, work)

    async def _handle_edit(self, after: discord.Message, work: MessageWork) -> None:
        state = await self.state(after.guild.id)
        # Edits to messages from before the jar was last turned on are skipped, so past messages can't be fined.
        if state.matcher is None or after.id < state.live_since or not await find_channel(after):
            return
        allowed, channel_id = self._checks(after.guild, after.channel, state)
        if not allowed or await self._banned(after, state):
            return
        tiers = await _find_swears(state.matcher, after.content)
        if tiers:
            # A swear edited in counts on the day of the edit, not on the message's own, which may be paid already.
            await self._fine(after, channel_id, state, tiers, work, utc_day(time.time()))

    def _spam_rule(self, key: tuple[int, int], now: float) -> tuple[bool, float]:
        """Returns whether a fine at `now` is doubled and when the member's penalty ends (0 for none), without changing anything. More than SPAM_LIMIT fines within SPAM_WINDOW seconds, this one included, starts a penalty of SPAM_PENALTY seconds, and the message that trips it is already doubled."""
        recent = sum(now - at <= SPAM_WINDOW for at in self.recent.get(key, ()))
        until = now + SPAM_PENALTY if recent >= SPAM_LIMIT else self.spam_until.get(key, 0.0)
        return until > now, until

    def _register_fine(self, key: tuple[int, int], now: float) -> None:
        """Adds a saved fine to the member's recent list and keeps the end of a penalty it started."""
        spam, until = self._spam_rule(key, now)
        recent = self.recent[key]
        recent.append(now)
        while now - recent[0] > SPAM_WINDOW:
            recent.popleft()
        if spam:
            self.spam_until[key] = until

    async def _fine(
        self,
        message: discord.Message,
        channel_id: int,
        state: JarState,
        tiers: list[int],
        work: MessageWork,
        day: int,
    ) -> None:
        """Charges a swearing message (or the increase from an edit) atomically on the UTC day `day` and replies to it. One whose author or server was banned, reset or deleted since the message arrived is left alone, also when that happened while the fine waited for the database."""
        swears, amount = fine_for(tiers, prices(state.settings))

        def may_save() -> bool:
            return not work.dropped and not blacklist.blocked_by(self.bot, (message,))

        if not amount:
            return
        if not may_save():
            await self._take_down_unfined(message)
            return
        key = (message.guild.id, message.author.id)

        def saved(now: float) -> None:
            self._lose_streak(*key)
            # A reset that began while the fine was being saved deletes it right after, so it isn't remembered for the spam rule either.
            if not work.dropped:
                self._register_fine(key, now)

        # Prior-fine dedup and delta calculation run under the server's database lock, so concurrent edits can't double-charge.
        member, reached, added_amount, spam = await self.bot.db.jar_record_fine(
            message.guild.id,
            message.author.id,
            channel_id,
            message.id,
            swears=swears,
            amount=amount,
            day=day,
            spam_multiplier=SPAM_MULTIPLIER,
            may_save=may_save,
            on_fine=lambda now: self._spam_rule(key, now),
            on_saved=saved,
        )
        if member is None:
            if not may_save():
                await self._take_down_unfined(message)
            return
        if added_amount <= 0:
            # An edit to more swears that cost no more: there is no fine to answer with, but delete mode still removes the message.
            if state.settings["delete_mode"]:
                await self._take_down(message)
            return
        await self._answer(message, state.settings, added_amount, member["balance"], spam)
        # A fine ends the clean streak, so that role is taken away. Only a Member has roles, and the author can be a plain User.
        if hasattr(message.author, "roles"):
            await self._set_role(message.guild, state.settings["clean_role_id"], remove=[message.author])
        if reached is not None:
            await self._announce_goal(message.guild, state.settings, reached)

    async def _banned(self, message: discord.Message, state: JarState) -> bool:
        """Returns True if the author is banned from WordCounter, and the caller then skips them. In delete mode their swearing is still removed, with a notice, but they are never fined or counted."""
        if message.author.id not in self.bot.blacklisted:
            return False
        if state.settings["delete_mode"] and await _find_swears(state.matcher, message.content):
            await self._take_down(message)
        return True

    async def _take_down(self, message: discord.Message) -> bool:
        """`_remove` for a swearing message that isn't fined."""
        return await self._remove(message, f"{message.author.mention}'s message was removed for swearing.")

    async def _take_down_unfined(self, message: discord.Message) -> None:
        """Removes a swearing message whose fine was given up because of a reset, a deletion or a ban, when the server's jar is still on, in delete mode, and the server isn't banned itself."""
        if message.guild.id in self.bot.blacklisted:
            return
        # Read again, because what was reset can be the jar itself.
        state = await self.state(message.guild.id)
        if state.matcher is not None and state.settings["delete_mode"]:
            await self._take_down(message)

    async def _remove(self, message: discord.Message, description: str) -> bool:
        """Deletes a message and posts a short notice. Returns False if the message couldn't be deleted. What WordCounter lacks a permission for isn't asked of Discord, which counts refused requests against the whole bot."""
        me = message.guild.me
        if not own_permissions(message.channel, me).manage_messages:
            return False
        try:
            await message.delete()
        except DISCORD_REST_ERRORS:
            return False
        if not can_post_in(message.channel, me):
            return True
        # The notice names the author but pings nobody, and deletes itself after NOTICE_SECONDS.
        notice = create_v2_view("Message removed", description, color=WARNING_COLOR)
        with contextlib.suppress(DISCORD_REST_ERRORS):
            await message.channel.send(
                view=notice, delete_after=NOTICE_SECONDS, allowed_mentions=discord.AllowedMentions.none()
            )
        return True

    async def _answer(
        self, message: discord.Message, settings: dict[str, Any], amount: int, balance: int, spam: bool
    ) -> None:
        if settings["delete_mode"]:
            doubled = f" That's doubled: {SPAM_NOTE}" if spam else ""
            description = (
                f"{message.author.mention}'s message was removed for swearing and fined **{safe_money(settings, amount)}**.{doubled}\n"
                f"{'Debt' if balance < 0 else 'Wallet'}: **{safe_money(settings, abs(balance))}**"
            )
            if await self._remove(message, description):
                return
        # The reply when delete mode is off, and the fallback when the message couldn't be deleted: a reaction, a different one during the spam penalty.
        have = own_permissions(message.channel, message.guild.me)
        if not (have.add_reactions and have.read_message_history):
            return
        with contextlib.suppress(DISCORD_REST_ERRORS):
            await message.add_reaction(SPAM_EMOJI if spam else JAR_EMOJI)

    async def _set_role(
        self,
        guild: discord.Guild,
        role_id: int | None,
        *,
        add: Sequence[discord.Member] = (),
        remove: Sequence[discord.Member] = (),
        lost_by: Callable[[int], bool] = lambda _: False,
    ) -> Exception | None:
        """Gives `add` the role and takes it from `remove`. Does nothing if the role is gone or isn't the jar's to touch (see left_alone), and never gives one with staff permissions. `lost_by(user_id)` is asked right before and right after one is given, and says whether the member may no longer have it.

        One member's error doesn't keep the change from the others, but a missing permission does, which each of them would run into, and so do MAX_ROLE_FAILURES outages in a row. Returns the first error that means Discord couldn't be reached, so a caller that needs every change made can try again.
        """
        role = guild.get_role(role_id or 0)
        if role is None or left_alone(guild, role):
            return None
        changes = [(member, True) for member in (() if staff_powers(role) else add) if role not in member.roles]
        changes += [
            (member, False)
            for member in remove
            if role in member.roles or (guild.id, member.id, role.id) in self._given
        ]
        outage: Exception | None = None
        outages = 0
        for member, give in changes:
            given = (guild.id, member.id, role.id)
            try:
                if give:
                    if lost_by(member.id):
                        continue
                    self._given.add(given)
                    await member.add_roles(role, reason="Swear jar")
                if not give or lost_by(member.id):
                    self._given.discard(given)
                    await member.remove_roles(role, reason="Swear jar")
            except discord.Forbidden:
                break
            except DISCORD_REST_ERRORS as error:
                if resilience.is_transient_error(error):
                    outage = outage or error
                    outages += 1
                    if outages >= MAX_ROLE_FAILURES:
                        break
                continue
            outages = 0
        return outage

    async def _announce_goal(self, guild: discord.Guild, settings: dict[str, Any], goal: dict[str, Any]) -> None:
        """Posts the goal reached message in the goal's channel. It stays quiet if there is no channel or the bot can't send in it."""
        channel = guild.get_channel(goal["channel_id"] or 0)
        if not can_announce(guild, channel):
            return
        # The bot pings nobody by default, so this message passes its own allowed_mentions: @everyone only if the goal asks for it and the bot may.
        ping = bool(goal["ping"]) and can_ping_everyone(guild, channel)
        view = create_v2_view(
            "Swear jar goal reached",
            f"{'@everyone ' if ping else ''}The jar collected **{safe_money(settings, goal['target'])}**, so it's time for: **{safe_name(goal['label'])}**",
            footer="Someone with Manage Server can set the next goal in /swearjar settings.",
            color=SUCCESS_COLOR,
        )
        with contextlib.suppress(DISCORD_REST_ERRORS):
            await channel.send(
                view=view, allowed_mentions=discord.AllowedMentions(everyone=ping, users=False, roles=False)
            )

    def _count_day(self, key: tuple[int, int, int], n: int = 1) -> None:
        """Adds `n` messages to a (guild, user, day) count, keeping at most MAX_DAY_COUNTS of them."""
        if key not in self.day_counts:
            if len(self.day_counts) >= MAX_DAY_COUNTS:
                if self._oldest_day is None:
                    self._oldest_day = min(day for _, _, day in self.day_counts)
                oldest = self._oldest_day
                if key[2] <= oldest:
                    # Everything kept is from this day or a later one, so this count is the one left out. In an outage that goes for message after message, so none of them walks the counts again.
                    return
                dropped = [k for k in self.day_counts if k[2] == oldest]
                for k in dropped:
                    del self.day_counts[k]
                log.warning(
                    "Swear jar day counts couldn't be saved and reached %d; dropped the %d from UTC day %d",
                    MAX_DAY_COUNTS,
                    len(dropped),
                    oldest,
                )
            # Counts that were taken out leave room, so it can only be full again after a new one, which may be of any day.
            self._oldest_day = None
        self.day_counts[key] += n

    async def _flush_days(self) -> None:
        if not self.day_counts:
            return
        # A new dict takes the messages that arrive during the write. `forget` and `forget_member` reach the counts being written through `_saving`.
        counts, self.day_counts = self.day_counts, defaultdict(int)
        self._saving = counts
        try:
            await self.bot.db.jar_add_day_messages(counts)
        except BaseException:
            # The counts go back, so a failed write (or a cancel while the bot stops) doesn't lose a minute of messages. They are saved with the next flush. If the connection dies around the commit itself they may be saved twice, and for a day count that only means a day can reach its ACTIVE_DAY_MESSAGES a message early, which is better than losing them.
            for key, n in counts.items():
                self._count_day(key, n)
            raise
        finally:
            self._saving = {}

    def _forget_old_spam(self, now: float) -> None:
        """Drops spam tracking that has expired, so the dicts don't grow without limit."""
        for key in [key for key, recent in self.recent.items() if not recent or now - recent[-1] > SPAM_WINDOW]:
            del self.recent[key]
        for key in [key for key, until in self.spam_until.items() if until <= now]:
            del self.spam_until[key]

    async def _every_minute(self) -> None:
        """What can't wait for a daily pass that takes longer than a minute, which calls it between two servers: saving the day counts and forgetting old spam."""
        await self._flush_days()
        self._forget_old_spam(time.time())
        self._minute_done = time.monotonic()

    @tasks.loop(minutes=1)
    @resilience.keep_running
    async def upkeep(self) -> None:
        await self._every_minute()
        # Timed on the monotonic clock, which a change of the system clock doesn't move, and only once the pass worked, so one that failed is tried again at the next minute's upkeep instead of DAILY_INTERVAL later.
        if time.monotonic() - self.last_daily >= DAILY_INTERVAL:
            await self.run_daily(utc_day(time.time()))
            self.last_daily = time.monotonic()

    @upkeep.before_loop
    async def _before_upkeep(self) -> None:
        # run_daily skips guilds it can't find, so wait until the guild cache is filled.
        await self.bot.wait_until_ready()

    async def run_daily(self, today: int) -> None:
        """Credits every finished day since the last one processed, for each server with the jar on, then moves the Potty Mouth role if a new week has started.

        `today` is the current UTC day and is never credited itself. Each day is recorded in processed_day, so running this again does nothing new. A server that fails by itself is logged and skipped, so the others are still paid, and is tried again after a wait that grows with each failure (`_daily_waits`); old jar_fines and jar_days rows are pruned all the same. An outage of the database or of Discord concerns every server, so it ends the pass and is raised: the caller counts it and runs the whole pass again. One server's slow statement can look just like an outage, so the server a pass ended at is taken last the next time, after the others and the pruning.

        Most servers have nobody to pay on most days. They cost no round trip of their own: all of them are marked at once (`jar_pass_quiet`).
        """
        db = self.bot.db
        self._given.clear()
        # Save the pending message counts first, so a day that just ended is credited with all its messages.
        await self._flush_days()
        week = week_index(today)
        due = {jar.guild_id: jar for jar in await db.jar_due_guilds(today, week)}
        last = [guild_id for guild_id in self._daily_last if guild_id in due]
        self._daily_last = dict.fromkeys(last)
        first = [guild_id for guild_id in due if guild_id not in self._daily_last]
        await self._run_daily_each([due[guild_id] for guild_id in first], today, week)
        if self._pruned_day != today:
            await db.jar_prune_fines()
            await db.jar_prune_days(today)
            self._pruned_day = today
        # After the servers with somebody to pay, so trouble with these keeps nobody waiting.
        await db.jar_pass_quiet([guild_id for guild_id in first if self._payable(guild_id)], today - 1, week)
        if last:
            await self._run_daily_each([due[guild_id] for guild_id in last], today, week)
            await db.jar_pass_quiet([guild_id for guild_id in last if self._payable(guild_id)], today - 1, week)

    def _payable(self, guild_id: int) -> discord.Guild | None:
        """The server when the daily pass may do its part there now. Not for one in a Discord outage or not fully loaded, which has no roles and members to go by and is paid once it's back, for one that waits after a failure, or for a banned one: a ban deletes a server's rows, but one that broke off partway can leave some."""
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable or guild.me is None or not self._daily_waits.due(guild_id):
            return None
        return None if guild_id in self.bot.blacklisted else guild

    async def _run_daily_each(self, jars: Iterable[DueJar], today: int, week: int) -> None:
        """`run_daily` for those of these servers with a day somebody wrote on or a Potty Mouth role to move, one after another. Raises at the first error that looks like an outage and keeps that server in `_daily_last`."""
        for jar in jars:
            guild_id = jar.guild_id
            if jar.quiet and not (jar.potty and jar.rotated_week < week):
                self._daily_last.pop(guild_id, None)
                continue
            if time.monotonic() - self._minute_done >= MINUTE:
                await self._every_minute()
            guild = self._payable(guild_id)
            if guild is None:
                continue
            self._payday = PayDay(guild_id)
            try:
                await self._run_daily_for(guild, jar, today, week, self._payday)
            except Exception as error:
                # A member lookup that got no answer says why in its cause.
                reason = error.__cause__ if isinstance(error, member_lookup.Unanswered) else error
                if reason is not None and resilience.is_transient_error(reason):
                    # At the end, also when it was there already, so the servers kept here don't hold each other up either.
                    self._daily_last.pop(guild_id, None)
                    self._daily_last[guild_id] = None
                    raise
                log.exception("Swear jar daily pass failed in guild %s", guild_id)
                self._daily_waits.fail(guild_id)
            else:
                self._daily_waits.clear(guild_id)
            finally:
                self._payday = None
            self._daily_last.pop(guild_id, None)

    async def _run_daily_for(self, guild: discord.Guild, jar: DueJar, today: int, week: int, payday: PayDay) -> None:
        """One server's part of `run_daily`: its finished days, then the clean streak and the Potty Mouth role. It stops as soon as the server's jar is off, which it may be since the pass began."""
        db = self.bot.db
        streaks: dict[int, int] = {}
        # Each finished day is credited on its own, oldest first, going back at most DAY_HISTORY_DAYS days. Days nobody wrote on are left to `jar_pass_quiet`.
        unpaid = range(max(jar.processed_day + 1, today - DAY_HISTORY_DAYS), today)
        for day in () if jar.quiet else unpaid:
            credited = await db.jar_credit_day(guild.id, day, ACTIVE_DAY_MESSAGES, credit_for)
            if credited is None:
                return
            streaks.update(credited)
        # Whoever is at a streak of CLEAN_ROLE_STREAK days or more after the last of them gets the clean streak role, unless they're banned from WordCounter. One that Discord doesn't take now is tried again after the member's next clean day.
        clean = [
            guild.get_member(uid)
            for uid, streak in streaks.items()
            if streak >= CLEAN_ROLE_STREAK and uid not in self.bot.blacklisted
        ]
        rotate = jar.potty and jar.rotated_week < week
        if not any(clean) and not rotate:
            return
        # The roles as they're set now, which may have changed since the pass began.
        settings = await db.jar_settings(guild.id)
        if not settings["enabled"]:
            return
        outage = await self._set_role(
            guild, settings["clean_role_id"], add=[member for member in clean if member], lost_by=payday.lost_by
        )
        if outage is not None:
            raise outage
        if rotate:
            await self._rotate_potty_role(guild, settings, today)
            # Saved whether or not the role moved, so each new week is only looked at once.
            await db.jar_mark_week(guild.id, week)

    async def _rotate_potty_role(self, guild: discord.Guild, settings: dict[str, Any], today: int) -> None:
        """Gives the Potty Mouth role to whoever was fined the most last week (Monday to Sunday, UTC) and takes it from everyone else who has it. If nobody was fined, or whoever was is banned from WordCounter, nobody holds it. Nobody gets one with staff permissions (see _set_role), and one that is the clean streak role too stays where it is (`same_roles`). Raises when Discord couldn't be reached for any of it, so the week isn't marked as done and is tried again."""
        role = guild.get_role(settings["potty_role_id"] or 0)
        if role is None or same_roles(settings) or left_alone(guild, role):
            return
        start = week_start(today)
        winner_id = await self.bot.db.jar_top_fined(guild.id, start - 7 * DAY_SECONDS, start)
        # Asked of Discord when the member list doesn't have them, which can be incomplete.
        winner = (
            await member_lookup.find_member(guild, winner_id)
            if winner_id and winner_id not in self.bot.blacklisted
            else None
        )
        remove = [member for member in role.members if winner is None or member.id != winner.id]
        if len(remove) > POTTY_ROLE_MAX_HOLDERS:
            log.warning(
                "Skipping Potty Mouth rotation in guild %s: role %s has %s extra holders (limit %s)",
                guild.id,
                role.id,
                len(remove),
                POTTY_ROLE_MAX_HOLDERS,
            )
            return
        outage = await self._set_role(guild, role.id, add=[winner] if winner else [], remove=remove)
        if outage is not None:
            raise outage

    async def _look_up(
        self, interaction: discord.Interaction, *, public_defer: bool, **wanted: Any
    ) -> dict[str, Any] | None:
        """Reads the server's jar settings and whatever else the command needs (`wanted`, see `jar_lookup`), or returns None after answering privately that the command can't run here (not in a server, or the jar is off). The read can be slow, so the command has deferred before it, in public or not as `public_defer` says."""
        problem = SERVER_ONLY_MESSAGE
        if interaction.guild is not None:
            found = await self.bot.db.jar_lookup(interaction.guild.id, week_start=week_start(utc_day()), **wanted)
            if found["settings"]["enabled"]:
                return found
            problem = JAR_OFF_MESSAGE
        await private_followup(interaction, error_view(problem), public_defer=public_defer)
        return None

    @jar.command(
        name="wallet",
        description="See a member's swear jar wallet, debt and clean streak",
        extras={
            "details": "Shows a member's swear jar on an archive shelf, filled with gold coins for what they've saved or red IOU slips for what they owe, beside their picture, the amount, their clean streak and how many swears they've been fined for. Leave member empty to see your own. It works once staff turn the jar on in /swearjar settings. Only you see the answer where the server makes lookups private, and outside its command channels.",
            "bot_perms": ("Attach Files, for the jar picture"),
        },
    )
    @app_commands.describe(member="Whose wallet to show (yours if you leave it empty)")
    async def wallet(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        # The checks that need no database run before the defer, so their errors can be private without extra steps.
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        member = member or interaction.user
        if member.bot:
            await interaction.response.send_message(
                view=error_view("Bots don't have a swear jar wallet."), ephemeral=True
            )
            return
        if not await can_attach(interaction, "Can't show the wallet here"):
            return
        hidden, why = await reply_privately(self.bot, interaction)
        # Reading the settings and the wallet and drawing the card can take longer than the 3 seconds Discord allows for a first reply.
        await interaction.response.defer(ephemeral=hidden)
        # The picture comes from Discord while the database answers, as neither needs the other.
        fetching = asyncio.create_task(cards.avatar(member))
        try:
            found = await self._look_up(interaction, public_defer=not hidden, member=member.id)
            if found is None:
                return
            face = await fetching
        finally:
            fetching.cancel()
        settings, data = found["settings"], found["member"]
        balance = data["balance"]
        if balance < 0:
            headline = f"Owes {money(settings, -balance)}"
        elif balance > 0:
            headline = f"Saved {money(settings, balance)}"
        else:
            headline = "Nothing owed"
        lines = [
            f"Clean streak: {data['streak']:,} day(s), best {data['best_streak']:,}",
            f"Swears: {data['swears']:,} counted",
            f"About {days_to_clear(-balance, data['streak'])} more clean day(s) to pay it off"
            if balance < 0
            else f"{money(settings, data['week_fines'])} fined this week",
        ]
        # Drawing the card with Pillow is blocking work, so it runs in a thread.
        picture = await asyncio.to_thread(
            cards.jar_card,
            member.display_name,
            face,
            headline,
            lines,
            balance < 0,
            abs(balance),
        )
        container = create_v2_container(
            "Swear jar wallet",
            f"{member.mention}'s swear jar in **{safe_name(interaction.guild.name)}**.",
            fields=wallet_fields(settings, data),
            footer=earning_footer(settings),
            color=WARNING_COLOR if balance < 0 else SUCCESS_COLOR,
        )
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(
                cards.gallery(cards.JAR_FILE, f"{member.display_name}'s swear jar on an archive shelf: {headline}"),
                *container.children,
                accent_colour=container.accent_colour,
            )
        )
        await interaction.followup.send(view=view, file=cards.picture_file(picture, cards.JAR_FILE))
        await explain_private(interaction, why)

    @jar.command(
        name="top",
        description="Who swears most, owes most, saved most and has the longest clean streak",
        extras={
            "details": "Four rankings: who swears most, who owes most, who has saved most and who has the longest clean streak, with buttons to switch between them and pages of ten, up to the first 1,000 members of each. Your own line is marked, and a page without it says your place. Members who left show by name, and nobody is pinged. Only you see the answer where the server makes lookups private, and outside its command channels.",
        },
    )
    async def top(self, interaction: discord.Interaction) -> None:
        hidden, why = await reply_privately(self.bot, interaction)
        await interaction.response.defer(ephemeral=hidden)
        found = await self._look_up(interaction, public_defer=not hidden)
        if found is None:
            return
        paginator = JarTopPaginator(self.bot, interaction.guild, interaction.user.id, found["settings"])
        await paginator.load("swears")
        await paginator.start(interaction)
        await explain_private(interaction, why)

    @jar.command(
        name="goal",
        description="See what the swear jar is saving up for",
        extras={
            "details": "What the swear jar is saving up for, like a movie night, and how close it is. When the jar collects enough, WordCounter posts once in the goal's channel, and pings @everyone there only if staff chose that. Only you see the answer where the server makes lookups private, and outside its command channels.",
        },
    )
    async def goal(self, interaction: discord.Interaction) -> None:
        hidden, why = await reply_privately(self.bot, interaction)
        await interaction.response.defer(ephemeral=hidden)
        found = await self._look_up(interaction, public_defer=not hidden, goal=True)
        if found is None:
            return
        settings, goal = found["settings"], found["goal"]
        if goal is None:
            view = create_v2_view(
                "Swear jar goal",
                "There's no goal right now. Someone with Manage Server can set one in `/swearjar settings`.",
                color=NEUTRAL_COLOR,
            )
        elif goal["completed_at"]:
            view = create_v2_view(
                "Swear jar goal",
                f"The last goal, **{safe_name(goal['label'])}**, was reached <t:{int(goal['completed_at'])}:D> at {safe_money(settings, goal['target'])}.",
                color=SUCCESS_COLOR,
            )
        else:
            percent = goal_percent(goal)
            filled = percent // 10
            view = create_v2_view(
                "Swear jar goal",
                f"Saving up for **{safe_name(goal['label'])}**.\n\n`{'█' * filled}{'░' * (10 - filled)}` {percent}%\n"
                f"**{safe_money(settings, goal['progress'])}** of **{safe_money(settings, goal['target'])}**",
                footer="Every fine goes into the jar.",
                color=BRAND_COLOR,
            )
        await interaction.followup.send(view=view)
        await explain_private(interaction, why)

    @jar.command(
        name="settings",
        description="Turn the swear jar on and choose fines, words, channels, roles and goals",
        extras={
            "details": "Opens the swear jar's settings privately. Turn it on or off, pick money or your own server tokens and what each tier costs, turn English and Polish swears on or off (English is on and Polish off until you choose), add, remove or move words on the list and put removed ones back, choose where it listens with exceptions per channel and a switch for age-restricted channels, turn on delete mode, pick the weekly Potty Mouth role and the clean streak role, and set a goal. Every swear costs, by tier, and debt is only paid back by clean days. It stays off until you turn it on.",
            "user_perms": ("Manage Server"),
            "bot_perms": "Add Reactions for the 🫙 reaction, Manage Messages for delete mode, Manage Roles for the Potty Mouth and clean streak roles (its role above them), and Mention Everyone if a goal pings @everyone",
        },
    )
    @app_commands.default_permissions(manage_guild=True)
    async def settings(self, interaction: discord.Interaction) -> None:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        # Reading the settings can take longer than the 3 seconds Discord gives a first reply, so defer first. The menu is private either way.
        await interaction.response.defer(ephemeral=True)
        menu = JarSettingsView(self, interaction.guild, interaction.user.id, viewer=interaction.user)
        await menu.load_state()
        menu.build_ui()
        menu.message = await interaction.followup.send(view=menu, ephemeral=True, wait=True)

    async def message_fine(self, interaction: discord.Interaction, message: discord.Message) -> None:
        """The Swear Jar message menu: shows what the message was fined, then its author's wallet. The reply is private."""
        if message.author.bot:
            await interaction.response.send_message(view=error_view("Bot messages aren't fined."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        found = await self._look_up(interaction, public_defer=False, member=message.author.id, message=message.id)
        if found is None:
            return
        settings, record = found["settings"], found["fine"]
        if record:
            description = f"{message.author.mention} was fined **{safe_money(settings, record['amount'])}** for {record['swears']} swear(s) in this message."
        elif past_its_record(message):
            description = f"Fines are kept on record for {FINE_HISTORY_DAYS} days, and this message from {message.author.mention} is older, so there's no telling whether it was fined."
        else:
            description = f"This message from {message.author.mention} wasn't fined."
        await interaction.followup.send(
            view=create_v2_view(
                "Swear jar",
                description,
                fields=wallet_fields(settings, found["member"]),
                footer=earning_footer(settings),
                color=WARNING_COLOR if record else NEUTRAL_COLOR,
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SwearJar(bot))
