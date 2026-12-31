"""The analytics pages: a server's at /dashboard/<server>/analytics, for anyone with Manage Server in it, and WordCounter's own at /dashboard/owner/analytics, for the bot's owner alone.

Both show daily totals for the last 7, 30 or 90 days. A server's page names channels, keywords and commands, never a member, and shows only what the server counts now: a metric that is turned off, a channel that isn't counted, and the messages of members and roles the server leaves out are not on it, even when they were counted earlier. Nor is anything from a channel that the manager who opened it, or WordCounter, can't see: Manage Server doesn't show someone every channel. The owner's page adds every server together and names none of them.

The charts are SVG drawn in templates/_analytics.html with no script, so these pages keep the site's strictest policy (script-src 'none'); each chart's numbers are in a table under it. `dashboard_guard` (web/dashboard.py) checks every request for both pages before anything here runs.

A page reads its parts together, in one round trip on one connection, and answers 503 "try again" when the database isn't answering or its main part (the daily counts, or the bot's totals) can't be read. When only another part is refused, that part says so and the rest still shows (`read_parts`).

`count_answers`, the middleware that counts how the website answers, is here too. It keeps the part of the site and the kind of status, never the address, the visitor or their IP address.
"""

from __future__ import annotations
import asyncio
import logging
import math
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, UTC
from typing import Any

import discord
from aiohttp import web
from discord.ext import tasks

from cogs.utils import people, resilience
from cogs.utils.analytics_store import (
    COMMAND,
    GUILD_JOIN,
    GUILD_LEAVE,
    HOURS_PEOPLE,
    WEB,
    Read,
    activity_read,
    adoption_read,
    commands_read,
    global_read,
    hours_read,
    keywords_read,
    tables_read,
    totals_read,
)
from cogs.utils.components import author_of, place_of
from cogs.utils.mysql import DatabaseError
from cogs.utils.rules import Author, GuildRules, Place, ServerRules, format_utc_offset
from cogs.utils.server_settings import TRACKABLE_CHANNEL_TYPES
from cogs.utils.voice_time import duration
from web.core import SECURITY_HEADERS, TryAgain, render
from web.dashboard import (
    OWNER_PAGE,
    channel_label,
    guild_context,
    is_unseen,
    manager_access,
    wrong_method_on_a_server,
)
from web.health import connected
from web.pages import STARTING

routes = web.RouteTableDef()
log = logging.getLogger(__name__)

PERIODS = (7, 30, 90)
DEFAULT_DAYS = 30
# How many rows a ranked list shows.
TOP = 10
# What a failed read raises: the database's own errors, and a connection that is refused, lost or too slow.
READ_ERRORS = (DatabaseError, OSError, TimeoutError)
# A read that fails for a reason other than an outage is logged at most this often, however often the pages are opened; outages are counted on the database's tracker, which logs one line for each.
FAILURE_LOG_SECONDS = 600.0
# How long a server page waits for Discord to send a member list that isn't complete.
MEMBER_LIST_SECONDS = 10.0
DATABASE_DOWN = (
    "WordCounter's database didn't answer, so these numbers can't be read right now. Refresh the page in a moment."
)
MEMBERS_UNKNOWN = "WordCounter couldn't get this server's member list from Discord, so it can't tell whose messages to leave out. Refresh the page in a moment."

# How long the owner's page keeps the reads that go through whole tables. The daily totals move with every message, and what servers use and how big the tables are hardly do.
OWNER_KEPT_SECONDS = {"totals": 60.0, "adoption": 300.0, "tables": 300.0}
_failure_logged: dict[str, float] = {}
# How long an answer to "send this server's member list" is used. People who have left never come with it, so without this every view of a page that counts one would ask Discord again.
MEMBER_LIST_AGAIN_SECONDS = 300.0
# Server -> the server object its list was asked for, and the request. An entry goes when the request fails or MEMBER_LIST_AGAIN_SECONDS have passed.
_member_lists: dict[int, tuple[discord.Guild, asyncio.Task[None]]] = {}


def period(value: str | None) -> int:
    """The time frame in `?days=`: 7, 30 or 90, and DEFAULT_DAYS for anything else. Only a short run of plain digits reaches int(), which refuses characters like a superscript two and very long numbers."""
    text = value or ""
    if len(text) <= 3 and text.isascii() and text.isdigit() and int(text) in PERIODS:
        return int(text)
    return DEFAULT_DAYS


