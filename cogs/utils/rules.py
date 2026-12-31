"""What a server counts and how: its counting settings, its keyword rules, and the one measurer that turns a message into counts by them.

Pure, with no Discord objects and no database, so the live counter, `/analyze_chat`, `/settings`, the website and the checks all read and apply the same rules. The settings are stored in `guild_settings` and the keyword rules in `keyword` with its lists (database.py). A server with no row gets the defaults, which count the things WordCounter counted before these settings existed, so a server's staff only have to set what they want different.
"""

from __future__ import annotations
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, UTC
from functools import cached_property, lru_cache
from typing import Any, NamedTuple
from collections.abc import Collection, Iterable, Mapping

from cogs.utils.counting import NOTHING, MessageStats
from cogs.utils.emoji import CUSTOM_EMOJI_PATTERN, count_emojis, is_emoji, qualify_emoji

log = logging.getLogger(__name__)

# The time frames a lookup can ask for, in the order menus list them, with their labels.
TIMEFRAMES: dict[str, str] = {
    "today": "Today",
    "7d": "Last 7 days",
    "30d": "Last 30 days",
    "month": "This month",
    "last_month": "Last month",
    "year": "This year",
    "all": "All time",
}


@dataclass(frozen=True)
class Setting:
    """One server setting: its column in `guild_settings`, its kind (`bool`, `int`, `choice` or `text`), its default, what menus and the website call it, and whether changing it changes what a message counts (`counting`), which moves the server's `rules_at` so edits and deletes of older messages leave their counts alone."""

    name: str
    kind: str
    default: Any
    label: str
    help: str
    group: str
    counting: bool = True
    low: int = 0
    high: int = 0
    choices: tuple[tuple[str, str], ...] = ()
    max_length: int = 0


# The `guild_settings` row that keeps a server's GuildRules.update_notice, beside the settings and `rules_at`: "1" while the note shows, or the time of a server-wide reset since (GuildRules.update_notice_reset); no row once it is hidden.
UPDATE_NOTICE = "update_notice"


def update_notice_value(reset_ms: int) -> str:
    """What the UPDATE_NOTICE row holds while the note shows: "1", or the time in milliseconds of a server-wide reset since."""
    return str(reset_ms) if reset_ms else "1"


# The one-time note for servers that used WordCounter before the update (GuildRules.update_notice): on /settings, and privately after the next command of each member who can manage the server (counter_cmds.UpdateNoteView). The website's settings page says the same in its own words, in server_settings.html.
UPDATE_NOTE = (
    "### WordCounter has changed a lot\n"
    "This update adds counting rules (what's counted, how words are counted, whose messages and where), keyword rules with alerts, quick setups, a time zone, command channels, and counts for Today and the last 7 and 30 days.\n\n"
    "Your tracked channels, keywords, counts and swear jar carried over, and everything counts the way it did until you change a setting. You don't have to do anything.\n\n"
    "**Optional, for the fullest numbers:** open **Data & Reset Tools** in `/settings`, press **Allow re-analysis for everyone**, then run `/analyze_chat whole_server`. It rebuilds everyone's counts from the message history (settings and keywords stay), so the last 120 days of older messages get the new day-by-day counts, and older messages are counted by any counting rules you change first. When that run finishes, this note hides itself for everyone."
)


# The groups settings are shown in, on /settings and the website, with their titles.
GROUPS: dict[str, str] = {
    "counted": "What's counted",
    "words": "How words are counted",
    "where": "Where",
    "who": "Who's counted",
    "edits": "Edits and deletes",
    "voice": "Voice time",
    "display": "Replies and display",
    "global": "Global numbers",
}

SETTINGS: tuple[Setting, ...] = (
    Setting("track_words", "bool", True, "Words", "Count the words in each message.", "counted"),
    Setting("track_messages", "bool", True, "Messages", "Count each message sent.", "counted"),
    Setting("track_files", "bool", True, "Uploaded files", "Count files and images as attachments.", "counted"),
    Setting("track_stickers", "bool", True, "Stickers", "Count stickers as attachments.", "counted"),
    Setting("track_links", "bool", True, "Links", "Count links as attachments.", "counted"),
    Setting(
        "track_unicode_emojis", "bool", True, "Standard emojis", "Count emojis like 😀 in the emoji total.", "counted"
    ),
    Setting(
        "track_custom_emojis",
        "bool",
        True,
        "Custom emojis",
        "Count the server's own emojis in the emoji total.",
        "counted",
    ),
    Setting(
        "track_keywords",
        "bool",
        True,
        "Keywords",
        "Count the keywords you track. Off stops every keyword at once; each keyword also has its own rules.",
        "counted",
    ),
    Setting("words_skip_links", "bool", False, "Skip links", "A link isn't counted as a word.", "words"),
    Setting(
        "words_skip_mentions",
        "bool",
        False,
        "Skip mentions",
        "Mentions of people, roles and channels aren't counted as words.",
        "words",
    ),
    Setting(
        "words_skip_custom_emojis",
        "bool",
        False,
        "Skip custom emojis",
        "A custom emoji on its own isn't counted as a word.",
        "words",
    ),
    Setting(
        "words_skip_code", "bool", False, "Skip code", "Words inside code blocks and `code` aren't counted.", "words"
    ),
    Setting(
        "min_word_length",
        "int",
        1,
        "Shortest word",
        "Words shorter than this many letters aren't counted (1 counts every word).",
        "words",
        low=1,
        high=20,
    ),
    Setting(
        "count_threads", "bool", True, "Threads", "Count messages in threads, under the thread's channel.", "where"
    ),
    Setting("count_forums", "bool", True, "Forum posts", "Count messages in forum posts, under the forum.", "where"),
    Setting(
        "count_voice_chats", "bool", True, "Voice channel chats", "Count the text chat inside voice channels.", "where"
    ),
    Setting("count_bots", "bool", False, "Bots", "Count messages from other bots.", "who"),
    Setting("count_webhooks", "bool", False, "Webhooks", "Count messages posted by webhooks and integrations.", "who"),
    Setting(
        "ignore_prefixes",
        "text",
        "",
        "Command prefixes",
        "Messages starting with one of these (separated by spaces, like `! ? .`) aren't counted, so other bots' commands don't add up.",
        "who",
        max_length=40,
    ),
    # These two say what happens to a message later, not what it counted for, so neither moves `rules_at`: messages from before the change are followed too.
    Setting(
        "follow_edits",
        "bool",
        True,
        "Follow edits",
        "When a message is edited, its counts change to match.",
        "edits",
        counting=False,
    ),
    Setting(
        "follow_deletes",
        "bool",
        True,
        "Follow deletes",
        "When a message is deleted, its counts are taken back out.",
        "edits",
        counting=False,
    ),
    Setting(
        "private_replies",
        "bool",
        False,
        "Private replies",
        "Lookups and `/help` answer only the person who asked. Anyone can still share by turning `private` off on a command (`ephemeral` on `/help`), but not an answer about a channel that isn't open to everyone.",
        "display",
        counting=False,
    ),
    Setting(
        "default_timeframe",
        "choice",
        "all",
        "Default time frame",
        "The time frame a lookup uses when nobody picks one.",
        "display",
        counting=False,
        choices=tuple(TIMEFRAMES.items()),
    ),
    Setting(
        "utc_offset",
        "int",
        0,
        "Time zone",
        "Where your day starts and ends, for Today and the daily counts, as hours from UTC: UTC+1 for Central Europe in winter, UTC-5 for New York.",
        "display",
        counting=False,
        low=-720,
        high=840,
    ),
    Setting(
        "include_left",
        "bool",
        True,
        "Show members who left",
        "Leaderboards and lookups still list members who left the server, by name.",
        "display",
        counting=False,
    ),
    Setting(
        "show_global",
        "bool",
        False,
        "Offer global numbers",
        "Lookups show a Global button with the same count across every server that shares its numbers. Off, global numbers appear only when someone asks for them.",
        "global",
        counting=False,
    ),
    Setting(
        "contribute_global",
        "bool",
        True,
        "Share this server's numbers",
        "Add this server's counts to the global numbers (WordCounter's totals and global lookups). Only totals are shared, never names. Except for words and messages, a number is shown only once at least five servers have counted it, and rounded until 20 have.",
        "global",
        counting=False,
    ),
    # Voice time changes no message's counts, so none of these moves `rules_at`.
    Setting(
        "track_voice",
        "bool",
        False,
        "Voice time",
        "Count how long members spend in the voice and stage channels you count, never in the AFK channel and never for bots. Only how long and in which channel is kept, never audio or anything said.",
        "voice",
        counting=False,
    ),
    Setting(
        "voice_count_muted",
        "bool",
        True,
        "Muted members",
        "Time counts while someone is muted, by themselves or by staff, as long as they can still hear the call. A stage's audience counts as muted.",
        "voice",
        counting=False,
    ),
    Setting(
        "voice_count_deafened",
        "bool",
        False,
        "Deafened members",
        "Time counts while someone is deafened and can't hear the call.",
        "voice",
        counting=False,
    ),
    Setting(
        "voice_count_alone",
        "bool",
        False,
        "Alone in a channel",
        "Time counts for someone with nobody else in the channel (bots aren't company).",
        "voice",
        counting=False,
    ),
)
SETTING_BY_NAME: dict[str, Setting] = {setting.name: setting for setting in SETTINGS}

