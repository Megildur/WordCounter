"""Every MySQL read and write WordCounter makes, as methods on `WordCounterDatabase` (`bot.db`).

This file holds the schema, the counter upserts, tracking periods, resets and the analysis run tables that `/analyze_chat` checkpoints into. The swear jar, the owner data tools and the analytics pages add their own methods through `SwearJarQueries` (swear_store.py), `StoredDataQueries` (stored_data.py) and `AnalyticsQueries` (analytics_store.py).

The connection and `?` placeholder handling live in mysql.py.
"""

from __future__ import annotations
import asyncio
import contextlib
import contextvars
import itertools
import re
import time
import weakref
from dataclasses import replace
from collections import Counter, OrderedDict, defaultdict
from functools import cache
from typing import Any
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
import logging
from asyncmy import errors as asyncmy_errors

from cogs.utils import background, config, list_history, resilience, sql_batch
from cogs.utils.keep_warm import keep_warm
from cogs.utils.rules import (
    CHANNEL_MODES,
    EVERYONE_IGNORED,
    EVERYONE_PICKED,
    KEYWORD_LIMIT,
    KEYWORDS_PER_SERVER,
    PRESETS,
    SETTINGS,
    UPDATE_NOTICE,
    GuildRules,
    update_notice_value,
    KeywordChange,
    KeywordRule,
    ServerRules,
    counting_changed,
    folded,
    is_blank,
    matching_changed,
    merge_keyword_rule,
    merged,
    rule_fields,
    rules_from_rows,
    stored_text,
    validate_keyword_rule,
    with_lists,
    with_settings,
    without_unused_lists,
)
from cogs.utils.activity_buffer import ActivityBuffer, Clearings, Taken
from cogs.utils.analytics_store import (
    ANALYTICS_COUNT_TABLES,
    ANALYTICS_SCHEMA,
    AnalyticsQueries,
    Event,
    event_change,
    member_hours_delete,
)
from cogs.utils.list_history import LIST_HISTORY_SCHEMA, ListHistory
from cogs.utils.lookup import channel_months, channel_months_statement, forget_global
from cogs.utils.mysql import (
    TABLE_OPTIONS,
    DatabaseError,
    Session,
    SessionPool,
    answer_lost,
    close_at_once,
    create_pool,
    now_snowflake,
    roll_back,
    running_task,
)
from cogs.utils.stored_data import BLACKLIST_SCHEMA, META_SCHEMA, Kind, StoredDataQueries, id_column
from cogs.utils.stats_panel_store import STATS_PANEL_SCHEMA, StatsPanelQueries
from cogs.utils.banner_store import BANNER_SCHEMA, BannerQueries
from cogs.utils.swear_store import (
    JAR_DEFAULTS,
    JAR_SCHEMA,
    JAR_TABLES,
    SWEAR_COUNT_TABLES,
    SwearCounts,
    SwearJarQueries,
    member_from,
    member_statements,
    settings_from,
)
from cogs.utils.web_sessions import WEB_SESSION_SCHEMA, WebSessionQueries

log = logging.getLogger(__name__)


def _error_summary(error: BaseException) -> str:
    """Short database error label without embedded row values such as user IDs or keywords."""
    if error.args and isinstance(error.args[0], int):
        return f"{type(error).__name__} ({error.args[0]})"
    return type(error).__name__


# What an analysis hands over for one member: counts per (channel_id, year, month) as [words, messages, attachments, emojis] and keyword counts per (channel_id, keyword, year, month), then optionally the same per (channel_id, day) and (channel_id, keyword, day) for the messages the daily tables keep (DAILY_KEEP_DAYS).
UserActivity = tuple[Mapping[Any, Any], ...]
# What `_write` takes: pairs of an SQL statement and the rows to run it with.
Statements = Sequence[tuple[str, Sequence[Sequence[Any]]]]
# A server's tracking periods, reset markers and list history, as `get_count_history` returns them.
CountHistory = tuple[list[tuple[int, int | None]], dict[tuple[int, int], int], ListHistory]

# Every counter table with a single count column (monthly_user_stats has four and uses the MONTHLY_* statements): its key columns in the order the INSERT and `_key_values` use, and the column that holds the count. The statements for these tables are built from this, so a new counter table starts here.
COUNT_TABLES: dict[str, tuple[tuple[str, ...], str]] = {
    "counters": (("guild_id", "user_id", "channel_id"), "count"),
    "server": (("guild_id", "user_id"), "count"),
    "message_channels": (("guild_id", "user_id", "channel_id"), "messages"),
    "message_user": (("guild_id", "user_id"), "messages"),
    "attachments_channels": (("guild_id", "channel_id", "user_id"), "count"),
    "attachments_users": (("guild_id", "user_id"), "count"),
    "emojis_channels": (("guild_id", "channel_id", "user_id"), "count"),
    "emojis_users": (("guild_id", "user_id"), "count"),
    "keyword_channel": (("guild_id", "channel_id", "keyword", "user_id"), "count"),
    "keyword_user": (("guild_id", "user_id", "keyword"), "count"),
    "monthly_user_keywords": (("guild_id", "user_id", "channel_id", "keyword", "year", "month"), "count"),
    "daily_counts": (("guild_id", "user_id", "channel_id", "day", "metric"), "count"),
    "daily_keywords": (("guild_id", "user_id", "channel_id", "keyword", "day"), "count"),
    "voice_channels": (("guild_id", "user_id", "channel_id"), "seconds"),
    "voice_users": (("guild_id", "user_id"), "seconds"),
    "voice_monthly": (("guild_id", "user_id", "channel_id", "year", "month"), "seconds"),
    **SWEAR_COUNT_TABLES,
    **ANALYTICS_COUNT_TABLES,
}

# Each metric's (per-channel table, per-user table). A message adds to both, and a channel reset subtracts from the per-user one because it has no channel column.
METRIC_TABLES: dict[str, tuple[str, str]] = {
    "words": ("counters", "server"),
    "messages": ("message_channels", "message_user"),
    "attachments": ("attachments_channels", "attachments_users"),
    "emojis": ("emojis_channels", "emojis_users"),
    "voice": ("voice_channels", "voice_users"),
}

LEADERBOARD_TABLES: dict[str, tuple[str, str]] = {**METRIC_TABLES, "swears": ("swears_channels", "swears_users")}

MONTHLY_KEYS = "guild_id = ? AND user_id = ? AND channel_id = ? AND year = ? AND month = ?"

# One row, run with execute, so `?` is filled in the UPDATE part too. The insert gets the deltas clamped to 0 and the update adds the signed deltas, floored at 0, because an edit can add words and remove emojis in one go.
MONTHLY_UPSERT = """
    INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON DUPLICATE KEY UPDATE
        words = GREATEST(0, words + ?),
        messages = GREATEST(0, messages + ?),
        attachments = GREATEST(0, attachments + ?),
        emojis = GREATEST(0, emojis + ?)
"""

# The same upsert for executemany, which only fills the VALUES list, so the UPDATE part adds VALUES(col) instead of using `?`. Every value is non-negative here, so there is no floor.
MONTHLY_BULK_UPSERT = """
    INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON DUPLICATE KEY UPDATE
        words = words + VALUES(words),
        messages = messages + VALUES(messages),
        attachments = attachments + VALUES(attachments),
        emojis = emojis + VALUES(emojis)
"""

# For a deleted or shortened message. It only changes a row that exists, and MONTHLY_PRUNE then deletes the row once everything in it is zero.
MONTHLY_DECREMENT = f"""
    UPDATE monthly_user_stats SET
        words = GREATEST(0, words + ?),
        messages = GREATEST(0, messages + ?),
        attachments = GREATEST(0, attachments + ?),
        emojis = GREATEST(0, emojis + ?)
    WHERE {MONTHLY_KEYS}
"""

MONTHLY_PRUNE = f"""
    DELETE FROM monthly_user_stats
    WHERE {MONTHLY_KEYS} AND words <= 0 AND messages <= 0 AND attachments <= 0 AND emojis <= 0
"""

# The most rows one page of a leaderboard query gives, and the furthest it starts.
MAX_PAGE_ROWS = 1000
MAX_PAGE_OFFSET = 10_000_000
# The most member IDs asked about in one statement.
CHUNK = 500

# Run on every start. CREATE TABLE IF NOT EXISTS leaves existing tables alone, so a column added later also needs an entry in ADDED_COLUMNS.
SCHEMA = tuple(
    statement + TABLE_OPTIONS
    for statement in (
        # counters (per channel) and server (per user) hold the word counts. The other metrics have tables named after them.
        """CREATE TABLE IF NOT EXISTS counters (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id),
        INDEX idx_counters_channel (guild_id, channel_id, count))""",
        # Where counting is on. channel_id is a channel, a category, or 1 for the entire server.
        """CREATE TABLE IF NOT EXISTS channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""",
        """CREATE TABLE IF NOT EXISTS server (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_server_rank (guild_id, count))""",
        # `ignore` is a reserved word in MySQL, so it is always written with backticks.
        """CREATE TABLE IF NOT EXISTS `ignore` (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""",
        # A keyword and its rule (rules.KeywordRule); the defaults are how keywords were matched before rules existed. Its channel, role and member lists are in keyword_scope, keyword_roles and keyword_users.
        """CREATE TABLE IF NOT EXISTS keyword (
        guild_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL,
        match_mode VARCHAR(16) NOT NULL DEFAULT 'word', case_sensitive TINYINT NOT NULL DEFAULT 0,
        once_per_message TINYINT NOT NULL DEFAULT 0, channel_mode VARCHAR(16) NOT NULL DEFAULT 'server',
        people_mode VARCHAR(16) NOT NULL DEFAULT 'everyone', alert_mode VARCHAR(16) NOT NULL DEFAULT 'off',
        alert_step INT NOT NULL DEFAULT 100, alert_channel_id BIGINT NOT NULL DEFAULT 0, alert_cooldown INT NOT NULL DEFAULT 60,
        alert_reaction VARCHAR(64) NOT NULL DEFAULT '', rules_at BIGINT NOT NULL DEFAULT 0, added_at BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, keyword))""",
        """CREATE TABLE IF NOT EXISTS keyword_scope (
        guild_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, channel_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, keyword, channel_id))""",
        """CREATE TABLE IF NOT EXISTS keyword_roles (
        guild_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, role_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, keyword, role_id))""",
        """CREATE TABLE IF NOT EXISTS keyword_users (
        guild_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, user_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, keyword, user_id),
        INDEX idx_keyword_users_user (user_id))""",
        # A server's settings (rules.SETTINGS), one row per setting that differs from its default, the value as text; `rules_at` is kept here too. Key and value rows mean a new setting needs no ALTER TABLE.
        """CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id BIGINT NOT NULL, name VARCHAR(64) NOT NULL, value VARCHAR(255) NOT NULL,
        PRIMARY KEY (guild_id, name))""",
        # Roles and members whose messages the server doesn't count at all.
        """CREATE TABLE IF NOT EXISTS count_ignored_roles (
        guild_id BIGINT NOT NULL, role_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, role_id))""",
        """CREATE TABLE IF NOT EXISTS count_ignored_users (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_count_ignored_users_user (user_id))""",
        # The channels where WordCounter's commands answer publicly; none means everywhere.
        """CREATE TABLE IF NOT EXISTS command_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""",
        # Counts per day (day is YYYYMMDD in the server's time zone, metric one of words, messages, attachments, emojis), kept DAILY_KEEP_DAYS for the short time frames of lookups. Months and all time come from the other tables.
        """CREATE TABLE IF NOT EXISTS daily_counts (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, day INT NOT NULL,
        metric VARCHAR(16) NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id, day, metric),
        INDEX idx_daily_counts_day (guild_id, day),
        INDEX idx_daily_counts_prune (day, metric, guild_id),
        INDEX idx_daily_counts_user (user_id))""",
        """CREATE TABLE IF NOT EXISTS daily_keywords (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL,
        day INT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id, keyword, day),
        INDEX idx_daily_keywords_day (guild_id, day),
        INDEX idx_daily_keywords_prune (day),
        INDEX idx_daily_keywords_user (user_id))""",
        """CREATE TABLE IF NOT EXISTS keyword_channel (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, user_id BIGINT NOT NULL,
        count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, keyword, user_id),
        INDEX idx_keyword_channel_user (guild_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS keyword_user (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, keyword),
        INDEX idx_keyword_user_kw (guild_id, keyword, count))""",
        """CREATE TABLE IF NOT EXISTS attachments_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, user_id),
        INDEX idx_attachments_channels_user (guild_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS attachments_users (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_attachments_users_rank (guild_id, count))""",
        """CREATE TABLE IF NOT EXISTS message_channels (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, messages BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id),
        INDEX idx_message_channels_channel (guild_id, channel_id, messages))""",
        """CREATE TABLE IF NOT EXISTS message_user (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, messages BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_message_user_rank (guild_id, messages))""",
        # analyzed_at is the snowflake of the moment the analysis read the server's lists and rules, in rows from before that was kept the moment it finished, and NULL in the oldest ones. A later edit or delete tells by it whether the analysis ran after a reset wiped the member's counts, and whether it read a channel.
        """CREATE TABLE IF NOT EXISTS analyzed_users (
        user_id BIGINT NOT NULL, guild_id BIGINT NOT NULL, analyzed_at BIGINT NULL,
        PRIMARY KEY (user_id, guild_id),
        INDEX idx_analyzed_users_guild (guild_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS emojis_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, user_id),
        INDEX idx_emojis_channels_user (guild_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS emojis_users (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_emojis_users_rank (guild_id, count))""",
        """CREATE TABLE IF NOT EXISTS monthly_user_stats (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL,
        year INT NOT NULL, month INT NOT NULL,
        words BIGINT NOT NULL DEFAULT 0, messages BIGINT NOT NULL DEFAULT 0,
        attachments BIGINT NOT NULL DEFAULT 0, emojis BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, channel_id, year, month),
        INDEX idx_monthly_user (guild_id, user_id, year, month),
        INDEX idx_monthly_channel (guild_id, channel_id, year, month),
        INDEX idx_monthly_month (guild_id, year, month))""",
        """CREATE TABLE IF NOT EXISTS monthly_user_keywords (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL,
        year INT NOT NULL, month INT NOT NULL, count BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, channel_id, keyword, year, month),
        INDEX idx_monthly_kw_channel (guild_id, channel_id),
        INDEX idx_monthly_kw_month (guild_id, year, month, keyword))""",
        # started and ended are snowflakes (see now_snowflake), so they compare directly with message IDs. ended is NULL while counting is on.
        """CREATE TABLE IF NOT EXISTS tracking_periods (
        guild_id BIGINT NOT NULL, started BIGINT NOT NULL, ended BIGINT,
        PRIMARY KEY (guild_id, started))""",
        # One marker per reset scope, with user_id or channel_id 0 meaning all. Messages older than reset_at lost their counts, so an analysis counts them again.
        """CREATE TABLE IF NOT EXISTS count_resets (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, reset_at BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id))""",
        # The next three tables hold an analysis that is running or was interrupted, one run per server. analysis_runs keeps the kind (member, server or swears), the snowflake the crawl reads back from (cutoff), the progress message to edit, and the running totals as JSON, which also lists the member ids the run has counted (`credited` and `swear_members`) and, for swears, those it leaves out because their data was deleted (`left_out`), so `stored_data.ID_LISTS` reads that format to find, remove and note a user's id.
        """CREATE TABLE IF NOT EXISTS analysis_runs (
        guild_id BIGINT PRIMARY KEY, kind VARCHAR(32) NOT NULL, cutoff BIGINT NOT NULL,
        status_channel_id BIGINT, status_message_id BIGINT, started_at DOUBLE NOT NULL,
        messages_read BIGINT NOT NULL DEFAULT 0, totals MEDIUMTEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS analysis_run_members (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id))""",
        # Per channel: while status is reading, before_id is the oldest message read so far and where a restart continues. Finished channels have a status of done, unreadable or failed, and before_id then says how far one of the last two was read, if at all.
        """CREATE TABLE IF NOT EXISTS analysis_run_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, before_id BIGINT, status VARCHAR(32) NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""",
        # The members who can manage a server and have seen the one-time update note (rules.UPDATE_NOTICE), after a command or in /settings, so it shows once to each, restarts included. A server's rows go when its note is hidden.
        """CREATE TABLE IF NOT EXISTS update_notice_seen (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, seen_at DOUBLE NOT NULL,
        PRIMARY KEY (guild_id, user_id))""",
        # Voice time in seconds (cogs/voice.py): all time per channel and per member, and per UTC month like monthly_user_stats. The days are rows of daily_counts with the metric `voice`. Only durations are kept.
        """CREATE TABLE IF NOT EXISTS voice_channels (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, seconds BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id),
        INDEX idx_voice_channels_channel (guild_id, channel_id, seconds))""",
        """CREATE TABLE IF NOT EXISTS voice_users (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, seconds BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_voice_users_rank (guild_id, seconds))""",
        """CREATE TABLE IF NOT EXISTS voice_monthly (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, channel_id BIGINT NOT NULL,
        year INT NOT NULL, month INT NOT NULL, seconds BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id, channel_id, year, month),
        INDEX idx_voice_monthly_month (guild_id, year, month),
        INDEX idx_voice_monthly_channel (guild_id, channel_id))""",
        *ANALYTICS_SCHEMA,
    )
)

# Every table of the bot, in the order create_tables makes them.
EVERY_TABLE = (
    *SCHEMA,
    *JAR_SCHEMA,
    *BLACKLIST_SCHEMA,
    *META_SCHEMA,
    *WEB_SESSION_SCHEMA,
    *STATS_PANEL_SCHEMA,
    *BANNER_SCHEMA,
    *LIST_HISTORY_SCHEMA,
)

# Everything a counts reset clears: the counted activity, but none of the settings.
COUNT_DATA_TABLES = (
    "server",
    "counters",
    "message_user",
    "message_channels",
    "attachments_users",
    "attachments_channels",
    "emojis_users",
    "emojis_channels",
    "keyword_user",
    "keyword_channel",
    "monthly_user_stats",
    "monthly_user_keywords",
    "daily_counts",
    "daily_keywords",
    "voice_channels",
    "voice_users",
    "voice_monthly",
    "hourly_counts",
)
# Voice time's own tables. A re-analysis keeps them (and the voice rows of daily_counts), since an analysis reads messages and can't count calls again.
VOICE_TABLES = ("voice_channels", "voice_users", "voice_monthly")
# A server's counting rules: its settings and keyword lists. A "stats and settings" wipe clears them with the rest of TRACKING_TABLES.
RULE_TABLES = (
    "guild_settings",
    "count_ignored_roles",
    "count_ignored_users",
    "command_channels",
    "keyword_scope",
    "keyword_roles",
    "keyword_users",
)
# How many days of daily counts are kept; older ones are pruned, since months and all time are kept in their own tables.
DAILY_KEEP_DAYS = 120
DAILY_TABLES = ("daily_counts", "daily_keywords")
# The servers whose counts go into the global numbers: all but those that turned the `contribute_global` setting off.
SHARING_SERVERS = (
    "guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE name = 'contribute_global' AND value = '0')"
)
# A keyword's lists, deleted with it.
KEYWORD_RULE_TABLES = ("keyword_scope", "keyword_roles", "keyword_users")

ANALYSIS_RUN_TABLES = ("analysis_runs", "analysis_run_members", "analysis_run_channels")

# Every table of the tracking side with a guild_id, apart from a saved analysis. `reset_entire_server` deletes one server's rows from these and from JAR_TABLES (the swear jar), so a new per-server table must be added to one of the two. The one exception is `stats_panels`, the bot owner's own panel, which isn't the server's data and stays.
TRACKING_TABLES = (
    *COUNT_DATA_TABLES,
    "analyzed_users",
    "channels",
    "ignore",
    "keyword",
    "tracking_periods",
    "count_resets",
    "list_history",
    *RULE_TABLES,
    "update_notice_seen",
    "server_banners",
    "analytics_daily_guild",
)
# The most (server, member) pairs kept in memory as having seen the update note; the rest are read from update_notice_seen.
MAX_NOTICE_SEEN = 20_000


