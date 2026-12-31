"""The database side of the analytics pages (web/analytics.py), mixed into WordCounterDatabase: three small tables of daily totals, and the reads that add up what the other tables already hold.

Most of what the pages show comes from `daily_counts` and `daily_keywords`, which every counted message and stretch of voice time already adds to. Only what nothing else records has a table here, and no row names a person:
- `analytics_daily_guild`: how often each command was used in a server, per day.
- `analytics_daily_global`: the same for the whole bot, with the servers that added it or that it left, and the website's answers by part of the site and kind of status. It names no server.
- `hourly_counts`: messages counted per channel, day and hour, for the busiest hours.

They are written with the waiting counts (`WordCounterDatabase.queue_activity` and `count_events`), so they share everything those do: a save that is cancelled or finds the database gone keeps them for the next one, a row the database refuses is dropped and logged without holding up the rest, and a reset or deletion never runs at the same time as a save. Rows are kept ANALYTICS_KEEP_DAYS.

What a page reads is made of `Read`s, one for each part, so `analytics_read` can ask for all of them in one round trip. Public methods open their own database block, so don't call them from inside one.
"""

from __future__ import annotations
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from cogs.utils.lookup import SHARING_SERVERS

# How many days the tables here are kept, as the Privacy Policy says, and the longest time frame the pages offer.
ANALYTICS_KEEP_DAYS = 90
# How many people must have written in a channel on one day before its hours are shown, as the page and the Privacy Policy say. With fewer, the busiest hours would come down to when one of them is awake.
HOURS_PEOPLE = 5
# What a row of the two event tables counts.
COMMAND = "command"
GUILD_JOIN = "guild_join"
GUILD_LEAVE = "guild_leave"
WEB = "web"
# The widths of the `metric` and `item` columns. A longer value would make the database refuse the whole save.
METRIC_LIMIT = 16
ITEM_LIMIT = 100

ANALYTICS_SCHEMA = (
    # Commands used in a server per day (day is YYYYMMDD in the server's time zone). `item` is the command as people type it.
    """CREATE TABLE IF NOT EXISTS analytics_daily_guild (
        guild_id BIGINT NOT NULL, day INT NOT NULL, metric VARCHAR(16) NOT NULL, item VARCHAR(100) NOT NULL,
        count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, day, metric, item),
        INDEX idx_analytics_daily_guild_day (day))""",
    # The whole bot's totals per UTC day: commands, servers joined and left, website answers. No server or person is named.
    """CREATE TABLE IF NOT EXISTS analytics_daily_global (
        day INT NOT NULL, metric VARCHAR(16) NOT NULL, item VARCHAR(100) NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (day, metric, item))""",
    # Messages counted per channel and hour (day and hour in the server's time zone), never whose.
    """CREATE TABLE IF NOT EXISTS hourly_counts (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, day INT NOT NULL, hour TINYINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, day, hour),
        INDEX idx_hourly_counts_day (day),
        INDEX idx_hourly_counts_guild_day (guild_id, day))""",
)
ANALYTICS_TABLES = ("analytics_daily_guild", "analytics_daily_global", "hourly_counts")
# Same shape as COUNT_TABLES in database.py, which includes these so the waiting counts write them like the others.
ANALYTICS_COUNT_TABLES: dict[str, tuple[tuple[str, ...], str]] = {
    "analytics_daily_guild": (("guild_id", "day", "metric", "item"), "count"),
    "analytics_daily_global": (("day", "metric", "item"), "count"),
    "hourly_counts": (("guild_id", "channel_id", "day", "hour"), "count"),
}

# One event to count: (server, or None for the whole bot's totals; day as YYYYMMDD; metric; item; how many).
Event = tuple[int | None, int, str, str, int]


def event_change(event: Event) -> tuple[str, tuple[Any, ...], int]:
    """The waiting change (table, key values, amount) that counts one event."""
    guild_id, day, metric, item, amount = event
    names = metric[:METRIC_LIMIT], item[:ITEM_LIMIT]
    if guild_id is None:
        return "analytics_daily_global", (day, *names), amount
    return "analytics_daily_guild", (guild_id, day, *names), amount


def member_hours_delete(
    user_id: int, guild_id: int | None = None, channel_id: int | None = None
) -> tuple[str, tuple[Any, ...]]:
    """The statement that deletes every hourly count a member's messages may be part of, in one server or channel or everywhere. The hours name nobody, so the whole day of each channel the member wrote in goes. It finds those days in daily_counts, so it has to run before the member's rows there are deleted. Written with IN, MariaDB starts from those few days; with EXISTS it reads, and locks, every server's hours."""
    scope = [
        (column, value) for column, value in (("guild_id", guild_id), ("channel_id", channel_id)) if value is not None
    ]
    where = "".join(f" AND {column} = ?" for column, _ in scope)
    return (
        "DELETE FROM hourly_counts WHERE (guild_id, channel_id, day) IN "
        f"(SELECT guild_id, channel_id, day FROM daily_counts WHERE user_id = ? AND metric = 'messages'{where})",
        (user_id, *(value for _, value in scope)),
    )