# What a keyword matches: the whole word or phrase, anywhere inside other text, or a pattern with * and ?.
MATCH_MODES: dict[str, str] = {
    "word": "Whole word or phrase",
    "contains": "Anywhere, even inside words",
    "wildcard": "Pattern (* = any letters, ? = one letter)",
}
# Where a keyword is counted.
CHANNEL_MODES: dict[str, str] = {
    "server": "Wherever the server counts",
    "only": "Only in the channels picked",
    "exclude": "Wherever the server counts, except the channels picked",
    "everywhere": "Every channel, even ones the server doesn't count",
}
# The ones that go by the channels picked for the keyword.
LISTED_CHANNEL_MODES = ("only", "exclude")
# Whose messages a keyword counts.
PEOPLE_MODES: dict[str, str] = {
    "everyone": "Everyone",
    "only": "Only the roles and members picked",
    "ignore": "Everyone but the roles and members picked",
}
# What WordCounter does when a keyword is said.
ALERT_MODES: dict[str, str] = {
    "off": "Count silently",
    "milestone": "Post when the server total reaches a milestone",
    "every": "Reply every time (with a cooldown)",
}
# The most `*` a pattern may hold.
MAX_WILDCARDS = 3
# The most `?`.
MAX_SINGLE_WILDCARDS = 16
# What one `*` may stand for: up to this many letters, digits or underscores, more than any real word has.
WILDCARD_SPAN = 100
# A milestone step and a reply cooldown, at the least and the most.
ALERT_STEP_RANGE = (1, 1_000_000)
ALERT_COOLDOWN_RANGE = (0, 86_400)
# Keyword lists picked in one rule: channels, roles, members.
MAX_RULE_TARGETS = 25

BACKTICKS_PATTERN = re.compile(r"`+")
# A web address, which needs something after the slashes, and the start of the address in `[text](address)`.
LINK_PATTERN = re.compile(r"https?://[\w\[]", re.IGNORECASE)
NAMED_LINK_PATTERN = re.compile(r"\]\(<?https?://[\w\[]", re.IGNORECASE)
COMMAND_MENTION_PATTERN = re.compile(r"</[-\w]{1,32}(?: [-\w]{1,32}){0,2}:[0-9]+>")
# A mention of a member, a role, a channel, a command (its spaces taken out) or one of the server's own pages, and the two that ping everybody.
MENTION_PATTERN = re.compile(r"<(?:@[!&]?[0-9]+|#[0-9]+|/[-\w]{1,96}:[0-9]+|id:[a-z-]+)>|@everyone|@here")


# A whole number in plain digits: int() also reads "1_0" and the digits of other scripts. No setting needs more than six.
WHOLE_NUMBER_PATTERN = re.compile(r"[+-]?[0-9]{1,6}")


def setting_value(setting: Setting, raw: Any) -> Any:
    """Turns a stored or submitted value into the setting's kind, or raises ValueError with a sentence that says what is wrong."""
    if setting.kind == "bool":
        if isinstance(raw, str):
            lowered = raw.strip().lower()
            if lowered in ("1", "true", "on", "yes"):
                return True
            if lowered in ("0", "false", "off", "no", ""):
                return False
        elif isinstance(raw, int) and raw in (0, 1):
            return bool(raw)
        raise ValueError(f"{setting.label} must be on or off.")
    if setting.kind == "int":
        digits = str(raw).strip()
        if not WHOLE_NUMBER_PATTERN.fullmatch(digits):
            raise ValueError(f"{setting.label} must be a whole number.")
        number = int(digits)
        if not setting.low <= number <= setting.high:
            # A time zone is kept in minutes, which nobody types.
            written = format_utc_offset if setting.name == "utc_offset" else str
            raise ValueError(f"{setting.label} must be between {written(setting.low)} and {written(setting.high)}.")
        return number
    if setting.kind == "choice":
        value = str(raw).strip()
        if value not in dict(setting.choices):
            raise ValueError(f"{setting.label} isn't one of the choices.")
        return value
    if setting.kind == "text" and isinstance(raw, str):
        text = " ".join(raw.split())
        if len(text) > setting.max_length:
            raise ValueError(f"{setting.label} can be at most {setting.max_length} characters.")
        return text
    raise ValueError(f"{setting.label} can't be read.")


@lru_cache(maxsize=1024)
def _split_prefixes(text: str) -> tuple[str, ...]:
    """The prefixes in an `ignore_prefixes` setting, kept because every message asks."""
    return tuple(text.split())