def _notice_reset(guild_id: int) -> tuple[str, tuple[Any, ...]]:
    """The statement that notes a server-wide reset on the update note's row (rules.GuildRules.update_notice_reset). A server whose note is hidden has no row, so nothing is written there."""
    return "UPDATE guild_settings SET value = ? WHERE guild_id = ? AND name = ?", (
        update_notice_value(int(time.time() * 1000)),
        guild_id,
        UPDATE_NOTICE,
    )


@cache
def _increment_sql(table: str) -> str:
    """The upsert that adds to a counter table. It uses VALUES(col) rather than `?` in the UPDATE part because the same statement also runs through executemany."""
    keys, column = COUNT_TABLES[table]
    names = ", ".join(keys)
    marks = ", ".join("?" * (len(keys) + 1))
    return (
        f"INSERT INTO {table} ({names}, {column}) VALUES ({marks}) "
        f"ON DUPLICATE KEY UPDATE {column} = {column} + VALUES({column})"
    )


@cache
def _decrement_sql(table: str) -> tuple[str, str]:
    """Returns the pair of statements that take a count off a counter table: an UPDATE floored at 0, then a DELETE of rows that reached 0 so empty rows don't pile up."""
    keys, column = COUNT_TABLES[table]
    where = " AND ".join(f"{key} = ?" for key in keys)
    return (
        f"UPDATE {table} SET {column} = GREATEST(0, {column} - ?) WHERE {where}",
        f"DELETE FROM {table} WHERE {where} AND {column} <= 0",
    )


def _channel_off_totals(
    channel_table: str, user_table: str, guild_id: int, channel_id: int, user_id: int | None = None
) -> list[tuple[str, tuple[int, ...]]]:
    """Returns the pair of statements that take one channel's counts (everyone's, or one member's) off the totals per member, floored at 0, and delete the totals that reached it. They run before the channel's own rows are deleted. The database does the matching: one statement for each row would hold everyone's counting up while a busy channel is reset."""
    keys, total = COUNT_TABLES[user_table]
    column, own = COUNT_TABLES[channel_table][1], keys[1:]
    member = " AND user_id = ?" if user_id is not None else ""
    picked = (user_id,) if user_id is not None else ()
    held = " AND ".join(f"held.{key} = {user_table}.{key}" for key in own)
    return [
        (
            f"UPDATE {user_table} SET {total} = GREATEST(0, {total} - (SELECT held.{column} FROM {channel_table} held WHERE held.guild_id = ? AND held.channel_id = ? AND {held})) WHERE guild_id = ?{member} AND ({', '.join(own)}) IN (SELECT {', '.join(own)} FROM {channel_table} WHERE guild_id = ? AND channel_id = ?{member})",
            (guild_id, channel_id, guild_id, *picked, guild_id, channel_id, *picked),
        ),
        (f"DELETE FROM {user_table} WHERE guild_id = ?{member} AND {total} <= 0", (guild_id, *picked)),
    ]


