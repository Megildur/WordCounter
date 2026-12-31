"""Count lookups: one metric or keyword, in any channels or the whole server (or across servers), for one member or everyone, over any time frame, as a total, a ranking of members or a ranking of channels.

Shared by `/count`, the context menus and the website, so a lookup gives the same number everywhere. The time frame decides the table: all time reads the running totals, a window inside the last DAILY_KEEP_DAYS reads the daily tables, and longer windows read the monthly tables (whole months, by UTC). Global lookups add up every server that shares its numbers (the `contribute_global` setting) and, for anything but PUBLIC_TOTALS, answer only once at least GLOBAL_MIN_SERVERS have a count, so what one server alone counts never shows that server's numbers, and only roughly until GLOBAL_EXACT_SERVERS do.
"""

from __future__ import annotations
import asyncio
import calendar
from collections import OrderedDict
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, UTC
from typing import Any, NamedTuple
from collections.abc import Callable, Iterable, Sequence

import discord
from cogs.utils import resilience
from cogs.utils.components import (
    error_view,
    is_hidden,
    member_can_see,
    reply_privately,
    safe_name,
    send_ephemeral,
)
from cogs.utils.discord_shims import is_obfuscated_channel
from cogs.utils.rules import TIMEFRAMES, GuildRules, ServerRules, folded
from cogs.utils.voice_time import duration

# The same filter as database.SHARING_SERVERS, written out so this module doesn't import the database layer.
SHARING_SERVERS = (
    "guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE name = 'contribute_global' AND value = '0')"
)

# Words, messages, attachments and emojis: (per-channel table, its column, per-member table, its column, monthly column).
METRICS: dict[str, tuple[str, str, str, str, str]] = {
    "words": ("counters", "count", "server", "count", "words"),
    "messages": ("message_channels", "messages", "message_user", "messages", "messages"),
    "attachments": ("attachments_channels", "count", "attachments_users", "count", "attachments"),
    "emojis": ("emojis_channels", "count", "emojis_users", "count", "emojis"),
    "voice": ("voice_channels", "seconds", "voice_users", "seconds", "seconds"),
}
# The metrics whose months aren't columns of monthly_user_stats: (their monthly table, its column).
MONTHLY_TABLES: dict[str, tuple[str, str]] = {"voice": ("voice_monthly", "seconds")}
# Swears (the swear jar's leaderboard) are kept as all-time totals only, so they have no monthly column; a time frame is refused for them.
ALL_TIME_ONLY: dict[str, tuple[str, str, str, str]] = {"swears": ("swears_channels", "count", "swears_users", "count")}
METRIC_LABELS = {
    "words": "Words",
    "messages": "Messages",
    "attachments": "Attachments",
    "emojis": "Emojis",
    "voice": "Voice time",
}
# The overall ranking adds one point per message and one per whole minute in voice, so chatting and talking count alike.
OVERALL = "overall"
OVERALL_LABEL = "Overall"
# The channels of a lookup that may read none. No channel has this ID.
NO_CHANNEL = (0,)
# Under a line that adds up the channels a list doesn't name: for an answer everybody can read, and for one only the person who asked sees.
OTHERS_PUBLIC = "Deleted channels and ones not everyone in this server can see."
OTHERS_PRIVATE = "Deleted channels and ones you can't see."
# Under a ranking of members with a total above it, in a server that hides the ones who left (`include_left`).
LEFT_UNRANKED = "Members who left the server aren't ranked, but the total has their counts."
# On the answer for a category that `expand_channels` left channels out of.
LEFT_OUT_PUBLIC = "Channels in this category that not everyone in this server can see aren't counted here. Set `private` to count the ones you can see."
LEFT_OUT_PRIVATE = "Channels in this category that you or WordCounter can't see aren't counted here."
THREAD_NOTE = "Threads count under their channel, so this is the whole channel."
CANT_ASK = "You or WordCounter can't see that channel, so nothing was looked up. Pick another one."
# On an answer about a channel that not everybody who would read it can see, and for a press on a public one whose channel was closed since.
KEPT_PRIVATE = "Answered privately: not everyone in this server can see that channel."
CLOSED_SINCE = "Not everyone here can see that channel any more, so this public answer can't be changed. Use the command again for one that only you see."
# A metric is a key of METRICS, or this prefix and a keyword.
KEYWORD_PREFIX = "kw:"
VIEWS = {"total": "Total", "members": "Top members", "channels": "Top channels"}
SCOPES = {"server": "This server", "global": "Every server"}
# How many days of daily counts a lookup may read (database.DAILY_KEEP_DAYS keeps a day more for servers behind UTC).
DAILY_DAYS = 120
# The year Discord started: no message is older.
FIRST_DAY = date(2015, 1, 1)
# The global totals WordCounter shows everybody anyway, in its status and on the website (`get_global_totals`).
PUBLIC_TOTALS = ("words", "messages")
GLOBAL_MIN_SERVERS = 5
# Any other global count is rounded until this many servers have one. Somebody with a few servers of their own can fill up the least number and take their own counts off the total, and an exact one would leave them the count of a single server.
GLOBAL_EXACT_SERVERS = 20
# A rounded count (of hours, for voice time) under this is only said to be under it.
ROUNDED_FROM = 100
GLOBAL_SECONDS = 600.0
# The most global metric/keyword results kept in memory at once, oldest evicted first so arbitrary keyword lookups can't grow the cache without bound.
MAX_GLOBAL_KEPT = 1000
# The most members or channels a ranking holds, and the most members it holds for each keyword when it ranks them all. The menus show the first few, so there are plenty left once members who left the server are taken out.
RANK_LIMIT = 1000
KEYWORD_RANK_LIMIT = 200
_global_kept: OrderedDict[str, tuple[float, int, int]] = OrderedDict()
# How many times they were forgotten, so a read that began before one doesn't bring its number back.
_global_epoch = 0
# The global reads going on now, by the key they are kept under, each with the epoch it began in.
_global_reads: dict[str, tuple[int, asyncio.Future[tuple[int, int]]]] = {}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class Window:
    """Which rows a time frame reads: `kind` is all, days (low and high are YYYYMMDD) or months (YYYYMM), with a label for people and a note when it isn't quite what was asked for (rounded to whole months, or a month of UTC's that isn't the server's)."""

    kind: str
    low: int = 0
    high: int = 0
    label: str = "All time"
    note: str = ""