@dataclass(frozen=True)
class GuildRules:
    """A server's settings, with each field named after its `Setting`, plus the lists kept in their own tables."""

    track_words: bool = True
    track_messages: bool = True
    track_files: bool = True
    track_stickers: bool = True
    track_links: bool = True
    track_unicode_emojis: bool = True
    track_custom_emojis: bool = True
    track_keywords: bool = True
    words_skip_links: bool = False
    words_skip_mentions: bool = False
    words_skip_custom_emojis: bool = False
    words_skip_code: bool = False
    min_word_length: int = 1
    count_threads: bool = True
    count_forums: bool = True
    count_voice_chats: bool = True
    count_bots: bool = False
    count_webhooks: bool = False
    ignore_prefixes: str = ""
    follow_edits: bool = True
    follow_deletes: bool = True
    private_replies: bool = False
    default_timeframe: str = "all"
    utc_offset: int = 0
    include_left: bool = True
    show_global: bool = False
    contribute_global: bool = True
    track_voice: bool = False
    voice_count_muted: bool = True
    voice_count_deafened: bool = False
    voice_count_alone: bool = False
    # The snowflake of the last change to a setting that changes what a message counts; 0 when none was ever made.
    rules_at: int = 0
    # Whether /settings, the website and the next command of each member who can manage the server still show the one-time note about what the update added (UPDATE_NOTICE): the start-up migration sets it for servers that used WordCounter before, and anyone who can manage the server dismisses it.
    update_notice: bool = False
    # When a server-wide reset (of the counts, the analyzed members or everything) happened while the note was on, in milliseconds since 1970; 0 when none has. The note's row holds it in place of "1" (update_notice_value), and a whole-server /analyze_chat that starts after it hides the note when it finishes (database.finish_analysis_run).
    update_notice_reset: int = 0
    ignored_roles: frozenset[int] = frozenset()
    ignored_users: frozenset[int] = frozenset()
    command_channels: frozenset[int] = frozenset()

    @classmethod
    def from_row(
        cls,
        row: Mapping[str, Any] | None,
        ignored_roles: Iterable[int] = (),
        ignored_users: Iterable[int] = (),
        command_channels: Iterable[int] = (),
    ) -> GuildRules:
        """Builds the rules from a `guild_settings` row (column name to value; None for a server without one). A stored value the setting no longer accepts falls back to its default, so a narrowed range never stops a server from counting."""
        values: dict[str, Any] = {}
        for setting in SETTINGS:
            if row is not None and row.get(setting.name) is not None:
                try:
                    values[setting.name] = setting_value(setting, row[setting.name])
                except ValueError:
                    pass
        notice = stored_number((row or {}).get(UPDATE_NOTICE)) or 0
        return cls(
            **values,
            rules_at=stored_number((row or {}).get("rules_at")) or 0,
            update_notice=notice > 0,
            update_notice_reset=notice if notice > 1 else 0,
            ignored_roles=frozenset(ignored_roles),
            ignored_users=frozenset(ignored_users),
            command_channels=frozenset(command_channels),
        )

    def values(self) -> dict[str, Any]:
        """{setting name: value} for every setting, the shape the website's settings document and the presets use."""
        return {setting.name: getattr(self, setting.name) for setting in SETTINGS}

    def prefixes(self) -> tuple[str, ...]:
        return _split_prefixes(self.ignore_prefixes)

    def counts_kind(self, kind: str) -> bool:
        """Whether messages in this kind of place (`Place.kind`) are counted."""
        off = {
            "thread": not self.count_threads,
            "forum_post": not self.count_forums,
            "voice": not self.count_voice_chats,
        }
        return not off.get(kind, False)

    def counts_only_keywords(self) -> bool:
        """Whether the server counts its keywords and nothing else, as the Keyword tracker quick setup leaves it."""
        return self.track_keywords and not any(
            (
                self.track_words,
                self.track_messages,
                self.track_files,
                self.track_stickers,
                self.track_links,
                self.track_unicode_emojis,
                self.track_custom_emojis,
            )
        )

    def counts_anything(self) -> bool:
        """Whether any metric or keyword in messages can still be counted at all. Voice time (`track_voice`) isn't in messages, so it doesn't matter here."""
        return any(
            (
                self.track_words,
                self.track_messages,
                self.track_files,
                self.track_stickers,
                self.track_links,
                self.track_unicode_emojis,
                self.track_custom_emojis,
                self.track_keywords,
            )
        )


@dataclass(frozen=True)
class KeywordRule:
    """One tracked keyword and how it is counted. A keyword stored before these rules existed reads with the defaults, which are how every keyword was counted then: the whole word, any case, every time it is said, wherever the server counts, silently."""

    keyword: str
    match_mode: str = "word"
    case_sensitive: bool = False
    once_per_message: bool = False
    channel_mode: str = "server"
    people_mode: str = "everyone"
    alert_mode: str = "off"
    alert_step: int = 100
    alert_channel_id: int = 0
    alert_cooldown: int = 60
    alert_reaction: str = ""
    # The snowflake of the moment the keyword was added or its matching changed; 0 for a keyword from before rules were kept.
    rules_at: int = 0
    # The snowflake of the moment the keyword was added; 0 when it had counts from before that, or was added before this was kept, so nobody can say which messages it was counted in. Saving a rule never changes it.
    added_at: int = 0
    channels: frozenset[int] = frozenset()
    roles: frozenset[int] = frozenset()
    users: frozenset[int] = frozenset()

    def pattern(self, marked: bool = False) -> re.Pattern[str]:
        return keyword_pattern(self.keyword, self.match_mode, self.case_sensitive, marked)

    @cached_property
    def sought(self) -> tuple[str, bool]:
        """(text that has to be in a message for the keyword to be, whether the keyword is that text as one whole word). Kept with the rule, so most keywords never need their pattern."""
        text = plain(self.keyword) if self.case_sensitive else folded(self.keyword)
        if self.match_mode == "wildcard":
            return max(re.split(r"[*?]+", text), key=len), False
        # A word with an underscore of its own at an end goes by its pattern, because `Said` counts words without the underscores around them too.
        return text, self.match_mode == "word" and WORD.fullmatch(text) is not None and text == text.strip("_")

    def count(self, said: Said) -> int:
        """How many times the keyword is in the message, as this rule counts it."""
        text, words, marked = said.spelled(self.case_sensitive)
        needle, whole_word = self.sought
        if whole_word:
            hits = words.get(needle, 0)
            return min(hits, 1) if self.once_per_message else hits
        if needle not in text:
            return 0
        pattern = self.pattern(marked)
        if self.once_per_message:
            return 0 if pattern.search(text) is None else 1
        return len(pattern.findall(text))

    def in_scope(self, place: Place) -> bool:
        if self.channel_mode == "everywhere":
            return True
        if self.channel_mode == "only":
            return bool(place.related & self.channels)
        if self.channel_mode == "exclude":
            return place.tracked and not place.related & self.channels
        return place.tracked

    def counts_author(self, author: Author) -> bool:
        if self.people_mode == "everyone":
            return True
        picked = author.user_id in self.users or bool(author.role_ids & self.roles)
        return picked if self.people_mode == "only" else not picked