def _key_values(table: str, values: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(values[key] for key in COUNT_TABLES[table][0])


# The key columns of the monthly table, in the order MONTHLY_UPSERT and the other monthly statements take them.
MONTHLY_TABLE = "monthly_user_stats"
MONTHLY_KEY_COLUMNS = ("guild_id", "user_id", "channel_id", "year", "month")
# Every table `queue_activity` writes to and the names of its key columns, for the buffer's `forget`.
ACTIVITY_KEY_NAMES: dict[str, tuple[str, ...]] = {
    **{table: keys for table, (keys, _) in COUNT_TABLES.items()},
    MONTHLY_TABLE: MONTHLY_KEY_COLUMNS,
}
# Once this many changes wait in memory, only messages whose changes all join waiting ones are still counted (ActivityBuffer.fits) and the others are dropped, so a database that stays down can't use up the bot's memory.
ACTIVITY_LIMIT = 50_000
# When the waiting counts can't be written, they are tried again after a wait that doubles from this up to ACTIVITY_RETRY_MAX_SECONDS, instead of every ACTIVITY_FLUSH_SECONDS.
ACTIVITY_RETRY_SECONDS = 5.0
ACTIVITY_RETRY_MAX_SECONDS = 60.0
# The longest a cancelled flush waits for the commit it had already sent (one round trip, about 90 ms), after which its connection is closed. Only a cancel reaches it: shutdown, or a write that ran out of its time.
COMMIT_WAIT_SECONDS = 0.5
# How long shutdown's last write of the waiting counts may take when the stages before it left the time for it (it always gets over 2 seconds, and then background.CUT_OFF_SECONDS to end, which covers a commit it had sent), and how long a pool still being opened and the pool's connections get to close before they are forced. A last write is a round trip or two, but after an outage it can hold hours of counts; these bound a database that stopped answering, so the shutdown ends before the host kills the process (main.py has the whole budget).
SHUTDOWN_FLUSH_SECONDS = 3.0
POOL_CLOSE_SECONDS = 0.5
# A change that couldn't be saved is logged at most this often.
ACTIVITY_LOG_SECONDS = 60.0

# The table a CREATE TABLE IF NOT EXISTS statement makes. A statement that doesn't match is always run.
CREATED_TABLE = re.compile(r"^\s*CREATE TABLE IF NOT EXISTS\s+`?(\w+)`?", re.IGNORECASE)
# How long the tracking settings and keywords of a server stay in memory, and how long the totals do.
KEPT_SECONDS = 60.0
TOTALS_SECONDS = 120.0
# How long after a failed read of the totals the next one is tried, so an outage doesn't keep everyone who opens the home page waiting in line for a connection.
TOTALS_RETRY_SECONDS = 15.0
# The most servers whose tracking settings, keywords and change counts are kept at once; the one used longest ago goes first, so a bot in many servers never grows them without end.
MAX_KEPT_GUILDS = 5000


class AnalysisBusy(Exception):
    """A reset was refused, with nothing deleted, because an /analyze_chat run that is going on or saved for the server would write what it deletes back."""


class NotConfirmed(Exception):
    """A change was refused, with nothing saved, because it would clear a whole list (the tracked channels or the keywords) and the person hasn't said yes to that. It is decided under the server's lock, by what the list holds then: the page they pressed on may have shown another one."""


class CommitOutcomeUnknown(Exception):
    """An /analyze_chat write whose COMMIT failed after it may have reached the server, so whether it was saved can't be known. It isn't an outage error (resilience.is_transient_error), so nothing writes the same counts again: a crawl stops and resumes from whatever the database holds, and a search stops and says that it can't tell."""


def _keep_bounded(store: dict[int, Any], key: int, value: Any) -> int:
    """Stores `value` as the newest entry of `store` and drops the oldest past MAX_KEPT_GUILDS. Returns how many it dropped."""
    store[key] = value
    if isinstance(store, OrderedDict):
        store.move_to_end(key)
    dropped = 0
    while len(store) > MAX_KEPT_GUILDS:
        store.pop(next(iter(store)))
        dropped += 1
    return dropped


def _touch(store: dict[int, Any], key: int) -> None:
    if isinstance(store, OrderedDict):
        store.move_to_end(key)


# Columns added after their table first shipped, as (table, column, definition). They are in CREATE TABLE too, and `create_tables` adds them to databases made before them.
ADDED_COLUMNS = (
    ("monthly_user_stats", "emojis", "BIGINT NOT NULL DEFAULT 0"),
    ("jar_settings", "english", "INT NOT NULL DEFAULT 1"),
    ("jar_settings", "polish", "INT NOT NULL DEFAULT 0"),
    ("analyzed_users", "analyzed_at", "BIGINT NULL"),
    ("jar_fines", "units", "BIGINT NULL"),
    ("keyword", "match_mode", "VARCHAR(16) NOT NULL DEFAULT 'word'"),
    ("keyword", "case_sensitive", "TINYINT NOT NULL DEFAULT 0"),
    ("keyword", "once_per_message", "TINYINT NOT NULL DEFAULT 0"),
    ("keyword", "channel_mode", "VARCHAR(16) NOT NULL DEFAULT 'server'"),
    ("keyword", "people_mode", "VARCHAR(16) NOT NULL DEFAULT 'everyone'"),
    ("keyword", "alert_mode", "VARCHAR(16) NOT NULL DEFAULT 'off'"),
    ("keyword", "alert_step", "INT NOT NULL DEFAULT 100"),
    ("keyword", "alert_channel_id", "BIGINT NOT NULL DEFAULT 0"),
    ("keyword", "alert_cooldown", "INT NOT NULL DEFAULT 60"),
    ("keyword", "alert_reaction", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("keyword", "rules_at", "BIGINT NOT NULL DEFAULT 0"),
    ("keyword", "added_at", "BIGINT NOT NULL DEFAULT 0"),
)
# The `db_meta` row that says the update note (rules.UPDATE_NOTICE) was turned on for the servers that used WordCounter before the update, so it is done once per database.
UPDATE_NOTICE_MARK = "update_notice_5_0"
# Indexes added after their table first shipped, as (table, index_name, columns_sql). They are in CREATE TABLE too, and `create_tables` adds them to databases made before them.
ADDED_INDEXES = (
    ("counters", "idx_counters_channel", "guild_id, channel_id, count"),
    ("message_channels", "idx_message_channels_channel", "guild_id, channel_id, messages"),
    ("analyzed_users", "idx_analyzed_users_guild", "guild_id, user_id"),
    ("jar_days", "idx_jar_days_day", "guild_id, day"),
    # `jar_prune_days` deletes old days of every server at once, holding the flush lock.
    ("jar_days", "idx_jar_days_prune", "day"),
    # The swear jar's rankings (`/swearjar top`).
    ("jar_members", "idx_jar_members_balance", "guild_id, balance"),
    ("jar_members", "idx_jar_members_streak", "guild_id, streak"),
    ("jar_fines", "idx_jar_fines_at", "fined_at"),
    ("jar_fines", "idx_jar_fines_member", "guild_id, user_id, fined_at"),
    ("monthly_user_keywords", "idx_monthly_kw_channel", "guild_id, channel_id"),
    # A lookup of a month or a year reads those rows of every member and channel (`lookup.months_clause`).
    ("monthly_user_stats", "idx_monthly_month", "guild_id, year, month"),
    ("monthly_user_keywords", "idx_monthly_kw_month", "guild_id, year, month, keyword"),
    # `prune_daily` deletes old days of every server at once, holding the flush lock.
    ("daily_counts", "idx_daily_counts_prune", "day, metric, guild_id"),
    ("daily_keywords", "idx_daily_keywords_prune", "day"),
    # A server's analytics page reads the hours of its last days, in every channel.
    ("hourly_counts", "idx_hourly_counts_guild_day", "guild_id, day"),
    ("keyword_user", "idx_keyword_user_kw", "guild_id, keyword, count"),
    ("server", "idx_server_rank", "guild_id, count"),
    ("message_user", "idx_message_user_rank", "guild_id, messages"),
    ("attachments_users", "idx_attachments_users_rank", "guild_id, count"),
    ("emojis_users", "idx_emojis_users_rank", "guild_id, count"),
    ("swears_users", "idx_swears_users_rank", "guild_id, count"),
    ("voice_monthly", "idx_voice_monthly_channel", "guild_id, channel_id"),
    # A member's reset or deletion looks for their rows in every channel.
    ("keyword_channel", "idx_keyword_channel_user", "guild_id, user_id"),
    ("attachments_channels", "idx_attachments_channels_user", "guild_id, user_id"),
    ("emojis_channels", "idx_emojis_channels_user", "guild_id, user_id"),
    ("swears_channels", "idx_swears_channels_user", "guild_id, user_id"),
    # /kept_data, which anyone can use, and the owner's data commands look for a person in every server. These are the tables /kept_data reads and the biggest ones that name people.
    ("count_ignored_users", "idx_count_ignored_users_user", "user_id"),
    ("keyword_users", "idx_keyword_users_user", "user_id"),
    ("daily_counts", "idx_daily_counts_user", "user_id"),
    ("daily_keywords", "idx_daily_keywords_user", "user_id"),
    ("jar_days", "idx_jar_days_user", "user_id"),
    ("jar_fines", "idx_jar_fines_user", "user_id"),
)


# What the start-up needs besides the schema, read in the same round trip as it (`create_tables`): whether the update note was turned on already (UPDATE_NOTICE_MARK), and every banned ID for bot.blacklisted. Both tables are in every database WordCounter has started on; a new one lacks them until `create_tables` makes them, and MySQL's error 1146 (no such table) then sends the start the long way, once.
STARTUP_READS = (
    ("SELECT value FROM db_meta WHERE name = ?", (UPDATE_NOTICE_MARK,)),
    ("SELECT target_id FROM blacklist", ()),
)
NO_SUCH_TABLE = 1146


def _schema_text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


# MySQL's refusals of a column (1060) and an index (1061) that is there already: another process, such as the one a restart is replacing, added it after this one read the schema.
ALREADY_THERE_CODES = frozenset({1060, 1061})


def _already_there(error: DatabaseError) -> bool:
    return bool(error.args) and error.args[0] in ALREADY_THERE_CODES


# How many rows of one table the database may refuse one after the other before the writing stops looking for the good ones between them. By then the table most likely refuses everything, and each row takes about four round trips while every other write of counts waits.
REFUSED_IN_A_ROW = 20
# asyncmy's OperationalErrors that a row, or the statement written for it, gets every time it is sent: a column that isn't there, a value that is wrong, too long or out of range, and a CHECK that fails (MySQL's 3819, MariaDB's 4025).
ROW_REFUSED_CODES = frozenset({1054, 1292, 1366, 1406, 1690, 3819, 4025})


def _counts_wait(error: BaseException) -> bool:
    """Whether waiting counts that failed with `error` before their commit go back to wait. True for a cancelled task, a lost connection, and a refusal that has nothing to do with the counts and may pass (a deadlock, a lock waited for too long, a full disk, a missing right). False when the same row would be refused every time, which would hold back every count behind it."""
    if not isinstance(error, Exception) or sql_batch.connection_lost(error):
        return True
    return isinstance(error, sql_batch.errors.OperationalError) and error.args[0] not in ROW_REFUSED_CODES


def _commit_unknown(error: BaseException) -> bool:
    """Whether counts whose COMMIT failed with `error` may have been saved all the same. False only for one MySQL refused or never got, which surely saved nothing."""
    return not isinstance(error, DatabaseError) or answer_lost(error)


class _Planned:
    """Stands in for a session while a batch is planned: each statement is kept in order, an executemany as one multi-row statement where it can be, to be sent together (`Session.run_many`)."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.statements.append((sql, tuple(params)))

    async def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        self.statements.extend(sql_batch.many_rows(sql, list(rows), mark="?"))


# One member's totals in a server, as `get_user_full_stats` returns them: words, messages, attachments, emojis, then (keyword, count) pairs. Each takes (guild_id, user_id).
USER_TOTALS_SQL = (
    "SELECT count FROM server WHERE guild_id = ? AND user_id = ?",
    "SELECT messages FROM message_user WHERE guild_id = ? AND user_id = ?",
    "SELECT count FROM attachments_users WHERE guild_id = ? AND user_id = ?",
    "SELECT count FROM emojis_users WHERE guild_id = ? AND user_id = ?",
    "SELECT keyword, count FROM keyword_user WHERE guild_id = ? AND user_id = ? AND count > 0",
)
# One member's monthly rows and monthly keyword rows, which `_build_monthly_breakdown` puts together. Each takes (guild_id, user_id).
USER_MONTHS_SQL = (
    """
    SELECT year, month, channel_id, words, messages, attachments, emojis
    FROM monthly_user_stats
    WHERE guild_id = ? AND user_id = ?
    ORDER BY year DESC, month DESC, words DESC
    """,
    """
    SELECT year, month, channel_id, keyword, count
    FROM monthly_user_keywords
    WHERE guild_id = ? AND user_id = ? AND count > 0
    """,
)
# A member's voice time: all time, then by UTC month. Each takes (guild_id, user_id).
USER_VOICE_SQL = (
    "SELECT seconds FROM voice_users WHERE guild_id = ? AND user_id = ?",
    "SELECT year, month, SUM(seconds) FROM voice_monthly WHERE guild_id = ? AND user_id = ? GROUP BY year, month",
)


def _user_voice(total: Any, months: Any) -> tuple[int, dict[tuple[int, int], int]]:
    """The answers to USER_VOICE_SQL as (seconds of all time, {(year, month): seconds})."""
    return (
        int(total.rows[0][0]) if total.rows else 0,
        {(int(year), int(month)): int(seconds) for year, month, seconds in months.rows},
    )


def _user_totals(outcomes: Sequence[sql_batch.Outcome]) -> tuple[int, int, int, int, list[tuple[str, int]]]:
    """The answers to USER_TOTALS_SQL as (words, messages, attachments, emojis, keywords), with 0 for a member with no row."""
    words, messages, attachments, emojis = (
        out.rows[0][0] if out.rows and out.rows[0][0] is not None else 0 for out in outcomes[:4]
    )
    return words, messages, attachments, emojis, outcomes[4].rows


class WordCounterDatabase(
    SwearJarQueries, StoredDataQueries, WebSessionQueries, StatsPanelQueries, BannerQueries, AnalyticsQueries
):
    """The bot's database, available as `bot.db`.

    `self.db` is the open `Session` of the current task and exists only inside `async with self.db_session:`, which borrows a pool connection and commits when the block ends. Blocks of different tasks run side by side on their own connections. Public methods that read or write open their own block, so they can't be called from inside one: SessionPool refuses a second block in the same task.

    Which blocks wait for which (`_guild_lock` and `_flush_lock`, always taken in that order):
    - Plain reads wait for nothing. Reads of the counter tables write the waiting counts first (`flush_activity`), so they see every message counted so far.
    - A block that reads a server's rows and writes back what it worked out from them (keywords, tracking periods, the jar's languages, fines and daily pay, an analysis run) holds that server's `_guild_lock`, so two of them for one server never interleave while other servers carry on.
    - Every write to the counter tables (the waiting counts, a message written straight away, the jar's day counts, fines and daily pay, analysis results, resets and deletions) holds `_flush_lock`, so they never run at once and a reset or deletion is ordered against the counts.

    Methods that start with an underscore expect the caller to have a block open already, except `_write`, which opens its own.
    """

    def __init__(self, bot) -> None:
        self.pool = None
        # The current task's open block, as (task, session); `db` reads it. SessionPool sets it as a block opens and resets it by its token as the block ends.
        self.session_var: contextvars.ContextVar[tuple[asyncio.Task | None, Session] | None] = contextvars.ContextVar(
            "wc_db_session", default=None
        )
        self.db_session = SessionPool(self)
        # Opening the pool is done once even when several blocks ask for it at the same moment.
        self._connect_lock = asyncio.Lock()
        # Set as the pool opens and cleared once the tables are there, so a caller that finds the pool open during the set-up, or after one that failed, waits for the tables or makes them (`ensure_connected`).
        self._tables_due = False
        # Setting the database up is done by one caller at a time. Taken before `_connect_lock`, which `close` waits for.
        self._setup_lock = asyncio.Lock()
        # Set by main.py from before the website loads until the tables are ready and the blacklist is loaded, so a website request meanwhile fails at once (ensure_connected) instead of waiting, racing the set-up or being answered without the blacklist.
        self.waiting_at_start = False
        # Set as `begin_closing` begins, so counts that still arrive join its last write or are reported lost and start no flusher that would outlive it, and nothing opens a pool or a keep-warm task any more.
        self._closing = False
        # Set by `close` once its last write is done, so nothing still running at shutdown (a website request, a straggling task) opens a new pool after it.
        self._closed = False
        # Writes to the counter tables, one at a time (see the class docstring). It is taken after a server's lock, never before.
        self._flush_lock = asyncio.Lock()
        # One lock per server, alive while it is held or waited for (never pruned by `locked()`, which is also false between a release and the next waiter running).
        self._guild_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
        self.bot = bot
        # What every message needs and almost never changes, per server: (time read, watched IDs, ignored IDs) and (time read, keywords). They last KEPT_SECONDS at most, so a change made some way `forget_kept` didn't see still shows up soon, and each keeps MAX_KEPT_GUILDS servers at most.
        self._config_kept: OrderedDict[int, tuple[float, set[int], set[int]]] = OrderedDict()
        self._keywords_kept: OrderedDict[int, tuple[float, list[str]]] = OrderedDict()
        # The same for a server's counting rules (rules.ServerRules: its settings and keyword rules).
        self._rules_kept: OrderedDict[int, tuple[float, ServerRules]] = OrderedDict()
        # The same for its tracking periods, reset markers and list history, which every edit and delete asks for (`get_kept_history`).
        self._history_kept: OrderedDict[int, tuple[float, CountHistory]] = OrderedDict()
        # How many changes `forget_kept` has seen, for every server and per server (MAX_KEPT_GUILDS servers at most; a server not listed counts as 0).
        self._kept_epoch = 0
        self._guild_epochs: OrderedDict[int, int] = OrderedDict()
        # What `forget_kept` calls with its server ID (None for any server), for whoever acts on a change as soon as it is saved: the voice time cog. They must not wait or raise.
        self.forget_listeners: list[Callable[[int | None], None]] = []
        # How many times counts were deleted (a reset, a re-analysis, a server wipe, a data deletion), for every server and per server (MAX_KEPT_GUILDS servers at most; a server not listed counts as 0), so what keeps a running total (keyword alerts) knows to read it again (`counts_version`).
        self._counts_cleared_all = 0
        self._counts_cleared: OrderedDict[int, int] = OrderedDict()
        # The same for the times /analyze_chat added keyword counts (`counts_added`).
        self._counts_added_all = 0
        self._counts_added: OrderedDict[int, int] = OrderedDict()
        # Reads of those in flight, per (what, server) with the epoch they began in: everyone who asks meanwhile waits for the same read (`_read_once`).
        self._kept_reads: dict[tuple[str, int], tuple[tuple[int, int], asyncio.Future[Any]]] = {}
        # The totals every status line and home page view asks for, which sum whole tables, how many times they were forgotten (`forget_global_totals`), the last read that failed, and the lock that makes callers share one read.
        self._totals_kept: tuple[float, tuple[int, int]] | None = None
        self._totals_epoch = 0
        self._totals_failed: tuple[float, Exception] | None = None
        self._totals_lock = asyncio.Lock()
        # The same for the slow parts of the owner's analytics page (web/analytics.py, `owner_parts`), as (when each is too old, the answer), and the lock its readers take turns with.
        self.owner_kept: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self.owner_lock = asyncio.Lock()
        # Counts waiting to be written (see activity_buffer.py), the task that writes them every few seconds, and when a loss was last logged.
        self._activity = ActivityBuffer(ACTIVITY_KEY_NAMES)
        # The latest deletions of counts, which a message being worked on meanwhile mustn't undo (`clearing`).
        self._clearings = Clearings()
        self._flusher: asyncio.Task | None = None
        self._activity_logged = float("-inf")
        # Keeps a few connections open while the bot is quiet (keep_warm.py).
        self._keeper: asyncio.Task | None = None
        # Website sessions found alive or missing a moment ago, and the look-ups under way (see web_sessions.py).
        self._web_kept: OrderedDict[str, tuple[float, int | None]] = OrderedDict()
        self._web_looking: dict[str, asyncio.Task[int | None]] = {}
        self._web_epoch = 0
        self._web_pruned = float("-inf")
        self._web_servers: dict[int, tuple[float, list[dict[str, Any]], asyncio.TimerHandle | None]] = {}
        # (server, member) pairs known to have seen the update note, so each command doesn't ask the database again (MAX_NOTICE_SEEN at most).
        self._notice_seen: OrderedDict[tuple[int, int], None] = OrderedDict()
        # How many times `forget_update_notice_seen` ran, so an answer read before one of them isn't kept after it.
        self._notice_epoch = 0

    @property
    def db(self) -> Session | None:
        """The session of the block the current task has open, or None outside one. A task started from inside a block copies the context but is a different task, so it gets None, never its parent's session."""
        held = self.session_var.get()
        return held[1] if held is not None and held[0] is running_task() else None

    @db.setter
    def db(self, session: Session | None) -> None:
        # Only tests stand in for a block this way; SessionPool sets session_var itself, with a token it resets.
        self.session_var.set(None if session is None else (running_task(), session))

    def note_counts_cleared(self, guild_id: int | None = None) -> None:
        """Records that one server's counts, or anyone's (None), were just deleted, and drops the numbers added up over every server, which held them."""
        self.forget_global_totals()
        if guild_id is None:
            self._counts_cleared_all += 1
        elif _keep_bounded(self._counts_cleared, guild_id, self._counts_cleared.get(guild_id, 0) + 1):
            # A dropped server's count reads as 0 again, which a total kept before its first deletion would match; moving the shared count on makes every kept total be read again instead.
            self._counts_cleared_all += 1

    def forget_global_totals(self) -> None:
        """Drops the kept totals of the status line, the home page and the owner's analytics page, and the kept global lookups, so a server that stopped sharing its numbers or had counts deleted is out of them at once. One still being read isn't kept either."""
        self._totals_epoch += 1
        self._totals_kept = None
        # A new dict, not an emptied one: a read under way puts its answer in the old one.
        self.owner_kept = {}
        forget_global()

    def counts_version(self, guild_id: int) -> tuple[int, int]:
        """Changes whenever the server's counts are deleted, and now and then when another server's are; a total kept beside an older version is read again."""
        return (self._counts_cleared_all, self._counts_cleared.get(guild_id, 0))

    def _note_counts_added(self, guild_id: int, results: Mapping[int, UserActivity]) -> None:
        """Records that analysis results with keyword counts were written, or may have been when their COMMIT failed."""
        if any(activity[1] for activity in results.values()) and _keep_bounded(
            self._counts_added, guild_id, self._counts_added.get(guild_id, 0) + 1
        ):
            # A dropped server reads as 0 again, as in `note_counts_cleared`.
            self._counts_added_all += 1

    def counts_added(self, guild_id: int) -> tuple[int, int]:
        """Changes whenever /analyze_chat adds keyword counts of old messages, and now and then when it does in another server; a total kept beside an older version is read again. It isn't part of `counts_version`, because nothing that was counted is gone."""
        return (self._counts_added_all, self._counts_added.get(guild_id, 0))

    @contextlib.contextmanager
    def clearing(self, guild_id: int = 0, user_id: int | None = None, channel_id: int | None = None) -> Iterator[int]:
        """Around a deletion of counts that holds `_flush_lock`: from here on nothing is counted for a message sent before this moment that the deletion covers (Clearings; a `guild_id` of 0 is every server). Yields the moment as a snowflake, for the reset marker, so memory and the marker agree on which messages were wiped. What is waiting as it begins must be written or dropped before anything else can be counted, so take it with no await in between. A deletion that fails keeps out what was being worked on all the same, since it may have been saved."""
        scope, before = (guild_id, user_id or 0, channel_id or 0), now_snowflake()
        self._clearings.begin(scope, before)
        try:
            yield before
        finally:
            self._clearings.end(scope)

    def counting_since(self) -> int:
        """The moment to give `queue_activity` as `since`. Ask for it before reading what decides an edit's or a delete's change, so counts deleted after that are left alone."""
        return self._clearings.ended

    def _guild_lock(self, guild_id: int) -> asyncio.Lock:
        """The lock that runs one server's read-then-write blocks one at a time. Take it before `_flush_lock`, never after."""
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = self._guild_locks[guild_id] = asyncio.Lock()
        return lock

    async def connect_pool(self) -> None:
        """Opens the pool and its keep-warm task, once. Raises DatabaseClosed (a ConnectionError) from the moment `begin_closing` begins, which every block that finds no pool (SessionPool) and `ensure_connected` come through, so the pool is never opened again at shutdown and no keep-warm task outlives it."""
        async with self._connect_lock:
            if self._closing or self._closed:
                raise resilience.DatabaseClosed("database is closed")
            if self.pool is None:
                pool = await create_pool()
                if self._closing or self._closed:
                    # The shutdown began while this waited for the server, so the pool is nobody's: its connections end here instead of staying open until the process does, and at once, since nothing bounds a wait for a server that stopped answering.
                    close_at_once(pool)
                    raise resilience.DatabaseClosed("database is closed")
                self.pool, self._tables_due = pool, True
            if self._keeper is None or self._keeper.done():
                self._keeper = asyncio.get_running_loop().create_task(
                    keep_warm(self.pool, on_answer=self.db_session.mark_used)
                )

    async def connect(self) -> set[int]:
        """Opens the pool and readies the database (`initialize_database`), after anyone else who is doing so. Returns every banned user and server ID, which main.py loads into bot.blacklisted."""
        async with self._setup_lock:
            return await self._set_up()

    async def _set_up(self) -> set[int]:
        """What `connect` does, for a caller that holds `_setup_lock`."""
        await self.connect_pool()
        return await self.initialize_database()

    async def ensure_connected(self) -> None:
        """Opens the pool and creates the tables if that hasn't happened yet, or waits for whoever is doing it. Public methods call it before they open a block. Until the start-up has the tables ready and the blacklist loaded (the website is up before that) it raises DatabaseUnavailable, and once `close` has run DatabaseClosed (both ConnectionErrors, from resilience.py), at once instead of waiting or opening a new pool. The pool being open isn't enough: it opens before the tables are checked, and stays open when that check fails and is tried again."""
        if self._closed:
            raise resilience.DatabaseClosed("database is closed")
        if self.waiting_at_start:
            raise resilience.DatabaseUnavailable("the database isn't ready yet")
        if self.pool is None or self._tables_due:
            async with self._setup_lock:
                if self.pool is None or self._tables_due:
                    await self._set_up()

    async def begin_closing(self) -> None:
        """Ends the keep-warm task and the flusher and starts neither again; counts that still arrive wait for the last write (`close`). main.py calls it before the cogs unload, because a flusher whose write hangs holds `_flush_lock`, which the swear jar's last save needs. The flusher is waited for, so the batch it was writing is back with the waiting counts before the last write takes them."""
        self._closing = True
        keeper, self._keeper = self._keeper, None
        flusher, self._flusher = self._flusher, None
        await background.close_all([keeper, flusher], "database")

    async def close(self) -> None:
        """Writes the waiting counts one last time (at most SHUTDOWN_FLUSH_SECONDS), then marks the database closed, drops the kept website server lists and closes the pool, also when it is cancelled partway. A pool that never opened isn't opened for it. main.py calls it after every cog has unloaded, so what they handed over at unload is in that last write."""
        try:
            await self.begin_closing()
            await self._write_last()
        finally:
            self._closed = True
            # Their timers run for up to an hour and would hold the lists until then.
            self.forget_web_servers()
            await self._close_pool()

    async def _write_last(self) -> None:
        """Writes the waiting counts, for `close`. What can't be written is logged as lost."""
        if self.pool is None:
            # A start that ended before the database answered. Writing would open a pool and set the database up in the middle of the shutdown, for the website's few answers during the wait.
            if self._activity:
                log.warning(
                    "%s counts are lost: WordCounter stopped before its database connected", f"{self._activity.count:,}"
                )
        else:
            try:
                # While the database is still open, or the counts that were still waiting would be lost. A write cut off by the time limit puts its counts back (or, mid-commit, waits for the commit), and they are reported lost below.
                rest = background.CUT_OFF_SECONDS + POOL_CLOSE_SECONDS
                limit = max(0.0, background.time_left(SHUTDOWN_FLUSH_SECONDS + rest) - rest)
                await background.save_within(self.flush_activity(), "waiting counts", limit)
            except Exception as error:
                # Nothing waits when the write got through just as its time ran out, or when its commit's outcome isn't known, which has been logged.
                if self._activity:
                    log.error(
                        "%s counts that were still waiting couldn't be saved at shutdown and are lost: %s",
                        f"{self._activity.count:,}",
                        _error_summary(error),
                    )
            else:
                # Queued while the last write ran, by something that was still running.
                if self._activity:
                    log.error(
                        "%s counts queued during the last write at shutdown are lost", f"{self._activity.count:,}"
                    )

    async def _close_pool(self) -> None:
        """Closes the pool within POOL_CLOSE_SECONDS, or at once when that isn't enough or the wait is cancelled."""
        pool = None
        try:
            async with asyncio.timeout(POOL_CLOSE_SECONDS):
                # A connect still under way ends first and closes the pool it opened (`connect_pool`). It can take DATABASE_CONNECT_SECONDS, so it is waited for only within this bound.
                async with self._connect_lock:
                    pool, self.pool = self.pool, None
                if pool is not None:
                    pool.close()
                    await pool.wait_closed()
        except TimeoutError:
            if pool is None:
                log.warning("A connection to the database was still being opened after %.1f s", POOL_CLOSE_SECONDS)
            else:
                log.warning("Database connection was still in use after %.1f s; closing it", POOL_CLOSE_SECONDS)
                close_at_once(pool)
        except BaseException:
            if pool is None:
                pool, self.pool = self.pool, None
            if pool is not None:
                close_at_once(pool)
            raise

    def _epoch_for(self, guild_id: int) -> tuple[int, int]:
        guild_epochs = getattr(self, "_guild_epochs", None)
        return (self._kept_epoch, guild_epochs.get(guild_id, 0) if guild_epochs is not None else 0)

    def forget_kept(self, guild_id: int | None = None) -> None:
        """Drops what is kept in memory of the tracking settings, keywords, counting rules, tracking periods, reset markers and list history, for one server or all of them. A block that wrote to those tables calls it right after a commit of its own and when it ends, however it ends and whichever method wrote (`Session.forget_kept`). A read that began before the change and ends after it sees the new epoch and doesn't store its old rows. The `forget_listeners` hear of it last, when nothing old is kept any more."""
        if guild_id is None:
            self._kept_epoch += 1
            self._config_kept.clear()
            self._keywords_kept.clear()
            getattr(self, "_rules_kept", {}).clear()
            getattr(self, "_history_kept", {}).clear()
        else:
            guild_epochs = getattr(self, "_guild_epochs", None)
            if guild_epochs is None:
                guild_epochs = self._guild_epochs = OrderedDict()
            if _keep_bounded(guild_epochs, guild_id, guild_epochs.get(guild_id, 0) + 1):
                # A dropped server's count reads as 0 again, which a read that began before its last change could match; moving the shared count on makes every read in flight miss instead.
                self._kept_epoch += 1
            self._config_kept.pop(guild_id, None)
            self._keywords_kept.pop(guild_id, None)
            getattr(self, "_rules_kept", {}).pop(guild_id, None)
            getattr(self, "_history_kept", {}).pop(guild_id, None)
        for heard in getattr(self, "forget_listeners", ()):
            heard(guild_id)

    async def _change_tables(self, creates: Sequence[str], additions: Sequence[tuple[str, str]]) -> None:
        """Runs the CREATE TABLE statements and then the additions, given as (table, its ADD COLUMN or ADD INDEX clause), in one round trip with one ALTER TABLE per table. A table or column the server refuses is raised, and so is a lost connection. An index only makes reads faster, so one it refuses (a full disk, no permission) is logged and left for the next start. Call it inside a block."""
        clauses: dict[str, list[str]] = {}
        for table, clause in additions:
            clauses.setdefault(table, []).append(clause)
        statements = [*creates, *(f"ALTER TABLE `{table}` {', '.join(adds)}" for table, adds in clauses.items())]
        if not statements:
            return
        try:
            await self.db.run_many([(statement, ()) for statement in statements])
        except DatabaseError as error:
            if sql_batch.connection_lost(error):
                raise
            # MySQL refuses the whole ALTER TABLE when it refuses one of its clauses, and runs nothing after it, so the tables are made again (each only if it isn't there) and then each clause is tried by itself, the ones that got through included.
            if creates:
                await self.db.run_many([(statement, ()) for statement in creates])
            for table, clause in additions:
                try:
                    await self.db.execute(f"ALTER TABLE `{table}` {clause}")
                except DatabaseError as refused:
                    if _already_there(refused):
                        continue
                    if sql_batch.connection_lost(refused) or not clause.startswith("ADD INDEX"):
                        raise
                    clauses[table].remove(clause)
                    log.warning(
                        "The database refused an index, so some reads stay slower until a start can add it: %s, %s (%s)",
                        table,
                        clause,
                        refused,
                    )
        for table, adds in clauses.items():
            if not adds:
                continue
            log.info("Changed the table %s: %s", table, ", ".join(adds))

    async def create_tables(self) -> tuple[bool, set[int]] | None:
        """Makes the tables, columns and indexes the database lacks. Returns what STARTUP_READS read in the same round trip, as (whether the update note was turned on already, every banned ID), or None when the database lacked their tables before this (a new one), so the caller reads them now that they exist."""
        schema_reads = [
            ("SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()", ()),
            (
                "SELECT DISTINCT TABLE_NAME, INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE()",
                (),
            ),
        ]
        async with self.db_session:
            # What is there is read first, so a database that lacks nothing is sent no change at all. The start-up's other reads ride along.
            try:
                columns_out, indexes_out, mark_out, banned_out = await self.db.run_many([*schema_reads, *STARTUP_READS])
                startup: tuple[bool, set[int]] | None = (bool(mark_out.rows), {int(row[0]) for row in banned_out.rows})
            except asyncmy_errors.ProgrammingError as error:
                # MySQL ran the schema reads and stopped at the missing table, leaving nothing unread on the connection (sql_batch.must_close_connection), and nothing was written, so the block goes on.
                if not (error.args and error.args[0] == NO_SUCH_TABLE):
                    raise
                columns_out, indexes_out = await self.db.run_many(schema_reads)
                startup = None
            col_rows = [
                (_schema_text(table).lower(), _schema_text(column).lower()) for table, column in columns_out.rows
            ]
            existing = {table for table, _ in col_rows}
            present = set(col_rows)
            present_indexes = {
                (_schema_text(table).lower(), _schema_text(index_name).lower())
                for table, index_name in indexes_out.rows
            }
            creates = [
                statement
                for statement in EVERY_TABLE
                if (named := CREATED_TABLE.match(statement)) is None or named.group(1).lower() not in existing
            ]
            # A table made just now has all of these already, so only one that was there before can lack any. The columns go first, since an index may be on one of them.
            additions = [
                (table, f"ADD COLUMN `{column}` {definition}")
                for table, column, definition in ADDED_COLUMNS
                if table.lower() in existing and (table.lower(), column.lower()) not in present
            ]
            additions += [
                (table, f"ADD INDEX `{index_name}` ({columns_sql})")
                for table, index_name, columns_sql in ADDED_INDEXES
                if table.lower() in existing and (table.lower(), index_name.lower()) not in present_indexes
            ]
            await self._change_tables(creates, additions)
            if "channels" in existing and "list_history" not in existing:
                # A stop between the two leaves the table empty, which takes every channel as counted since its server was.
                await self.db.run_many(list_history.first_statements(now_snowflake()))
                await self.db.commit()
        return startup

    async def initialize_database(self) -> set[int]:
        """Creates the tables, adds the columns and indexes that older databases lack, and turns the update note on once for the servers that used WordCounter before it. Returns every banned user and server ID. On a database that has its tables this is one round trip."""
        startup = await self.create_tables()
        self._tables_due = False
        if startup is None:
            await self._mark_update_notice()
            return await self.blacklisted_ids()
        marked, banned = startup
        if not marked:
            await self._mark_update_notice(marked=False)
        return banned

    async def _mark_update_notice(self, marked: bool | None = None) -> None:
        """Once per database (the `db_meta` row UPDATE_NOTICE_MARK), turns the update note on for every server that has tracked channels, keywords or word counts from before it. A server that starts using WordCounter later never sees it. `marked` is whether the row is there, when the caller has read it already (False skips that read); None reads it."""
        async with self.db_session:
            if marked is None:
                cursor = await self.db.execute("SELECT value FROM db_meta WHERE name = ?", (UPDATE_NOTICE_MARK,))
                marked = await cursor.fetchone() is not None
            if marked:
                return
            await self.db.run_many(
                [
                    (
                        "INSERT IGNORE INTO guild_settings (guild_id, name, value) SELECT guild_id, ?, '1' FROM "
                        "(SELECT guild_id FROM channels UNION SELECT guild_id FROM keyword UNION SELECT guild_id FROM server) AS earlier",
                        (UPDATE_NOTICE,),
                    ),
                    (
                        "INSERT IGNORE INTO db_meta (name, value) VALUES (?, ?)",
                        (UPDATE_NOTICE_MARK, str(int(time.time()))),
                    ),
                ]
            )
            await self.db.commit()

    async def dismiss_update_notice(self, guild_id: int) -> None:
        """Hides the update note for the server, on /settings, the website and after commands, and deletes the record of who has seen it."""
        try:
            await self._write(
                [
                    ("DELETE FROM guild_settings WHERE guild_id = ? AND name = ?", [(guild_id, UPDATE_NOTICE)]),
                    ("DELETE FROM update_notice_seen WHERE guild_id = ?", [(guild_id,)]),
                ],
                kept_guild=guild_id,
            )
        finally:
            # Also when it failed: a commit whose answer was lost may have saved it.
            self.forget_update_notice_seen(guild_id)

    async def update_notice_seen(self, guild_id: int, user_id: int) -> bool:
        """Whether the member has seen the update note in the server. A yes is kept in memory, unless the note was hidden or data deleted while it was read; a no is read again next time."""
        key = (guild_id, user_id)
        if key in self._notice_seen:
            self._notice_seen.move_to_end(key)
            return True
        epoch = self._notice_epoch
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("SELECT 1 FROM update_notice_seen WHERE guild_id = ? AND user_id = ?", key)
            seen = await cursor.fetchone() is not None
        if seen and epoch == self._notice_epoch:
            self._remember_notice_seen(key)
        return seen

    async def mark_update_notice_seen(self, guild_id: int, user_id: int) -> None:
        """Saves that the member has seen the update note in the server, only while the note's row is there: both run under the server's lock, which hiding the note takes too, so a note hidden meanwhile leaves no row behind. The note's row is read by itself rather than inside the INSERT, because the session takes any write that names guild_settings for a change to the server's rules and forgets the ones it keeps."""
        epoch = self._notice_epoch
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            cursor = await self.db.execute(
                "SELECT 1 FROM guild_settings WHERE guild_id = ? AND name = ?", (guild_id, UPDATE_NOTICE)
            )
            if await cursor.fetchone() is None:
                return
            await self.db.execute(
                "INSERT IGNORE INTO update_notice_seen (guild_id, user_id, seen_at) VALUES (?, ?, ?)",
                (guild_id, user_id, time.time()),
            )
            await self.db.commit()
        if epoch == self._notice_epoch:
            self._remember_notice_seen((guild_id, user_id))

    def _remember_notice_seen(self, key: tuple[int, int]) -> None:
        self._notice_seen[key] = None
        self._notice_seen.move_to_end(key)
        while len(self._notice_seen) > MAX_NOTICE_SEEN:
            self._notice_seen.popitem(last=False)

    def forget_update_notice_seen(self, target_id: int) -> None:
        """Drops what memory holds about who has seen the update note, for a server's ID or a user's (an ID is never both). Answers still being read are not kept either."""
        self._notice_epoch += 1
        for key in [key for key in self._notice_seen if target_id in key]:
            del self._notice_seen[key]

    async def _fetch_value(self, sql: str, params: Sequence[Any]) -> int:
        """Returns the first column of the first row, or 0 when there is no row or the value is NULL (a SUM over no rows). Call it inside a block."""
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        return row[0] if row and row[0] is not None else 0

    async def _write(
        self,
        statements: Statements,
        sync_tracking_for: int | None = None,
        kept_guild: int | None = None,
        guild: int | None = None,
        drain: bool = False,
        lock_held: bool = False,
        sync_lists: bool = False,
    ) -> None:
        """Plans all (sql, rows) pairs into batched statements and runs them in one transaction (and one round trip up to MAX_BYTES) and commits. It opens its own block, so don't call it from inside one. Pass `sync_tracking_for` when the statements change a server's channels, so its tracking period is opened or closed in the same transaction, and `sync_lists` with `kept_guild` when they change any of `list_history.LISTS`, so the change is noted there. With no rows to write it returns at once, without a connection, unless `drain` asks for the waiting counts to be written.

        The block holds the server's `_guild_lock` when `guild`, `sync_tracking_for` or `kept_guild` names one, and with `drain` also `_flush_lock`, writing the waiting counts first: pass it for a reset, which has to be ordered against the counts. Pass `lock_held` when the caller already holds the server's `_guild_lock` (it isn't re-entrant) because it read what it writes under it.
        """
        planned = _Planned()
        for sql, rows in statements:
            await planned.executemany(sql, list(rows))
        if not planned.statements and not drain:
            return
        await self.ensure_connected()
        guild_id = next((value for value in (guild, sync_tracking_for, kept_guild) if value is not None), None)
        async with contextlib.AsyncExitStack() as held:
            if guild_id is not None and not lock_held:
                await held.enter_async_context(self._guild_lock(guild_id))
            if drain:
                await held.enter_async_context(self._flush_lock)
                await self._flush_held()
            async with self.db_session:
                if kept_guild is not None:
                    self.db.kept_scope = kept_guild
                if sync_lists:
                    for sql, rows in list_history.sync_statements(kept_guild, now_snowflake()):
                        await planned.executemany(sql, rows)
                if planned.statements:
                    await self.db.run_many(planned.statements)
                if sync_tracking_for is not None:
                    await self._sync_tracking_period(sync_tracking_for)
                await self.db.commit()

    async def _sync_tracking_period(self, guild_id: int) -> None:
        """Keeps tracking_periods in step with `channels`: a period opens when the first channel is switched on and closes when the last one is switched off."""
        enabled_out, open_out = await self.db.run_many(
            [
                ("SELECT COUNT(*) FROM channels WHERE guild_id = ?", (guild_id,)),
                ("SELECT COUNT(*) FROM tracking_periods WHERE guild_id = ? AND ended IS NULL", (guild_id,)),
            ]
        )
        enabled = enabled_out.rows[0][0] if enabled_out.rows and enabled_out.rows[0][0] is not None else 0
        is_open = open_out.rows[0][0] if open_out.rows and open_out.rows[0][0] is not None else 0
        if enabled and not is_open:
            # A period that ended in this very millisecond has the same key, and goes on.
            await self.db.execute(
                "INSERT INTO tracking_periods (guild_id, started, ended) VALUES (?, ?, NULL) ON DUPLICATE KEY UPDATE ended = NULL",
                (guild_id, now_snowflake()),
            )
        elif is_open and not enabled:
            await self.db.execute(
                "UPDATE tracking_periods SET ended = ? WHERE guild_id = ? AND ended IS NULL",
                (now_snowflake(), guild_id),
            )

    async def _guilds_without_period(self) -> set[int]:
        """The servers with tracking on and no open tracking period."""
        cursor = await self.db.execute(
            "SELECT DISTINCT c.guild_id FROM channels c LEFT JOIN tracking_periods tp ON tp.guild_id = c.guild_id AND tp.ended IS NULL WHERE tp.guild_id IS NULL"
        )
        return {guild_id for (guild_id,) in await cursor.fetchall()}

    async def ensure_tracking_periods(self, guild_starts: dict[int, int]) -> None:
        """Opens a tracking period for every server in `guild_starts` with tracking on and no open one, from the snowflake given for it (start-up passes when the bot joined). They are written in one batch, under those servers' locks and only where one is still missing by then, so tracking switched on or off meanwhile keeps its own period."""
        if not guild_starts:
            return
        await self.ensure_connected()
        async with self.db_session:
            missing = await self._guilds_without_period() & guild_starts.keys()
        if not missing:
            return
        async with contextlib.AsyncExitStack() as held:
            # Everything else holds one server's lock at a time, so taking several can't end in two tasks waiting for each other.
            for guild_id in sorted(missing):
                await held.enter_async_context(self._guild_lock(guild_id))
            async with self.db_session:
                missing &= await self._guilds_without_period()
                if missing:
                    await self.db.executemany(
                        "INSERT INTO tracking_periods (guild_id, started, ended) VALUES (?, ?, NULL) ON DUPLICATE KEY UPDATE ended = NULL",
                        [(guild_id, guild_starts[guild_id]) for guild_id in sorted(missing)],
                    )
                    await self.db.commit()

    async def get_kept_history(self, guild_id: int) -> CountHistory:
        """The same as `get_count_history`, for edits and deletes: kept for KEPT_SECONDS, dropped when a change to it is committed, and used past its time while the database can't be reached, like the tracking settings are. Don't change what it returns."""
        kept = self._history_kept.get(guild_id)
        if kept is not None and time.monotonic() - kept[0] < KEPT_SECONDS:
            _touch(self._history_kept, guild_id)
            return kept[1]

        async def read(epoch: tuple[int, int]) -> CountHistory:
            history = await self.get_count_history(guild_id)
            if epoch == self._epoch_for(guild_id):
                _keep_bounded(self._history_kept, guild_id, (time.monotonic(), history))
            return history

        return await resilience.kept_while_down(
            lambda: self._read_once("history", guild_id, read),
            kept[1] if kept is not None else None,
            "a server's tracking periods",
        )

    async def get_count_history(self, guild_id: int) -> CountHistory:
        """Returns the server's tracking periods as (started, ended), its reset markers as {(user_id, channel_id): reset_at}, with 0 meaning all users or all channels, and which channels its lists counted when. The analysis skips messages inside a period unless a reset marker says their counts were wiped or the lists of that time left their channel out."""
        await self.ensure_connected()
        async with self.db_session:
            period_rows, reset_rows, list_rows = await self.db.run_many(
                [
                    ("SELECT started, ended FROM tracking_periods WHERE guild_id = ?", (guild_id,)),
                    ("SELECT user_id, channel_id, reset_at FROM count_resets WHERE guild_id = ?", (guild_id,)),
                    list_history.read_statement(guild_id),
                ]
            )
        periods = [(row[0], row[1]) for row in period_rows.rows]
        resets = {(row[0], row[1]): row[2] for row in reset_rows.rows}
        return periods, resets, ListHistory(list_rows.rows)

    async def get_settled_history(self, guild_id: int) -> CountHistory:
        """The same as `get_count_history`, for an analysis: read under the server's lock, so a reset that was let through before the analysis claimed the server has written its markers. A reset that asks later is refused."""
        await self.ensure_connected()
        async with self._guild_lock(guild_id):
            return await self.get_count_history(guild_id)

    async def get_member_coverage(
        self, guild_id: int, user_id: int
    ) -> tuple[list[tuple[int, int | None]], dict[tuple[int, int], int], bool, int | None]:
        """Returns what decides whether one member's old message was ever counted: the server's tracking periods and reset markers (as `get_count_history`), whether the member was analyzed, and when (None for a member analyzed before the time was kept). One round trip, so an edit or a delete of such a message asks once."""
        await self.ensure_connected()
        async with self.db_session:
            period_rows, reset_rows, analyzed = await self.db.run_many(
                [
                    ("SELECT started, ended FROM tracking_periods WHERE guild_id = ?", (guild_id,)),
                    ("SELECT user_id, channel_id, reset_at FROM count_resets WHERE guild_id = ?", (guild_id,)),
                    ("SELECT analyzed_at FROM analyzed_users WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)),
                ]
            )
        periods = [(row[0], row[1]) for row in period_rows.rows]
        resets = {(row[0], row[1]): row[2] for row in reset_rows.rows}
        row = analyzed.rows[0] if analyzed.rows else None
        return periods, resets, row is not None, row[0] if row else None

    async def _read_once(self, what: str, guild_id: int, load: Callable[[tuple[int, int]], Awaitable[Any]]) -> Any:
        """Runs `load(epoch)` once for everyone who asks for `what` of a server while it runs. Without this, every message that arrives while an expired value is read again starts a read of its own, each borrowing a connection. A caller joins a read only when nothing was committed since it began (the same epoch), so nobody gets rows from before a change they could already see, and a caller that is cancelled doesn't cancel the read for the others."""
        epoch = self._epoch_for(guild_id)
        key = (what, guild_id)
        flight = self._kept_reads.get(key)
        if flight is None or flight[0] != epoch:
            task = asyncio.ensure_future(load(epoch))
            flight = (epoch, task)
            self._kept_reads[key] = flight

            def done(
                finished: asyncio.Future[Any],
                key: tuple[str, int] = key,
                flight: tuple[tuple[int, int], asyncio.Future[Any]] = flight,
            ) -> None:
                if self._kept_reads.get(key) is flight:
                    del self._kept_reads[key]
                # Fetched here so an error that every caller stopped waiting for isn't reported as never retrieved.
                if not finished.cancelled():
                    finished.exception()

            task.add_done_callback(done)
        return await asyncio.shield(flight[1])

    async def get_guild_tracking_config(self, guild_id: int) -> tuple[set[int], set[int]]:
        """Returns (watched IDs, ignored IDs), as copies. Either set can hold categories as well as channels, and 1 in the watched set means the entire server. Every message asks, so the answer is kept for KEPT_SECONDS and dropped when a change to the tables is committed, and callers that ask while it is read again share that read. While the database can't be reached, an expired copy is used instead (resilience.kept_while_down), so messages are still counted into the waiting counts."""
        kept = self._config_kept.get(guild_id)
        if kept is not None and time.monotonic() - kept[0] < KEPT_SECONDS:
            _touch(self._config_kept, guild_id)
            return set(kept[1]), set(kept[2])
        stale = (kept[1], kept[2]) if kept is not None else None
        watched_ids, ignored_ids = await resilience.kept_while_down(
            lambda: self._read_once("config", guild_id, lambda epoch: self._read_tracking_config(guild_id, epoch)),
            stale,
            "a server's tracking settings",
        )
        return set(watched_ids), set(ignored_ids)

    async def _read_tracking_config(self, guild_id: int, epoch: tuple[int, int]) -> tuple[set[int], set[int]]:
        """Reads the server's tracking settings, and its counting rules in the same round trip when those aren't kept either, because a message asks for both, one after the other."""
        await self.ensure_connected()
        kept = self._rules_kept.get(guild_id)
        with_rules = kept is None or time.monotonic() - kept[0] >= KEPT_SECONDS
        async with self.db_session:
            watched, ignored, *answers = await self.db.run_many(
                [
                    ("SELECT channel_id FROM channels WHERE guild_id = ?", (guild_id,)),
                    ("SELECT channel_id FROM `ignore` WHERE guild_id = ?", (guild_id,)),
                    *(self._rules_statements(guild_id) if with_rules else ()),
                ]
            )
        watched_ids = {row[0] for row in watched.rows}
        ignored_ids = {row[0] for row in ignored.rows}
        # Only kept when nothing was committed to these tables since the read began.
        if epoch == self._epoch_for(guild_id):
            read_at = time.monotonic()
            _keep_bounded(self._config_kept, guild_id, (read_at, set(watched_ids), set(ignored_ids)))
            if with_rules:
                rules = rules_from_rows(*(answer.rows for answer in answers))
                _keep_bounded(self._rules_kept, guild_id, (read_at, rules))
        return watched_ids, ignored_ids

    async def has_tracking_enabled(self, guild_id: int) -> bool:
        watched, _ = await self.get_guild_tracking_config(guild_id)
        return bool(watched)

    async def enable_whole_server(self, guild_id: int, *, sure: bool = True) -> None:
        """Tracks the whole server, in place of the picked channels. With sure=False, picked channels that would be lost raise NotConfirmed instead."""
        async with self._guild_lock(guild_id):
            if not sure:
                watched, _ = await self.get_guild_tracking_config(guild_id)
                if watched and 1 not in watched:
                    raise NotConfirmed(f"server {guild_id} has picked channels")
            await self._write(
                [
                    ("DELETE FROM channels WHERE guild_id = ?", [(guild_id,)]),
                    ("INSERT INTO channels (guild_id, channel_id) VALUES (?, 1)", [(guild_id,)]),
                ],
                sync_tracking_for=guild_id,
                kept_guild=guild_id,
                lock_held=True,
                sync_lists=True,
            )

    async def _change_list(
        self,
        guild_id: int,
        statements: Statements,
        *,
        whole: bool,
        picked: bool = True,
        not_all_of: Collection[int] = (),
    ) -> bool:
        """Changes a server's channel lists while it is in whole server mode (`whole`) or isn't. The ignore list belongs to that mode and the picked channels to the other one. Returns False, with nothing changed, when the server is in the other mode by now, because the page the change comes from was drawn before somebody switched it. Pass picked=False when the statements leave the `channels` table alone, so its tracking period isn't looked at. With `not_all_of`, a server that tracks nothing but these raises NotConfirmed instead."""
        if not any(rows for _, rows in statements):
            return True
        async with self._guild_lock(guild_id):
            watched, _ = await self.get_guild_tracking_config(guild_id)
            if (1 in watched) is not whole:
                return False
            if not_all_of and watched and watched <= set(not_all_of):
                raise NotConfirmed(f"nothing else is tracked in server {guild_id}")
            await self._write(
                statements,
                sync_tracking_for=guild_id if picked else None,
                kept_guild=guild_id,
                lock_held=True,
                sync_lists=True,
            )
            return True

    async def switch_to_specific_mode(self, guild_id: int) -> None:
        """Ends whole server mode, so nothing is counted until channels are picked. The ignore list is kept for the next time the whole server is tracked. A server with picked channels keeps them."""
        # Every row goes, not only the whole server's: a channel beside it isn't on any page, so nobody expects it to be counted now.
        await self._change_list(guild_id, [("DELETE FROM channels WHERE guild_id = ?", [(guild_id,)])], whole=True)

    async def disable_server_tracking(self, guild_id: int) -> None:
        await self._write(
            [
                ("DELETE FROM channels WHERE guild_id = ?", [(guild_id,)]),
                ("DELETE FROM `ignore` WHERE guild_id = ?", [(guild_id,)]),
            ],
            sync_tracking_for=guild_id,
            kept_guild=guild_id,
            sync_lists=True,
        )

    # Each of the six below returns whether the list was changed: False means that the server is in the other mode by now (`_change_list`).

    async def add_watched_channels(self, guild_id: int, channel_ids: Sequence[int]) -> bool:
        """Adds to the picked channels, and takes the same ones off the ignore list, so tracking the whole server later doesn't leave them out."""
        rows = [(guild_id, cid) for cid in channel_ids]
        return await self._change_list(
            guild_id,
            [
                ("INSERT IGNORE INTO channels (guild_id, channel_id) VALUES (?, ?)", rows),
                ("DELETE FROM `ignore` WHERE guild_id = ? AND channel_id = ?", rows),
            ],
            whole=False,
        )

    async def remove_watched_channels(self, guild_id: int, channel_ids: Sequence[int], *, sure: bool = True) -> bool:
        """Takes these off the picked channels. Taking off the last one turns tracking off, which with sure=False raises NotConfirmed instead."""
        rows = [(guild_id, cid) for cid in channel_ids]
        return await self._change_list(
            guild_id,
            [("DELETE FROM channels WHERE guild_id = ? AND channel_id = ?", rows)],
            whole=False,
            not_all_of=() if sure else channel_ids,
        )

    async def clear_watched_channels(self, guild_id: int) -> bool:
        return await self._change_list(
            guild_id, [("DELETE FROM channels WHERE guild_id = ?", [(guild_id,)])], whole=False
        )

    async def add_ignored_channels(self, guild_id: int, channel_ids: Sequence[int]) -> bool:
        rows = [(guild_id, cid) for cid in channel_ids]
        return await self._change_list(
            guild_id,
            [("INSERT IGNORE INTO `ignore` (guild_id, channel_id) VALUES (?, ?)", rows)],
            whole=True,
            picked=False,
        )

    async def remove_ignored_channels(self, guild_id: int, channel_ids: Sequence[int]) -> bool:
        rows = [(guild_id, cid) for cid in channel_ids]
        return await self._change_list(
            guild_id,
            [("DELETE FROM `ignore` WHERE guild_id = ? AND channel_id = ?", rows)],
            whole=True,
            picked=False,
        )

    async def clear_ignored_channels(self, guild_id: int) -> bool:
        return await self._change_list(
            guild_id, [("DELETE FROM `ignore` WHERE guild_id = ?", [(guild_id,)])], whole=True, picked=False
        )

    @staticmethod
    def _plan_activity(
        guild_id: int,
        user_id: int,
        channel_id: int,
        year: int,
        month: int,
        words: int,
        messages: int,
        attachments: int,
        emojis: int,
        keywords: Mapping[str, int] | None,
        day: int | None = None,
        voice: int = 0,
        hour: int | None = None,
    ) -> tuple[list[tuple[str, tuple[Any, ...], int]], tuple[int, ...], tuple[int, int, int, int]]:
        """Returns one message's effect as ([(counter table, its key values, change)], the monthly table's key, the monthly changes). Each value is a change, so a deleted message passes negatives and an edit passes the difference. `keywords` maps keyword to its change. Zero changes are left out. With `day` (YYYYMMDD in the server's time zone) the daily tables get the same changes, and with `hour` too (0 to 23, in the same time zone) the message count goes to hourly_counts, which names the channel and never the member. `voice` is seconds spent in a voice channel (cogs/voice.py), which go to the voice tables, voice_monthly and the daily counts. `/analyze_chat` doesn't come through here: `_write_results` saves its counts, the daily ones included."""
        ids: dict[str, Any] = {
            "guild_id": guild_id,
            "user_id": user_id,
            "channel_id": channel_id,
            "year": year,
            "month": month,
            "day": day,
        }
        changes: list[tuple[str, tuple[Any, ...], int]] = []
        for metric, delta in (
            ("words", words),
            ("messages", messages),
            ("attachments", attachments),
            ("emojis", emojis),
            ("voice", voice),
        ):
            if delta:
                channel_table, user_table = METRIC_TABLES[metric]
                changes += [
                    (channel_table, _key_values(channel_table, ids), delta),
                    (user_table, _key_values(user_table, ids), delta),
                ]
                if day is not None:
                    changes.append(("daily_counts", _key_values("daily_counts", {**ids, "metric": metric}), delta))
        if messages and day is not None and hour is not None:
            changes.append(("hourly_counts", _key_values("hourly_counts", {**ids, "hour": hour}), messages))
        for keyword, delta in (keywords or {}).items():
            if delta:
                keyword_ids = {**ids, "keyword": keyword}
                changes += [
                    (table, _key_values(table, keyword_ids), delta)
                    for table in ("keyword_channel", "keyword_user", "monthly_user_keywords")
                ]
                if day is not None:
                    changes.append(("daily_keywords", _key_values("daily_keywords", keyword_ids), delta))
        if voice:
            changes.append(("voice_monthly", _key_values("voice_monthly", ids), voice))
        return changes, (guild_id, user_id, channel_id, year, month), (words, messages, attachments, emojis)

    @staticmethod
    async def _apply_change(session, table: str, key: tuple[Any, ...], delta: Any) -> None:
        """Writes one change to one row: for the monthly table `delta` is its four numbers, for the others one number. A positive change upserts. A negative one subtracts without going below zero and deletes the row once it reaches zero."""
        if table == MONTHLY_TABLE:
            # Any positive change takes the upsert, which applies the negative ones too. Only an all-negative change needs the update and prune.
            if any(value > 0 for value in delta):
                await session.execute(MONTHLY_UPSERT, (*key, *(max(0, value) for value in delta), *delta))
            else:
                await session.execute(MONTHLY_DECREMENT, (*delta, *key))
                await session.execute(MONTHLY_PRUNE, key)
        elif delta > 0:
            await session.execute(_increment_sql(table), (*key, delta))
        else:
            decrement, prune = _decrement_sql(table)
            await session.execute(decrement, (-delta, *key))
            await session.execute(prune, key)

    async def apply_activity(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        year: int,
        month: int,
        *,
        words: int = 0,
        messages: int = 0,
        attachments: int = 0,
        emojis: int = 0,
        keywords: Mapping[str, int] | None = None,
        day: int | None = None,
        voice: int = 0,
        hour: int | None = None,
    ) -> None:
        """Applies one message's effect (or a stretch of voice time) to every counter table in a single transaction, now. `queue_activity` takes the same values and writes them a moment later together with other messages'."""
        changes, month_key, monthly = self._plan_activity(
            guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis, keywords, day, voice, hour
        )
        if any(monthly):
            changes.append((MONTHLY_TABLE, month_key, monthly))
        await self._apply_now(changes)

    async def _apply_now(
        self, changes: Sequence[tuple[str, tuple[Any, ...], Any]], too_late: Callable[[], bool] = lambda: False
    ) -> bool:
        """Writes changes to the counter tables in one transaction, after whatever was waiting. Returns False, with nothing written, when `too_late` says so once the flush lock is held, which every deletion of counts holds too."""
        if not changes:
            return True
        await self.ensure_connected()
        async with self._flush_lock:
            if too_late():
                return False
            await self._flush_held()
            planned = _Planned()
            for table, key, delta in changes:
                await self._apply_change(planned, table, key, delta)
            async with self.db_session:
                await self.db.run_many(planned.statements)
                await self.db.commit()
        return True

    async def queue_activity(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        year: int,
        month: int,
        *,
        words: int = 0,
        messages: int = 0,
        attachments: int = 0,
        emojis: int = 0,
        keywords: Mapping[str, int] | None = None,
        day: int | None = None,
        voice: int = 0,
        hour: int | None = None,
        hold: bool = False,
        message_id: int | None = None,
        since: int | None = None,
    ) -> bool:
        """Like `apply_activity`, but the changes wait in memory and are written with the next batch (see activity_buffer.py), so the message handler doesn't wait for the database. With ACTIVITY_FLUSH_SECONDS set to 0 it writes straight away, unless `hold` is set: the changes then wait all the same, and the caller calls `flush_activity`.

        Returns False when nothing is counted: too many counts wait already (`_hold`), or, for what a message counts for (pass its `message_id`), counts it belongs to were deleted while it was worked on. An edit or a delete passes `since` too (`counting_since`), and a message that was just sent doesn't.
        """
        changes, month_key, monthly = self._plan_activity(
            guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis, keywords, day, voice, hour
        )
        if any(monthly):
            changes.append((MONTHLY_TABLE, month_key, monthly))

        def too_late() -> bool:
            return message_id is not None and self._clearings.too_late(guild_id, user_id, channel_id, message_id, since)

        if config.ACTIVITY_FLUSH_SECONDS <= 0 and not hold:
            return await self._apply_now(changes, too_late)
        return not too_late() and self._hold(changes)

    async def count_events(self, events: Iterable[Event]) -> None:
        """Counts what the analytics pages show besides messages (analytics_store.Event: commands, servers joined and left, the website's answers). They wait and are written like every other count. With ACTIVITY_FLUSH_SECONDS at 0 they are written before this returns; either way they are the database layer's from here on, so a caller never sends them again after an error, which could count them twice."""
        # An amount of 0 would be written as a subtraction, with a delete after it.
        self._hold([event_change(event) for event in events if event[-1]])
        if config.ACTIVITY_FLUSH_SECONDS <= 0:
            await self.flush_activity()

    def _hold(self, changes: Sequence[tuple[str, tuple[Any, ...], Any]]) -> bool:
        """Puts changes with the waiting counts and starts the task that writes them (there is none with ACTIVITY_FLUSH_SECONDS at 0). Returns False, with the changes dropped and a line in the log, when too many wait already and these need more room."""
        if not changes:
            return True
        if not self._activity.fits((((table, key), delta) for table, key, delta in changes), ACTIVITY_LIMIT):
            now = time.monotonic()
            if now - self._activity_logged >= ACTIVITY_LOG_SECONDS:
                self._activity_logged = now
                log.error(
                    "%s counts are waiting to be saved and the database isn't taking them, so new ones are being dropped",
                    f"{self._activity.count:,}",
                )
            return False
        for table, key, delta in changes:
            self._activity.add((table, key), delta)
        # Once `begin_closing` has begun only the last write in `close` saves them, and a flusher started now would only fail on the closed database.
        if not self._closing and config.ACTIVITY_FLUSH_SECONDS > 0 and (self._flusher is None or self._flusher.done()):
            self._flusher = asyncio.get_running_loop().create_task(self._flush_regularly())
        return True

    async def _flush_regularly(self) -> None:
        """Writes what is waiting every ACTIVITY_FLUSH_SECONDS for as long as anything is, then ends. The next queued change starts it again. When a write fails, the counts stay in memory and the next try waits longer each time (ACTIVITY_RETRY_SECONDS up to ACTIVITY_RETRY_MAX_SECONDS): a database that can't be reached is counted on its outage tracker, and any other refusal is logged once every ACTIVITY_LOG_SECONDS at most. The first write that works saves them all. While the start is still setting the database up (`waiting_at_start`) nothing is tried, so a count the website made meanwhile isn't taken for an outage."""
        backoff = resilience.Backoff(ACTIVITY_RETRY_SECONDS, 2.0, ACTIVITY_RETRY_MAX_SECONDS)
        wait = config.ACTIVITY_FLUSH_SECONDS
        try:
            while self._activity:
                await asyncio.sleep(wait)
                if self.waiting_at_start:
                    continue
                try:
                    await self.flush_activity()
                    wait = config.ACTIVITY_FLUSH_SECONDS
                    backoff.reset()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    # The changes are kept, and the next round tries again.
                    wait = backoff.next_delay()
                    if resilience.is_transient_error(error):
                        resilience.tracker("database").record_failure(error, "saving the waiting counts")
                        continue
                    now = time.monotonic()
                    if now - self._activity_logged >= ACTIVITY_LOG_SECONDS:
                        self._activity_logged = now
                        log.warning(
                            "Couldn't save %s waiting counts, will try again: %s",
                            f"{self._activity.count:,}",
                            _error_summary(error),
                        )
        finally:
            if self._flusher is asyncio.current_task():
                self._flusher = None

    async def flush_activity(self) -> None:
        """Writes the waiting counts now, under `_flush_lock`. Reads of the counter tables call it first, so they see every message counted so far; it costs nothing when nothing is waiting."""
        if not self._activity:
            return
        await self.ensure_connected()
        async with self._flush_lock:
            await self._flush_held()

    async def _flush_held(self) -> None:
        """Writes the waiting counts in a block of their own. The caller holds `_flush_lock`, so no other write to the counter tables runs meanwhile: a reset or deletion that holds it writes them first, so counts that were waiting go in before it, as they happened."""
        if not self._activity:
            return
        async with self.db_session:
            await self.flush_into(self.db)

    async def flush_into(self, session) -> None:
        """Writes what is waiting into `session` and commits it on its own, so a block that fails afterwards can't roll it back. If it can't be written the error is raised, and a reset or deletion waiting on it doesn't run, because running it first would put it ahead of changes that happened before it."""
        if not self._activity:
            return
        # What is still to be written, in parts that are each written and committed on their own; the last one is next.
        parts = [self._activity.take()]
        # How many parts of each table were dropped since one of its parts was saved.
        in_a_row: Counter[str] = Counter()
        while parts:
            part = parts.pop()
            committing = refused = False
            try:
                await self._write_activity(session, part)
                committing = True
                await self._commit_batch(session)
                for table in {table for table, _ in part}:
                    in_a_row[table] = 0
            except BaseException as error:
                # A write cancelled during its commit goes by how the commit ended (`_commit_batch`).
                failure = (error.__cause__ if isinstance(error, asyncio.CancelledError) else None) or error
                unknown = committing and _commit_unknown(failure)
                refused = not committing and not _counts_wait(error)
                tables = {table for table, _ in part}
                if refused and len(tables) > 1:
                    # The database refused something in the part (a value out of range, or a mistake in the code). Holding it all back would make every database block fail until the bot restarts, so each table is written on its own.
                    parts += ({key: part[key] for key in part if key[0] == table} for table in sorted(tables))
                elif refused and len(part) > 1 and in_a_row[min(tables)] < REFUSED_IN_A_ROW:
                    # Then the table's halves, down to the row that is refused.
                    rows = list(part.items())
                    parts += (dict(rows[len(rows) // 2 :]), dict(rows[: len(rows) // 2]))
                elif refused:
                    # One row, or a whole part once too many were refused in a row. Only the table and sanitized error label are logged, never the IDs or keywords in the rows.
                    in_a_row.update(tables)
                    log.warning(
                        "Waiting counts for %s row(s) of %s were refused by the database and dropped: %s",
                        len(part),
                        min(tables),
                        _error_summary(error),
                    )
                elif not unknown:
                    # Nothing is wrong with the counts and none of the part were saved.
                    parts.append(part)
                elif isinstance(failure, Exception):
                    # The server may have committed before this failed, and putting the part back could count it twice, so it is dropped and said so.
                    log.error(
                        "Waiting counts may not have been saved: the commit failed and its outcome isn't known, so they are not written again: %s",
                        _error_summary(failure),
                    )
                if not refused:
                    self._keep_waiting(parts)
                if isinstance(error, Exception) and not sql_batch.connection_closed(session.connection):
                    try:
                        await self._rollback(session)
                    except BaseException:
                        # Cut off while rolling back: what is left waits for the next batch.
                        if refused:
                            self._keep_waiting(parts)
                        raise
                if not refused:
                    raise

    def _keep_waiting(self, parts: Iterable[Taken]) -> None:
        """Puts parts of a batch that weren't written back with the waiting counts."""
        for part in parts:
            self._activity.restore(part)

    @staticmethod
    async def _commit_batch(session) -> None:
        """Commits, and lets a commit that has begun finish even when the task is cancelled, so a cancellation can't leave a half-sent commit whose outcome nobody knows. When that commit fails, the CancelledError raised has its error as the cause."""
        commit = asyncio.ensure_future(session.commit())
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError as cut_off:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + COMMIT_WAIT_SECONDS
            while not commit.done():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    # It is stuck. The connection can't be handed on with a commit still running on it, so it is closed.
                    commit.cancel()
                    # Whatever it still ends with is fetched, so Python doesn't report an error nobody asked for.
                    commit.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
                    try:
                        session.connection.close()
                    except Exception:
                        pass
                    log.error(
                        "Waiting counts: the commit didn't finish in %.1f s and the connection was closed",
                        COMMIT_WAIT_SECONDS,
                    )
                    break
                try:
                    await asyncio.wait({commit}, timeout=remaining)
                except asyncio.CancelledError:
                    # A second cancel doesn't let go of the connection while its commit is still running.
                    continue
            if commit.done() and not commit.cancelled() and commit.exception() is not None:
                raise cut_off from commit.exception()
            raise

    @staticmethod
    async def _rollback(session) -> None:
        """Rolls back the batch. After a rollback that failed or got no answer the half-written batch may still be open, so `roll_back` closes the connection: the server then discards it, and writing the batch's halves fails on the closed connection and keeps the counts waiting instead of committing the rest of the batch along with the first half."""
        await roll_back(session.connection)

    async def _write_activity(self, session, taken: Taken) -> None:
        """Writes a batch, every statement of it in one round trip (`Session.run_many`). A row whose changes are all additions gets one summed upsert, in bulk, and one whose changes are all subtractions gets one summed decrement. A row with both gets its changes applied one by one in the order they arrived, which is what writing each message on its own did."""
        plan = _Planned()
        await self._plan_batch(plan, taken)
        await session.run_many(plan.statements)

    async def _plan_batch(self, session, taken: Taken) -> None:
        """The statements of `_write_activity`, given to `session` in the order they run."""
        increments: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        monthly_rows: list[tuple[Any, ...]] = []
        in_order: list[tuple[str, tuple[Any, ...], list[Any]]] = []
        for (table, key), changes in taken.items():
            if not any(any(change) if table == MONTHLY_TABLE else change for change in changes):
                continue
            if table == MONTHLY_TABLE:
                if all(min(change) >= 0 for change in changes):
                    monthly_rows.append((*key, *(sum(column) for column in zip(*changes))))
                    continue
            elif all(change > 0 for change in changes):
                increments[table].append((*key, sum(changes)))
                continue
            # Only subtractions (a burst of deletions hits the same rows): each stops at zero, and so does their sum, since max(0, max(0, x - a) - b) is max(0, x - a - b), so one decrement and prune does what applying them one by one did.
            if table == MONTHLY_TABLE:
                if all(max(change) <= 0 for change in changes):
                    changes = [tuple(sum(column) for column in zip(*changes))]
            elif all(change <= 0 for change in changes):
                changes = [sum(changes)]
            in_order.append((table, key, changes))
        # executemany only fills the VALUES list, which is why both of these add with VALUES(col) in their UPDATE part.
        for table, rows in increments.items():
            await session.executemany(_increment_sql(table), rows)
        if monthly_rows:
            await session.executemany(MONTHLY_BULK_UPSERT, monthly_rows)
        for table, key, changes in in_order:
            for change in changes:
                await self._apply_change(session, table, key, change)

    def forget_activity(self, target_id: int, kind: Kind) -> int:
        """Drops the waiting counts of a user or a server, for `/owner delete_data` and `/owner blacklist`: what is only in memory can't be reached by the database delete. A member's waiting messages are part of hourly counts that don't name them, so those days of their channels are dropped too, as `member_hours_delete` does in the database. Returns how many were dropped."""
        column = id_column(target_id, kind)
        if kind != "user":
            return self._activity.forget(column, target_id)
        cells = {
            (guild_id, channel_id, day)
            for table, key in self._activity.ops
            if table == "daily_counts"
            for guild_id, user_id, channel_id, day, metric in [key]
            if user_id == target_id and metric == "messages"
        }
        hours = self._activity.drop(lambda table, key: table == "hourly_counts" and key[:3] in cells) if cells else 0
        return hours + self._activity.forget(column, target_id)

    async def _write_results(
        self, session: Session | _Planned, guild_id: int, results: Mapping[int, UserActivity]
    ) -> None:
        """Adds analysis results, a `UserActivity` per user, to the counter tables, the daily ones included when it has them. It adds to what is already stored instead of replacing it, so a checkpoint's partial results can be saved one after another. The caller has a block open, holds `_flush_lock` and commits."""
        rows: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        monthly_rows: list[tuple[int, ...]] = []

        for user_id, (monthly, monthly_keywords, *daily) in results.items():
            daily_counts, daily_keywords = daily if daily else ({}, {})
            for (channel_id, day), counts in daily_counts.items():
                for metric, value in zip(("words", "messages", "attachments", "emojis"), counts):
                    if value > 0:
                        rows["daily_counts"].append((guild_id, user_id, channel_id, day, metric, value))
            for (channel_id, keyword, day), count in daily_keywords.items():
                if count > 0:
                    rows["daily_keywords"].append((guild_id, user_id, channel_id, keyword, day, count))
            # The per-channel and per-user totals are summed from the monthly counts, so every table agrees with them.
            channel_totals: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
            for (channel_id, year, month), counts in monthly.items():
                # Messages that counted only for a keyword have their own rows below, as they do when they are counted live.
                if any(counts):
                    monthly_rows.append((guild_id, user_id, channel_id, year, month, *counts))
                totals = channel_totals[channel_id]
                for index, value in enumerate(counts):
                    totals[index] += value

            user_totals = [sum(column) for column in zip(*channel_totals.values())] or [0, 0, 0, 0]
            for index, metric in enumerate(("words", "messages", "attachments", "emojis")):
                channel_table, user_table = METRIC_TABLES[metric]
                for channel_id, totals in channel_totals.items():
                    if totals[index]:
                        ids = {"guild_id": guild_id, "user_id": user_id, "channel_id": channel_id}
                        rows[channel_table].append((*_key_values(channel_table, ids), totals[index]))
                if user_totals[index]:
                    rows[user_table].append((guild_id, user_id, user_totals[index]))

            keyword_channels: dict[tuple[int, str], int] = defaultdict(int)
            keyword_users: dict[str, int] = defaultdict(int)
            for (channel_id, keyword, year, month), count in monthly_keywords.items():
                if count <= 0:
                    continue
                ids = {
                    "guild_id": guild_id,
                    "user_id": user_id,
                    "channel_id": channel_id,
                    "keyword": keyword,
                    "year": year,
                    "month": month,
                }
                rows["monthly_user_keywords"].append((*_key_values("monthly_user_keywords", ids), count))
                keyword_channels[(channel_id, keyword)] += count
                keyword_users[keyword] += count
            for (channel_id, keyword), count in keyword_channels.items():
                rows["keyword_channel"].append((guild_id, channel_id, keyword, user_id, count))
            for keyword, count in keyword_users.items():
                rows["keyword_user"].append((guild_id, user_id, keyword, count))

        # executemany only fills the VALUES list, which is why both of these add with VALUES(col) in their UPDATE part.
        for table, table_rows in rows.items():
            await session.executemany(_increment_sql(table), table_rows)
        await session.executemany(MONTHLY_BULK_UPSERT, monthly_rows)

    async def _mark_analyzed(
        self, session: Session | _Planned, guild_id: int, user_ids: Iterable[int], read_at: int | None
    ) -> None:
        """Marks members as analyzed, which stops `/analyze_chat` from counting them a second time, with the snowflake of the moment the analysis read the server's lists and rules (`read_at`, now when it is None). Members already marked are ignored, so their time stays the first one."""
        at = now_snowflake() if read_at is None else read_at
        await session.executemany(
            "INSERT IGNORE INTO analyzed_users (user_id, guild_id, analyzed_at) VALUES (?, ?, ?)",
            [(user_id, guild_id, at) for user_id in user_ids],
        )

    async def save_retroactive_results(
        self,
        guild_id: int,
        results: Mapping[int, UserActivity],
        analyzed_user_ids: Iterable[int],
        should_skip: Callable[[], bool] | None = None,
        read_at: int | None = None,
    ) -> bool:
        """Saves a finished search for one member, and marks them analyzed (`read_at` as in `_mark_analyzed`), in one transaction. Returns False without writing if `should_skip` reports True once the server's lock and the flush lock are held (a reset or a deletion holds them too). Raises CommitOutcomeUnknown when the COMMIT fails."""
        await self.ensure_connected()
        committing = False
        try:
            async with self._guild_lock(guild_id), self._flush_lock:
                await self._flush_held()
                async with self.db_session:
                    if should_skip is not None and should_skip():
                        return False
                    planned = _Planned()
                    await self._write_results(planned, guild_id, results)
                    await self._mark_analyzed(planned, guild_id, analyzed_user_ids, read_at)
                    await self.db.run_many(planned.statements)
                    committing = True
                    try:
                        await self.db.commit()
                    finally:
                        self._note_counts_added(guild_id, results)
                    return True
        except Exception as error:
            if committing:
                raise CommitOutcomeUnknown("a member's /analyze_chat write") from error
            raise

    async def start_analysis_run(
        self,
        guild_id: int,
        kind: str,
        cutoff: int,
        status_channel_id: int | None,
        status_message_id: int | None,
        user_ids: Iterable[int],
        should_skip: Callable[[], bool] | None = None,
    ) -> bool:
        """Records a new run so it can resume after a restart. `kind` is member, server or swears, `cutoff` is the snowflake the crawl reads back from, and `user_ids` are the members to mark analyzed when it finishes. Returns False, with nothing written, when a run is saved for the server already: what that one counted is in the tables, and only its rows say which channels it read, so replacing it would count them twice. The same when `should_skip` reports True.

        `should_skip` and `user_ids` are only asked once the server's lock and the flush lock are held. A deletion holds the flush lock, so the rows of someone, or of a server, whose data was deleted while this waited aren't written after it."""
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self._flush_lock, self.db_session:
            if should_skip is not None and should_skip():
                return False
            cursor = await self.db.execute("SELECT 1 FROM analysis_runs WHERE guild_id = ?", (guild_id,))
            if await cursor.fetchone() is not None:
                return False
            # The run and its members go in one round trip.
            planned = _Planned()
            for table in ANALYSIS_RUN_TABLES[1:]:
                await planned.execute(f"DELETE FROM `{table}` WHERE guild_id = ?", (guild_id,))
            await planned.execute(
                """INSERT INTO analysis_runs (guild_id, kind, cutoff, status_channel_id, status_message_id, started_at, totals)
                    VALUES (?, ?, ?, ?, ?, ?, '{}')""",
                (guild_id, kind, cutoff, status_channel_id, status_message_id, time.time()),
            )
            await planned.executemany(
                "INSERT IGNORE INTO analysis_run_members (guild_id, user_id) VALUES (?, ?)",
                [(guild_id, user_id) for user_id in user_ids],
            )
            await self.db.run_many(planned.statements)
            await self.db.commit()
            return True

    async def get_analysis_run(self, guild_id: int) -> dict[str, Any] | None:
        """Returns the saved run for a server, or None. It has kind, cutoff, status_channel_id, status_message_id, started_at, messages_read and `totals` (still the raw JSON string), plus `members` (a set of user IDs) and `channels` ({channel_id: (before_id, status)})."""
        await self.ensure_connected()
        async with self.db_session:
            # The run and its members and channels in one round trip (the last two are empty when there is no run).
            run, member_rows, channel_rows = await self.db.run_many(
                [
                    (
                        """SELECT kind, cutoff, status_channel_id, status_message_id, started_at, messages_read, totals
                FROM analysis_runs WHERE guild_id = ?""",
                        (guild_id,),
                    ),
                    ("SELECT user_id FROM analysis_run_members WHERE guild_id = ?", (guild_id,)),
                    ("SELECT channel_id, before_id, status FROM analysis_run_channels WHERE guild_id = ?", (guild_id,)),
                ]
            )
        if not run.rows:
            return None
        row = run.rows[0]
        members = {r[0] for r in member_rows.rows}
        channels = {r[0]: (r[1], r[2]) for r in channel_rows.rows}
        keys = ("kind", "cutoff", "status_channel_id", "status_message_id", "started_at", "messages_read", "totals")
        return {**dict(zip(keys, row)), "members": members, "channels": channels}

    async def saved_analysis(self, guild_id: int) -> str | None:
        """Returns the kind of the server's saved analysis ("member", "server" or "swears"), or None. A running one is saved too."""
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("SELECT kind FROM analysis_runs WHERE guild_id = ?", (guild_id,))
            row = await cursor.fetchone()
            return row[0] if row else None

    async def list_analysis_runs(self) -> list[int]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("SELECT guild_id FROM analysis_runs")
            return [row[0] for row in await cursor.fetchall()]

    async def set_analysis_run_message(self, guild_id: int, channel_id: int, message_id: int) -> None:
        await self._write(
            [
                (
                    "UPDATE analysis_runs SET status_channel_id = ?, status_message_id = ? WHERE guild_id = ?",
                    [(channel_id, message_id, guild_id)],
                )
            ],
            guild=guild_id,
        )

    async def checkpoint_analysis_run(
        self,
        guild_id: int,
        results: Mapping[int, UserActivity],
        channels: Mapping[int, tuple[int | None, str]],
        messages_read: int,
        totals: Callable[[], str],
        swears: SwearCounts | None = None,
        should_skip: Callable[[], bool] | None = None,
    ) -> bool:
        """Saves one checkpoint of a crawl in a single transaction: the counts read since the last checkpoint, the running totals JSON, and where each channel stands. `totals` is a function that returns the JSON and is called once the server's lock and the flush lock are held, like the lazy `results` and `swears`, so the owner deleting a member's data (which holds the flush lock) while this write waited can't have the ID saved again. `channels` holds the channels that moved since the last checkpoint, as {channel_id: (before_id, status)} like `get_analysis_run` returns them: the oldest message read so far, also for a channel given up partway, and "reading" or the final status.

        Counts and cursors commit together, so after a restart the crawl continues from exactly where the saved counts stop and nothing is counted twice.

        Returns False, with nothing written, when the run row is gone because the server was reset or `should_skip` reports True. The crawl treats that as a cancel. Any other failure before the COMMIT saved nothing and is raised as it is, so the crawl can put the counts back and save them later; a failure from the COMMIT on is raised as CommitOutcomeUnknown, because the checkpoint may then be saved already.
        """
        await self.ensure_connected()
        committing = False
        try:
            async with self._guild_lock(guild_id), self._flush_lock:
                await self._flush_held()
                async with self.db_session:
                    if should_skip is not None and should_skip():
                        return False
                    # Updated first on purpose. The reset deletes this row, so a rowcount of 0 means the run was cancelled and none of the writes below should happen.
                    cursor = await self.db.execute(
                        "UPDATE analysis_runs SET messages_read = ?, totals = ? WHERE guild_id = ?",
                        (messages_read, totals(), guild_id),
                    )
                    if cursor.rowcount == 0:
                        return False
                    # The rest goes in one round trip, because every server's counting waits for the flush lock.
                    planned = _Planned()
                    await self._write_results(planned, guild_id, results)
                    if swears:
                        await self._write_swear_counts(planned, guild_id, swears)
                    await planned.executemany(
                        """INSERT INTO analysis_run_channels (guild_id, channel_id, before_id, status) VALUES (?, ?, ?, ?)
                        ON DUPLICATE KEY UPDATE before_id = VALUES(before_id), status = VALUES(status)""",
                        [(guild_id, channel_id, before, status) for channel_id, (before, status) in channels.items()],
                    )
                    await self.db.run_many(planned.statements)
                    committing = True
                    try:
                        await self.db.commit()
                    finally:
                        self._note_counts_added(guild_id, results)
                    return True
        except Exception as error:
            if committing:
                raise CommitOutcomeUnknown("an /analyze_chat checkpoint") from error
            raise

    async def finish_analysis_run(
        self,
        guild_id: int,
        results: Mapping[int, UserActivity],
        user_ids: Iterable[int],
        swears: SwearCounts | None = None,
        swear_history: Sequence[tuple[int, int, int]] = (),
        should_skip: Callable[[], bool] | None = None,
        reanalysis_since: float | None = None,
        read_at: int | None = None,
    ) -> bool:
        """Saves the last results, marks the members analyzed (`read_at` as in `_mark_analyzed`) and removes the run, all in one transaction. For a whole-server run, `reanalysis_since` is when it started (time.time()): a server-wide reset noted on the update note before then means this is the re-analysis the note asks for, so the note is hidden for the server in the same transaction. Returns False without writing anything when the run row is already gone or `should_skip` reports True. For a swear run, `swear_history` lists what it counted of each channel, as (channel_id, started, ended) snowflakes, so a later run skips that and still counts the channels this one couldn't read. Failures are raised as `checkpoint_analysis_run` raises them: as they are before the COMMIT, as CommitOutcomeUnknown from it on."""
        await self.ensure_connected()
        committing = False
        try:
            async with self._guild_lock(guild_id), self._flush_lock:
                await self._flush_held()
                async with self.db_session:
                    if should_skip is not None and should_skip():
                        return False
                    self.db.kept_scope = guild_id
                    # Deleting the run row first doubles as the cancel check, like the update in a checkpoint.
                    run, notice = await self.db.run_many(
                        [
                            ("DELETE FROM analysis_runs WHERE guild_id = ?", (guild_id,)),
                            (
                                "SELECT value FROM guild_settings WHERE guild_id = ? AND name = ?",
                                (guild_id, UPDATE_NOTICE),
                            ),
                        ]
                    )
                    if run.rowcount == 0:
                        return False
                    # The rest goes in one round trip, as in a checkpoint.
                    planned = _Planned()
                    hides_notice = (
                        reanalysis_since is not None
                        and notice.rows
                        and await self._hide_notice_after_reanalysis(
                            planned, guild_id, _schema_text(notice.rows[0][0]), reanalysis_since
                        )
                    )
                    await self._write_results(planned, guild_id, results)
                    await self._mark_analyzed(planned, guild_id, user_ids, read_at)
                    if swears:
                        await self._write_swear_counts(planned, guild_id, swears)
                    await self._add_swear_history(planned, guild_id, swear_history)
                    for table in ANALYSIS_RUN_TABLES[1:]:
                        await planned.execute(f"DELETE FROM `{table}` WHERE guild_id = ?", (guild_id,))
                    await self.db.run_many(planned.statements)
                    committing = True
                    try:
                        await self.db.commit()
                    finally:
                        # Also when the COMMIT failed, because it may have reached the database all the same.
                        self._note_counts_added(guild_id, results)
                        if hides_notice:
                            self.forget_update_notice_seen(guild_id)
                    return True
        except Exception as error:
            if committing:
                raise CommitOutcomeUnknown("the final /analyze_chat write") from error
            raise

    async def _hide_notice_after_reanalysis(
        self, session: Session | _Planned, guild_id: int, value: str, since: float
    ) -> bool:
        """Hides the update note, and deletes who has seen it, when `value`, read from its row in the same transaction, notes a server-wide reset (GuildRules.update_notice_reset) from before `since`, the run's start. The caller holds the server's lock, which every write of the row takes. The delete names the value too, so a row changed in between is left alone. Returns whether it hid the note."""
        if not (value.isascii() and value.isdigit()) or value in ("0", "1") or int(value) > since * 1000:
            return False
        await session.execute(
            "DELETE FROM guild_settings WHERE guild_id = ? AND name = ? AND value = ?", (guild_id, UPDATE_NOTICE, value)
        )
        await session.execute("DELETE FROM update_notice_seen WHERE guild_id = ?", (guild_id,))
        return True

    async def get_leaderboard_page(
        self,
        metric: str,
        guild_id: int,
        channel_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[int, int]], int, list[tuple[int, ...]]]:
        """Returns (page_rows, total_ranked, the channel's months as `channel_months` gives them, or none for the whole server) for one metric in one round trip using SQL LIMIT/OFFSET. An offset past the end gives the last page instead (one more round trip), and `limit` and `offset` are brought within MAX_PAGE_ROWS and MAX_PAGE_OFFSET, because MariaDB answers a negative number, or one that doesn't fit in 64 bits, with a syntax error. Each page is its own query, so equal counts are ordered by user ID too: without it MySQL may order ties differently each time, and a member could show on two pages or on none. For words and messages in one channel that order is the channel index read backwards (InnoDB ends it with the primary key's user_id); the other tables have no count index and sort. Members with a count of 0 are left out."""
        # The table and column names in these f-strings come from LEADERBOARD_TABLES and COUNT_TABLES, never from user input.
        channel_table, user_table = LEADERBOARD_TABLES[metric]
        limit = max(1, min(limit, MAX_PAGE_ROWS))
        offset = max(0, min(offset, MAX_PAGE_OFFSET))
        await self.ensure_connected()
        await self.flush_activity()
        async with self.db_session:
            if channel_id is None:
                column = COUNT_TABLES[user_table][1]
                count_sql = f"SELECT COUNT(*) FROM {user_table} WHERE guild_id = ? AND {column} > 0"
                page_sql = f"SELECT user_id, {column} FROM {user_table} WHERE guild_id = ? AND {column} > 0 ORDER BY {column} DESC, user_id DESC LIMIT ? OFFSET ?"
                params: tuple[int, ...] = (guild_id,)
            else:
                column = COUNT_TABLES[channel_table][1]
                count_sql = (
                    f"SELECT COUNT(*) FROM {channel_table} WHERE guild_id = ? AND channel_id = ? AND {column} > 0"
                )
                page_sql = f"SELECT user_id, {column} FROM {channel_table} WHERE guild_id = ? AND channel_id = ? AND {column} > 0 ORDER BY {column} DESC, user_id DESC LIMIT ? OFFSET ?"
                params = (guild_id, channel_id)
            months = [channel_months_statement(guild_id, channel_id)] if channel_id is not None else []
            count_out, page_out, *months_out = await self.db.run_many(
                [(count_sql, params), (page_sql, (*params, limit, offset)), *months]
            )
            total = int(count_out.rows[0][0] or 0) if count_out.rows else 0
            if total and offset >= total:
                last = (total - 1) // limit * limit
                (page_out,) = await self.db.run_many([(page_sql, (*params, limit, last))])
        return page_out.rows, total, channel_months(months_out[0].rows) if months_out else []

    async def get_member_totals_for_ids(
        self, guild_id: int, user_ids: Sequence[int]
    ) -> tuple[dict[int, int], dict[int, int]]:
        """Returns ({user_id: words}, {user_id: messages}) for only the requested user IDs, each asked about once and CHUNK at a time, so no statement grows with the server, all in one round trip."""
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return {}, {}
        reads = [
            (
                f"SELECT user_id, {column} FROM {table} WHERE guild_id = ? AND user_id IN ({', '.join('?' * len(chunk))})",
                (guild_id, *chunk),
            )
            for table, column in (("server", "count"), ("message_user", "messages"))
            for chunk in itertools.batched(ids, CHUNK, strict=False)
        ]
        await self.ensure_connected()
        await self.flush_activity()
        async with self.db_session:
            answers = await self.db.run_many(reads)
        half = len(reads) // 2
        words, messages = (
            {int(uid): int(count) for answer in part for uid, count in answer.rows}
            for part in (answers[:half], answers[half:])
        )
        return words, messages

    async def get_member_totals(
        self, guild_id: int, user_id: int | None = None
    ) -> tuple[dict[int, int], dict[int, int], set[int]]:
        """Returns ({user_id: words}, {user_id: messages}, everyone with a count of anything) for a server or for one person in it, from the counts above 0, in one round trip: the dashboard's former members list shows both numbers for everyone who has any."""
        # The table and column names come from LEADERBOARD_TABLES and COUNT_TABLES, never from user input.
        others = [table for metric, (_, table) in LEADERBOARD_TABLES.items() if metric not in ("words", "messages")]
        reads = [
            "SELECT user_id, count FROM server WHERE guild_id = ? AND count > 0",
            "SELECT user_id, messages FROM message_user WHERE guild_id = ? AND messages > 0",
            "SELECT DISTINCT user_id FROM keyword_user WHERE guild_id = ? AND count > 0",
            *(f"SELECT user_id FROM {table} WHERE guild_id = ? AND {COUNT_TABLES[table][1]} > 0" for table in others),
        ]
        one, params = ("", (guild_id,)) if user_id is None else (" AND user_id = ?", (guild_id, user_id))
        await self.ensure_connected()
        await self.flush_activity()
        async with self.db_session:
            words_out, msg_out, *rest = await self.db.run_many([(sql + one, params) for sql in reads])
        return (
            {int(uid): int(count) for uid, count in words_out.rows},
            {int(uid): int(msgs) for uid, msgs in msg_out.rows},
            {int(row[0]) for out in (words_out, msg_out, *rest) for row in out.rows},
        )

    async def get_global_totals(self) -> tuple[int, int]:
        """Returns (messages, words) counted across every server that shares its numbers (all but those that turned `contribute_global` off), in that order. The status line and the home page use it. Both sums read a whole table, so the answer is kept for TOTALS_SECONDS and callers that arrive during a read share it. When the database fails, the last answer is returned if there is one, otherwise the error is raised, and the same goes for whoever asks within TOTALS_RETRY_SECONDS of it, without another try: they get the very same error object, so a caller can tell that it has logged it."""
        kept = self._totals_kept
        if kept is not None and time.monotonic() - kept[0] < TOTALS_SECONDS:
            return kept[1]
        async with self._totals_lock:
            kept = self._totals_kept
            if kept is not None and time.monotonic() - kept[0] < TOTALS_SECONDS:
                return kept[1]
            failed = self._totals_failed
            if failed is not None and time.monotonic() - failed[0] < TOTALS_RETRY_SECONDS:
                if kept is None:
                    # The same error again, without the frames of everyone it was raised for before: they would pile up and keep those requests in memory.
                    raise failed[1].with_traceback(None)
                return kept[1]
            epoch = self._totals_epoch
            try:
                await self.ensure_connected()
                await self.flush_activity()
                async with self.db_session:
                    messages_out, words_out = await self.db.run_many(
                        [
                            (f"SELECT SUM(messages) FROM message_user WHERE {SHARING_SERVERS}", ()),
                            (f"SELECT SUM(count) FROM server WHERE {SHARING_SERVERS}", ()),
                        ]
                    )
                messages = messages_out.rows[0][0] if messages_out.rows and messages_out.rows[0][0] is not None else 0
                words = words_out.rows[0][0] if words_out.rows and words_out.rows[0][0] is not None else 0
            # A RuntimeError is the connection pool while it closes, and an EOFError a server that hung up mid-answer.
            except (DatabaseError, OSError, EOFError, RuntimeError) as error:
                # Before the bot has connected this says nothing about the database, which is there a moment later.
                if not self.waiting_at_start:
                    self._totals_failed = (time.monotonic(), error)
                if kept is None or epoch != self._totals_epoch:
                    raise
                log.warning("Could not read the totals, so the last ones are shown", exc_info=True)
                return kept[1]
            self._totals_failed = None
            if epoch == self._totals_epoch:
                self._totals_kept = (time.monotonic(), (messages, words))
            return messages, words

    async def get_keywords(self, guild_id: int) -> list[str]:
        """Returns the server's keywords, sorted, as a copy. Every message asks, so they are kept, read again once and used past their time while the database can't be reached, like the tracking settings are."""
        kept = self._keywords_kept.get(guild_id)
        if kept is not None and time.monotonic() - kept[0] < KEPT_SECONDS:
            _touch(self._keywords_kept, guild_id)
            return list(kept[1])
        stale = kept[1] if kept is not None else None
        return list(
            await resilience.kept_while_down(
                lambda: self._read_once("keywords", guild_id, lambda epoch: self._read_keywords(guild_id, epoch)),
                stale,
                "a server's keywords",
            )
        )

    async def _read_keywords(self, guild_id: int, epoch: tuple[int, int]) -> list[str]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                "SELECT keyword FROM keyword WHERE guild_id = ? ORDER BY keyword ASC", (guild_id,)
            )
            keywords = [row[0] for row in await cursor.fetchall()]
        if epoch == self._epoch_for(guild_id):
            _keep_bounded(self._keywords_kept, guild_id, (time.monotonic(), list(keywords)))
        return keywords

    async def add_keywords(
        self, guild_id: int, keywords: Sequence[str], channel_mode: str | None = None
    ) -> KeywordChange:
        """Adds keywords and says what became of each. One the server already has in any case is left as it is. A keyword added again, in any case, takes back the spelling its counts were kept under (the one with the most), so its counts come back; any other keeps the spelling it was typed in. New keywords start with the default rule (whole word, any case, every time, silent) and `channel_mode`, one of CHANNEL_MODES, which by default is every channel when the server counts only keywords (the Keyword tracker) and the server's channels otherwise, and their `rules_at` is now, so edits and deletes of older messages leave their counts alone. So is their `added_at`, which tells /analyze_chat that no older message was counted for them, but for one that takes back counts."""
        if channel_mode is not None and channel_mode not in CHANNEL_MODES:
            raise ValueError(f"{channel_mode} isn't a way to pick a keyword's channels")
        return await self._change_keywords(guild_id, keywords, channel_mode, replacing=False)

    async def replace_keywords(
        self, guild_id: int, keywords: Sequence[str], seen: Sequence[str] | None = None, *, sure: bool = True
    ) -> KeywordChange:
        """Makes the server's keyword list the given one: keywords no longer listed are removed with their rules, new ones are added as `add_keywords` does, and the ones already there (in any case) keep their spelling, rule and counts.

        `seen` is the list the person changed, as their form showed it. What somebody else added since then stays and what they took off stays off, as `rules.merged` does for the settings' lists. Without it the list is replaced whole. With sure=False, a change that would leave the server without any keyword raises NotConfirmed instead."""
        return await self._change_keywords(guild_id, keywords, None, replacing=True, seen=seen, sure=sure)

    async def _change_keywords(
        self,
        guild_id: int,
        keywords: Sequence[str],
        channel_mode: str | None,
        *,
        replacing: bool,
        seen: Sequence[str] | None = None,
        sure: bool = True,
    ) -> KeywordChange:
        """The work of add_keywords and replace_keywords. The list is read fresh and changed in one transaction under the server's `_guild_lock`, so it ends up as asked for, or as it was when anything fails. Nothing is written when nothing changes."""
        change = KeywordChange([], [], [], [], [], [])
        shown = None if seen is None else {folded(keyword) for keyword in seen}
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            self.db.kept_scope = guild_id
            settings, rows, counted = await self.db.run_many(
                [
                    ("SELECT name, value FROM guild_settings WHERE guild_id = ?", (guild_id,)),
                    ("SELECT keyword FROM keyword WHERE guild_id = ?", (guild_id,)),
                    ("SELECT keyword, SUM(count) FROM keyword_user WHERE guild_id = ? GROUP BY keyword", (guild_id,)),
                ]
            )
            listed = [row[0] for row in rows.rows]
            have = {folded(keyword) for keyword in listed}
            asked, wanted = set(), {}
            for keyword in (typed.strip() for typed in keywords if not is_blank(typed)):
                if len(keyword) > KEYWORD_LIMIT:
                    change.too_long.append(keyword)
                    continue
                if folded(keyword) in have or folded(keyword) in asked:
                    change.known.append(keyword)
                elif shown is not None and folded(keyword) in shown:
                    change.dropped.append(keyword)
                else:
                    wanted[folded(keyword)] = keyword
                asked.add(folded(keyword))
            gone = [keyword for keyword in listed if folded(keyword) not in asked] if replacing else []
            if shown is not None:
                change.kept.extend(keyword for keyword in gone if folded(keyword) not in shown)
                gone = [keyword for keyword in gone if folded(keyword) in shown]
            room = max(0, KEYWORDS_PER_SERVER - len(listed) + len(gone))
            change.no_room.extend(list(wanted.values())[room:])
            # The spelling each keyword's counts are kept under, the one with the most when there are several.
            spelled = {
                folded(keyword): keyword for keyword, _ in sorted(counted.rows, key=lambda row: int(row[1] or 0))
            }
            change.added.extend(spelled.get(form, keyword) for form, keyword in list(wanted.items())[:room])
            if not gone and not change.added:
                return change
            if not sure and len(gone) == len(listed) and not change.added:
                raise NotConfirmed(f"that would remove every keyword of server {guild_id}")
            if gone:
                marks = ", ".join("?" * len(gone))
                await self.db.run_many(
                    [
                        (f"DELETE FROM `{table}` WHERE guild_id = ? AND keyword IN ({marks})", (guild_id, *gone))
                        for table in ("keyword", *KEYWORD_RULE_TABLES)
                    ]
                )
            if change.added:
                if channel_mode is None:
                    only_keywords = GuildRules.from_row(dict(settings.rows) or None).counts_only_keywords()
                    channel_mode = "everywhere" if only_keywords else "server"
                stamp = now_snowflake()
                # One that takes back counts was counted before, and nobody can say in which messages.
                await self.db.executemany(
                    "INSERT INTO keyword (guild_id, keyword, channel_mode, rules_at, added_at) VALUES (?, ?, ?, ?, ?)",
                    [
                        (guild_id, keyword, channel_mode, stamp, 0 if folded(keyword) in spelled else stamp)
                        for keyword in change.added
                    ],
                )
            await self.db.commit()
        return change

    async def remove_keywords(self, guild_id: int, keywords: Sequence[str]) -> None:
        """Stops counting the keywords and drops their rules. Their counts stay, as they always did, and come back if the keyword is added again, in any case (add_keywords takes back their spelling)."""
        rows = [(guild_id, k) for k in keywords]
        await self._write(
            [
                (f"DELETE FROM `{table}` WHERE guild_id = ? AND keyword = ?", rows)
                for table in ("keyword", *KEYWORD_RULE_TABLES)
            ],
            kept_guild=guild_id,
        )

    async def clear_keywords(self, guild_id: int) -> None:
        await self._write(
            [
                (f"DELETE FROM `{table}` WHERE guild_id = ?", [(guild_id,)])
                for table in ("keyword", *KEYWORD_RULE_TABLES)
            ],
            kept_guild=guild_id,
        )

    async def get_rules(self, guild_id: int) -> ServerRules:
        """Returns the server's counting rules (settings and keyword rules). Every message asks, so they are kept, read again once and used past their time while the database can't be reached, like the tracking settings are."""
        kept = self._rules_kept.get(guild_id)
        if kept is not None and time.monotonic() - kept[0] < KEPT_SECONDS:
            _touch(self._rules_kept, guild_id)
            return kept[1]
        stale = kept[1] if kept is not None else None
        return await resilience.kept_while_down(
            lambda: self._read_once("rules", guild_id, lambda epoch: self._read_rules(guild_id, epoch)),
            stale,
            "a server's counting rules",
        )

    async def voice_servers(self, guild_ids: Collection[int]) -> set[int]:
        """Which of these servers count voice time: it is on there and at least one channel counts. One round trip for all of them, so the voice time cog reads the rules of those alone."""
        if not guild_ids:
            return set()
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                f"SELECT guild_id FROM guild_settings WHERE guild_id IN ({', '.join('?' * len(guild_ids))}) AND name = 'track_voice' AND value = '1' AND guild_id IN (SELECT guild_id FROM channels)",
                tuple(guild_ids),
            )
            return {int(guild_id) for (guild_id,) in await cursor.fetchall()}

    @staticmethod
    def _settings_statements(guild_id: int) -> list[tuple[str, tuple[Any, ...]]]:
        """The reads that `GuildRules.from_row` builds a server's settings from, in the order it takes them."""
        return [
            ("SELECT name, value FROM guild_settings WHERE guild_id = ?", (guild_id,)),
            ("SELECT role_id FROM count_ignored_roles WHERE guild_id = ?", (guild_id,)),
            ("SELECT user_id FROM count_ignored_users WHERE guild_id = ?", (guild_id,)),
            ("SELECT channel_id FROM command_channels WHERE guild_id = ?", (guild_id,)),
        ]

    @classmethod
    def _rules_statements(cls, guild_id: int) -> list[tuple[str, tuple[Any, ...]]]:
        """The reads that `rules_from_rows` builds a server's rules from, in the order it takes them."""
        return [
            *cls._settings_statements(guild_id),
            (
                f"SELECT keyword, {', '.join(rule_fields())} FROM keyword WHERE guild_id = ? ORDER BY keyword ASC",
                (guild_id,),
            ),
            ("SELECT keyword, channel_id FROM keyword_scope WHERE guild_id = ?", (guild_id,)),
            ("SELECT keyword, role_id FROM keyword_roles WHERE guild_id = ?", (guild_id,)),
            ("SELECT keyword, user_id FROM keyword_users WHERE guild_id = ?", (guild_id,)),
        ]

    async def _read_rules(self, guild_id: int, epoch: tuple[int, int]) -> ServerRules:
        await self.ensure_connected()
        async with self.db_session:
            answers = await self.db.run_many(self._rules_statements(guild_id))
        rules = rules_from_rows(*(answer.rows for answer in answers))
        if epoch == self._epoch_for(guild_id):
            _keep_bounded(self._rules_kept, guild_id, (time.monotonic(), rules))
        return rules

    async def save_settings(
        self,
        guild_id: int,
        changes: Mapping[str, Any],
        *,
        ignored_roles: Iterable[int] | None = None,
        ignored_users: Iterable[int] | None = None,
        command_channels: Iterable[int] | None = None,
        base: GuildRules | None = None,
    ) -> GuildRules:
        """Saves setting changes ({setting name: value}) and, when given, the ignored roles, ignored members and command channels: with `base`, the settings as the caller showed them, what was added to and taken off a list is done to the list as it is saved now (`merged`), and without it the list is replaced. Raises ValueError, with a sentence for the person, for an unknown setting or a value it doesn't accept, for a list `with_lists` refuses, or for @everyone put on the ignored roles, before anything is written. A setting back at its default has its row deleted. A change to what a message counts moves `rules_at` to now. Returns the settings as saved."""
        lists = {
            name: frozenset(values)
            for name, values in (
                ("ignored_roles", ignored_roles),
                ("ignored_users", ignored_users),
                ("command_channels", command_channels),
            )
            if values is not None
        }
        return await self._change_settings(guild_id, changes, lists, base)

    async def _change_settings(
        self,
        guild_id: int,
        changes: Mapping[str, Any],
        lists: dict[str, frozenset[int]],
        base: GuildRules | None = None,
        keyword_mode: str | None = None,
    ) -> GuildRules:
        """The work of save_settings and apply_preset; `lists` holds only the lists being saved, and `keyword_mode` is a channel mode for every keyword, one that goes by no list. The settings are read fresh and written back in one transaction under the server's `_guild_lock`, so two saves at once both land and one that fails changes nothing. Nothing is written when nothing changes."""
        await self.ensure_connected()
        current = updated = None
        try:
            async with self._guild_lock(guild_id), self.db_session:
                self.db.kept_scope = guild_id
                answers = await self.db.run_many(self._settings_statements(guild_id))
                current = GuildRules.from_row(
                    dict(answers[0].rows) or None, *([int(value) for (value,) in found.rows] for found in answers[1:])
                )
                if base is not None:
                    lists = {
                        name: merged(getattr(current, name), getattr(base, name), picked)
                        for name, picked in lists.items()
                    }
                if guild_id in lists.get("ignored_roles", frozenset()) - current.ignored_roles:
                    raise ValueError(EVERYONE_IGNORED)
                updated = with_lists(with_settings(current, changes), lists)
                if counting_changed(current, updated):
                    # Never earlier than the last change, even when the clock was set back in between.
                    updated = replace(updated, rules_at=max(current.rules_at, now_snowflake()))
                planned = _Planned()
                for sql, rows in self._settings_writes(guild_id, current, updated):
                    await planned.executemany(sql, rows)
                if keyword_mode is not None:
                    # Dated under the lock, or messages counted by the old rules while it waited would be taken for newer than the change.
                    await planned.execute(
                        "UPDATE keyword SET channel_mode = ?, rules_at = GREATEST(rules_at, ?) WHERE guild_id = ? AND channel_mode <> ?",
                        (keyword_mode, now_snowflake(), guild_id, keyword_mode),
                    )
                    await planned.execute("DELETE FROM keyword_scope WHERE guild_id = ?", (guild_id,))
                if planned.statements:
                    await self.db.run_many(planned.statements)
                    await self.db.commit()
        finally:
            # Also when it failed: a commit whose answer was lost may have saved it.
            if updated is not None and updated.contribute_global != current.contribute_global:
                self.forget_global_totals()
        return updated

    @staticmethod
    def _settings_writes(
        guild_id: int, current: GuildRules, updated: GuildRules
    ) -> list[tuple[str, Sequence[Sequence[Any]]]]:
        """The statements that turn a server's saved settings into `updated`: none when they are the same. Rows with a name this version doesn't know stay as they are, so a newer version's settings outlive a step back to this one."""
        statements: list[tuple[str, Sequence[Sequence[Any]]]] = []
        if updated == current:
            return statements
        names = [*(setting.name for setting in SETTINGS), "rules_at", UPDATE_NOTICE]
        statements.append(
            (
                f"DELETE FROM guild_settings WHERE guild_id = ? AND name IN ({', '.join('?' * len(names))})",
                [(guild_id, *names)],
            )
        )
        rows = [
            (guild_id, setting.name, stored_text(getattr(updated, setting.name)))
            for setting in SETTINGS
            if getattr(updated, setting.name) != setting.default
        ]
        if updated.rules_at:
            rows.append((guild_id, "rules_at", str(updated.rules_at)))
        if updated.update_notice:
            rows.append((guild_id, UPDATE_NOTICE, update_notice_value(updated.update_notice_reset)))
        if rows:
            statements.append(("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, ?)", rows))
        for table, column, name in (
            ("count_ignored_roles", "role_id", "ignored_roles"),
            ("count_ignored_users", "user_id", "ignored_users"),
            ("command_channels", "channel_id", "command_channels"),
        ):
            picked = getattr(updated, name)
            if picked != getattr(current, name):
                statements.append((f"DELETE FROM {table} WHERE guild_id = ?", [(guild_id,)]))
                if picked:
                    statements.append(
                        (
                            f"INSERT INTO {table} (guild_id, {column}) VALUES (?, ?)",
                            [(guild_id, value) for value in sorted(picked)],
                        )
                    )
        return statements

    async def save_keyword_rule(self, guild_id: int, rule: KeywordRule, base: KeywordRule | None = None) -> str | None:
        """Saves one keyword's rule, its channels, roles and members. Returns why it couldn't (the keyword isn't tracked, the rule isn't valid, or @everyone was put among its roles), or None. A change to what the keyword matches or where and whose messages it counts moves its `rules_at` to now; otherwise the saved `rules_at` stays, whatever the caller's copy says. With `base`, the rule as the caller showed it (an open /settings menu or website page), only what was changed from it is written, onto the rule as it is saved now (`merge_keyword_rule`), so a change saved meanwhile elsewhere isn't undone; a list picked under a mode that was changed meanwhile is refused. Without it the whole rule is written."""
        problems = validate_keyword_rule(rule)
        if problems:
            return " ".join(problems)
        await self.ensure_connected()
        # Read fresh and written in one transaction under the server's lock, like save_settings, so two saves never interleave.
        async with self._guild_lock(guild_id), self.db_session:
            self.db.kept_scope = guild_id
            return await self._save_keyword_rule_held(guild_id, rule, base)

    async def _save_keyword_rule_held(self, guild_id: int, rule: KeywordRule, base: KeywordRule | None) -> str | None:
        """save_keyword_rule's work, inside its block and with the server's lock held."""
        key = (guild_id, rule.keyword)
        answers = await self.db.run_many(
            [
                (f"SELECT keyword, {', '.join(rule_fields())} FROM keyword WHERE guild_id = ? AND keyword = ?", key),
                *(
                    (f"SELECT keyword, {column} FROM {table} WHERE guild_id = ? AND keyword = ?", key)
                    for table, column in (
                        ("keyword_scope", "channel_id"),
                        ("keyword_roles", "role_id"),
                        ("keyword_users", "user_id"),
                    )
                ),
            ]
        )
        current = rules_from_rows((), (), (), (), *(answer.rows for answer in answers)).keyword(rule.keyword)
        if current is None:
            return f"{rule.keyword} isn't tracked any more."
        if base is not None:
            try:
                rule = merge_keyword_rule(current, base, rule)
            except ValueError as error:
                return str(error)
            problems = validate_keyword_rule(rule)
            if problems:
                return " ".join(problems)
        # A caller's copy may be older than a matching change saved since; writing its `rules_at` back would date the rule too early, and edits and deletes of messages from between would be counted against it.
        rule = without_unused_lists(replace(rule, rules_at=current.rules_at, added_at=current.added_at))
        if guild_id in rule.roles - current.roles:
            return EVERYONE_PICKED
        # A member kept on a keyword's "leave out" list (stored_data.KEPT_ROWS) must never be carried straight into an "only these members" list when switching modes.
        if current.people_mode == "ignore" and rule.people_mode == "only" and (rule.users & current.users):
            return "Someone this keyword leaves out can't be moved straight onto its list of members it only counts. Pick other members, or set it to count everyone, save, and then pick them."
        if matching_changed(current, rule):
            rule = replace(rule, rules_at=max(current.rules_at, now_snowflake()))
        columns = rule_fields()
        values = tuple(
            int(value) if isinstance(value, bool) else value for value in (getattr(rule, name) for name in columns)
        )
        planned = _Planned()
        await planned.execute(
            f"UPDATE keyword SET {', '.join(f'{name} = ?' for name in columns)} WHERE guild_id = ? AND keyword = ?",
            (*values, *key),
        )
        for table, column, picked in (
            ("keyword_scope", "channel_id", rule.channels),
            ("keyword_roles", "role_id", rule.roles),
            ("keyword_users", "user_id", rule.users),
        ):
            await planned.execute(f"DELETE FROM {table} WHERE guild_id = ? AND keyword = ?", key)
            if picked:
                await planned.executemany(
                    f"INSERT INTO {table} (guild_id, keyword, {column}) VALUES (?, ?, ?)",
                    [(*key, value) for value in sorted(picked)],
                )
        await self.db.run_many(planned.statements)
        await self.db.commit()
        return None

    async def apply_preset(self, guild_id: int, preset: str) -> GuildRules:
        """Applies one of rules.PRESETS, all of it or nothing: its settings, and its keyword channel mode to every keyword (moving their `rules_at` when it changes). Raises KeyError for an unknown preset."""
        _, _, changes, channel_mode = PRESETS[preset]
        return await self._change_settings(guild_id, changes, {}, keyword_mode=channel_mode)

    async def get_keyword_total(self, guild_id: int, keyword: str) -> int:
        """The server's all-time count of one keyword, with every message counted until it returns. Messages go on being counted while it reads, so it holds `_flush_lock`, under which nothing they add can be written, and adds what is waiting once it has read."""
        await self.ensure_connected()
        async with self._flush_lock:
            await self._flush_held()
            async with self.db_session:
                total = int(
                    await self._fetch_value(
                        "SELECT COALESCE(SUM(count), 0) FROM keyword_user WHERE guild_id = ? AND keyword = ?",
                        (guild_id, keyword),
                    )
                    or 0
                )
            # More can be waiting to be taken off than is saved: a flush leaves such a count at 0.
            return max(0, total + self._activity.waiting("keyword_user", {"guild_id": guild_id, "keyword": keyword}))

    async def prune_daily(self, before_day: int, batch: int = 5000, tables: Sequence[str] = DAILY_TABLES) -> int:
        """Deletes the rows of `tables` (the daily counts, or analytics_store.ANALYTICS_TABLES) older than `before_day` (YYYYMMDD), a batch at a time so no statement holds the tables long, and returns how many rows went. It holds the flush lock for each batch, as every write to the counter tables does."""
        await self.ensure_connected()
        removed = 0
        for table in tables:
            while True:
                async with self._flush_lock:
                    async with self.db_session:
                        cursor = await self.db.execute(
                            f"DELETE FROM `{table}` WHERE day < ? LIMIT {int(batch)}", (before_day,)
                        )
                        gone = cursor.rowcount or 0
                        await self.db.commit()
                removed += gone
                if gone < batch:
                    break
        return removed

    async def get_user_full_stats(
        self, guild_id: int, user_id: int
    ) -> tuple[int, int, int, int, list[tuple[str, int]]]:
        """Returns (words, messages, attachments, emojis, [(keyword, count)]). A member with no rows gets zeros and an empty list."""
        await self.ensure_connected()
        params = (guild_id, user_id)
        await self.flush_activity()
        async with self.db_session:
            outcomes = await self.db.run_many([(sql, params) for sql in USER_TOTALS_SQL])
        return _user_totals(outcomes)

    async def get_user_stats_with_monthly(
        self, guild_id: int, user_id: int
    ) -> tuple[
        tuple[int, int, int, int, list[tuple[str, int]]], list[dict[str, Any]], tuple[int, dict[tuple[int, int], int]]
    ]:
        """Returns what `get_user_full_stats` and `get_user_monthly_breakdown` return, and the member's voice time as (seconds of all time, {(year, month): seconds}), together, after one write of the waiting counts and in one round trip: /stats user shows all three."""
        await self.ensure_connected()
        params = (guild_id, user_id)
        await self.flush_activity()
        async with self.db_session:
            outcomes = await self.db.run_many(
                [(sql, params) for sql in (*USER_TOTALS_SQL, *USER_MONTHS_SQL, *USER_VOICE_SQL)]
            )
        return (
            _user_totals(outcomes),
            self._build_monthly_breakdown(outcomes[5].rows, outcomes[6].rows),
            _user_voice(outcomes[7], outcomes[8]),
        )

    @contextlib.asynccontextmanager
    async def _free_for_reset(
        self, guild_id: int, before: Callable[[], None] | None, *, saved: str | None = ""
    ) -> AsyncIterator[None]:
        """Holds the server's lock for a reset, after making sure no `/analyze_chat` run would write back what it deletes. Raises AnalysisBusy when a run is saved for the server: `saved` narrows down which kind, as the end of a WHERE clause, and None is for a reset that deletes the saved run itself. A run's row is written under the same lock, so none can appear until the reset is done.

        `before` is called once the reset is sure to go ahead, with nothing written yet and before the flush lock is asked for. It drops what the caller holds in memory of the counts (nothing may be dropped for a reset that is then refused), and may raise AnalysisBusy itself."""
        async with self._guild_lock(guild_id):
            if saved is not None:
                async with self.db_session:
                    cursor = await self.db.execute(
                        f"SELECT 1 FROM analysis_runs WHERE guild_id = ?{saved}", (guild_id,)
                    )
                    if await cursor.fetchone() is not None:
                        raise AnalysisBusy(f"an analysis is saved for server {guild_id}")
            if before is not None:
                before()
            yield

    async def reset_counts(
        self,
        guild_id: int,
        user_id: int | None = None,
        channel_id: int | None = None,
        *,
        before: Callable[[], None] | None = None,
    ) -> None:
        """Clears counts for the whole server, one member, one channel, or one member in one channel, and records a reset marker. Settings, the keyword list and the analyzed flags are kept. Raises AnalysisBusy, with nothing changed, while an analysis is saved for the server (`_free_for_reset`, which calls `before`). Called through resets.py, which also clears what the cogs hold in memory."""
        await self.ensure_connected()
        async with self._free_for_reset(guild_id, before):
            # The counts that were waiting are written first, under the same flush lock as the clear, so none of them can land after it and bring cleared rows back.
            try:
                async with self._flush_lock, self.db_session:
                    with self.clearing(guild_id, user_id, channel_id) as reset_at:
                        await self.flush_into(self.db)
                        await self._clear_counts(
                            guild_id,
                            user_id,
                            channel_id,
                            reset_at=reset_at,
                            extra_statements=[_notice_reset(guild_id)]
                            if user_id is None and channel_id is None
                            else (),
                        )
                        await self.db.commit()
            finally:
                # Also when it failed: a commit whose answer was lost, or that was cut off, may have cleared them.
                self.note_counts_cleared(guild_id)

    async def allow_reanalysis(
        self, guild_id: int, user_id: int | None = None, *, before: Callable[[], None] | None = None
    ) -> None:
        """Clears the counts and the analyzed flags for the whole server or one member, so `/analyze_chat` can read their messages again. Voice time stays, since no analysis can count it again. The hourly counts they were part of go with the rest, and no analysis fills those: they come from live messages only. Refused with AnalysisBusy as `reset_counts` is."""
        await self.ensure_connected()
        if user_id is None:
            extra = [("DELETE FROM analyzed_users WHERE guild_id = ?", (guild_id,)), _notice_reset(guild_id)]
        else:
            extra = [("DELETE FROM analyzed_users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))]
        async with self._free_for_reset(guild_id, before):
            try:
                async with self._flush_lock, self.db_session:
                    with self.clearing(guild_id, user_id) as reset_at:
                        await self.flush_into(self.db)
                        await self._clear_counts(
                            guild_id, user_id, None, reset_at=reset_at, extra_statements=extra, keep_voice=True
                        )
                        await self.db.commit()
            finally:
                # As in reset_counts: a commit that failed may have cleared them.
                self.note_counts_cleared(guild_id)

    async def _clear_counts(
        self,
        guild_id: int,
        user_id: int | None,
        channel_id: int | None,
        *,
        reset_at: int | None = None,
        extra_statements: Sequence[tuple[str, Sequence[Any]]] = (),
        keep_voice: bool = False,
    ) -> None:
        """Deletes counts for the given scope and writes the reset marker, at the snowflake `reset_at` (what `clearing` gives, or now), or leaves the marker where it is when the clock was set back since the last one. With `keep_voice` (a re-analysis, which is never for one channel) voice time is left as it is. The caller has a block open, holds the server's lock and `_flush_lock`, and commits."""
        if user_id == 0 or channel_id == 0:
            # The marker writes 0 for "all of them", so this would note a reset of the whole server.
            raise ValueError("0 isn't a member's or a channel's ID")
        # The extra statements may note the reset in the server's settings, and only this server's kept rows are out of date then.
        self.db.kept_scope = guild_id
        reset_stmt = (
            """INSERT INTO count_resets (guild_id, user_id, channel_id, reset_at) VALUES (?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE reset_at = GREATEST(reset_at, VALUES(reset_at))""",
            (guild_id, user_id or 0, channel_id or 0, now_snowflake() if reset_at is None else reset_at),
        )
        if channel_id is None:
            scope = "guild_id = ?" + (" AND user_id = ?" if user_id is not None else "")
            params = (guild_id,) + ((user_id,) if user_id is not None else ())
            statements: list[tuple[str, Sequence[Any]]] = [member_hours_delete(user_id, guild_id)] if user_id else []
            statements += [
                (
                    f"DELETE FROM `{table}` WHERE {scope}"
                    + (" AND metric <> 'voice'" if keep_voice and table == "daily_counts" else ""),
                    params,
                )
                for table in COUNT_DATA_TABLES
                if not (keep_voice and table in VOICE_TABLES)
                # hourly_counts has no member to match, so one member's reset is the statement above.
                and not (user_id and table == "hourly_counts")
            ]
            statements.append(reset_stmt)
            statements.extend(extra_statements)
            await self.db.run_many(statements)
            return

        scope = "guild_id = ? AND channel_id = ?" + (" AND user_id = ?" if user_id is not None else "")
        params = (guild_id, channel_id) + ((user_id,) if user_id is not None else ())
        # The per-user tables have no channel column, so what the channel held is taken off them before its rows go.
        statements = []
        for channel_table, user_table in (*METRIC_TABLES.values(), ("keyword_channel", "keyword_user")):
            statements += _channel_off_totals(channel_table, user_table, guild_id, channel_id, user_id)
            statements.append((f"DELETE FROM {channel_table} WHERE {scope}", params))
        # Before daily_counts below, which is where a member's days are found.
        statements.append(
            member_hours_delete(user_id, guild_id, channel_id)
            if user_id
            else (f"DELETE FROM hourly_counts WHERE {scope}", params)
        )
        statements += [
            (f"DELETE FROM `{table}` WHERE {scope}", params)
            for table in ("monthly_user_stats", "monthly_user_keywords", "voice_monthly", *DAILY_TABLES)
        ]
        # A marker of 0 for the user or the channel means all of them. The analysis reads these to count the wiped messages again.
        statements.append(reset_stmt)
        statements.extend(extra_statements)
        await self.db.run_many(statements)

    async def reset_entire_server(
        self,
        guild_id: int,
        counts: bool = True,
        jar: bool = True,
        *,
        before: Callable[[], None] | None = None,
    ) -> None:
        """Deletes one server's data: with `counts` the tracking side (counts, who was analyzed, tracked and ignored channels, keywords, tracking periods, reset markers and a saved member or server analysis), with `jar` the whole swear jar (settings, words, channel rules, goal, balances, fines, swear counts, coverage and a saved swears analysis). Both is a reset of everything. `before` is called as `_free_for_reset` says."""
        if not counts and not jar:
            return
        tables = [*(TRACKING_TABLES if counts else ()), *(JAR_TABLES if jar else ())]
        statements: list[tuple[str, Sequence[Sequence[Any]]]] = [
            # The update note's row stays through the wipe and notes it, so the whole-server /analyze_chat that the note asks for still hides it when it finishes. Who has seen it goes with the rest.
            ("DELETE FROM guild_settings WHERE guild_id = ? AND name <> ?", [(guild_id, UPDATE_NOTICE)])
            if table == "guild_settings"
            else (f"DELETE FROM `{table}` WHERE guild_id = ?", [(guild_id,)])
            for table in tables
        ]
        if counts and not jar:
            # The swear jar goes on with nothing tracked, so its record of which channels were counted goes on too, from now.
            statements += list_history.sync_statements(guild_id, now_snowflake())
            statements.append(
                (
                    "DELETE FROM list_history WHERE guild_id = ? AND NOT EXISTS (SELECT 1 FROM jar_settings WHERE jar_settings.guild_id = ?)",
                    [(guild_id, guild_id)],
                )
            )
        if counts:
            reset_sql, reset_params = _notice_reset(guild_id)
            statements.append((reset_sql, [reset_params]))
        # A server has one saved run, and its kind says which side it belongs to. Its two detail tables have no kind, so they go first, while the run row they are matched against is still there.
        kind = "" if counts and jar else " AND kind <> 'swears'" if counts else " AND kind = 'swears'"
        for table in ANALYSIS_RUN_TABLES[1:]:
            statements.append(
                (
                    f"DELETE FROM `{table}` WHERE guild_id IN (SELECT guild_id FROM analysis_runs WHERE guild_id = ?{kind})",
                    [(guild_id,)],
                )
            )
        statements.append((f"DELETE FROM analysis_runs WHERE guild_id = ?{kind}", [(guild_id,)]))
        planned = _Planned()
        for sql, rows in statements:
            await planned.executemany(sql, rows)
        await self.ensure_connected()
        async with self._free_for_reset(guild_id, before, saved=None):
            try:
                async with self._flush_lock, self.db_session:
                    with self.clearing(guild_id) if counts else contextlib.nullcontext():
                        await self.flush_into(self.db)
                        if counts:
                            self.db.kept_scope = guild_id
                        await self.db.run_many(planned.statements)
                        await self.db.commit()
            finally:
                # As in reset_counts: a commit that failed may have deleted them.
                if counts:
                    self.note_counts_cleared(guild_id)
                    self.forget_update_notice_seen(guild_id)

    async def is_user_analyzed(self, guild_id: int, user_id: int) -> bool:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                "SELECT 1 FROM analyzed_users WHERE user_id = ? AND guild_id = ?",
                (user_id, guild_id),
            )
            return await cursor.fetchone() is not None

    async def get_analyzed_users(self, guild_id: int) -> set[int]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("SELECT user_id FROM analyzed_users WHERE guild_id = ?", (guild_id,))
            return {row[0] for row in await cursor.fetchall()}

    async def get_user_monthly_breakdown(self, guild_id: int, user_id: int) -> list[dict[str, Any]]:
        """Returns one dict per month something was counted in, newest first. Each has year, month, words, messages, attachments, emojis, `keywords` ({keyword: count}) and `channels` ({channel_id: the same counts and keywords}). A month or a channel where only keywords counted is there too, with zeros for the rest."""
        await self.ensure_connected()
        await self.flush_activity()
        async with self.db_session:
            stats, keywords = await self.db.run_many([(sql, (guild_id, user_id)) for sql in USER_MONTHS_SQL])
        return self._build_monthly_breakdown(stats.rows, keywords.rows)

    @staticmethod
    def _build_monthly_breakdown(
        stat_rows: Sequence[tuple[Any, ...]], keyword_rows: Sequence[tuple[Any, ...]]
    ) -> list[dict[str, Any]]:
        months: dict[tuple[int, int], dict[str, Any]] = {}
        metrics = ("words", "messages", "attachments", "emojis")

        def places(year: int, month: int, channel_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
            entry = months.setdefault(
                (year, month),
                {
                    "year": year,
                    "month": month,
                    **dict.fromkeys(metrics, 0),
                    "keywords": defaultdict(int),
                    "channels": {},
                },
            )
            return entry, entry["channels"].setdefault(channel_id, {**dict.fromkeys(metrics, 0), "keywords": {}})

        for year, month, channel_id, *counts in stat_rows:
            for place in places(year, month, channel_id):
                for metric, count in zip(metrics, counts):
                    place[metric] += count

        for year, month, channel_id, keyword, count in keyword_rows:
            entry, channel = places(year, month, channel_id)
            entry["keywords"][keyword] += count
            channel["keywords"][keyword] = count

        ordered = sorted(months.values(), key=lambda item: (item["year"], item["month"]), reverse=True)
        for entry in ordered:
            entry["keywords"] = dict(entry["keywords"])
        return ordered

    async def dashboard_member_bundle(
        self,
        guild_id: int,
        user_id: int,
        week_start: float,
        *,
        include_tracking: bool = False,
        include_analyzed: bool = False,
    ) -> dict[str, Any]:
        """Reads all member stats, monthly breakdown, voice time, the server's current keywords and swear jar summary in one block and one round trip, after the waiting counts are written. `include_tracking` adds whether the server tracks anything, and `include_analyzed` whether the member was analyzed and the kind of the server's saved analysis (`analysis`, as `saved_analysis` gives it). `recorded` says whether anything read here is about this person in this server, also a jar that is switched off."""
        await self.ensure_connected()
        params = (guild_id, user_id)
        statements: list[tuple[str, Sequence[Any]]] = [
            *((sql, params) for sql in (*USER_TOTALS_SQL, *USER_MONTHS_SQL)),
            (f"SELECT {', '.join(JAR_DEFAULTS)} FROM jar_settings WHERE guild_id = ?", (guild_id,)),
            *member_statements(guild_id, user_id, week_start),
        ]
        if include_tracking:
            statements.append(("SELECT 1 FROM channels WHERE guild_id = ? LIMIT 1", (guild_id,)))
        if include_analyzed:
            statements += [
                ("SELECT 1 FROM analyzed_users WHERE user_id = ? AND guild_id = ? LIMIT 1", (user_id, guild_id)),
                ("SELECT kind FROM analysis_runs WHERE guild_id = ?", (guild_id,)),
            ]
        keywords_at = len(statements)
        statements.append(("SELECT keyword FROM keyword WHERE guild_id = ?", (guild_id,)))
        voice_at = len(statements)
        statements += [(sql, params) for sql in USER_VOICE_SQL]

        await self.flush_activity()
        async with self.db_session:
            outcomes = await self.db.run_many(statements)

        full_stats = _user_totals(outcomes)
        months = self._build_monthly_breakdown(outcomes[5].rows, outcomes[6].rows)
        voice = _user_voice(outcomes[voice_at], outcomes[voice_at + 1])

        jar_settings = settings_from(outcomes[7].rows)
        jar_member = member_from(outcomes[8:11])

        idx = 11
        tracking = False
        if include_tracking:
            tracking = bool(outcomes[idx].rows)
            idx += 1
        analyzed, analysis = False, None
        if include_analyzed:
            analyzed = bool(outcomes[idx].rows)
            analysis = outcomes[idx + 1].rows[0][0] if outcomes[idx + 1].rows else None
        return {
            "full_stats": full_stats,
            "months": months,
            "voice": voice,
            "keywords": [row[0] for row in outcomes[keywords_at].rows],
            "jar_settings": jar_settings,
            "jar_member": jar_member,
            "tracking": tracking,
            "analyzed": analyzed,
            "analysis": analysis,
            # Every answer about the person themselves: the counts and months, the jar's rows (not the server's settings between them), and the voice time.
            "recorded": analyzed or any(out.rows for out in (*outcomes[:7], *outcomes[8:10], *outcomes[voice_at:])),
        }