def _marks(values: Collection[Any]) -> str:
    return ", ".join("?" * len(values))


# Keywords stay saved while tracking or keyword counting is off in a server, but nothing counts them then.
_KEYWORDS_COUNT = "guild_id IN (SELECT guild_id FROM channels) AND guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE name = 'track_keywords' AND value = '0')"
# What the owner's page counts servers by, as (key, the FROM and WHERE that find their IDs). `analytics_adoption` counts each server once, and only those WordCounter is in now.
ADOPTION: tuple[tuple[str, str], ...] = (
    ("tracking", "channels WHERE 1 = 1"),
    (
        "messages_off",
        "guild_settings WHERE name = 'track_messages' AND value = '0' AND guild_id IN (SELECT guild_id FROM channels)",
    ),
    ("keywords", f"keyword WHERE {_KEYWORDS_COUNT}"),
    ("alerts", f"keyword WHERE alert_mode <> 'off' AND {_KEYWORDS_COUNT}"),
    (
        "voice",
        "guild_settings WHERE name = 'track_voice' AND value = '1' AND guild_id IN (SELECT guild_id FROM channels)",
    ),
    # A paused banner (no Level 2, no Manage Server, or tracking off) is switched on but not updated, so it isn't counted as used.
    ("banner", "server_banners WHERE enabled = 1 AND paused = ''"),
    ("history", "analyzed_users WHERE 1 = 1"),
    ("jar", "jar_settings WHERE enabled = 1"),
)


@dataclass(frozen=True)
class Read:
    """One part of what a page reads: its statements, whose answers all have the same columns, and `parse`, which makes the part of all their rows. Without statements it is made of no rows and asks nothing."""

    statements: Sequence[tuple[str, tuple[Any, ...]]]
    parse: Callable[[list[tuple[Any, ...]]], Any]


def activity_read(guild_id: int, first: int, last: int, left_out: Collection[int] = ()) -> Read:
    """One server's counts as (day, channel, metric, total) without the members in `left_out`."""
    skip = f" AND user_id NOT IN ({_marks(left_out)})" if left_out else ""
    statement = (
        f"SELECT day, channel_id, metric, SUM(count) FROM daily_counts WHERE guild_id = ? AND day BETWEEN ? AND ?{skip} GROUP BY day, channel_id, metric",
        (guild_id, first, last, *left_out),
    )
    return Read(
        [statement],
        lambda rows: [(int(day), int(channel), str(metric), int(total)) for day, channel, metric, total in rows],
    )


def keywords_read(
    guild_id: int,
    first: int,
    last: int,
    everyone: Collection[str],
    picky: Collection[str],
    left_out: Collection[int] = (),
) -> Read:
    """Keyword totals as (keyword, channel, member, total) without the members in `left_out`: the keywords in `everyone` count all members alike, so their member is None and the database adds them up, and the ones in `picky` have a rule about whose messages count, so they come one row per member for the caller to check."""
    skip = f" AND user_id NOT IN ({_marks(left_out)})" if left_out else ""
    statements = [
        (
            f"SELECT keyword, channel_id, {member}, SUM(count) FROM daily_keywords WHERE guild_id = ? AND day BETWEEN ? AND ? AND keyword IN ({_marks(names)}){skip} GROUP BY keyword, channel_id{grouped}",
            (guild_id, first, last, *names, *left_out),
        )
        for names, member, grouped in ((everyone, "NULL", ""), (picky, "user_id", ", user_id"))
        if names
    ]
    return Read(
        statements,
        lambda rows: [
            (str(keyword), int(channel), None if member is None else int(member), int(total))
            for keyword, channel, member, total in rows
        ],
    )


def hours_read(
    guild_id: int, first: int, last: int, left_out: Collection[int] = (), bots: Collection[int] = ()
) -> Read:
    """Messages as (channel, hour, total), from the days of a channel in which at least HOURS_PEOPLE people wrote; `bots` aren't people. The hours don't say whose messages they are, so every day of a channel that a member in `left_out` has counts for is left out whole.

    The number goes for each day of each channel, not for the whole time frame, because that is the piece the answer grows and shrinks by: whoever compares two answers, say before and after leaving out one member, sees at least that many people's messages added together in the difference."""
    person = f"count > 0 AND user_id NOT IN ({_marks(bots)})" if bots else "count > 0"
    skip = f" AND SUM(CASE WHEN user_id IN ({_marks(left_out)}) THEN 1 ELSE 0 END) = 0" if left_out else ""
    statement = (
        "SELECT hours.channel_id, hours.hour, SUM(hours.count) FROM hourly_counts AS hours JOIN "
        "(SELECT channel_id, day FROM daily_counts WHERE guild_id = ? AND day BETWEEN ? AND ? AND metric = 'messages' GROUP BY channel_id, day "
        f"HAVING COUNT(DISTINCT CASE WHEN {person} THEN user_id END) >= ?{skip}) AS shared "
        "ON shared.channel_id = hours.channel_id AND shared.day = hours.day "
        "WHERE hours.guild_id = ? AND hours.day BETWEEN ? AND ? GROUP BY hours.channel_id, hours.hour",
        (guild_id, first, last, *bots, HOURS_PEOPLE, *left_out, guild_id, first, last),
    )
    return Read([statement], lambda rows: [(int(channel), int(hour), int(total)) for channel, hour, total in rows])