def validate_keyword_rule(rule: KeywordRule) -> list[str]:
    """Returns what is wrong with a rule, one sentence each, or an empty list."""
    problems: list[str] = []
    if is_blank(rule.keyword):
        problems.append("A keyword needs at least one letter or sign.")
    elif len(rule.keyword) > KEYWORD_LIMIT:
        problems.append(f"A keyword can be at most {KEYWORD_LIMIT} characters long.")
    elif rule.match_mode not in MATCH_MODES:
        problems.append("Pick how the keyword matches.")
    elif rule.match_mode == "wildcard":
        if rule.keyword.count("*") > MAX_WILDCARDS:
            problems.append(f"A pattern can have at most {MAX_WILDCARDS} `*`.")
        if rule.keyword.count("?") > MAX_SINGLE_WILDCARDS:
            problems.append(f"A pattern can have at most {MAX_SINGLE_WILDCARDS} `?`.")
        if only_wildcards(rule.keyword):
            problems.append("A pattern needs at least one letter that isn't `*` or `?`.")
    if rule.channel_mode not in CHANNEL_MODES:
        problems.append("Pick where the keyword is counted.")
    elif rule.channel_mode in LISTED_CHANNEL_MODES and not rule.channels:
        problems.append(f"Pick at least one channel or category for “{CHANNEL_MODES[rule.channel_mode]}”.")
    if rule.people_mode not in PEOPLE_MODES:
        problems.append("Pick whose messages count.")
    elif rule.people_mode != "everyone" and not (rule.roles or rule.users):
        problems.append("Pick at least one role or member, or count everyone.")
    if rule.alert_mode not in ALERT_MODES:
        problems.append("Pick what happens when the keyword is said.")
    # True and False are numbers to Python, and would be stored as 1 and 0.
    if type(rule.alert_step) is not int or not ALERT_STEP_RANGE[0] <= rule.alert_step <= ALERT_STEP_RANGE[1]:
        problems.append(f"The milestone must be between {ALERT_STEP_RANGE[0]:,} and {ALERT_STEP_RANGE[1]:,}.")
    if (
        type(rule.alert_cooldown) is not int
        or not ALERT_COOLDOWN_RANGE[0] <= rule.alert_cooldown <= ALERT_COOLDOWN_RANGE[1]
    ):
        problems.append(
            f"The cooldown must be between {ALERT_COOLDOWN_RANGE[0]} and {ALERT_COOLDOWN_RANGE[1]:,} seconds."
        )
    if rule.alert_reaction and not is_emoji(rule.alert_reaction):
        # Discord would refuse it for every message that says the keyword.
        problems.append("The reaction must be one emoji, or empty for none.")
    if max(len(rule.channels), len(rule.roles), len(rule.users)) > MAX_RULE_TARGETS:
        problems.append(f"Pick at most {MAX_RULE_TARGETS} channels, roles and members each.")
    if not are_ids((*rule.channels, *rule.roles, *rule.users)) or not (
        rule.alert_channel_id == 0 or are_ids((rule.alert_channel_id,))
    ):
        problems.append("One of the channels, roles or members picked doesn't exist. Pick again.")
    return problems


def is_blank(keyword: str) -> bool:
    """Whether a keyword has nothing anyone could see."""
    return not folded(keyword).strip()


def only_wildcards(keyword: str) -> bool:
    """Whether a pattern has nothing but `*`, `?` and spaces, and would count nearly every word anybody writes."""
    return is_blank(keyword.replace("*", " ").replace("?", " "))


def are_ids(values: Iterable[Any]) -> bool:
    """Whether every value can be a Discord ID, and fits the tables' BIGINT columns."""
    return all(type(value) is int and 0 < value < 2**63 for value in values)


def without_unused_lists(rule: KeywordRule) -> KeywordRule:
    """The rule without the channels, roles and members its modes don't go by. Kept, they would come back unasked when the mode is changed again, to be left out where they had been the only ones counted."""
    if rule.channel_mode not in LISTED_CHANNEL_MODES and rule.channels:
        rule = replace(rule, channels=frozenset())
    if rule.people_mode == "everyone" and (rule.roles or rule.users):
        rule = replace(rule, roles=frozenset(), users=frozenset())
    return rule


# The settings that are lists of IDs, and what each holds.
SETTING_LISTS: dict[str, str] = {
    "ignored_roles": "roles to ignore",
    "ignored_users": "members to ignore",
    "command_channels": "command channels",
}


# Why the server's @everyone role, which has the server's own ID and is on every member, is refused where roles are picked. A list saved with it by an older version can still be changed, and it can be taken off.
EVERYONE_IGNORED = "@everyone is every member, so ignoring it would count nobody. Nothing was changed. To stop counting, turn tracking off instead."
EVERYONE_PICKED = "@everyone is every member, so it can't be picked for a keyword. Nothing was changed. Pick the roles or members you mean, or have the keyword count everyone."


def with_lists(now: GuildRules, lists: Mapping[str, frozenset[int]]) -> GuildRules:
    """A copy of the settings with the given SETTING_LISTS. Raises ValueError, with a sentence for the person, for a value that can't be an ID, and for more than MAX_RULE_TARGETS, the most the menus in Discord can show. A list that is longer already may stay so and get shorter."""
    for name, picked in lists.items():
        if not are_ids(picked):
            raise ValueError(f"One of the {SETTING_LISTS[name]} doesn't exist. Pick again.")
        if len(picked) > max(MAX_RULE_TARGETS, len(getattr(now, name))):
            raise ValueError(f"Pick at most {MAX_RULE_TARGETS} {SETTING_LISTS[name]}, counting the ones already saved.")
    return replace(now, **lists)


def merged[T](now: Collection[T], was: Collection[T], picked: Collection[T]) -> frozenset[T]:
    """A list as it will be: what is saved `now`, with the entries this person added to and took off the list as they saw it (`was`). Worked out under the lock, so what somebody else changed since then stays."""
    return (frozenset(now) - (frozenset(was) - frozenset(picked))) | (frozenset(picked) - frozenset(was))


# What each of a keyword rule's modes gives a meaning to: the same members are left out under one mode and the only ones counted under another, so a mode and its lists are saved together or not at all.
RULE_LISTS: dict[str, tuple[str, ...]] = {"channel_mode": ("channels",), "people_mode": ("roles", "users")}
# The KeywordRule fields that only the database sets, whatever the rule somebody saves says.
KEPT_FIELDS = ("rules_at", "added_at")
RULE_CONFLICTS: dict[str, str] = {
    "channel_mode": "Where this keyword is counted was changed somewhere else since you opened it, so nothing was saved. Open the keyword again to see it as it is now, then make your change.",
    "people_mode": "Whose messages this keyword counts was changed somewhere else since you opened it, so nothing was saved. Open the keyword again to see it as it is now, then make your change.",
}


# For each of a keyword's modes that go by a list, the two that mean the opposite with the same list.
OPPOSITE_MODES: dict[str, tuple[str, str]] = {"channel_mode": ("only", "exclude"), "people_mode": ("only", "ignore")}


def turned_around(rule: KeywordRule, field: str, mode: str) -> bool:
    """Whether `mode` means the opposite of the rule's own, so that the channels or members it leaves out would become the only ones it counts. Its list is never carried over then."""
    return {getattr(rule, field), mode} == set(OPPOSITE_MODES.get(field, ()))


def merge_keyword_rule(now: KeywordRule, was: KeywordRule, picked: KeywordRule) -> KeywordRule:
    """The rule as it is saved `now`, with what this person changed (`picked`) from the rule as they saw it (`was`). Under the same mode, what they added to and took off a list is done to the list as it is now; a new mode takes the lists they picked for it. Raises ValueError, with a sentence for the person, when they changed a mode or its lists and somebody else has changed that mode."""
    tied = {name for mode, lists in RULE_LISTS.items() for name in (mode, *lists)}
    changes = {
        item.name: getattr(picked, item.name)
        for item in fields(KeywordRule)
        if item.name not in ("keyword", *KEPT_FIELDS, *tied) and getattr(picked, item.name) != getattr(was, item.name)
    }
    for mode, lists in RULE_LISTS.items():
        mine = {name: getattr(picked, name) for name in (mode, *lists)}
        if any(all(getattr(rule, name) == value for name, value in mine.items()) for rule in (was, now)):
            continue
        if getattr(now, mode) != getattr(was, mode):
            raise ValueError(RULE_CONFLICTS[mode])
        if mine[mode] == getattr(was, mode):
            mine |= {name: merged(getattr(now, name), getattr(was, name), mine[name]) for name in lists}
        changes |= mine
    return replace(now, **changes)


