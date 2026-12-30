"""Count lookups: one metric or keyword, in any channels or the whole server (or across servers), for one member or everyone, over any time frame, as a total, a ranking of members or a ranking of channels.

Shared by `/count`, the context menus and the website, so a lookup gives the same number everywhere. The time frame decides the table: all time reads the running totals, a window inside the last DAILY_KEEP_DAYS reads the daily tables, and longer windows read the monthly tables (whole months). Global lookups add up every server that shares its numbers (the `contribute_global` setting) and answer for a keyword only once at least GLOBAL_MIN_SERVERS count it, so a word one server tracks never shows that server's numbers, and only roughly until GLOBAL_EXACT_SERVERS do.
"""

from __future__ import annotations
import asyncio
import calendar
from collections import OrderedDict
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, UTC
from typing import Any
from collections.abc import Callable, Iterable, Sequence

import discord
from cogs.utils import resilience
from cogs.utils.components import member_can_see, safe_name
from cogs.utils.discord_shims import is_obfuscated_channel
from cogs.utils.rules import TIMEFRAMES, folded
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
# Under a line that adds up the channels a list doesn't name: for an answer everybody can read, and for one only the person who asked sees.
OTHERS_PUBLIC = "Deleted channels and ones not everyone in this server can see."
OTHERS_PRIVATE = "Deleted channels and ones you can't see."
# On the answer for a category that `expand_channels` left channels out of.
LEFT_OUT_PUBLIC = "Channels in this category that not everyone in this server can see aren't counted here. Set `private` to count the ones you can see."
LEFT_OUT_PRIVATE = "Channels in this category that you or WordCounter can't see aren't counted here."
CANT_ASK = "You or WordCounter can't see that channel, so nothing was looked up. Pick another one."
# A metric is a key of METRICS, or this prefix and a keyword.
KEYWORD_PREFIX = "kw:"
VIEWS = {"total": "Total", "members": "Top members", "channels": "Top channels"}
SCOPES = {"server": "This server", "global": "Every server"}
# How many days of daily counts a lookup may read (database.DAILY_KEEP_DAYS keeps a day more for servers behind UTC).
DAILY_DAYS = 120
GLOBAL_MIN_SERVERS = 5
# A keyword's global count is rounded until this many servers count it. Somebody with a few servers of their own can fill up the least number and take their own counts off the total, and an exact one would leave them the count of a single server.
GLOBAL_EXACT_SERVERS = 20
# A rounded count under this is only said to be under it.
ROUNDED_FROM = 100
GLOBAL_SECONDS = 600.0
# The most global metric/keyword results kept in memory at once, oldest evicted first so arbitrary keyword lookups can't grow the cache without bound.
MAX_GLOBAL_KEPT = 1000
# The most members or channels a ranking holds.
RANK_LIMIT = 1000
_global_kept: OrderedDict[str, tuple[float, int, int]] = OrderedDict()
# How many times they were forgotten, so a read that began before one doesn't bring its number back.
_global_epoch = 0
# The global reads going on now, by the key they are kept under, each with the epoch it began in.
_global_reads: dict[str, tuple[int, asyncio.Future[tuple[int, int]]]] = {}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class Window:
    """Which rows a time frame reads: `kind` is all, days (low and high are YYYYMMDD) or months (YYYYMM), with a label for people and a note when the window had to be changed (rounded to whole months)."""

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

    def figure(self) -> str:
        """The total as people read it: "1,204", or "about 1,000" and "under 100" for a rounded one."""
        if not self.about:
            return number(self.query.metric, self.total)
        return f"about {self.total:,}" if self.total else f"under {ROUNDED_FROM}"