def days_back(days: int, utc_offset: int = 0) -> list[date]:
    """The last `days` days, oldest first, ending today in a time zone `utc_offset` minutes from UTC."""
    today = (discord.utils.utcnow() + timedelta(minutes=utc_offset)).date()
    return [today - timedelta(days=back) for back in range(days - 1, -1, -1)]


def number(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


def day_label(day: date) -> str:
    return f"{day.day} {day:%b}"


def _count(value: int) -> str:
    return f"{value:,}"


def chart(
    labels: Sequence[str],
    series: Sequence[tuple[str, Sequence[int]]],
    text: Callable[[int], str] = _count,
    mirrored: bool = False,
) -> dict[str, Any]:
    """Everything the column chart in _analytics.html draws: one column per label, 4 units wide in a drawing 100 units high that stretches to the page, whose bars stand on a line half a unit thick. Two series need `mirrored`: the second hangs below the line on the same scale, and each side gets the height its biggest count needs. A value that isn't a finite number counts as 0."""
    if len(series) > 1 and not mirrored:
        raise ValueError("bars of two series would hide each other, so the second has to hang below the line")
    series = [(name, [value if math.isfinite(value) else 0 for value in values]) for name, values in series]
    most = [max((value for value in values if value > 0), default=0) for _, values in series]
    total = sum(most)
    # The bars get 92 units. The rest is the line and some air, where a bar too small for the scale fits too.
    line = round(4.0 + most[0] / total * 92.0, 2) if mirrored and total else 99.5
    columns = []
    for index, label in enumerate(labels):
        bars = []
        for place, (_, values) in enumerate(series):
            if values[index] > 0:
                # A count too small to see beside the biggest still gets a sliver.
                height = max(round(values[index] / total * 92.0, 2), 1.0)
                bars.append(
                    {"slot": place + 1, "y": line + 0.5 if place else round(max(0.0, line - height), 2), "h": height}
                )
        columns.append(
            {
                "x": index * 4,
                "label": label,
                "bars": bars,
                "texts": [text(values[index]) for _, values in series],
                "title": f"{label}: " + ", ".join(f"{text(values[index])} {name.lower()}" for name, values in series),
            }
        )
    return {
        "empty": not total,
        "top": text(most[0]),
        "bottom": text(most[1]) if mirrored else None,
        "width": max(1, len(labels) * 4),
        "line": line,
        "names": [name for name, _ in series],
        "columns": columns,
        # The first, the middle and the last, each once.
        "ticks": list(dict.fromkeys([labels[0], labels[len(labels) // 2], labels[-1]])) if labels else [],
    }


def share(value: int, of: int) -> float:
    """How wide a bar for `value` out of `of` is, in percent: nothing for none, and otherwise at least enough to see."""
    return min(100.0, max(1.0, round(value / of * 100, 1))) if value > 0 and of > 0 else 0


def ranking(totals: Mapping[str, int] | Iterable[tuple[str, int]], text: Callable[[int], str] = _count) -> list[dict]:
    """The TOP biggest, with each bar's width as a percentage of the first's."""
    rows = totals.items() if isinstance(totals, Mapping) else totals
    found = sorted(((name, value) for name, value in rows if value > 0), key=lambda row: (-row[1], row[0]))[:TOP]
    return [{"name": name, "value": text(value), "width": share(value, found[0][1])} for name, value in found]


def note_failure(error: BaseException, what: str) -> None:
    """Logs a failed read without filling the log: an outage is counted on the database's tracker, and anything else is logged at most once in FAILURE_LOG_SECONDS for each kind of read. A database that isn't open yet, or not any more, is the bot starting or stopping and no fault."""
    if isinstance(error, resilience.DatabaseUnavailable):
        return
    if resilience.is_transient_error(error):
        resilience.tracker("database").record_failure(error, what)
        return
    now = time.monotonic()
    if now - _failure_logged.get(what, float("-inf")) >= FAILURE_LOG_SECONDS:
        _failure_logged[what] = now
        log.warning("The analytics pages couldn't read %s", what, exc_info=error)


async def needed(read: Awaitable[Any], what: str) -> Any:
    """A read the page can't do without: the database not answering becomes a 503 that says to try again."""
    try:
        return await read
    except READ_ERRORS as error:
        note_failure(error, what)
        # Exactly this one: DatabaseClosed, which comes of it, is the bot stopping.
        starting = type(error) is resilience.DatabaseUnavailable
        raise TryAgain(text=STARTING if starting else DATABASE_DOWN) from error


async def optional(read: Awaitable[Any], what: str) -> Any:
    """A read the page can do without: None when it fails, which the page shows as "can't be read right now"."""
    try:
        return await read
    except READ_ERRORS as error:
        note_failure(error, what)
        return None


async def read_parts(db: Any, parts: Mapping[str, tuple[Read, str]]) -> dict[str, Any]:
    """What each part of a page found, all of them read in one round trip on one connection. When the database refuses that (a table that is missing, say), each is read again on its own, one after the other, and one that fails then is None. A database that isn't answering isn't asked again: its error is raised."""
    try:
        return dict(zip(parts, await db.analytics_read(*(read for read, _ in parts.values())), strict=True))
    except READ_ERRORS as error:
        if resilience.is_transient_error(error) or isinstance(error, resilience.DatabaseUnavailable):
            raise
    found = {}
    for name, (read, what) in parts.items():
        answer = await optional(db.analytics_read(read), what)
        found[name] = None if answer is None else answer[0]
    return found


async def written_first(db: Any, parts: Mapping[str, tuple[Read, str]]) -> dict[str, Any]:
    """`read_parts` after the waiting counts are written, so what was counted a moment ago is in it."""
    await db.flush_activity()
    return await read_parts(db, parts)


async def owner_parts(db: Any, first: int, last: int, tomorrow: int, guild_ids: Sequence[int]) -> dict[str, Any]:
    """What the owner's page reads. Its three slow parts, which go through whole tables, are kept on the database object for OWNER_KEPT_SECONDS, and whoever asks during a read waits for it, so reloading the page doesn't read them again. `forget_global_totals` puts a new dict in `owner_kept`, so what a read under way finds isn't kept after a server's counts were deleted or it stopped sharing."""
    keys = {"totals": ("totals", first, last), "adoption": ("adoption",), "tables": ("tables",)}
    parts = {
        "counts": (global_read(first, last), "the bot's daily totals"),
        "totals": (totals_read(first, tomorrow), "every server's totals"),
        "adoption": (adoption_read(guild_ids), "what servers use"),
        "tables": (tables_read(), "the table sizes"),
    }
    async with db.owner_lock:
        kept = db.owner_kept
        now = time.monotonic()
        for key in [key for key, (until, _) in kept.items() if until <= now]:
            del kept[key]
        known = {name: kept[key][1] for name, key in keys.items() if key in kept}
        found = await written_first(db, {name: part for name, part in parts.items() if name not in known})
        for name, answer in found.items():
            if name in keys and answer is not None:
                kept[keys[name]] = (time.monotonic() + OWNER_KEPT_SECONDS[name], answer)
    return known | found


def page(request: web.Request, template: str, days: int, path: str, **context: Any) -> web.Response:
    response = render(
        request,
        template,
        "dashboard",
        days=days,
        longest=days == max(PERIODS),
        periods=[{"days": choice, "href": f"{path}?days={choice}", "active": choice == days} for choice in PERIODS],
        **context,
    )
    # These pages load no script, so they keep the strict policy instead of the one site_middleware gives a server's other pages.
    response.headers["Content-Security-Policy"] = SECURITY_HEADERS["Content-Security-Policy"]
    return response


async def ask_for_members(bot: Any, guild: discord.Guild) -> None:
    """Has Discord send a server's whole member list, at most once in MEMBER_LIST_AGAIN_SECONDS while it succeeds, and waits MEMBER_LIST_SECONDS for it. A view that gives up leaves the request running: discord.py notes a request before sending it, so one cancelled in between, or made without a connection, would keep everyone who asks for that list later (like /analyze_chat) waiting for an answer that never comes.

    An answer counts only for the server object it was asked for. After a reconnect that starts a new session discord.py makes every server again with an empty member list, and ends the requests it had under way with whatever part of the list had come."""

    async def whole_list() -> None:
        if not connected(bot):
            raise ConnectionError("there is no connection to Discord")
        # The members are in the server's own cache by now. Returned from here they would be held for as long as this request is.
        await guild.chunk()

    if guild.id in _member_lists and _member_lists[guild.id][0] is not guild:
        # Not cancelled, for the reason above: it ends by itself.
        del _member_lists[guild.id]
    if guild.id not in _member_lists:
        request = asyncio.ensure_future(whole_list())

        def forget() -> None:
            if _member_lists.get(guild.id, (None, None))[1] is request:
                del _member_lists[guild.id]

        def forget_failure(done: asyncio.Task[None]) -> None:
            if done.cancelled() or done.exception():
                forget()

        def ask_again() -> None:
            # Long sent by now, so stopping the wait is safe.
            request.cancel()
            forget()

        request.add_done_callback(forget_failure)
        asyncio.get_running_loop().call_later(MEMBER_LIST_AGAIN_SECONDS, ask_again)
        _member_lists[guild.id] = guild, request
    await asyncio.wait_for(asyncio.shield(_member_lists[guild.id][1]), MEMBER_LIST_SECONDS)


async def left_out_members(
    bot: Any, guild: discord.Guild, rules: ServerRules, user_ids: Iterable[int]
) -> tuple[list[int], list[int]]:
    """Which of these members the server doesn't count now, and which of the others are bots. It doesn't count the ones it left out by name or by role, bots unless it counts them, and anyone banned from WordCounter. Roles and bots are known only from the member list, so when that isn't complete Discord is asked for it first, and if it doesn't come the page answers 503 instead of showing someone who was left out. Someone who has left the server is a bot only if the bot still knows their account; a webhook can't be told from them, which the page says."""
    user_ids = list(user_ids)
    settings = rules.settings
    by_list = (
        bool(settings.ignored_roles)
        or not settings.count_bots
        or (settings.track_keywords and any(r.people_mode != "everyone" for r in rules.keywords))
    )
    if by_list and not guild.chunked and any(guild.get_member(user_id) is None for user_id in user_ids):
        try:
            await ask_for_members(bot, guild)
        except (discord.DiscordException, *resilience.NETWORK_ERRORS) as error:
            log.warning("A server's member list couldn't be read for its analytics (%s)", type(error).__name__)
            raise TryAgain(text=MEMBERS_UNKNOWN) from error
        if bot.get_guild(guild.id) is not guild:
            # A new gateway session replaced the server while its list was coming, so what came may be a part of it. `guild.chunked` can't tell: it compares the list with Discord's own count, which can be off for good, and a page that waited for the two to match might never open.
            log.warning("A server was loaded again while its member list was coming, so its analytics weren't shown")
            raise TryAgain(text=MEMBERS_UNKNOWN)
    left_out, bots = [], []
    for user_id in user_ids:
        member = guild.get_member(user_id)
        known = member if member is not None else bot.get_user(user_id)
        author = author_of(known) if known is not None else Author(user_id)
        if (
            user_id in settings.ignored_users
            or user_id in bot.blacklisted
            or author.role_ids & settings.ignored_roles
            or (author.bot and not settings.count_bots)
        ):
            left_out.append(user_id)
        elif author.bot:
            bots.append(user_id)
    return sorted(left_out), sorted(bots)


def place_now(guild: discord.Guild, channel_id: int, watched: set[int], ignored: set[int]) -> Place:
    """Where a channel's counts come from, by the server's channel rules now. A deleted channel's category isn't known any more, so while the whole server is counted but for some channels or categories, it isn't tracked: it may have been in one of them."""
    place = place_of(guild, channel_id, watched, ignored)
    unsure = 1 in watched and ignored and guild.get_channel(channel_id) is None
    return replace(place, tracked=False) if unsure else place


def shown_place(
    guild: discord.Guild, channel_id: int, settings: GuildRules, watched: set[int], ignored: set[int]
) -> Place | None:
    """`place_now` for a channel's message counts, or None when the server doesn't count that kind of channel (its forums, or the chats of its voice channels). A deleted channel's kind isn't known any more, so it is None too while the server leaves either of those out."""
    channel = guild.get_channel(channel_id)
    if channel is None and not (settings.count_forums and settings.count_voice_chats):
        return None
    place = place_now(guild, channel_id, watched, ignored)
    kind = getattr(channel, "type", None)
    if kind in (discord.ChannelType.forum, discord.ChannelType.media) and not settings.count_forums:
        return None
    if kind in (discord.ChannelType.voice, discord.ChannelType.stage_voice) and not settings.count_voice_chats:
        return None
    return place


def metrics_on(settings: GuildRules) -> set[str]:
    """The daily_counts metrics the server counts now."""
    return {
        metric
        for metric, on in (
            ("messages", settings.track_messages),
            ("words", settings.track_words),
            ("attachments", settings.track_files or settings.track_stickers or settings.track_links),
            ("emojis", settings.track_unicode_emojis or settings.track_custom_emojis),
            ("voice", settings.track_voice),
        )
        if on
    }


def keyword_totals(
    guild: discord.Guild,
    rules: ServerRules,
    rows: Iterable[tuple[str, int, int | None, int]],
    place: Callable[[int], Place | None],
) -> dict[str, int]:
    """Adds up the keyword counts that each keyword's own rule counts now, by channel and, where the rule picks members or roles, by member."""
    totals: dict[str, int] = defaultdict(int)
    for keyword, channel_id, user_id, count in rows:
        rule = rules.keyword(keyword)
        where = place(channel_id)
        if rule is None or where is None or not where.server_on or not rule.in_scope(where):
            continue
        if rule.channel_mode == "exclude" and guild.get_channel(channel_id) is None:
            # It may have been in a category the keyword leaves out.
            continue
        if user_id is not None:
            member = guild.get_member(user_id)
            if not rule.counts_author(author_of(member) if member is not None else Author(user_id)):
                continue
        totals[keyword] += count
    return totals


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/analytics")
async def server_analytics(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    bot = request.app["bot"]
    db = bot.db
    days = period(request.query.get("days"))
    # In this order: reading the tracked channels brings the rules along, so asking for those next costs nothing.
    watched, ignored = await needed(db.get_guild_tracking_config(guild.id), "a server's tracked channels")
    rules = await needed(db.get_rules(guild.id), "a server's rules")
    settings = rules.settings
    dates = days_back(days, settings.utc_offset)
    first, last = number(dates[0]), number(dates[-1])
    on = metrics_on(settings)

    # With counting off the page shows only the commands, so nothing else is read.
    with_keywords = bool(watched and settings.track_keywords and rules.keywords)
    parts = {"commands": (commands_read(guild.id, first, last), "a server's command counts")}
    if watched:
        members = await needed(db.analytics_members(guild.id, first, last), "who a server's counts belong to")
        left_out, bots = await left_out_members(bot, guild, rules, members)
        parts["activity"] = (activity_read(guild.id, first, last, left_out), "a server's daily counts")
        if "messages" in on:
            parts["hours"] = (hours_read(guild.id, first, last, left_out, bots), "a server's hourly counts")
        if with_keywords:
            everyone = [rule.keyword for rule in rules.keywords if rule.people_mode == "everyone"]
            picky = [rule.keyword for rule in rules.keywords if rule.people_mode != "everyone"]
            read = keywords_read(guild.id, first, last, everyone, picky, left_out)
            parts["keywords"] = (read, "a server's keyword counts")
        found = await needed(read_parts(db, parts), "a server's daily counts")
        if found["activity"] is None:
            raise TryAgain(text=DATABASE_DOWN)
    else:
        found = await optional(written_first(db, parts), "a server's command counts") or {}
    commands = found.get("commands")

    sight: dict[int, bool] = {}
    places: dict[int, Place | None] = {}

    def in_sight(channel_id: int) -> bool:
        if channel_id not in sight:
            sight[channel_id] = not is_unseen(guild, channel_id, member)
        return sight[channel_id]

    def place(channel_id: int) -> Place | None:
        if channel_id not in places:
            seen = in_sight(channel_id)
            places[channel_id] = shown_place(guild, channel_id, settings, watched, ignored) if seen else None
        return places[channel_id]

    def counted(channel_id: int) -> bool:
        where = place(channel_id)
        return where is not None and where.tracked

    voice_places: dict[int, bool] = {}
    afk = guild.afk_channel.id if guild.afk_channel else None

    def heard(channel_id: int) -> bool:
        """Whether voice time counts in a channel. It has a switch of its own, so the channel's chat doesn't have to count, and it never does in the AFK channel."""
        if channel_id not in voice_places:
            voice_places[channel_id] = (
                channel_id != afk and in_sight(channel_id) and place_now(guild, channel_id, watched, ignored).tracked
            )
        return voice_places[channel_id]

    per_day: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    per_channel: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for day, channel_id, metric, count in found.get("activity") or ():
        if metric in on and (heard(channel_id) if metric == "voice" else counted(channel_id)):
            per_day[metric][day] += count
            per_channel[metric][channel_id] += count

    top_keywords = by_hour = None
    if found.get("keywords") is not None:
        top_keywords = keyword_totals(guild, rules, found["keywords"], place)
    if found.get("hours") is not None:
        by_hour = [0] * 24
        for channel_id, hour, count in found["hours"]:
            if counted(channel_id) and 0 <= hour < 24:
                by_hour[hour] += count

    labels = [day_label(day) for day in dates]

    def daily(metric: str, name: str, text: Callable[[int], str] = _count) -> dict[str, Any]:
        return chart(labels, [(name, [per_day[metric].get(number(day), 0) for day in dates])], text)

    def channels(metric: str, text: Callable[[int], str] = _count) -> list[dict]:
        # By channel and not by name, since channels can share one. The deleted ones, whose names are gone, share a row.
        rows = []
        deleted = 0
        for channel_id, count in per_channel[metric].items():
            if guild.get_channel(channel_id) is None:
                deleted += count
            else:
                rows.append((channel_label(guild, channel_id, member), count))
        return ranking([*rows, ("Deleted channels", deleted)], text)

    per_command: dict[str, int] = defaultdict(int)
    command_days: dict[int, int] = defaultdict(int)
    for day, name, count in commands or ():
        per_command[name] += count
        command_days[day] += count
    totals = {metric: sum(per_day[metric].values()) for metric in on}
    tiles = [
        (name, text(totals[metric]))
        for metric, name, text in (
            ("messages", "Messages", _count),
            ("words", "Words", _count),
            ("voice", "Voice time", duration),
            ("attachments", "Attachments", _count),
            ("emojis", "Emojis", _count),
        )
        if metric in on
    ]
    if with_keywords:
        tiles.append(("Keywords", "–" if top_keywords is None else _count(sum(top_keywords.values()))))
    tiles.append(("Commands", _count(sum(per_command.values())) if commands is not None else "–"))
    peak = max(range(24), key=by_hour.__getitem__) if by_hour and max(by_hour) > 0 else None
    return page(
        request,
        "server_analytics.html",
        days,
        f"/dashboard/{guild.id}/analytics",
        zone=format_utc_offset(settings.utc_offset),
        tracking=bool(watched),
        # Goes by the channels there are and not by what was counted in them, or the note would say that one of them is in use.
        some_unseen=any(
            channel.type in TRACKABLE_CHANNEL_TYPES and not in_sight(channel.id) for channel in guild.channels
        ),
        on=on,
        # Keywords that can't be read may have been said.
        nothing=not any(totals.values())
        and not (with_keywords and (top_keywords is None or any(top_keywords.values()))),
        tiles=tiles,
        messages_chart=daily("messages", "Messages"),
        words_chart=daily("words", "Words"),
        voice_chart=daily("voice", "Voice time", duration),
        attachments_chart=daily("attachments", "Attachments"),
        emojis_chart=daily("emojis", "Emojis"),
        top_channels=channels("messages" if "messages" in on else "words"),
        top_channels_by="messages" if "messages" in on else "words",
        voice_channels=channels("voice", duration),
        attachment_channels=channels("attachments"),
        emoji_channels=channels("emojis"),
        keywords_on=settings.track_keywords,
        has_keywords=bool(rules.keywords),
        top_keywords=None if top_keywords is None else ranking(top_keywords),
        hours_read=by_hour is not None,
        hours_people=HOURS_PEOPLE,
        hours_chart=chart([f"{hour:02d}:00" for hour in range(24)], [("Messages", by_hour or [0] * 24)]),
        peak=None if peak is None else f"{peak:02d}:00 and {(peak + 1) % 24:02d}:00",
        commands_read=commands is not None,
        commands_chart=chart(labels, [("Commands", [command_days.get(number(day), 0) for day in dates])]),
        top_commands=ranking(per_command),
        **guild_context(guild, True, "analytics"),
    )


# The owner's page: how each part of WordCounter is named, by the key analytics_store.ADOPTION counts it under.
ADOPTION_NAMES = {
    "tracking": "Counting turned on",
    "messages_on": "Counting messages",
    "messages_off": "Counting, with messages turned off",
    "keywords": "Keywords",
    "alerts": "Keyword alerts",
    "voice": "Voice time",
    "banner": "Server banner",
    "history": "Past messages counted (/analyze_chat)",
    "jar": "Swear jar",
}


# The kinds of status the owner's page has a column for.
ANSWER_KINDS = ("2xx", "3xx", "4xx", "5xx")


def loops_of(bot: Any) -> tuple[int, list[str]]:
    """How many of the cogs' background loops are running, and the names of the ones that aren't."""
    running, stopped = 0, []
    for name, cog in sorted(getattr(bot, "cogs", {}).items()):
        # `dir` and not `vars`, which leaves out what a cog inherits.
        for attribute in dir(type(cog)):
            if isinstance(getattr(type(cog), attribute, None), tasks.Loop):
                if getattr(cog, attribute).is_running():
                    running += 1
                else:
                    stopped.append(f"{name}.{attribute}")
    return running, stopped


@routes.route("*", OWNER_PAGE)
async def owner_analytics(request: web.Request) -> web.Response:
    """WordCounter's own numbers. The route takes every method so the router never answers 405, which would tell anyone the page exists; `dashboard_guard` lets only the owner's GET and HEAD through."""
    bot = request.app["bot"]
    db = bot.db
    days = period(request.query.get("days"))
    dates = days_back(days)
    first, last = number(dates[0]), number(dates[-1])
    get_cog = getattr(bot, "get_cog", None)
    cog = get_cog("Analytics") if callable(get_cog) else None
    if cog is not None:
        # The website's answers since the last minute, so the page has them too.
        await needed(cog.hand_over(), "the website's own counts")
    guilds = [guild for guild in bot.guilds if guild.id not in bot.blacklisted]
    tomorrow = number(dates[-1] + timedelta(days=1))
    found = await needed(
        owner_parts(db, first, last, tomorrow, [guild.id for guild in guilds]), "the bot's daily totals"
    )
    counts, totals, adoption, tables = (found[name] for name in ("counts", "totals", "adoption", "tables"))
    if counts is None:
        raise TryAgain(text=DATABASE_DOWN)
    # After the others and not beside them, so the page never holds more than one connection.
    all_time = await optional(db.get_global_totals(), "the all-time totals")

    per_day: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    per_command: dict[str, int] = defaultdict(int)
    answers: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for day, metric, item, count in counts:
        per_day[metric][day] += count
        if metric == COMMAND:
            per_command[item] += count
        elif metric == WEB:
            part, _, kind = item.rpartition(" ")
            if kind in ANSWER_KINDS:
                answers[part][kind] += count
    for day, metric, count in totals or ():
        # These go by each server's own day, and a server ahead of UTC is in tomorrow's for up to 14 hours a day. The page has no column for that day yet, so it goes with today's.
        per_day[metric][min(day, last)] += count

    labels = [day_label(day) for day in dates]

    def values(metric: str) -> list[int]:
        return [per_day[metric].get(number(day), 0) for day in dates]

    joins, leaves = values(GUILD_JOIN), values(GUILD_LEAVE)
    net = sum(joins) - sum(leaves)
    unread = "–"
    reach = people.reach(bot)
    tiles = [
        ("Servers now", _count(len(guilds))),
        (
            "People in them",
            f"{'' if reach.exact else 'about '}{reach.unique:,}",
            f"{reach.across_servers:,} across all servers, no bots",
        ),
        ("Servers joined", _count(sum(joins))),
        ("Servers left", _count(sum(leaves))),
        ("Net growth", f"{net:+,}" if net else "0"),
        ("Commands", _count(sum(per_command.values()))),
        ("Messages", unread if totals is None else _count(sum(values("messages")))),
        ("Words", unread if totals is None else _count(sum(values("words")))),
        ("Voice time", unread if totals is None else duration(sum(values("voice")))),
    ]
    if adoption is not None:
        # In a copy, because the answer itself is kept.
        adoption = adoption | {"messages_on": max(0, adoption["tracking"] - adoption["messages_off"])}
    running, stopped = loops_of(bot)
    latency = getattr(bot, "latency", float("nan"))
    started = getattr(bot, "started_at", None)
    return page(
        request,
        "owner_analytics.html",
        days,
        OWNER_PAGE,
        tiles=tiles,
        growth_chart=chart(labels, [("Joined", joins), ("Left", leaves)], mirrored=True),
        totals_read=totals is not None,
        messages_chart=chart(labels, [("Messages", values("messages"))]),
        words_chart=chart(labels, [("Words", values("words"))]),
        voice_chart=chart(labels, [("Voice time", values("voice"))], duration),
        all_time=all_time,
        commands_chart=chart(labels, [("Commands", values(COMMAND))]),
        top_commands=ranking(per_command),
        servers=len(guilds),
        adoption=None
        if adoption is None
        else [
            {
                "name": name,
                "value": _count(adoption[key]),
                # What servers use is kept for some minutes, so the bot can be in fewer of them by now.
                "width": share(adoption[key], len(guilds)),
            }
            for key, name in ADOPTION_NAMES.items()
        ],
        health={
            "discord": connected(bot),
            # NaN before the first heartbeat, which is in no range.
            "latency": round(latency * 1000) if 0 <= latency < 1000 else None,
            "up": duration(int(time.time() - started)) if started else None,
            "extensions": len(getattr(bot, "extensions", {})),
            "running": running,
            "stopped": stopped,
            "out": [resilience.LABELS.get(name, name) for name in resilience.offline()],
            "waiting": db.waiting_counts(),
        },
        answers=[
            {
                "part": part,
                "counts": [_count(kinds.get(kind, 0)) for kind in ANSWER_KINDS],
                "total": _count(sum(kinds.values())),
            }
            for part, kinds in sorted(answers.items(), key=lambda row: (-sum(row[1].values()), row[0]))
        ],
        tables=None
        if tables is None
        else {"count": len(tables), "rows": _count(sum(rows for _, rows in tables)), "largest": ranking(tables)},
        read_at=f"{datetime.now(UTC):%H:%M} UTC",
    )


def part_of_site(request: web.Request, status: int) -> str | None:
    """The part of the site an answer came from, by the page's pattern and never the address asked for, so no server, member or search ends up in it. None for the files under /static/, which aren't counted."""
    resource = request.match_info.route.resource
    if resource is None:
        # A page has no pattern for a method it doesn't take. A server's pages are told by the server in the address.
        return "a server's dashboard" if wrong_method_on_a_server(request) else "unknown address"
    pattern = resource.canonical
    if pattern == OWNER_PAGE and status == 404:
        # What everyone but the owner gets there, the same as at an address that doesn't exist.
        return "unknown address"
    if pattern.startswith("/static/"):
        return None
    if pattern.startswith("/dashboard/{guild_id}"):
        return "a server's dashboard"
    return "home page" if pattern == "/" else pattern.split("/")[1]


@web.middleware
async def count_answers(request: web.Request, handler) -> web.StreamResponse:
    """Counts every answer, also one that leaves as an error, which aiohttp turns into a page after this. A visitor who went away before it (a cancellation) got none."""
    try:
        response = await handler(request)
    except web.HTTPException as error:
        _count_answer(request, error.status)
        raise
    except Exception:
        _count_answer(request, 500)
        raise
    _count_answer(request, response.status)
    return response


def _count_answer(request: web.Request, status: int) -> None:
    try:
        get_cog = getattr(request.app["bot"], "get_cog", None)
        cog = get_cog("Analytics") if callable(get_cog) else None
        part = part_of_site(request, status) if cog is not None else None
        if part is not None:
            cog.answered(part, status)
    except Exception:
        # A count that fails never costs the visitor their page.
        log.exception("Couldn't count one of the website's answers")