def matching_changed(old: KeywordRule, new: KeywordRule) -> bool:
    """Whether a rule change changes what a message counts for the keyword (moving its `rules_at`), as opposed to only what happens when it is said."""
    keys = (
        "match_mode",
        "case_sensitive",
        "once_per_message",
        "channel_mode",
        "people_mode",
        "channels",
        "roles",
        "users",
    )
    return any(getattr(old, key) != getattr(new, key) for key in keys)


# The width of the tables' keyword VARCHAR(255) columns.
KEYWORD_LIMIT = 255
# The most keywords a server can add: every message is searched for each of them. A server that already has more keeps them.
KEYWORDS_PER_SERVER = 500


class KeywordChange(NamedTuple):
    """What came of the keywords somebody typed: the ones added, the ones the server already had, the ones left out for being longer than KEYWORD_LIMIT or past KEYWORDS_PER_SERVER, and, for a whole list, what somebody else changed after it was opened: the ones they added, which were `kept`, and the ones they took off, which were `dropped` from this list too."""

    added: list[str]
    known: list[str]
    too_long: list[str]
    no_room: list[str]
    kept: list[str]
    dropped: list[str]

    def total(self) -> int:
        """How many keywords the server has after a whole list was saved."""
        return len({folded(keyword) for keyword in (*self.added, *self.known, *self.kept)})

    def meanwhile(self) -> str:
        """A sentence for the person about what somebody else changed while they had the list open, or nothing."""
        what = [
            f"{len(keywords)} {did}"
            for keywords, did in ((self.kept, "added"), (self.dropped, "taken off"))
            if keywords
        ]
        return f"What somebody else changed meanwhile stays: {' and '.join(what)}." if what else ""

    def left_out(self) -> str:
        """A sentence or two for the person about the keywords that were left out, or nothing."""
        why = []
        if self.too_long:
            why.append(f"{len(self.too_long)} left out for being over {KEYWORD_LIMIT} characters.")
        if self.no_room:
            why.append(
                f"{len(self.no_room)} left out because a server can have {KEYWORDS_PER_SERVER} keywords at most."
            )
        return " ".join(why)


# Characters nobody sees, which some keyboards and copied text put between letters: the zero-width space, the word joiner, the byte order mark, the soft hyphen, and the selector that asks for an emoji's picture. The joiners that make one emoji of several, or shape letters in Persian and Hindi, are left in.
_UNSEEN = dict.fromkeys((0x200B, 0x2060, 0xFEFF, 0x00AD, 0xFE0F))


def plain(text: str) -> str:
    """The text without the characters nobody sees, and with each accent written the one way, because some keyboards type é as an e and an accent after it."""
    return text if text.isascii() else unicodedata.normalize("NFC", text.translate(_UNSEEN))


def folded(keyword: str) -> str:
    """What every spelling of one keyword has in common, for telling whether two are the same: `plain` and in lowercase, the way `keyword_pattern` matches. The Turkish İ counts as an i and the Greek ς, which only ends words, as a σ. casefold() would make ß an ss, and take "straße" and "strasse" for one keyword although neither is counted where the other is said."""
    if keyword.isascii():
        return keyword.lower()
    # lower() makes İ an i with a dot of its own, and is asked before the accents are joined because it can leave some apart.
    lowered = keyword.translate(_UNSEEN).lower().replace("i\u0307", "i").replace("ς", "σ")
    return unicodedata.normalize("NFC", lowered)


def _marks() -> str:
    """The inside of a regex character class for the accents and vowel signs that are characters of their own, which `\\w` leaves out although Hindi, Thai and Arabic words are written with them. The variation selectors aren't part of a word."""
    ranges: list[list[int]] = []
    for point in range(0x300, 0x10000):
        if unicodedata.category(chr(point)) in ("Mn", "Mc") and not 0xFE00 <= point <= 0xFE0F:
            if ranges and ranges[-1][1] == point - 1:
                ranges[-1][1] = point
            else:
                ranges.append([point, point])
    return "".join(f"{chr(low)}-{chr(high)}" for low, high in ranges)


_MARKS = _marks()
_MARK = re.compile(f"[{_MARKS}]")
# A word, as keywords are matched: a run of letters, digits, underscores and the marks written on them.
WORD = re.compile(rf"[\w{_MARKS}]+")
# How many underscores around a word are formatting: Discord writes _italics_, __underlined__ and ___both___ with them. More are part of the word.
UNDERSCORES = 3
# What goes on with an emoji, so that the emoji before it isn't said on its own: a joiner, a skin tone, a keycap, or the letters of a flag like Scotland's.
_EMOJI_GOES_ON = "\u200d\u20e3\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f"
_ENDS_WITH_CUSTOM_EMOJI = re.compile(rf"(?:{CUSTOM_EMOJI_PATTERN.pattern})\Z", re.ASCII)


class Spelling(NamedTuple):
    """A message's text as one kind of keyword is looked for in it: the text, how often each of its words is in it, and whether it has marks (`_MARKS`)."""

    text: str
    words: dict[str, int]
    marked: bool


class Said:
    """What one message says, as keywords are looked for in it: worked out once, however many keywords the server has."""

    __slots__ = ("content", "spellings")

    def __init__(self, content: str) -> None:
        self.content = content
        self.spellings: dict[bool, Spelling] = {}

    def spelled(self, exact: bool) -> Spelling:
        """The message with its capitals for a keyword that goes by exact case, and folded for the others."""
        if exact not in self.spellings:
            text = plain(self.content) if exact else folded(self.content)
            words = Counter(WORD.findall(text))
            if "_" in text:
                for word, times in list(words.items()):
                    bare = word.strip("_")
                    before = word.find(bare)
                    if bare and bare != word and max(before, len(word) - before - len(bare)) <= UNDERSCORES:
                        words[bare] += times
            self.spellings[exact] = Spelling(text, words, not text.isascii() and _MARK.search(text) is not None)
        return self.spellings[exact]


def _edge(text: str, end: bool, wildcard: bool, letter: str, marks: str) -> str:
    """What has to stand before a keyword (or after it, for its `end`) for the keyword to be on its own there. In a `wildcard` pattern a `?` is a letter, and a `*` takes the underscores itself. Next to a letter, a digit or a mark, that is anything which isn't one, past the underscores of formatting; next to an underscore, anything that isn't part of a word; next to a symbol like the ones in `c++` and `:3`, anything but a letter or a digit; next to an emoji, anything that doesn't make another emoji of it."""
    look = "(?!" if end else "(?<!"
    char = text[-1] if end else text[0]
    if char == "_" or (wildcard and char == "*"):
        return f"{look}{letter})"
    if (wildcard and char == "?") or WORD.match(char):
        return f"_{{0,{UNDERSCORES}}}(?!{letter})" if end else f"(?<!{letter})_{{0,{UNDERSCORES}}}"
    if (_ENDS_WITH_CUSTOM_EMOJI.search if end else CUSTOM_EMOJI_PATTERN.match)(text):
        return ""
    if char >= "\U0001f000" or unicodedata.category(char) == "So":
        return f"{look}[{_EMOJI_GOES_ON}])" if end else f"{look}\u200d)"
    return rf"{look}[^\W_])" + (f"{look}[{marks}])" if marks else "")