@dataclass(frozen=True)
class Query:
    guild_id: int
    metric: str = "words"
    channel_ids: tuple[int, ...] = ()
    user_id: int | None = None
    timeframe: str = "all"
    start: date | None = None
    end: date | None = None
    scope: str = "server"
    view: str = "total"
    utc_offset: int = 0
    # A channel whose months are read along with the ranking of members, for a leaderboard that shows both.
    history_of: int | None = None

    @property
    def keyword(self) -> str | None:
        return self.metric[len(KEYWORD_PREFIX) :] if self.metric.startswith(KEYWORD_PREFIX) else None


@dataclass
class Result:
    query: Query
    window: Window
    total: int = 0
    rows: list[tuple[int, int]] = field(default_factory=list)
    servers: int = 0
    note: str = ""
    refused: str = ""
    # Whether `total` is only roughly the count (see `rounded`).
    about: bool = False
    # The months of the query's `history_of`, as `channel_months` gives them.
    history: list[tuple[int, ...]] = field(default_factory=list)

    def figure(self) -> str:
        """The total as people read it: "1,204", or "about 1,000" and "under 100" for a rounded one ("about 1,000h" and "under 100h" for voice time)."""
        if not self.about:
            return number(self.query.metric, self.total)
        count, hours = (self.total // 3600, "h") if self.query.metric == "voice" else (self.total, "")
        return f"about {count:,}{hours}" if count else f"under {ROUNDED_FROM}{hours}"


def metric_label(metric: str) -> str:
    """A metric's name in plain text, with a keyword in quotation marks. A Discord message writes a keyword with `code_span` instead, or its own symbols would format the message."""
    return (
        f"“{metric[len(KEYWORD_PREFIX) :]}”" if metric.startswith(KEYWORD_PREFIX) else METRIC_LABELS.get(metric, metric)
    )


def number(metric: str, count: int) -> str:
    """A count as people read it: "1,204" for most metrics, and voice time as a duration ("3h 05m")."""
    return duration(count) if metric == "voice" else f"{count:,}"


def amount(metric: str, count: int) -> str:
    """A count with its noun: "1,204 words", "3 times" for a keyword, "3h 05m" for voice time, "12 points" overall."""
    if metric == "voice":
        return duration(count)
    return f"{count:,} {unit(metric, count)}"


def unit(metric: str, count: int) -> str:
    """The noun for a count: '3 times' for a keyword, '3 words' for a metric, 'in voice' for voice time (whose number is a duration) and 'points' for the overall ranking."""
    if metric.startswith(KEYWORD_PREFIX):
        return "time" if count == 1 else "times"
    if metric == "voice":
        return "in voice"
    if metric == OVERALL:
        return "point" if count == 1 else "points"
    name = METRIC_LABELS.get(metric, metric).lower()
    return name[:-1] if count == 1 and name.endswith("s") else name


# A typed date: year, month and day (parse_day turns / and . into -).
DATE_PATTERN = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")


def parse_day(text: str | None) -> date | None:
    """Reads a date typed as YYYY-MM-DD (or with / or ., and the month and day with one digit or two). Raises ValueError with a sentence for the person."""
    if not text:
        return None
    parts = DATE_PATTERN.fullmatch(text.strip().replace("/", "-").replace(".", "-"))
    try:
        if parts is None:
            raise ValueError
        return date(*(int(part) for part in parts.groups()))
    except ValueError:
        raise ValueError(f"“{text[:20]}” isn't a date. Write it as YYYY-MM-DD, like 2026-12-08.") from None


def _months_back(year: int, month: int, back: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) - back
    return index // 12, index % 12 + 1


def window(
    timeframe: str,
    utc_offset: int = 0,
    now: datetime | None = None,
    start: date | None = None,
    end: date | None = None,
) -> Window:
    """The rows a time frame reads, as of `now`. Days are the server's own (`utc_offset` minutes from UTC), as the daily tables keep them. Months are UTC's, as the monthly tables keep them, so for the hours around the end of one the month it is there can be another than in the server, which is then said. A custom window (start and end) inside the last DAILY_DAYS reads days; one reaching further back is widened to whole months, since older counts are kept per month, and says so. One with no start and an end that isn't in the past is all time. Raises ValueError for a start in the future, an end before its start, or one before Discord."""
    now = now or datetime.now(UTC)
    utc, today = now.date(), (now + timedelta(minutes=utc_offset)).date()

    def day(value: date) -> int:
        return value.year * 10000 + value.month * 100 + value.day

    if end is not None and end < FIRST_DAY:
        raise ValueError(
            f"The end date is before {FIRST_DAY.year}, when Discord started, so there is nothing to count."
        )
    if start is None and end is not None and end >= today:
        return Window("all")
    if start or end:
        if start is not None and start > today:
            raise ValueError(f"The start date, {start:%b %d, %Y}, is in the future.")
        first, end = max(start or FIRST_DAY, FIRST_DAY), min(end or today, today)
        if end < first:
            raise ValueError("The end date is before the start date.")
        if first >= today - timedelta(days=DAILY_DAYS - 1):
            return Window("days", day(first), day(end), f"{first:%b %d, %Y} – {end:%b %d, %Y}")
        if end == today:
            end = max(end, utc)
        last = f"{calendar.month_abbr[end.month]} {end.year}"
        widened = f"{calendar.month_abbr[first.month]} {first.year} – {last}" if start else f"Up to {last}"
        return Window(
            "months",
            first.year * 100 + first.month,
            end.year * 100 + end.month,
            widened,
            f"Counts older than {DAILY_DAYS} days are kept per month, so this covers whole months{f': {widened}' if start else f', up to the end of {last}'}.",
        )
    if timeframe == "today":
        return Window("days", day(today), day(today), "Today")
    if timeframe in ("7d", "30d"):
        days = 7 if timeframe == "7d" else 30
        return Window("days", day(today - timedelta(days=days - 1)), day(today), TIMEFRAMES[timeframe])
    if timeframe in ("month", "last_month"):
        year, month = _months_back(utc.year, utc.month, 1 if timeframe == "last_month" else 0)
        bucket = year * 100 + month
        note = _utc_note(f"{utc:%B %Y}", f"{today:%B %Y}")
        return Window("months", bucket, bucket, f"{calendar.month_name[month]} {year}", note)
    if timeframe == "year":
        note = _utc_note(str(utc.year), str(today.year))
        return Window("months", utc.year * 100 + 1, utc.year * 100 + 12, str(utc.year), note)
    return Window("all")


def _utc_note(there: str, here: str) -> str:
    """What to say when the month or year it is in UTC isn't the server's."""
    return "" if there == here else f"Months are counted by UTC, where it is {there} now."


def months_clause(win: Window) -> tuple[str, list[Any]]:
    """The WHERE clause and parameters for a window of months. It compares the `year` and `month` columns themselves: with arithmetic on them the database can't use the indexes that hold them, and reads every month there is."""
    (first_year, first_month), (last_year, last_month) = divmod(win.low, 100), divmod(win.high, 100)
    if first_year != last_year:
        return (
            "year BETWEEN ? AND ? AND (year > ? OR month >= ?) AND (year < ? OR month <= ?)",
            [first_year, last_year, first_year, first_month, last_year, last_month],
        )
    if first_month == last_month:
        return "year = ? AND month = ?", [first_year, first_month]
    if (first_month, last_month) == (1, 12):
        return "year = ?", [first_year]
    return "year = ? AND month BETWEEN ? AND ?", [first_year, first_month, last_month]


def plan(query: Query, win: Window) -> tuple[str, str, list[str], list[Any], bool]:
    """Returns (table, value column, WHERE clauses, parameters, has a channel column) for a server lookup. Table and column names come from METRICS and fixed names only, never from what someone typed."""
    keyword = query.keyword
    where = ["guild_id = ?"]
    params: list[Any] = [query.guild_id]
    needs_channel = bool(query.channel_ids) or query.view == "channels"
    if win.kind == "days" and query.metric not in ALL_TIME_ONLY:
        table, column = ("daily_keywords", "count") if keyword is not None else ("daily_counts", "count")
        where.append("day BETWEEN ? AND ?")
        params += [win.low, win.high]
        if keyword is None:
            where.append("metric = ?")
            params.append(query.metric)
        has_channel = True
    elif query.metric in ALL_TIME_ONLY:
        if win.kind != "all":
            raise ValueError("Swears are kept as all-time totals only.")
        channel_table, channel_column, user_table, user_column = ALL_TIME_ONLY[query.metric]
        table, column, has_channel = (
            (channel_table, channel_column, True) if needs_channel else (user_table, user_column, False)
        )
    elif win.kind == "months":
        table, column = (
            ("monthly_user_keywords", "count")
            if keyword is not None
            else MONTHLY_TABLES.get(query.metric, ("monthly_user_stats", METRICS[query.metric][4]))
        )
        clause, values = months_clause(win)
        where.append(clause)
        params += values
        has_channel = True
    elif keyword is not None:
        table, column, has_channel = (
            ("keyword_channel", "count", True) if needs_channel else ("keyword_user", "count", False)
        )
    else:
        channel_table, channel_column, user_table, user_column, _ = METRICS[query.metric]
        table, column, has_channel = (
            (channel_table, channel_column, True) if needs_channel else (user_table, user_column, False)
        )
    if keyword is not None:
        where.append("keyword = ?")
        params.append(keyword)
    if query.channel_ids:
        where.append(f"channel_id IN ({', '.join('?' * len(query.channel_ids))})")
        params += list(query.channel_ids)
    if query.user_id is not None:
        where.append("user_id = ?")
        params.append(query.user_id)
    return table, column, where, params, has_channel


def statements(query: Query, win: Window) -> list[tuple[str, tuple[Any, ...]]]:
    """The SQL of a server lookup: the total, then the ranking its view asks for."""
    table, column, where, params, _ = plan(query, win)
    clause = " AND ".join(where)
    out = [(f"SELECT COALESCE(SUM({column}), 0) FROM `{table}` WHERE {clause}", tuple(params))]
    if query.view in ("members", "channels"):
        key = "user_id" if query.view == "members" else "channel_id"
        out.append(
            (
                f"SELECT {key}, SUM({column}) AS amount FROM `{table}` WHERE {clause} GROUP BY {key} HAVING amount > 0 ORDER BY amount DESC, {key} DESC LIMIT {RANK_LIMIT}",
                tuple(params),
            )
        )
    return out


def global_statement(metric: str) -> tuple[str, tuple[Any, ...]]:
    """The SQL of a global lookup: how many sharing servers have the count, and its sum. A server shares unless it turned `contribute_global` off, and one that counted nothing isn't one of them. A keyword is matched in any case, since each server keeps its own spelling."""
    sharing = SHARING_SERVERS
    if metric.startswith(KEYWORD_PREFIX):
        return (
            f"SELECT COUNT(DISTINCT guild_id), COALESCE(SUM(count), 0) FROM keyword_user WHERE LOWER(keyword) = LOWER(?) AND count > 0 AND {sharing}",
            (metric[len(KEYWORD_PREFIX) :],),
        )
    _, _, user_table, user_column, _ = METRICS[metric]
    return (
        f"SELECT COUNT(DISTINCT guild_id), COALESCE(SUM({user_column}), 0) FROM `{user_table}` WHERE {user_column} > 0 AND {sharing}",
        (),
    )


def rounded(count: int) -> int:
    """A count to its first digit (1,234 is 1,000), and 0 for one under ROUNDED_FROM."""
    return round(count, 1 - len(str(count))) if count >= ROUNDED_FROM else 0


def forget_global() -> None:
    """Drops every global number kept, so a server that stops sharing its numbers, or counts that were deleted, are out of them at once rather than after GLOBAL_SECONDS. A number still being read isn't kept either. The database layer calls it (`forget_global_totals`)."""
    global _global_epoch
    _global_epoch += 1
    _global_kept.clear()


def _value(outcome: Any) -> int:
    return int(outcome.rows[0][0]) if outcome.rows and outcome.rows[0][0] is not None else 0


async def run(db: Any, query: Query) -> Result:
    """Runs a lookup against the database (`bot.db`). The waiting counts are written first, as every read of the counter tables does."""
    if query.metric not in METRICS and query.metric not in ALL_TIME_ONLY and not query.keyword:
        raise ValueError(f"{query.metric} isn't something WordCounter counts.")
    win = window(query.timeframe, query.utc_offset, start=query.start, end=query.end)
    if query.scope == "global":
        return await _run_global(db, query, win)
    outcomes, history, note = await _read(db, query, win, statements(query, win))
    return _result(query, win, outcomes, note=note, history=history)


def _result(query: Query, win: Window, outcomes: list[Any], **beside: Any) -> Result:
    """What the statements of a server lookup, or of an overall one, answered."""
    if query.metric == OVERALL:
        rows = outcomes[0].rows
        ranked = [(int(user_id), int(points)) for user_id, points, _ in rows]
        return Result(query, win, total=int(rows[0][2]) if rows else 0, rows=ranked, **beside)
    result = Result(query, win, total=_value(outcomes[0]), **beside)
    if query.view in ("members", "channels"):
        result.rows = [(int(key), int(amount)) for key, amount in outcomes[1].rows]
    return result


async def together(db: Any, queries: Sequence[Query]) -> list[Result]:
    """Several server lookups in one round trip, for a picture that shows them side by side. One whose metric is OVERALL gives the overall ranking (see `overall`). Their results say nothing about the time frame (`note`)."""
    asked = []
    for query in queries:
        win = window(query.timeframe, query.utc_offset, start=query.start, end=query.end)
        ranks_overall = query.metric == OVERALL
        asked.append((query, win, [overall_statement(query, win)] if ranks_overall else statements(query, win)))
    if not asked:
        return []
    await db.ensure_connected()
    await db.flush_activity()
    async with db.db_session:
        outcomes = iter(await db.db.run_many([statement for _, _, sql in asked for statement in sql]))
    return [_result(query, win, [next(outcomes) for _ in sql]) for query, win, sql in asked]


async def _read(
    db: Any, query: Query, win: Window, sql: list[tuple[str, tuple[Any, ...]]]
) -> tuple[list[Any], list[tuple[int, ...]], str]:
    """Runs a server lookup's statements in one round trip with what goes beside them, and returns (their outcomes, the months of `history_of`, what to say about the time frame)."""
    beside = [channel_months_statement(query.guild_id, query.history_of)] if query.history_of is not None else []
    earliest = _earliest_statement(query.guild_id, win, query.keyword is not None)
    await db.ensure_connected()
    await db.flush_activity()
    async with db.db_session:
        outcomes = await db.db.run_many([*sql, *beside, *earliest])
    history = channel_months(outcomes[len(sql)].rows) if beside else []
    return outcomes[: len(sql)], history, _window_note(win, outcomes[-1])


def channel_months_statement(guild_id: int, channel_id: int) -> tuple[str, tuple[Any, ...]]:
    """The SQL of a channel's history, for `channel_months`. Each table is summed by month before the two are put together, so only a row per month goes into the second sum."""
    typed = "SELECT year, month, SUM(words) AS words, SUM(messages) AS messages, SUM(attachments) AS attachments, SUM(emojis) AS emojis, 0 AS seconds FROM monthly_user_stats WHERE guild_id = ? AND channel_id = ? GROUP BY year, month"
    spoken = "SELECT year, month, 0, 0, 0, 0, SUM(seconds) FROM voice_monthly WHERE guild_id = ? AND channel_id = ? GROUP BY year, month"
    return (
        f"SELECT year, month, SUM(words), SUM(messages), SUM(attachments), SUM(emojis), SUM(seconds) FROM ({typed} UNION ALL {spoken}) AS counted GROUP BY year, month ORDER BY year DESC, month DESC",
        (guild_id, channel_id, guild_id, channel_id),
    )


def channel_months(rows: Iterable[Sequence[Any]]) -> list[tuple[int, ...]]:
    """(year, month, words, messages, attachments, emojis, seconds in voice) for each month of a channel, summed over every member, newest first."""
    return [tuple(int(value or 0) for value in row) for row in rows]


def _earliest_statement(guild_id: int, win: Window, keywords: bool) -> list[tuple[str, tuple[Any, ...]]]:
    """The read of the server's first day in the daily table of its keywords or of its other counts, for a lookup that reads it; it goes last."""
    if win.kind != "days":
        return []
    table = "daily_keywords" if keywords else "daily_counts"
    return [(f"SELECT MIN(day) FROM {table} WHERE guild_id = ?", (guild_id,))]


def _window_note(win: Window, earliest_out: Any) -> str:
    """The window's own note and, for days, that the server's daily counts began later than it does (from the answer to `_earliest_statement`)."""
    if win.kind != "days":
        return win.note
    earliest = _value(earliest_out)
    if not earliest:
        late = "Day-by-day counts haven't started here yet; all-time and monthly counts have every message."
    elif earliest > win.low:
        first = date(earliest // 10000, earliest // 100 % 100, earliest % 100)
        late = f"Day-by-day counts here start on {first:%B %d, %Y}, so earlier days aren't included."
    else:
        late = ""
    return " ".join(part for part in (win.note, late) if part)


def overall_statement(query: Query, win: Window) -> tuple[str, tuple[Any, ...]]:
    """The SQL of the overall ranking: (user_id, points, the points of everyone together), from the same rows a messages and a voice lookup read. The seconds past a member's last whole minute are taken off before they are divided, so no database rounds them."""
    halves, params = [], []
    for metric, columns in (("messages", "{0} AS messages, 0 AS seconds"), ("voice", "0 AS messages, {0} AS seconds")):
        table, column, where, values, _ = plan(replace(query, metric=metric, view="members"), win)
        halves.append(f"SELECT user_id, {columns.format(column)} FROM `{table}` WHERE {' AND '.join(where)}")
        params += values
    each = f"SELECT user_id, SUM(messages) + (SUM(seconds) - SUM(seconds) % 60) / 60 AS points FROM ({' UNION ALL '.join(halves)}) AS counted GROUP BY user_id"
    return (
        f"SELECT user_id, points, SUM(points) OVER () FROM ({each}) AS members WHERE points > 0 ORDER BY points DESC, user_id DESC LIMIT {RANK_LIMIT}",
        tuple(params),
    )


async def overall(db: Any, query: Query) -> Result:
    """The overall ranking of members for a lookup's channels and time frame: messages plus whole minutes in voice. The database adds the two up for everyone before it ranks them, so each member's points agree with their two numbers, and `total` with everyone's points."""
    query = replace(query, metric=OVERALL, view="members")
    win = window(query.timeframe, query.utc_offset, start=query.start, end=query.end)
    outcomes, history, note = await _read(db, query, win, [overall_statement(query, win)])
    return _result(query, win, outcomes, note=note, history=history)


async def _read_global(db: Any, metric: str, cache_key: str, epoch: int) -> tuple[int, int]:
    await db.ensure_connected()
    await db.flush_activity()
    async with db.db_session:
        (outcome,) = await db.db.run_many([global_statement(metric)])
    row = outcome.rows[0] if outcome.rows else (0, 0)
    servers, total = int(row[0] or 0), int(row[1] or 0)
    if epoch == _global_epoch:
        _global_kept[cache_key] = (time.monotonic(), servers, total)
        _global_kept.move_to_end(cache_key)
        while len(_global_kept) > MAX_GLOBAL_KEPT:
            _global_kept.popitem(last=False)
    return servers, total


async def _global_numbers(db: Any, query: Query) -> tuple[int, int]:
    """(sharing servers, their total) for a global lookup. Each reads a whole table, so the answer is kept for GLOBAL_SECONDS, and everyone who asks for the same one while it is read shares that read (one that began before the numbers were last forgotten isn't joined). While the database can't be reached, the last answer is given instead, however old, unless it was forgotten meanwhile."""
    # Only A to Z are folded: the database's LOWER() leaves letters like ß alone where casefold() makes it ss, so a wider fold would give one keyword another's cached count.
    cache_key = KEYWORD_PREFIX + query.keyword.translate(_ASCII_LOWER) if query.keyword is not None else query.metric
    kept, epoch, outage = _global_kept.get(cache_key), _global_epoch, resilience.tracker("database")
    if kept is not None and (time.monotonic() - kept[0] < GLOBAL_SECONDS or outage.offline):
        _global_kept.move_to_end(cache_key)
        return kept[1], kept[2]
    flight = _global_reads.get(cache_key)
    if flight is None or flight[0] != epoch:
        task = asyncio.ensure_future(_read_global(db, query.metric, cache_key, epoch))
        flight = _global_reads[cache_key] = (epoch, task)

        def done(finished: asyncio.Future[Any], flight: tuple[int, asyncio.Future[Any]] = flight) -> None:
            if _global_reads.get(cache_key) is flight:
                del _global_reads[cache_key]
            # Fetched here so an error that every caller stopped waiting for isn't reported as never retrieved.
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(done)
    try:
        # Shielded, so one caller that is cancelled doesn't end the read for the others.
        return await asyncio.shield(flight[1])
    except Exception as error:
        if kept is None or epoch != _global_epoch or not resilience.is_transient_error(error):
            raise
        outage.record_failure(error, "a global count")
        return kept[1], kept[2]


async def _run_global(db: Any, query: Query, win: Window) -> Result:
    result = Result(replace(query, view="total", channel_ids=(), user_id=None), Window("all"))
    if query.metric in ALL_TIME_ONLY:
        result.refused = f"{metric_label(query.metric).capitalize()} are only counted within each server, so there is no number across all of them."
        return result
    notes = []
    if win.kind != "all" or query.channel_ids or query.user_id is not None or query.view != "total":
        notes.append(
            "Global numbers are all-time totals for every server, so the time frame, channel, member and ranking were left out."
        )
    servers, total = await _global_numbers(db, query)
    result.servers = servers
    what = "this keyword" if query.keyword is not None else metric_label(query.metric).lower()
    if query.metric not in PUBLIC_TOTALS and servers < GLOBAL_MIN_SERVERS:
        result.refused = f"Fewer than {GLOBAL_MIN_SERVERS} servers that share their numbers have counted {what}, so the global count stays private."
    elif query.metric not in PUBLIC_TOTALS and servers < GLOBAL_EXACT_SERVERS:
        result.total = rounded(total // 3600) * 3600 if query.metric == "voice" else rounded(total)
        result.about = True
        notes.append(f"Rounded, because fewer than {GLOBAL_EXACT_SERVERS} servers have counted {what}.")
    else:
        result.total = total
    result.note = " ".join(notes)
    return result


def cut_note(ranked: Sequence[Any]) -> str:
    """What to say under a ranking of members as it was read, when it may go on past the RANK_LIMIT that are read."""
    return f"Only the first {RANK_LIMIT:,} members are ranked." if len(ranked) >= RANK_LIMIT else ""


def still_here(guild: Any, ranked: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """A ranking of members without the ones who left the server."""
    return [(user_id, count) for user_id, count in ranked if guild.get_member(user_id) is not None]


def own_place(ranked: Iterable[tuple[int, int]], user_id: int, page: Iterable[tuple[int, int]]) -> str:
    """Where `user_id` is in a ranking, to say under a page that doesn't list them, or "" when it does or they aren't ranked. It names them, because everybody in the channel may read it."""
    if any(listed == user_id for listed, _ in page):
        return ""
    for rank, (listed, _) in enumerate(ranked, start=1):
        if listed == user_id:
            return f"<@{user_id}> is number {rank:,}."
    return ""


def turned_off(metric: str, settings: GuildRules) -> str:
    """What to say on an empty leaderboard whose metric the server doesn't count, or "" when it does. Swears belong to the swear jar, which has its own settings."""
    messages, voice = settings.track_messages, settings.track_voice
    counted = {
        "words": settings.track_words,
        "messages": messages,
        "attachments": settings.track_files or settings.track_stickers or settings.track_links,
        "emojis": settings.track_unicode_emojis or settings.track_custom_emojis,
        "voice": voice,
        OVERALL: messages or voice,
        "keywords": settings.track_keywords,
    }
    if counted.get(metric, True):
        return ""
    what = "messages and voice time" if metric == OVERALL else METRIC_LABELS.get(metric, metric).lower()
    return f"Counting {what} is turned off in `/settings`."


async def keywords_paused(db: Any, guild_id: int, settings: GuildRules) -> str:
    """Why none of a server's keywords is counted right now, as the end of a sentence, or "" when they are."""
    if not await db.has_tracking_enabled(guild_id):
        return "tracking is off in this server"
    return "" if settings.track_keywords else "keywords are turned off in this server"


def all_folded(keywords: Iterable[str]) -> set[str]:
    """The keywords on a server's list, `folded` to ask whether one is on it in any spelling. A keyword taken off the list keeps its counts, so every answer and page asks this before it names one."""
    return {folded(keyword) for keyword in keywords}


class KeywordRanking(NamedTuple):
    """One keyword's ranking: its first KEYWORD_RANK_LIMIT members as (user_id, count), biggest first, and how many members it has in all."""

    keyword: str
    rows: list[tuple[int, int]]
    members: int


class KeywordBoard(NamedTuple):
    """The rankings of a server's keywords, what to say about the time frame they cover, and the months of the channel that was asked about beside them (`history_of`)."""

    rankings: list[KeywordRanking]
    note: str
    history: Sequence[tuple[int, ...]] = ()


async def keyword_leaders(
    db: Any,
    guild_id: int,
    channel_ids: Sequence[int],
    win: Window,
    user_id: int | None = None,
    history_of: int | None = None,
) -> KeywordBoard:
    """The ranking of every keyword on the server's list that has a count, sorted by keyword, for the leaderboards' keyword tab over any channels and time frame (or with only one member, for the Keyword Counts menu). A keyword taken off the list keeps its counts but isn't ranked. `history_of` is a channel whose months are read in the same round trip."""
    table = {"days": "daily_keywords", "months": "monthly_user_keywords"}.get(
        win.kind, "keyword_channel" if channel_ids else "keyword_user"
    )
    where, params = ["guild_id = ?"], [guild_id]
    if win.kind == "days":
        where.append("day BETWEEN ? AND ?")
        params += [win.low, win.high]
    elif win.kind == "months":
        clause, values = months_clause(win)
        where.append(clause)
        params += values
    if channel_ids:
        where.append(f"channel_id IN ({', '.join('?' * len(channel_ids))})")
        params += list(channel_ids)
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)
    each = f"SELECT keyword, user_id, SUM(count) AS amount FROM `{table}` WHERE {' AND '.join(where)} GROUP BY keyword, user_id"
    placed = f"SELECT keyword, user_id, amount, ROW_NUMBER() OVER (PARTITION BY keyword ORDER BY amount DESC, user_id DESC) AS place, COUNT(*) OVER (PARTITION BY keyword) AS members FROM ({each}) AS counted WHERE amount > 0"
    beside = [channel_months_statement(guild_id, history_of)] if history_of is not None else []
    await db.ensure_connected()
    await db.flush_activity()
    async with db.db_session:
        outcomes = await db.db.run_many(
            [
                (
                    f"SELECT keyword, user_id, amount, members FROM ({placed}) AS placed WHERE place <= {KEYWORD_RANK_LIMIT} ORDER BY keyword, place",
                    tuple(params),
                ),
                *beside,
                *_earliest_statement(guild_id, win, True),
            ]
        )
    listed = all_folded(await db.get_keywords(guild_id))
    rankings: dict[str, KeywordRanking] = {}
    for keyword, user_id, amount, members in outcomes[0].rows:
        if folded(keyword) in listed:
            ranking = rankings.setdefault(keyword, KeywordRanking(keyword, [], int(members)))
            ranking.rows.append((int(user_id), int(amount)))
    history = channel_months(outcomes[1].rows) if beside else ()
    return KeywordBoard(list(rankings.values()), _window_note(win, outcomes[-1]), history)


def picked_channel(channel: Any) -> tuple[int | None, str]:
    """The ID to look up for the channel or category a command was given (None for none), and what to say about it on the answer. A thread stands for its channel. It is asked of the thread itself, because the server's list doesn't hold an archived one, and an ID alone would then be taken for a channel's."""
    if isinstance(channel, discord.Thread):
        return channel.parent_id, THREAD_NOTE
    return (channel.id if channel is not None else None), ""


def expand_channels(
    guild: Any, channel_id: int | None, *, escape: Callable[[str], str] = safe_name, viewer: Any = None
) -> tuple[tuple[int, ...], str]:
    """Returns (the channel ids a lookup reads, a label) for a channel or a category (every channel in it, or only the ones `viewer` can see when one is given: a member, or the @everyone role for an answer everybody reads), or ((), 'the whole server') for none. A thread's counts are kept under its channel, so it stands for that channel. The label is for a Discord message, with a category's name escaped by `escape`; the website passes `str`, since its templates do their own escaping. The label of a category WordCounter can't see says so, since its name here is one Discord made up."""
    if channel_id is None:
        return (), "the whole server"
    channel = guild.get_channel_or_thread(channel_id)
    if isinstance(channel, discord.Thread):
        channel_id = channel.parent_id
        channel = guild.get_channel(channel_id)
    children = getattr(channel, "channels", None)
    if children is not None:
        hidden = is_obfuscated_channel(channel)
        label = "a category WordCounter can't see" if hidden else f"the {escape(channel.name)} category"
        if viewer is not None:
            children = [child for child in children if member_can_see(viewer, child)]
        # With no channel left the category's own ID stands in: nothing is counted under it, while no ID at all would read the whole server.
        return tuple(child.id for child in children) or (channel_id,), label
    return (channel_id,), f"<#{channel_id}>"


def public_channels(guild: Any) -> tuple[int, ...]:
    """The channels everybody in the server can see, for an answer that anyone may see. With none, an ID nothing is counted under stands in, while no ID at all would read the whole server."""
    return (
        tuple(
            channel.id
            for channel in guild.channels
            if not isinstance(channel, discord.CategoryChannel) and member_can_see(guild.default_role, channel)
        )
        or NO_CHANNEL
    )


def leaves_out(channel: Any, viewer: Any) -> bool:
    """Whether `channel` is a category with channels `viewer` can't see, which `expand_channels` leaves out for them."""
    return any(not member_can_see(viewer, child) for child in getattr(channel, "channels", ()))


def can_ask_about(member: Any, channel: Any) -> bool:
    """Whether `member` may look up `channel`: one they can see, or a category they can see a channel of. A thread is asked about as its channel, whose counts it shares. Discord offers people only what they can see, but its commands take the ID of any channel."""
    channel = getattr(channel, "parent", None) or channel
    return member_can_see(member, channel) or any(
        member_can_see(member, child) for child in getattr(channel, "channels", ())
    )


def _who_sees(channel: Any) -> dict[int, bool]:
    """What a channel's own permissions say about seeing it, by role and member. Two channels with the same are seen by the same people."""
    return {
        target.id: allowed.view_channel
        for target, allowed in channel.overwrites.items()
        if allowed.view_channel is not None
    }


def open_to_readers(guild: Any, channel: Any, posted_in: Any) -> bool:
    """Whether an answer about `channel` may be read by everybody in `posted_in`: everyone in the server can ask about it, it is the channel the answer is in, or both have the same permissions. A thread is taken as its channel."""
    if can_ask_about(guild.default_role, channel):
        return True
    channel, posted_in = getattr(channel, "parent", None) or channel, getattr(posted_in, "parent", None) or posted_in
    if getattr(channel, "channels", None) is not None or posted_in is None or is_hidden(posted_in):
        return False
    return channel.id == posted_in.id or _who_sees(channel) == _who_sees(posted_in)


async def answer_privately(
    bot: Any, interaction: discord.Interaction, private: bool | None, channel: Any, rules: ServerRules | None = None
) -> tuple[bool, str]:
    """`reply_privately` for an answer about `channel` (None for the whole server): one that not everybody who would read it can see is only answered about privately, whatever the person or the server chose."""
    hidden, why = await reply_privately(bot, interaction, private, rules)
    if hidden or channel is None or open_to_readers(interaction.guild, channel, interaction.channel):
        return hidden, why
    return True, KEPT_PRIVATE


class SeenAtEachPress:
    """For an answer with buttons that names channels or counts in them, listed before the view's own base class (an AuthorOnlyView): it goes by what its readers can see at each press, not by what they could when it was sent, because the member and the server a view was made with never change. A public answer about a channel that was closed to some of its readers since isn't changed any more.

    `viewer` is the member who alone sees the answer, or None when everybody can, and `picked_id` the channel or category that was asked about, or None for the whole server.
    """

    guild: discord.Guild
    viewer: discord.Member | None = None
    picked_id: int | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        self.guild = interaction.guild or self.guild
        if self.viewer is not None:
            self.viewer = interaction.user
        channel = self.guild.get_channel_or_thread(self.picked_id) if self.picked_id is not None else None
        if channel is not None and not can_ask_about(interaction.user, channel):
            await send_ephemeral(interaction, error_view(CANT_ASK))
            return False
        if (
            channel is not None
            and self.viewer is None
            and not open_to_readers(self.guild, channel, interaction.channel)
        ):
            await send_ephemeral(interaction, error_view(CLOSED_SINCE))
            return False
        return True

    def channels_now(self, channel_ids: tuple[int, ...]) -> tuple[tuple[int, ...], str]:
        """What to read for the picked channel or category: (the channel ids, a note when a category has channels the readers can't see). Only a category's channels depend on who reads, so for anything else, and for a category deleted since, `channel_ids` come back as they are."""
        channel = self.guild.get_channel(self.picked_id) if self.picked_id is not None else None
        if getattr(channel, "channels", None) is None:
            return channel_ids, ""
        readers = self.viewer or self.guild.default_role
        note = ""
        if leaves_out(channel, readers):
            note = LEFT_OUT_PRIVATE if self.viewer else LEFT_OUT_PUBLIC
        return expand_channels(self.guild, channel.id, viewer=readers)[0], note