def commands_read(guild_id: int, first: int, last: int) -> Read:
    """Commands used in a server, as (day, command, times)."""
    statement = (
        "SELECT day, item, count FROM analytics_daily_guild WHERE guild_id = ? AND metric = ? AND day BETWEEN ? AND ?",
        (guild_id, COMMAND, first, last),
    )
    return Read([statement], lambda rows: [(int(day), str(item), int(total)) for day, item, total in rows])


def global_read(first: int, last: int) -> Read:
    """The whole bot's totals, as (day, metric, item, count)."""
    statement = (
        "SELECT day, metric, item, count FROM analytics_daily_global WHERE day BETWEEN ? AND ?",
        (first, last),
    )
    return Read(
        [statement],
        lambda rows: [(int(day), str(metric), str(item), int(total)) for day, metric, item, total in rows],
    )


def totals_read(first: int, last: int) -> Read:
    """Messages, words and voice seconds per day, added up over every server that shares its numbers (`contribute_global`), as (day, metric, total). A day is each server's own, so the servers ahead of UTC have rows for tomorrow's date."""
    statement = (
        f"SELECT day, metric, SUM(count) FROM daily_counts WHERE day BETWEEN ? AND ? AND metric IN ('messages', 'words', 'voice') AND {SHARING_SERVERS} GROUP BY day, metric",
        (first, last),
    )
    return Read([statement], lambda rows: [(int(day), str(metric), int(total)) for day, metric, total in rows])


def adoption_read(guild_ids: Collection[int]) -> Read:
    """How many of these servers use each part of WordCounter, by its key in ADOPTION. One statement, so every number is from the same moment (the page subtracts one from another) and the servers are listed once."""
    parts = " UNION ALL ".join(f"SELECT DISTINCT '{key}' AS part, guild_id FROM {source}" for key, source in ADOPTION)
    statement = (
        f"SELECT part, COUNT(*) FROM ({parts}) AS used WHERE guild_id IN ({_marks(guild_ids)}) GROUP BY part",
        tuple(guild_ids),
    )
    return Read(
        [statement] if guild_ids else [],
        lambda rows: dict.fromkeys((key for key, _ in ADOPTION), 0) | {str(part): int(used) for part, used in rows},
    )


def tables_read() -> Read:
    """Every table with the database's own estimate of its rows, biggest first."""
    return Read(
        [("SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()", ())],
        lambda rows: sorted(
            ((name.decode() if isinstance(name, bytes) else str(name), int(count or 0)) for name, count in rows),
            key=lambda row: (-row[1], row[0]),
        ),
    )


class AnalyticsQueries:
    async def analytics_read(self, *reads: Read) -> list[Any]:
        """What each of these reads found, in their order, on one connection and in one round trip. The waiting counts aren't written first: `flush_activity` or `analytics_members` does that. One read that fails fails them all."""
        statements = [statement for read in reads for statement in read.statements]
        outcomes = []
        if statements:
            await self.ensure_connected()
            async with self.db_session:
                outcomes = await self.db.run_many(statements)
        answers = iter(outcomes)
        return [read.parse([tuple(row) for _ in read.statements for row in next(answers).rows]) for read in reads]

    def waiting_counts(self) -> int:
        """How many changes are in memory, not written yet."""
        return self._activity.count

    async def analytics_members(self, guild_id: int, first: int, last: int) -> list[int]:
        """Everyone with daily counts or keyword counts in a server for the days from `first` to `last` (YYYYMMDD), so the caller can work out whom to leave out. The waiting counts are written first, so the reads after this one have every message counted so far."""
        await self.ensure_connected()
        await self.flush_activity()
        members = Read(
            [
                (
                    "SELECT DISTINCT user_id FROM daily_counts WHERE guild_id = ? AND day BETWEEN ? AND ? UNION SELECT DISTINCT user_id FROM daily_keywords WHERE guild_id = ? AND day BETWEEN ? AND ?",
                    (guild_id, first, last) * 2,
                )
            ],
            lambda rows: [int(user_id) for (user_id,) in rows],
        )
        return (await self.analytics_read(members))[0]