def _wildcard_source(text: str, letter: str) -> str:
    """The regular expression for a pattern's `*` and `?`, which match only what `letter` does: letters, digits, underscores and marks. `re` holds the whole bot while it matches, so nothing here may try the splits of a word between two `*`: a row of them is one count, and what stands after a `*` is taken at the first place it fits and never again (an atomic group), which finds the same words, since a later `*` can always stand for what the earlier one left. Only what stands after the last `*` has to be tried further on, because the word must end with it."""
    parts: list[str] = [""]
    for piece in re.split(r"([*?]+)", text):
        if "*" in piece:
            least = piece.count("?")
            parts += [rf"{letter}{{{least},{least + WILDCARD_SPAN}}}", ""]
        elif piece.startswith("?"):
            parts[-1] += rf"{letter}{{{len(piece)}}}"
        else:
            parts[-1] += re.escape(piece)
    first, *rest = parts
    stars = list(zip(rest[::2], rest[1::2], strict=True))
    between = "".join(rf"(?>{star}?{then})" for star, then in stars[:-1])
    return first + between + "".join(star + then for star, then in stars[-1:])


@lru_cache(maxsize=4096)
def keyword_pattern(
    keyword: str, match_mode: str = "word", case_sensitive: bool = False, marked: bool = False
) -> re.Pattern[str]:
    """The compiled pattern for a keyword, for the messages that hold its text (KeywordRule.count), read as `Said.spelled` gives them. What may stand next to the keyword is `_edge`'s to say, unless it counts anywhere. `marked` is for a message with marks: a pattern that knows them takes twenty times as long to compile, and most messages have none."""
    text = plain(keyword) if case_sensitive else folded(keyword)
    if not text:
        return re.compile(r"(?!)")
    if match_mode == "contains":
        return re.compile(re.escape(text))
    marks = _MARKS if marked else ""
    letter = rf"[\w{marks}]" if marked else r"\w"
    wildcard = match_mode == "wildcard"
    before, after = (_edge(text, end, wildcard, letter, marks) for end in (False, True))
    return re.compile(before + (_wildcard_source(text, letter) if wildcard else re.escape(text)) + after)


@dataclass(frozen=True, slots=True)
class Author:
    """Who sent a message, as far as the rules need: the id, their role ids, and whether a bot or a webhook sent it."""

    user_id: int
    role_ids: frozenset[int] = frozenset()
    bot: bool = False
    webhook: bool = False


@dataclass(frozen=True, slots=True)
class Place:
    """Where a message was sent. `channel_id` is the channel its counts are stored under (a thread's parent), `related` the channel, its parent and its category, `kind` one of `text`, `thread`, `forum_post` or `voice`, `tracked` whether the server's channel rules count there, and `server_on` whether tracking is on in the server at all."""

    channel_id: int
    related: frozenset[int]
    kind: str = "text"
    tracked: bool = True
    server_on: bool = True


@dataclass(frozen=True)
class ServerRules:
    """A server's settings and keyword rules together, the unit the database keeps in memory and the counter reads per message."""

    settings: GuildRules = field(default_factory=GuildRules)
    keywords: tuple[KeywordRule, ...] = ()

    def keyword(self, name: str) -> KeywordRule | None:
        return next((rule for rule in self.keywords if rule.keyword == name), None)

    def counts_anything(self) -> bool:
        """Whether a message can add anything by these rules. Counting only keywords adds nothing while there are none."""
        return self.settings.counts_anything() and (bool(self.keywords) or not self.settings.counts_only_keywords())

    @cached_property
    def reaches_further(self) -> bool:
        """Whether any keyword can count in a channel the server doesn't count."""
        return any(rule.channel_mode in ("everywhere", "only") for rule in self.keywords)

    @property
    def uses_roles(self) -> bool:
        """Whether any rule goes by the roles a message's author has."""
        return bool(self.settings.ignored_roles) or any(
            rule.roles and rule.people_mode != "everyone" for rule in self.keywords
        )

    def admits(self, author: Author, content: str, place: Place) -> bool:
        """Whether the server's own filters (tracking on, who, which kind of channel, command prefixes) let a message be counted at all."""
        settings = self.settings
        if not place.server_on:
            return False
        if author.webhook and not settings.count_webhooks:
            return False
        if author.bot and not author.webhook and not settings.count_bots:
            return False
        if author.user_id in settings.ignored_users or author.role_ids & settings.ignored_roles:
            return False
        if not settings.counts_kind(place.kind):
            return False
        prefixes = settings.prefixes()
        return not (prefixes and (content or "").lstrip().startswith(prefixes))

    def measure(self, content: str, files: int, stickers: int, place: Place, author: Author) -> MessageStats | None:
        """The counts one message adds by these rules, or None when it adds nothing. Words, messages, attachments and emojis are counted only where the server's channel rules count; a keyword is counted where its own channel rule says, which can reach channels the server doesn't count."""
        content = content or ""
        if not self.admits(author, content, place):
            return None
        settings = self.settings
        keywords: dict[str, int] = {}
        # A post of only files or stickers has no text to search.
        if content and settings.track_keywords and self.keywords and (place.tracked or self.reaches_further):
            said = Said(content)
            for rule in self.keywords:
                if rule.in_scope(place) and rule.counts_author(author):
                    hits = rule.count(said)
                    if hits:
                        keywords[rule.keyword] = hits
        if not place.tracked:
            return MessageStats(0, 0, 0, keywords, messages=0) if keywords else None
        emojis = links = 0
        if content:
            if settings.track_custom_emojis or settings.track_unicode_emojis:
                emojis = count_emojis(content, settings.track_custom_emojis, settings.track_unicode_emojis)
            if settings.track_links:
                links = sum(map(links_in, content.split())) if "://" in content else 0
        stats = MessageStats(
            words=count_words(content, settings) if settings.track_words else 0,
            attachments=(files if settings.track_files else 0) + (stickers if settings.track_stickers else 0) + links,
            emojis=emojis,
            keywords=keywords,
            messages=1 if settings.track_messages else 0,
        )
        return None if stats == NOTHING else stats


def links_in(word: str) -> int:
    """How many links a whitespace-separated piece of a message has: one for each `[text](address)`, or else one for an address, with whatever is around it."""
    if "://" not in word:
        return 0
    return len(NAMED_LINK_PATTERN.findall(word)) or int(LINK_PATTERN.search(word) is not None)


def without_code(content: str) -> str:
    """The message with a space for each code block and piece of inline code. As in Discord, a run of backticks is closed by the next run as long, and a run of three or more by any other such run."""
    runs = list(BACKTICKS_PATTERN.finditer(content))
    # Each run's next one of its kind, worked out from the end, so a message of backticks only is read once.
    closes: list[int | None] = [None] * len(runs)
    ahead: dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        kind = min(len(runs[index][0]), 3)
        closes[index] = ahead.get(kind)
        ahead[kind] = index
    kept: list[str] = []
    index = end = 0
    while index < len(runs):
        close = closes[index]
        if close is None:
            index += 1
            continue
        kept += (content[end : runs[index].start()], " ")
        end = runs[close].end()
        index = close + 1
    return "".join((*kept, content[end:]))


def _is_sign(char: str) -> bool:
    """Whether a character is punctuation in any script, or one Discord formats text with."""
    return char in "<>|~`" or unicodedata.category(char).startswith("P")


def _letters(word: str) -> int:
    """How long a word is, without the punctuation and formatting around it and with each accent as part of its letter."""
    if word.isalnum():
        return len(word)
    start, end = 0, len(word)
    while start < end and _is_sign(word[start]):
        start += 1
    while end > start and _is_sign(word[end - 1]):
        end -= 1
    return sum(1 for char in plain(word[start:end]) if not unicodedata.category(char).startswith("M"))