def metric_label(metric: str) -> str:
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
    """The rows a time frame reads, as of `now` in the server's time zone. A custom window (start and end) inside the last DAILY_DAYS reads days; one reaching further back is widened to whole months, since older counts are kept per month, and says so. Raises ValueError for a start in the future or an end before its start."""
    local = (now or datetime.now(UTC)) + timedelta(minutes=utc_offset)
    today = local.date()

    def day(value: date) -> int:
        return value.year * 10000 + value.month * 100 + value.day

    if start or end:
        if start is not None and start > today:
            raise ValueError(f"The start date, {start:%b %d, %Y}, is in the future.")
        start, end = start or date(2015, 1, 1), min(end or today, today)
        if end < start:
            raise ValueError("The end date is before the start date.")
        label = f"{start:%b %d, %Y} – {end:%b %d, %Y}"
        if start >= today - timedelta(days=DAILY_DAYS - 1):
            return Window("days", day(start), day(end), label)
        widened = f"{calendar.month_abbr[start.month]} {start.year} – {calendar.month_abbr[end.month]} {end.year}"
        return Window(
            "months",
            start.year * 100 + start.month,
            end.year * 100 + end.month,
            widened,
            f"Counts older than {DAILY_DAYS} days are kept per month, so this covers whole months: {widened}.",
        )
    if timeframe == "today":
        return Window("days", day(today), day(today), "Today")
    if timeframe in ("7d", "30d"):
        days = 7 if timeframe == "7d" else 30
        return Window("days", day(today - timedelta(days=days - 1)), day(today), TIMEFRAMES[timeframe])
    if timeframe == "month":
        return Window(
            "months",
            today.year * 100 + today.month,
            today.year * 100 + today.month,
            f"{calendar.month_name[today.month]} {today.year}",
        )
    if timeframe == "last_month":
        year, month = _months_back(today.year, today.month, 1)
        return Window("months", year * 100 + month, year * 100 + month, f"{calendar.month_name[month]} {year}")
    if timeframe == "year":
        return Window("months", today.year * 100 + 1, today.year * 100 + 12, str(today.year))
    return Window("all")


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
    await db.ensure_connected()
    await db.flush_activity()
    sql = statements(query, win)
    earliest_sql = None
    if win.kind == "days":
        earliest_table = "daily_keywords" if query.keyword is not None else "daily_counts"
        earliest_sql = (f"SELECT MIN(day) FROM {earliest_table} WHERE guild_id = ?", (query.guild_id,))
    async with db.db_session:
        outcomes = await db.db.run_many(sql + ([earliest_sql] if earliest_sql else []))
    result = Result(query, win, total=_value(outcomes[0]), note=win.note)
    if query.view in ("members", "channels"):
        result.rows = [(int(key), int(amount)) for key, amount in outcomes[1].rows]
    if earliest_sql:
        earliest = _value(outcomes[-1])
        if earliest and earliest > win.low:
            first = date(earliest // 10000, earliest // 100 % 100, earliest % 100)
            result.note = (
                result.note + " " if result.note else ""
            ) + f"Day-by-day counts here start on {first:%B %d, %Y}, so earlier days aren't included."
        elif not earliest:
            result.note = (
                result.note + " " if result.note else ""
            ) + "Day-by-day counts haven't started here yet; all-time and monthly counts have every message."
    return result


def overall_points(messages: int, voice_seconds: int) -> int:
    return messages + voice_seconds // 60


async def overall(db: Any, query: Query) -> Result:
    """The overall ranking of members for a lookup's channels and time frame: messages plus whole minutes in voice (`overall_points`). It reads the messages and voice rankings the same way /count does and adds them up, so each member's points agree with their two numbers; each ranking holds RANK_LIMIT members at most, so a member beyond that in both isn't ranked."""
    messages = await run(db, replace(query, metric="messages", view="members"))
    voice = await run(db, replace(query, metric="voice", view="members"))
    points: dict[int, int] = {}
    for user_id, count in messages.rows:
        points[user_id] = points.get(user_id, 0) + count
    for user_id, seconds in voice.rows:
        points[user_id] = points.get(user_id, 0) + seconds // 60
    result = Result(replace(query, metric=OVERALL, view="members"), messages.window, note=messages.note or voice.note)
    result.rows = sorted(
        ((user, total) for user, total in points.items() if total > 0), key=lambda row: (row[1], row[0]), reverse=True
    )[:RANK_LIMIT]
    result.total = overall_points(messages.total, voice.total)
    return result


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
    if query.keyword is not None and servers < GLOBAL_MIN_SERVERS:
        result.refused = f"Fewer than {GLOBAL_MIN_SERVERS} servers that share their numbers count this keyword, so its global count stays private."
    elif query.keyword is not None and servers < GLOBAL_EXACT_SERVERS:
        result.total, result.about = rounded(total), True
        notes.append(f"Rounded, because fewer than {GLOBAL_EXACT_SERVERS} servers count this keyword.")
    else:
        result.total = total
    result.note = " ".join(notes)
    return result


def all_folded(keywords: Iterable[str]) -> set[str]:
    """The keywords on a server's list, `folded` to ask whether one is on it in any spelling. A keyword taken off the list keeps its counts, so every answer and page asks this before it names one."""
    return {folded(keyword) for keyword in keywords}


async def keyword_leaders(
    db: Any, guild_id: int, channel_ids: Sequence[int], win: Window, user_id: int | None = None
) -> list[tuple[str, list[tuple[int, int]]]]:
    """Every counted keyword's members, also of keywords taken off the server's list since, biggest first, for the leaderboard's keyword tab over any channels and time frame (or for one member, for the Keyword Counts menu): [(keyword, [(user_id, count)])] sorted by keyword."""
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
    await db.ensure_connected()
    await db.flush_activity()
    async with db.db_session:
        (outcome,) = await db.db.run_many(
            [
                (
                    f"SELECT keyword, user_id, SUM(count) FROM `{table}` WHERE {' AND '.join(where)} GROUP BY keyword, user_id",
                    tuple(params),
                )
            ]
        )
    per_keyword: dict[str, dict[int, int]] = {}
    for keyword, user_id, amount in outcome.rows:
        if amount and int(amount) > 0:
            per_keyword.setdefault(keyword, {})[int(user_id)] = int(amount)
    return [
        (keyword, sorted(users.items(), key=lambda item: (item[1], item[0]), reverse=True))
        for keyword, users in sorted(per_keyword.items())
    ]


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


def leaves_out(channel: Any, viewer: Any) -> bool:
    """Whether `channel` is a category with channels `viewer` can't see, which `expand_channels` leaves out for them."""
    return any(not member_can_see(viewer, child) for child in getattr(channel, "channels", ()))


def can_ask_about(member: Any, channel: Any) -> bool:
    """Whether `member` may look up `channel`: one they can see, or a category they can see a channel of. A thread is asked about as its channel, whose counts it shares. Discord offers people only what they can see, but its commands take the ID of any channel."""
    channel = getattr(channel, "parent", None) or channel
    return member_can_see(member, channel) or any(
        member_can_see(member, child) for child in getattr(channel, "channels", ())
    )