def count_words(content: str, settings: GuildRules) -> int:
    """The words a message counts as under the server's word rules: whitespace-separated pieces, less the ones the rules skip. A piece is skipped as a mention or a custom emoji when nothing but punctuation is left without them."""
    text = without_code(content) if settings.words_skip_code else content
    skipped = [
        pattern
        for skip, pattern in (
            (settings.words_skip_mentions, MENTION_PATTERN),
            (settings.words_skip_custom_emojis, CUSTOM_EMOJI_PATTERN),
        )
        if skip
    ]
    if settings.words_skip_mentions and "</" in text:
        # A command's mention has its subcommand after a space, and is one piece all the same.
        text = COMMAND_MENTION_PATTERN.sub(lambda match: match[0].replace(" ", ""), text)
    total = 0
    for word in text.split():
        if settings.words_skip_links and links_in(word):
            continue
        rest = word
        for pattern in skipped:
            rest = pattern.sub("", rest)
        if rest != word and all(map(_is_sign, rest)):
            continue
        if settings.min_word_length > 1 and _letters(word) < settings.min_word_length:
            continue
        total += 1
    return total


def with_settings(rules: GuildRules, changes: Mapping[str, Any]) -> GuildRules:
    """A copy of the rules with the given settings changed. Raises ValueError for an unknown setting or a value it doesn't accept."""
    checked: dict[str, Any] = {}
    for name, raw in changes.items():
        setting = SETTING_BY_NAME.get(name)
        if setting is None:
            raise ValueError(f"There is no setting called {name}.")
        checked[name] = setting_value(setting, raw)
    return replace(rules, **checked)


def counting_changed(old: GuildRules, new: GuildRules) -> bool:
    """Whether going from `old` to `new` changes what a message counts (moving `rules_at`)."""
    if old.ignored_roles != new.ignored_roles or old.ignored_users != new.ignored_users:
        return True
    return any(getattr(old, setting.name) != getattr(new, setting.name) for setting in SETTINGS if setting.counting)


# One-press setups for /settings and the website: settings to set, and what keyword channel mode every keyword gets (None leaves keywords alone).
PRESETS: dict[str, tuple[str, str, dict[str, Any], str | None]] = {
    "keywords_only": (
        "Keyword tracker",
        "Counts only your keywords, in every channel while tracking is on, and nothing else. Words, messages, attachments, emojis and voice time stop being counted. Keywords you add later count in every channel too.",
        {
            "track_words": False,
            "track_messages": False,
            "track_files": False,
            "track_stickers": False,
            "track_links": False,
            "track_unicode_emojis": False,
            "track_custom_emojis": False,
            "track_keywords": True,
            "track_voice": False,
        },
        "everywhere",
    ),
    "full": (
        "Full analytics",
        "Counts everything WordCounter can: words, messages, files, stickers, links, emojis and keywords, in threads, forums and voice chats too, and the time members spend in voice channels.",
        {
            "track_words": True,
            "track_messages": True,
            "track_files": True,
            "track_stickers": True,
            "track_links": True,
            "track_unicode_emojis": True,
            "track_custom_emojis": True,
            "track_keywords": True,
            "count_threads": True,
            "count_forums": True,
            "count_voice_chats": True,
            "track_voice": True,
        },
        None,
    ),
    "silent": (
        "Silent tracking",
        "Answers lookups privately, so the bot never fills a channel. What is counted stays as it is. Pick command channels next if replies should stay in one place.",
        {"private_replies": True},
        None,
    ),
}


def preset_changes(rules: ServerRules, preset: str) -> tuple[dict[str, Any], str]:
    """What a quick setup changes from where the server is now: the settings that change with their new values, and a sentence on the keywords that move to its channel mode and those of them that lose the channels picked for them ("" when none move)."""
    _, _, wanted, channel_mode = PRESETS[preset]
    changes = {name: value for name, value in wanted.items() if getattr(rules.settings, name) != value}
    moving = [rule for rule in rules.keywords if channel_mode is not None and rule.channel_mode != channel_mode]
    if not moving:
        return changes, ""
    said = f"{len(moving)} keyword(s) will be counted in {CHANNEL_MODES[channel_mode].lower()}."
    losing = sum(1 for rule in moving if rule.channel_mode in LISTED_CHANNEL_MODES)
    return changes, f"{said} The channels picked for {losing} of them are cleared." if losing else said


def rule_fields() -> tuple[str, ...]:
    """The KeywordRule fields stored as columns of `keyword` (everything but the keyword and its three lists)."""
    return tuple(
        item.name for item in fields(KeywordRule) if item.name not in ("keyword", "channels", "roles", "users")
    )


def stored_text(value: Any) -> str:
    """How a setting's value is written in `guild_settings.value`."""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def whole_number(value: Any, limit: int = 2**63) -> int | None:
    """Returns `value` as an int from 0 up to `limit` - 1, when it is an int or a string of ASCII digits, otherwise None. The limit it has by itself is that of IDs and of the database's BIGINT.

    It reads IDs, page numbers and stored values from outside the bot. A bool, a float (which can be infinity or not a number), a minus sign, and digits like the Arabic ones or a superscript two are all refused. The length is checked first, because int() refuses thousands of digits.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit()) or len(value) > 20:
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 <= value < limit:
        return None
    return value


def stored_number(raw: Any) -> int | None:
    """The whole number a stored value holds, or None when it isn't one (see whole_number)."""
    return whole_number(str(raw).strip())


# What each KeywordRule field with fixed choices can be, and the numbers with a range.
RULE_CHOICES: dict[str, Mapping[str, str]] = {
    "match_mode": MATCH_MODES,
    "channel_mode": CHANNEL_MODES,
    "people_mode": PEOPLE_MODES,
    "alert_mode": ALERT_MODES,
}
RULE_RANGES: dict[str, tuple[int, int]] = {"alert_step": ALERT_STEP_RANGE, "alert_cooldown": ALERT_COOLDOWN_RANGE}


def _rule_column(name: str, raw: Any) -> Any:
    """A stored column of `keyword` as its KeywordRule field, or the field's default when the rule couldn't go by it."""
    default = getattr(KeywordRule, name)
    if isinstance(default, bool):
        return stored_number(raw) == 1 or str(raw).strip().lower() == "true"
    if isinstance(default, int):
        number = stored_number(raw)
        low, high = RULE_RANGES.get(name, (0, 2**63))
        return number if number is not None and low <= number <= high else default
    if name in RULE_CHOICES:
        return raw if raw in RULE_CHOICES[name] else default
    # The reaction: one Discord would refuse every time reads as none.
    typed = qualify_emoji(str(raw or "").strip())
    return typed if is_emoji(typed) else default


def rules_from_rows(
    settings: Iterable[tuple[str, str]],
    ignored_roles: Iterable[tuple[int]],
    ignored_users: Iterable[tuple[int]],
    command_channels: Iterable[tuple[int]],
    keywords: Iterable[tuple[Any, ...]],
    scope: Iterable[tuple[str, int]],
    roles: Iterable[tuple[str, int]],
    users: Iterable[tuple[str, int]],
) -> ServerRules:
    """Builds a server's rules from the rows of its tables, as `database.get_rules` reads them: `keywords` rows are the keyword then the columns of `rule_fields()` in order. Whatever a row holds, the server goes on counting: a column that can't be used reads as its default, and a keyword without text or an entry that can't be an ID is passed over and logged."""
    unusable = 0
    picked: dict[str, dict[str, set[int]]] = {}
    for kind, rows in (("channels", scope), ("roles", roles), ("users", users)):
        for keyword, target in rows:
            if found := stored_number(target):
                picked.setdefault(keyword, {}).setdefault(kind, set()).add(found)
            else:
                unusable += 1
    names = rule_fields()
    keyword_rules: list[KeywordRule] = []
    for keyword, *columns in keywords:
        if is_blank(keyword or ""):
            unusable += 1
            continue
        values = {name: _rule_column(name, raw) for name, raw in zip(names, columns)}
        if values["match_mode"] == "wildcard" and only_wildcards(keyword):
            values["match_mode"] = "word"
        lists = {kind: frozenset(targets) for kind, targets in picked.get(keyword, {}).items()}
        keyword_rules.append(without_unused_lists(KeywordRule(keyword, **values, **lists)))
    server_lists = [
        [stored_number(row[0]) for row in rows] for rows in (ignored_roles, ignored_users, command_channels)
    ]
    unusable += sum(not found for listed in server_lists for found in listed)
    if unusable:
        log.warning("Passed over %s stored rows of a server's rules that can't be used.", unusable)
    guild = GuildRules.from_row(
        dict(settings) or None, *([found for found in listed if found] for listed in server_lists)
    )
    return ServerRules(guild, tuple(keyword_rules))


def _local(moment: datetime, utc_offset: int) -> datetime:
    """A moment in a time zone `utc_offset` minutes from UTC. One without a time zone of its own is taken as UTC."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment + timedelta(minutes=utc_offset)


def day_number(moment: datetime, utc_offset: int = 0) -> int:
    """The day a moment falls on in a time zone `utc_offset` minutes from UTC, as YYYYMMDD, the `day` of the daily tables."""
    local = _local(moment, utc_offset)
    return local.year * 10000 + local.month * 100 + local.day


def hour_number(moment: datetime, utc_offset: int = 0) -> int:
    """The hour (0 to 23) of a moment in a time zone `utc_offset` minutes from UTC, the `hour` of hourly_counts."""
    return _local(moment, utc_offset).hour


def on_off(value: Any) -> str:
    """How the menus and the website write a setting that is on or off."""
    return "On" if value else "Off"


def format_utc_offset(minutes: int) -> str:
    """A time zone `minutes` from UTC as people write it: "UTC", "UTC+1", "UTC-5" or "UTC+5:30"."""
    if not minutes:
        return "UTC"
    sign = "+" if minutes > 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours}:{rest:02d}" if rest else f"UTC{sign}{hours}"


# The minutes come after a colon, or right after two digits of hours ("+0530"). A dot begins decimal hours, of which only quarters are taken: "+5.30" could mean 5:30 or 5:18.
UTC_OFFSET_PATTERN = re.compile(
    r"(?:utc|gmt)? ?([+-]?) ?([0-9]{1,2})(?::([0-9]{2})|(?<=[0-9]{2})([0-9]{2})|\.(0|00|25|5|50|75))?", re.IGNORECASE
)
# The minus sign and the en dash that websites write offsets with.
MINUS_SIGNS = str.maketrans("\u2212\u2013", "--")


def parse_utc_offset(text: str) -> int:
    """Reads a time zone typed as hours from UTC ("+1", "-5", "UTC+5:30", "+0530", "+5.5", "GMT-3", "0", "Z") into minutes, raising ValueError with a plain message when it can't, or when it is outside UTC-12 to UTC+14."""
    cleaned = " ".join(text.split()).translate(MINUS_SIGNS)
    if cleaned.lower() in ("", "utc", "gmt", "z"):
        return 0
    match = UTC_OFFSET_PATTERN.fullmatch(cleaned)
    if not match:
        raise ValueError("Type the time zone as hours from UTC, like +1, -5 or +5:30.")
    sign, hours, after_colon, compact, decimals = match.groups()
    rest = int(after_colon or compact or 0)
    if rest >= 60:
        raise ValueError("Minutes go up to 59.")
    minutes = int(hours) * 60 + (round(float(f"0.{decimals}") * 60) if decimals else rest)
    minutes = -minutes if sign == "-" else minutes
    setting = SETTING_BY_NAME["utc_offset"]
    if not setting.low <= minutes <= setting.high:
        raise ValueError("Time zones run from UTC-12 to UTC+14.")
    return minutes


def rule_badges(rule: KeywordRule) -> list[str]:
    """Short plain words for what is different about a keyword's rule (nothing for the default), for lists of keywords."""
    badges: list[str] = []
    if rule.match_mode == "contains":
        badges.append("inside words too")
    elif rule.match_mode == "wildcard":
        badges.append("pattern")
    if rule.case_sensitive:
        badges.append("exact case")
    if rule.once_per_message:
        badges.append("once per message")
    if rule.channel_mode == "everywhere":
        badges.append("every channel")
    elif rule.channel_mode == "only":
        badges.append(f"only {len(rule.channels)} channel(s)")
    elif rule.channel_mode == "exclude":
        badges.append(f"not in {len(rule.channels)} channel(s)")
    if rule.people_mode == "only":
        badges.append("only some people")
    elif rule.people_mode == "ignore":
        badges.append("ignores some people")
    if rule.alert_mode == "milestone":
        badges.append(f"milestone every {rule.alert_step:,}")
    elif rule.alert_mode == "every":
        badges.append("replies")
    if rule.alert_reaction:
        badges.append(f"reacts {rule.alert_reaction}")
    return badges


def ignored_reason(settings: GuildRules, author: Author) -> str:
    """Says in plain words why nothing this member writes is counted in the server, or returns "" when a manager ignores neither them nor a role of theirs."""
    if author.user_id in settings.ignored_users:
        return "This member's messages aren't counted here."
    if author.role_ids & settings.ignored_roles:
        return "This member has a role whose messages aren't counted here."
    return ""


def not_counted_reason(
    rules: ServerRules, author: Author, content: str, place: Place, files: int = 0, stickers: int = 0
) -> str:
    """Says in plain words why a message adds nothing to the server's stats, or returns "" when `ServerRules.measure` finds something in it to count, if only a keyword that reaches a channel the server doesn't count."""
    if rules.measure(content, files, stickers, place, author) is not None:
        return ""
    settings = rules.settings
    if not place.server_on:
        return "Tracking is off in this server."
    if author.webhook and not settings.count_webhooks:
        return "Webhook messages aren't counted here."
    if author.bot and not author.webhook and not settings.count_bots:
        return "Bot messages aren't counted here."
    if ignored := ignored_reason(settings, author):
        return ignored
    if place.kind == "thread" and not settings.count_threads:
        return "Messages in threads aren't counted here."
    if place.kind == "forum_post" and not settings.count_forums:
        return "Forum posts aren't counted here."
    if place.kind == "voice" and not settings.count_voice_chats:
        return "Voice channel chats aren't counted here."
    if settings.prefixes() and (content or "").lstrip().startswith(settings.prefixes()):
        return "It starts with a command prefix this server skips."
    if not settings.counts_anything():
        return "Every kind of count for messages is turned off in this server."
    if not place.tracked:
        return "This channel isn't counted (only keywords set to reach it are)."
    return "Nothing in it is of a kind this server counts."
