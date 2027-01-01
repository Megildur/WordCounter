"""The /analyze_chat commands: count messages that were sent before tracking started, while it was off or before their channel was counted, and past swears for the swear jar.

One member can be counted with Discord's message search. A whole-server run, a swear run, or a member whose search isn't available reads every channel's history instead. That crawl runs in the background, saves a checkpoint to MySQL every CHECKPOINT_INTERVAL seconds (the analysis_runs tables in database.py) and resumes after a restart. While Discord can't reach the server, or tracking or the swear jar is off, the run stays saved instead of finishing unread.

Messages the live counters already counted are skipped through `LiveCoverage`, so nothing is counted twice.
"""

from __future__ import annotations
import asyncio
import contextlib
import functools
import itertools
import json
import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import (
    Any,
)
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
import discord
from discord import app_commands
from discord.ext import commands
from discord.http import Route
from cogs.utils import background, blacklist, resilience
from cogs.utils.components import (
    NEUTRAL_COLOR,
    SUCCESS_COLOR,
    TRACKING_OFF_MESSAGE,
    WARNING_COLOR,
    ConfirmPanel,
    author_of,
    channel_family,
    check_channel_with_config,
    code_span,
    create_v2_view,
    error_view,
    is_hidden,
    keyword_summary,
    manager_check_error,
    place_of,
    posted_by_discord,
    private_followup,
)
from cogs.utils.counting import NOTHING, MessageStats
from cogs.utils.database import DAILY_KEEP_DAYS, CommitOutcomeUnknown
from cogs.utils.list_history import ListHistory, Lists, Span
from cogs.utils.mysql import LostCommit, now_snowflake
from cogs.utils.rules import Author, Place, ServerRules, day_number, ignored_reason
from cogs.utils.jar import JAR_OFF_MESSAGE, jar_checks
from cogs.utils.stored_data import Kind, json_object
from cogs.utils.swear_filter import MAX_FINED_PER_MESSAGE, SwearMatcher, languages_for, matcher_for
from cogs.utils.resilience import DISCORD_REST_ERRORS

log = logging.getLogger(__name__)

# One member's messages, words, attachments, emojis and keywords in a run (Tally.share).
type Share = tuple[int, int, int, int, dict[str, int]]

NOTHING_COUNTED_MESSAGE = "Every kind of count for messages is off in this server, so there is nothing to analyze. Someone with Manage Server can turn one on in `/settings`."
# The most members Discord sends by their IDs in one request. For more, the whole list is asked for.
MEMBERS_PER_QUERY = 100
# Results asked for per search request. A page with fewer hits than this may have been cut short.
SEARCH_PAGE_SIZE = 25
# The least time between the starts of two search requests, for all servers together (`_search_turn`).
SEARCH_INTERVAL = 6.0
# How often a search request, or the look-up of a channel it named, may fail before search is given up, with a wait that doubles from SEARCH_RETRY_SECONDS up to CRAWL_RETRY_MAX_SECONDS in between.
SEARCH_MAX_FAILURES = 5
SEARCH_RETRY_SECONDS = 10.0
# Extra passes over the windows that came back short while the search's own total says more messages exist.
SEARCH_RECHECKS = 2
MAX_RECHECK_WINDOWS = 15
# The longest wait, in seconds and per search request, for Discord to finish indexing a server before search is given up.
INDEX_WAIT_LIMIT = 120.0
# Pages of channel history read at the same time, across all servers, and the most channels one server reads side by side. The servers take turns page by page, so a big one doesn't hold up the others.
CRAWL_CONCURRENCY = 4
# The most messages Discord sends for one history request.
HISTORY_PAGE_SIZE = 100
CRAWL_ATTEMPTS = 3
# A channel whose history read keeps failing on a network error, a 429 or a Discord server error is retried with a wait that doubles from CRAWL_RETRY_SECONDS up to CRAWL_RETRY_MAX_SECONDS, and given up (marked failed, skipped on resume) only after CRAWL_GIVE_UP_SECONDS without a message read, so an internet outage of a few minutes doesn't leave channels uncounted. Any other refusal from Discord gets CRAWL_ATTEMPTS tries.
CRAWL_RETRY_SECONDS = 5.0
CRAWL_RETRY_MAX_SECONDS = 60.0
CRAWL_GIVE_UP_SECONDS = 15 * 60.0
# How many thread listings in a row are given up before the ones left aren't asked for at all: after so many it is Discord that is down, and not one of its answers.
LISTINGS_GIVEN_UP = 3
# Start-up (opening tracking periods and resuming interrupted runs) is tried again with a wait that doubles from this up to STARTUP_RETRY_MAX_SECONDS while the database doesn't answer.
STARTUP_RETRY_SECONDS = 5.0
STARTUP_RETRY_MAX_SECONDS = 300.0
CHECKPOINT_INTERVAL = 60.0
# How many checkpoints in a row can fail before a crawl stops reading until one is saved. Everything read since the last one is kept in memory, which an outage of hours would fill.
CHECKPOINTS_MISSED = 3
# How long unloading waits for the analyses it cancelled to stop; part of main.py's shutdown budget. A crawl stops at its next await, and what it counted since its last checkpoint is read again when the run resumes.
UNLOAD_WAIT = 1.0
# The share of UNLOAD_WAIT a search gets to say on its card that it was cut off.
UNLOAD_CARD_SHARE = 0.8
# Seconds a crawl counts messages in a row before it lets everything else the bot does have a turn.
CRAWL_BUSY_SECONDS = 0.01
# Seconds between edits of the progress message.
PROGRESS_INTERVAL = 8.0
LIST_LIMIT = 15

HISTORY_CHANNEL_TYPES = (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)
# Forum channels have no messages of their own, only posts (threads), so they are searched for threads and never read directly.
TRACKABLE_TYPES = (*HISTORY_CHANNEL_TYPES, discord.ForumChannel)
# Message types that count, as the raw numbers a search result carries. Joins, pins, boosts, poll results and whatever else Discord posts itself don't. The history crawl gets the same effect from `posted_by_discord`.
COUNTED_MESSAGE_TYPES = frozenset(
    kind.value
    for kind in (
        discord.MessageType.default,
        discord.MessageType.reply,
        discord.MessageType.chat_input_command,
        discord.MessageType.context_menu_command,
    )
)

HistoryChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread


RUN_KIND_LABEL = {
    "member": "one member's messages",
    "server": "the whole server's messages",
    "swears": "past swears",
}
RUN_COMMAND = {
    "member": "/analyze_chat single_user",
    "server": "/analyze_chat whole_server",
    "swears": "/analyze_chat swears",
}
UNREACHABLE_MESSAGE = "Discord can't reach this server right now, or WordCounter isn't in it. Everything counted up to the last checkpoint is saved, and the analysis goes on by itself once the server is back."
DATABASE_GONE_MESSAGE = "The database can't be reached right now. Everything counted up to the last checkpoint is saved, and the analysis goes on by itself once it is back."


class SearchUnavailable(Exception):
    """Message search can't be used for this server: it was rejected, kept failing, its index isn't ready, or Discord kept failing to say which channel a message it found is in. `run_member` then reads channel history instead."""

    pass


class AnalysisCancelled(Exception):
    """The run's rows are gone from the database, because the server's data was reset or deleted while it ran. A checkpoint or the final write raises it to stop the crawl."""

    pass


class AnalysisPaused(Exception):
    """The server can't be read right now, so finishing the run would mark members analyzed, or swears counted, for messages nobody read. The run stays saved as it was at its last checkpoint. The text says why and how it goes on, for the card. `waits` is whether it goes on by itself once Discord has the server again."""

    def __init__(self, reason: str, *, waits: bool = False) -> None:
        super().__init__(reason)
        self.waits = waits


def format_duration(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def mention_list(channel_ids: Iterable[int]) -> str:
    ids = list(dict.fromkeys(channel_ids))
    text = ", ".join(f"<#{cid}>" for cid in ids[:LIST_LIMIT])
    if len(ids) > LIST_LIMIT:
        text += f" and {len(ids) - LIST_LIMIT} more"
    return text


def tally_line(totals: Tally, nothing: str) -> str:
    """What a tally holds, without the kinds it has none of, since a server can turn off counting each of them. `nothing` is said when no kind is left."""
    counts = ((totals.words, "words"), (totals.messages, "messages"))
    counts += ((totals.attachments, "attachments"), (totals.emojis, "emojis"))
    return " · ".join(f"**{value:,}** {label}" for value, label in counts if value) or nothing


def member_deleted_view(who: str) -> discord.ui.LayoutView:
    """The card for a member's analysis whose member had their stored data deleted meanwhile, shown in place of the summary."""
    return create_v2_view(
        "Analysis stopped",
        f"{who}'s data was deleted while their messages were being counted, so nothing is saved for them.",
        color=NEUTRAL_COLOR,
    )


def analysis_stopped_view() -> discord.ui.LayoutView:
    """The card for an analysis whose server's data went away under it: a reset, a deletion, or a ban, which deletes it too."""
    return create_v2_view(
        "Analysis stopped",
        "This server's data was reset or deleted while the analysis was running, so it was cancelled.",
        color=NEUTRAL_COLOR,
    )


def run_label(kind: str, member_id: int | None = None) -> str:
    """What a saved run counts, in words. A run of one member names them when `member_id` is known."""
    return RUN_KIND_LABEL[kind] if member_id is None else f"<@{member_id}>'s messages"


def interrupted_view(kind: str, member_id: int | None = None, off: str | None = None) -> discord.ui.LayoutView:
    """What to do about an interrupted run that is saved for the server and stands in the way of another one. `off` is why it can't go on yet (`_off_reason`)."""
    who = "" if member_id is None else f" for <@{member_id}>"
    first = f"{off} Once it is on, run" if off else "Run"
    return error_view(
        f"An interrupted analysis of {run_label(kind, member_id)} is still saved for this server. {first} `{RUN_COMMAND[kind]}`{who} to resume it before starting a different one."
    )


def card_refusal(interaction: discord.Interaction) -> str | None:
    """Why the bot couldn't keep a card up to date in this channel, or None when it can. An answer to a command shows without any permission, but it can only be edited as an answer for 15 minutes, and an analysis goes on for longer, also after a restart."""
    can = interaction.app_permissions
    in_thread = isinstance(interaction.channel, discord.Thread)
    needs = [(can.view_channel, "View Channel")]
    needs.append(
        (can.send_messages_in_threads, "Send Messages in Threads")
        if in_thread
        else (can.send_messages, "Send Messages")
    )
    missing = [label for has, label in needs if not has]
    if not missing:
        return None
    where = "thread" if in_thread else "channel"
    return f"WordCounter needs **{' and '.join(missing)}** in this {where} to show how far the analysis is. Allow it here, or run this in another channel."


def goes_on_after(error: BaseException) -> bool:
    """Whether a saved run that stopped on this error can go on once the database answers again. That includes a write that may or may not have been saved, because a run goes on from what the database holds."""
    if isinstance(error, CommitOutcomeUnknown) and error.__cause__ is not None:
        error = error.__cause__
    return resilience.is_transient_error(error) and resilience.dependency_of(error) == "database"


def stopped_text(error: Exception) -> str:
    """What the card says when an analysis stopped on `error` before anything was known to be saved."""
    if isinstance(error, (LostCommit, CommitOutcomeUnknown)):
        return "The database stopped answering while the analysis was being saved, so it may or may not have been saved. You can run it again."
    return "The analysis stopped because of an unexpected error, so nothing was saved. You can run it again."


def search_cut_off_view(who: str, saving: bool) -> discord.ui.LayoutView:
    """The card for a search that a restart ended. Only a crawl is saved and goes on by itself. `saving` is whether its counts were being written."""
    saved = "so they may or may not have been saved" if saving else "so nothing is saved for them"
    return create_v2_view(
        "Analysis stopped",
        f"WordCounter restarted while {who}'s messages were being counted, {saved}. Run `{RUN_COMMAND['member']}` for them again.",
        color=NEUTRAL_COLOR,
    )


def can_pass(error: Exception) -> bool:
    """Whether a failed call to Discord can work later: a network error, a 429 or an error of Discord's own, as opposed to a refusal."""
    return not isinstance(error, discord.HTTPException) or error.status == 429 or error.status >= 500


def wait_after(error: Exception, backoff: resilience.Backoff, what: str) -> float:
    """How long to wait before a call that failed with an error that can pass is tried again: the backoff's next wait, or the one Discord asked for if that is longer (up to CRAWL_GIVE_UP_SECONDS, after which it is asked again anyway). The failure is counted on the network's outage, which logs one line for all of them, and `what` says there what failed."""
    resilience.tracker("network").record_failure(error, what)
    return backoff.next_delay(min(resilience.retry_after(error), CRAWL_GIVE_UP_SECONDS))


def answered(backoff: resilience.Backoff) -> None:
    """Notes that Discord answered. Only a call that had failed before ends the network's outage, or one channel that keeps failing would start a new one after every page of the others."""
    if backoff.tries:
        resilience.tracker("network").record_recovery()
        backoff.reset()


def can_read(channel: discord.abc.GuildChannel | discord.Thread, me: discord.Member) -> bool:
    """Returns whether the bot can read the channel's history: View Channel and Read Message History, plus Connect for voice and stage channels. A channel Discord hides from it, or a thread in one, is refused before the permissions are asked, because the ones the cache holds for it are made up."""
    if is_hidden(channel):
        return False
    try:
        perms = channel.permissions_for(me)
    except discord.ClientException:
        # A thread whose parent channel isn't cached can't be checked.
        return False
    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) and not perms.connect:
        return False
    return perms.view_channel and perms.read_message_history


class Tally:
    """Running counts for one member's messages. `monthly` is keyed by (channel_id, year, month) and holds [words, messages, attachments, emojis], and `monthly_keywords` by (channel_id, keyword, year, month). `daily` (channel_id, day) and `daily_keywords` (channel_id, keyword, day) hold the same for the messages recent enough for the daily tables. `activity` is what the database saves."""

    __slots__ = (
        "words",
        "messages",
        "attachments",
        "emojis",
        "keywords",
        "monthly",
        "monthly_keywords",
        "daily",
        "daily_keywords",
    )

    def __init__(self) -> None:
        self.words = self.messages = self.attachments = self.emojis = 0
        self.keywords: dict[str, int] = defaultdict(int)
        self.monthly: dict[tuple[int, int, int], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        self.monthly_keywords: dict[tuple[int, str, int, int], int] = defaultdict(int)
        self.daily: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        self.daily_keywords: dict[tuple[int, str, int], int] = defaultdict(int)

    def add(self, channel_id: int, created_at: datetime, stats: MessageStats, day: int | None = None) -> None:
        """Counts one message. `day` (YYYYMMDD in the server's time zone, ChannelScope.day_of) also counts it in the daily breakdown; None leaves it to the months."""
        if stats == NOTHING:
            return
        self.messages += stats.messages
        self.words += stats.words
        self.attachments += stats.attachments
        self.emojis += stats.emojis
        month = self.monthly[(channel_id, created_at.year, created_at.month)]
        month[0] += stats.words
        month[1] += stats.messages
        month[2] += stats.attachments
        month[3] += stats.emojis
        if day is not None:
            daily = self.daily[(channel_id, day)]
            for index, value in enumerate((stats.words, stats.messages, stats.attachments, stats.emojis)):
                daily[index] += value
        for keyword, count in stats.keywords.items():
            self.keywords[keyword] += count
            self.monthly_keywords[(channel_id, keyword, created_at.year, created_at.month)] += count
            if day is not None:
                self.daily_keywords[(channel_id, keyword, day)] += count

    @property
    def has_counts(self) -> bool:
        """Whether this tally holds any counted activity at all, even when `track_messages` is off (for example under the Keyword tracker preset)."""
        return bool(self.messages or self.words or self.attachments or self.emojis or self.keywords)

    @property
    def activity(
        self,
    ) -> tuple[
        dict[tuple[int, int, int], list[int]],
        dict[tuple[int, str, int, int], int],
        dict[tuple[int, int], list[int]],
        dict[tuple[int, str, int], int],
    ]:
        return self.monthly, self.monthly_keywords, self.daily, self.daily_keywords

    def totals(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "words": self.words,
            "attachments": self.attachments,
            "emojis": self.emojis,
            "keywords": dict(self.keywords),
        }

    def merge(self, other: Tally) -> None:
        """Adds `other`'s counts to these, the monthly and daily breakdowns included (CrawlRun.restore)."""
        self.messages += other.messages
        self.words += other.words
        self.attachments += other.attachments
        self.emojis += other.emojis
        for keyword, count in other.keywords.items():
            self.keywords[keyword] += count
        for key, month in other.monthly.items():
            mine = self.monthly[key]
            for index, value in enumerate(month):
                mine[index] += value
        for key, count in other.monthly_keywords.items():
            self.monthly_keywords[key] += count
        for key, day in other.daily.items():
            mine = self.daily[key]
            for index, value in enumerate(day):
                mine[index] += value
        for key, count in other.daily_keywords.items():
            self.daily_keywords[key] += count

    def share(self, before: Share | None) -> Share:
        """These totals added to `before`, as a CrawlRun keeps them for each member: without the breakdowns, so a big server's run stays small."""
        messages, words, attachments, emojis, keywords = before or (0, 0, 0, 0, {})
        return (
            messages + self.messages,
            words + self.words,
            attachments + self.attachments,
            emojis + self.emojis,
            {**keywords, **{keyword: keywords.get(keyword, 0) + count for keyword, count in self.keywords.items()}},
        )

    @classmethod
    def from_totals(cls, data: dict[str, Any]) -> Tally:
        tally = cls()
        for name in ("messages", "words", "attachments", "emojis"):
            setattr(tally, name, int(data.get(name, 0)))
        tally.keywords.update(data.get("keywords", {}))
        return tally


def combine(tallies: Iterable[Tally]) -> Tally:
    """Adds up the totals of several tallies. The monthly breakdown isn't carried over, because it is written to the database at each checkpoint instead of being kept."""
    total = Tally()
    for tally in tallies:
        total.messages += tally.messages
        total.words += tally.words
        total.attachments += tally.attachments
        total.emojis += tally.emojis
        for keyword, count in tally.keywords.items():
            total.keywords[keyword] += count
    return total


def within(spans: Iterable[Span], message_id: int) -> bool:
    """Whether a message was sent in one of these (start, end) spans, end None being one that goes on."""
    return any(start <= message_id and (end is None or message_id < end) for start, end in spans)


class LiveCoverage:
    """Decides which old messages still need counting, so nothing the live counters already counted is counted again.

    `periods` are the (start, end) snowflake spans in which messages were counted live, with end None while one is still open. `resets` maps (user_id, channel_id) to the snowflake of a reset, with 0 meaning all users or all channels. `history` is for a swear run: the (start, end) stretches of each channel and thread that earlier runs counted. `cutoff` is the snowflake of the moment the command ran, which is saved with a run. `authors` are the members being counted, whose resets are the only ones besides everyone's that matter; None takes them all. `left_out` returns the (start, end) spans in which a channel or thread wasn't counted although the server was, because its lists left it out then (`ChannelScope.left_out`); None says that there are none.

    `scan_before` is where a search starts reading, working back in time. It is the command's moment, or an earlier one when live counting has been on since then, because newer messages were counted live, though not earlier than `widened`, when the last channel that counts now began to. A crawl asks `reads` for each channel instead.
    """

    def __init__(
        self,
        periods: list[tuple[int, int | None]],
        resets: dict[tuple[int, int], int],
        cutoff: int,
        *,
        history: Mapping[int, list[tuple[int, int]]] | None = None,
        authors: Collection[int] | None = None,
        left_out: Callable[[int], Sequence[Span]] | None = None,
        widened: int = 0,
    ) -> None:
        self.left_out = left_out or (lambda _channel_id: ())
        self.widened = widened
        self.periods = periods
        self.resets = {key: at for key, at in resets.items() if authors is None or key[0] == 0 or key[0] in authors}
        self.cutoff = cutoff
        self.history = history or {}
        self._reset_before: dict[tuple[int, int], int] = {}
        open_starts = [start for start, end in periods if end is None]
        self.tracking_since = min(open_starts) if open_starts else None
        if self.tracking_since is None:
            self.scan_before = cutoff
        else:
            # Everything after the latest of the tracking start, the newest reset and the last channel added was counted live, so only older messages need reading.
            self.scan_before = min(cutoff, max([self.tracking_since, widened, *self.resets.values()]))

    def reset_marker(self, user_id: int, channel_id: int) -> int:
        """Returns the snowflake of the newest reset that covers this member in this channel, or 0 when none does. Messages older than it lost their counts."""
        if not self.resets:
            return 0
        key = (user_id, channel_id)
        reset_before = self._reset_before.get(key)
        if reset_before is None:
            # A reset can cover everyone, one member, one channel, or one member in one channel, so take the newest one that applies. The answer is cached per key because this runs for every message read.
            reset_before = self._reset_before[key] = max(
                self.resets.get((0, 0), 0),
                self.resets.get((user_id, 0), 0),
                self.resets.get((0, channel_id), 0),
                self.resets.get((user_id, channel_id), 0),
            )
        return reset_before

    def counts(self, user_id: int, channel_id: int, message_id: int, *, sent_in: int = 0) -> bool:
        """Returns whether the analysis should count this message, which is when it is older than a reset, falls outside every tracking period, or was sent while its channel was left out. `channel_id` is the channel it is credited to, and `sent_in` the channel or thread it was sent in when that is another one. Swear runs pass user_id 0 and have no reset markers, and always give `sent_in`, whose `history` is left out too."""
        # A reset may have wiped the count of any message older than it, so those are counted again even inside a tracking period.
        if message_id < self.reset_marker(user_id, channel_id):
            return True
        if within(self.history.get(sent_in, ()), message_id):
            return False
        return not within(self.periods, message_id) or within(self.left_out(sent_in or channel_id), message_id)

    def heard(self, user_id: int, channel_id: int, message_id: int, *, sent_in: int = 0) -> bool:
        """Whether a message was sent while the server was counted and its channel wasn't. Only the keywords that are set to reach such channels were counted then, and still are unless a reset came later."""
        return (
            message_id >= self.reset_marker(user_id, channel_id)
            and within(self.periods, message_id)
            and within(self.left_out(sent_in or channel_id), message_id)
        )

    def reads(self, channel_id: int, *, sent_in: int = 0) -> tuple[int, int] | None:
        """The part of a channel or thread that a crawl has to read, as (oldest, end), or None when nothing in it needs counting. `channel_id` is the channel it is credited to and `sent_in` its own id, which no message in it is older than."""
        reset = max((at for (_user, channel), at in self.resets.items() if channel in (0, channel_id)), default=0)
        history = self.history.get(sent_in, ())
        # Whether a message counts can only change at one of these moments.
        spans = (*self.periods, *history, *self.left_out(sent_in or channel_id))
        edges = {sent_in, reset, *(edge or 0 for span in spans for edge in span)}
        starts = sorted(edge for edge in edges if sent_in <= edge < self.cutoff)
        needed = [
            (start, end)
            for start, end in itertools.pairwise([*starts, self.cutoff])
            if start < reset or self.counts(0, channel_id, start, sent_in=sent_in)
        ]
        return (needed[0][0], needed[-1][1]) if needed else None


@dataclass
class Progress:
    """The numbers the progress card shows. `found` and `total` are for the search path. `read` and the channel counts are for the history crawl. `unreadable` and `failed` hold channel IDs listed in the summary; in a search, `unreadable` holds the ones Discord wouldn't tell about where it found messages that weren't counted live. `hidden` holds the ones a crawl left out because Discord hides them from the bot, which the summary only counts, because everyone in the channel it is posted in can read it. `rules_changed` says that a resumed run counts by other settings than its first part did."""

    started: float = field(default_factory=time.monotonic)
    note: str = ""
    found: int = 0
    total: int = 0
    pages: int = 0
    # Seconds the answered searches took, each with the wait for its turn. Waits for the index or after an error aren't in it, so they don't stretch the time that is left.
    searching: float = 0.0
    channels_done: int = 0
    channels_total: int = 0
    read: int = 0
    active: set[int] = field(default_factory=set)
    unreadable: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    # Channels whose threads Discord wouldn't list. Not among the unreadable ones, which a run is finished with: their own messages are still read.
    unlisted: list[int] = field(default_factory=list)
    hidden: set[int] = field(default_factory=set)
    used_history: bool = False
    rules_changed: bool = False

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started


class ChannelScope:
    """Decides which channels count and which channel a message is credited to, where a thread counts toward its parent. With `jar_rules` it adds the swear jar's channel rules on top of the tracking settings."""

    def __init__(
        self,
        guild: discord.Guild,
        watched: set[int],
        ignored: set[int],
        jar_rules: dict[int, str] | None = None,
        skip_age_restricted: bool = False,
    ) -> None:
        self.guild = guild
        self.watched = watched
        self.ignored = ignored
        self.jar_rules = jar_rules
        self.skip_age_restricted = skip_age_restricted
        self.thread_parents: dict[int, int] = {thread.id: thread.parent_id for thread in guild.threads}
        self._resolved: dict[int, int | None] = {}
        # Channels a search found messages in that Discord wouldn't tell about, so no rule can be checked for them. Nothing in them is counted.
        self.unknown: set[int] = set()
        # Ordinary channels the cache doesn't hold, as Discord gave them: an id alone says nothing of a channel's category or kind.
        self.fetched: dict[int, discord.abc.GuildChannel] = {}
        # Raises AnalysisCancelled when what asks for channels isn't wanted any more; set by a search.
        self.stop_if_over: Callable[[], None] = lambda: None
        # The server's counting rules, set by `_load_scope`; the defaults until then.
        self.rules = ServerRules()
        # The snowflake of the moment the lists and the rules were read, saved as the time the members were analyzed: a channel added later wasn't read.
        self.read_at = 0
        # What the lists were over time, set with the coverage that reads it.
        self.lists = ListHistory()
        self._left_out: dict[int, list[Span]] = {}
        # Messages from this moment on are recent enough for the daily tables (database.DAILY_KEEP_DAYS), as the live counter keeps them.
        self.daily_from = discord.utils.utcnow() - timedelta(days=DAILY_KEEP_DAYS)

    def day_of(self, created_at: datetime) -> int | None:
        """The day a past message is counted under in the daily tables, in the server's time zone, or None when it is older than they keep."""
        if created_at < self.daily_from:
            return None
        return day_number(created_at, self.rules.settings.utc_offset)

    def measure(
        self,
        content: str,
        files: int,
        stickers: int,
        channel: discord.abc.GuildChannel | discord.Thread | int,
        author: Author,
        heard: int = 0,
    ) -> MessageStats:
        """What a past message counts for by the server's rules, as the live counter measures it. A thread the server's cache doesn't hold, such as an archived one, is given as the thread itself, or as its id once `thread_parents` has its parent: with neither it would count as an ordinary channel. The analysis reads only channels the server counts, so every keyword rule that follows the server counts here too; a keyword set to reach channels the server doesn't count is counted there only live. `heard` is the ID of a message such keywords were counted in (`LiveCoverage.heard`), which leaves them out, but for the ones added after it; 0 for any other message."""
        if isinstance(channel, int):
            channel = self.fetched.get(channel, channel)
        place = place_of(self.guild, channel, self.watched, self.ignored, self.thread_parents)
        place = Place(place.channel_id, place.related, place.kind, True, True)
        stats = self.rules.measure(content, files, stickers, place, author) or NOTHING
        if heard and stats.keywords:
            outside = replace(place, tracked=False)
            reach = {rule.keyword for rule in self.rules.keywords if heard >= rule.added_at and rule.in_scope(outside)}
            stats = replace(stats, keywords={name: n for name, n in stats.keywords.items() if name not in reach})
        return stats

    def counts_kind(self, kind: str) -> bool:
        """Whether anything in this kind of place (`Place.kind`) is counted. The swear jar has no such setting."""
        return self.jar_rules is not None or self.rules.settings.counts_kind(kind)

    def check(self, channel: discord.abc.GuildChannel | discord.Thread) -> tuple[bool, int]:
        """Returns (is anything in it counted, the channel id its counts are stored under)."""
        if self.jar_rules is not None:
            return self.check_jar(channel)
        place = place_of(self.guild, channel, self.watched, self.ignored)
        # A forum has no messages of its own, only its posts'.
        kind = "forum_post" if isinstance(channel, discord.ForumChannel) else place.kind
        return place.tracked and self.counts_kind(kind), place.channel_id

    def learn_threads(self, threads: Iterable[dict[str, Any]]) -> None:
        for thread in threads:
            if thread.get("id") and thread.get("parent_id"):
                self.thread_parents[int(thread["id"])] = int(thread["parent_id"])

    def check_jar(self, channel: discord.abc.GuildChannel | discord.Thread) -> tuple[bool, int]:
        return jar_checks(
            self.guild,
            channel,
            self.watched,
            self.ignored,
            self.jar_rules,
            self.skip_age_restricted,
            self.thread_parents,
        )

    def left_out(self, channel: discord.abc.GuildChannel | discord.Thread | int) -> list[Span]:
        """The stretches in which the server's lists of the time left this channel or thread out, going by the category and parent it has now. Answers are cached by id, so a thread the cache doesn't hold is given as the thread itself once, before it is asked for by id. A channel Discord wouldn't tell about has none."""
        channel_id = channel if isinstance(channel, int) else channel.id
        spans = self._left_out.get(channel_id)
        if spans is None:
            if channel_id in self.unknown:
                return []
            channel = self.fetched.get(channel_id, channel)
            jar = self.jar_rules is not None

            def counted(lists: Lists) -> bool:
                if jar:
                    return jar_checks(self.guild, channel, *lists, self.thread_parents)[0]
                return check_channel_with_config(
                    self.guild, channel, lists.watched, lists.ignored, self.thread_parents
                )[0]

            effective_id = channel_family(self.guild, channel, self.thread_parents)[0]
            spans = self._left_out[channel_id] = self.lists.left_out(counted, effective_id, swears=jar)
        return spans

    def keywords_elsewhere(self) -> bool:
        """Whether a keyword also counts in a channel that isn't tracked, whose past messages aren't read."""
        channels = (channel for channel in self.guild.channels if isinstance(channel, TRACKABLE_TYPES))
        places = [place_of(self.guild, channel, self.watched, self.ignored) for channel in channels]
        return any(rule.in_scope(place) for place in places if not place.tracked for rule in self.rules.keywords)

    def changed_since(self, moment: int) -> bool:
        """Whether the server's counting rules, keywords or channel lists were changed after this moment."""
        dates = (self.rules.settings.rules_at, *(rule.rules_at for rule in self.rules.keywords))
        return max((*dates, *self.lists.changed.values())) > moment

    def widened(self) -> int:
        """When the last channel that counts now began to: before that, live counting left out something this analysis counts. A listed channel the cache doesn't hold, such as an archived thread, may be one, so its last change counts too. The entries 0 and 1 aren't channels (`list_history`, and the list entry that means every channel)."""
        counted = [channel for channel in (*self.guild.channels, *self.guild.threads) if self.check(channel)[0]]
        ends = [end or 0 for channel in counted for _start, end in self.left_out(channel)]
        unseen = [
            at
            for channel_id, at in self.lists.changed.items()
            if channel_id > 1 and self.guild.get_channel_or_thread(channel_id) is None
        ]
        return max([*ends, *unseen], default=0)

    async def _look_up(self, channel_id: int) -> discord.abc.GuildChannel | discord.Thread | None:
        """Asks Discord for a channel the cache doesn't hold. Returns None when it is gone, closed to the bot or of a kind discord.py doesn't know. An error that can pass is tried again as the search's own are, and one that doesn't pass raises SearchUnavailable: the member is analyzed only once, so leaving the messages out would lose them for good, while the channel history the run then reads needs no lookup and waits out a longer outage."""
        backoff = resilience.Backoff(SEARCH_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
        while True:
            try:
                channel = await self.guild.fetch_channel(channel_id)
            except discord.InvalidData:
                channel = None
            except DISCORD_REST_ERRORS as error:
                if can_pass(error):
                    if backoff.tries + 1 >= SEARCH_MAX_FAILURES:
                        raise SearchUnavailable(f"channel {channel_id} couldn't be looked up: {error}") from error
                    self.stop_if_over()
                    await asyncio.sleep(wait_after(error, backoff, "looking up a channel that search named"))
                    self.stop_if_over()
                    continue
                channel = None
            answered(backoff)
            return channel

    async def resolve(self, channel_id: int) -> int | None:
        """Returns the channel a search hit is credited to, or None when it isn't tracked or can't be known (it is in `unknown` then). Answers are cached, since a search returns many hits from the same channel. Raises SearchUnavailable when Discord keeps failing to say what the channel is."""
        if channel_id in self._resolved:
            return self._resolved[channel_id]
        known = True
        # A hit can come from a thread the bot hasn't cached, such as an archived one, so look it up once to learn its parent.
        if channel_id not in self.thread_parents and self.guild.get_channel_or_thread(channel_id) is None:
            channel = await self._look_up(channel_id)
            if isinstance(channel, discord.Thread):
                self.thread_parents[channel_id] = channel.parent_id
            elif channel is not None:
                self.fetched[channel_id] = channel
            known = channel is not None
        parent_id = self.thread_parents.get(channel_id)
        if not known or (parent_id is not None and self.guild.get_channel(parent_id) is None):
            # Counted by its bare id it would pass for an ordinary channel, past the thread and forum settings and past an ignored parent or category.
            self.unknown.add(channel_id)
            self._resolved[channel_id] = None
            return None
        tracked, effective_id = check_channel_with_config(
            self.guild, self.fetched.get(channel_id, channel_id), self.watched, self.ignored, self.thread_parents
        )
        self._resolved[channel_id] = effective_id if tracked else None
        return self._resolved[channel_id]


class StatusMessage:
    """The message that shows progress, saved with the run so a restart can edit the same one. `show` edits the message and falls back to the interaction's original response. After a restart only the message is known, so `interaction` is None."""

    def __init__(
        self,
        message: discord.Message | discord.PartialMessage | None,
        interaction: discord.Interaction | None = None,
    ) -> None:
        self.message = message
        self.interaction = interaction
        # Whether Discord refused the last edit in every way there is, instead of failing at it.
        self.refused = False

    @property
    def ids(self) -> tuple[int | None, int | None]:
        if self.message is None:
            return None, None
        return self.message.channel.id, self.message.id

    async def show(self, view: discord.ui.LayoutView) -> None:
        """Edits the status message. An HTTP error from the edit is logged, not raised, so a deleted message can't stop an analysis. A message that is gone and an interaction that ran out are let go, because no later edit can work."""
        errors: list[Exception] = []
        if self.message is not None:
            try:
                await self.message.edit(view=view)
                self.refused = False
                return
            except DISCORD_REST_ERRORS as error:
                errors.append(error)
                if isinstance(error, discord.NotFound):
                    self.message = None
        if self.interaction is not None:
            try:
                await self.interaction.edit_original_response(view=view)
                self.refused = False
                return
            except DISCORD_REST_ERRORS as error:
                errors.append(error)
                if getattr(error, "status", None) in (401, 404):
                    self.interaction = None
        self.refused = all(getattr(error, "status", None) in (401, 403, 404) for error in errors)
        if errors:
            log.warning("Could not update analysis status message: %s", errors[-1])

    async def refresh(self, view: discord.ui.LayoutView) -> None:
        """Shows the progress so far. Once Discord has refused an edit there is no other until the result, which is tried again because the bot can have been let back into the channel by then: a run of hours would ask in vain every few seconds."""
        if not self.refused:
            await self.show(view)


class WithoutForgotten(Mapping):
    """A read-only view of `counts` that leaves out the IDs in `forgotten` at the moment it is read, which for a database write is after it holds the flush lock, which a deletion holds too. A write that was already waiting when the owner deleted someone's data then finds that ID gone."""

    def __init__(self, counts: Mapping[int, Any], forgotten: set[int]) -> None:
        self.counts, self.forgotten = counts, forgotten

    def __getitem__(self, user_id: int) -> Any:
        return self.counts[user_id]

    def __iter__(self) -> Iterator[int]:
        return (user_id for user_id in self.counts if user_id not in self.forgotten)

    def __len__(self) -> int:
        return sum(1 for _ in self)


class CrawlRun:
    """The in-memory state of one crawl, rebuilt from the saved run record when it resumes.

    `authors` are the member IDs being counted. `tallies` hold counts not saved yet: `flush` hands them over and folds them into `totals`, and `restore` undoes that when the write failed before it could be saved. `cursors` maps channel_id to the oldest message read so far in channels still being read or given up partway, and `finished` maps channel_id to its final status (done, unreadable or failed). `forgotten` is the cog's set of IDs whose stored data the owner deleted since the run began, which the crawl stops counting and never saves counts for. A swears run saves the IDs themselves, so it still leaves them out when it resumes after a restart; the other kinds have their members in a table, which a deletion takes them out of.
    """

    def __init__(self, guild_id: int, record: dict[str, Any], coverage: LiveCoverage, forgotten: set[int]) -> None:
        # Totals that can't be read are only missing from the numbers on the card: what they add up is in the counters already, and the channels, saved apart from them, say where to go on.
        state = json_object(record["totals"]) or {}
        self.guild_id = guild_id
        self.forgotten = forgotten
        # Filled into the cog's own set, which whoever reads the messages and writes the counts asks.
        self.forgotten.update(state.get("left_out", []))
        self.kind: str = record["kind"]
        self.authors: set[int] = record["members"]
        self.cutoff: int = record["cutoff"]
        self.coverage = coverage
        self.tallies: dict[int, Tally] = {}
        self.totals = Tally.from_totals(state)
        self.credited: set[int] = set(state.get("credited", []))
        self.cursors: dict[int, int] = {cid: before for cid, (before, _) in record["channels"].items() if before}
        self.finished: dict[int, str] = {
            cid: status for cid, (_, status) in record["channels"].items() if status != "reading"
        }
        self.matcher: SwearMatcher | None = None
        # Cleared while the database has been out of reach for so many checkpoints that nothing more is read.
        self.may_read = asyncio.Event()
        self.may_read.set()
        self.missed_checkpoints = 0
        # The member a manager just picked, with their roles, for when the server's cache doesn't have them. A resumed run knows only their ID.
        self.target: discord.Member | None = None
        self.swears: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        self.swear_total = int(state.get("swears", 0))
        self.swear_members: set[int] = set(state.get("swear_members", []))
        # What each member has in `totals` and `swear_total`, as far as this process counted it, so the share of someone whose data is deleted can be left out. It isn't saved, so what somebody had before a restart stays in the totals.
        self._shares: dict[int, Share] = {}
        self._swear_shares: dict[int, int] = {}
        # What the last flush and flush_swears handed over, with the totals from before them, until `restore` puts them back.
        self._unsaved: tuple[dict[int, Tally], Tally, set[int], dict[int, Share]] | None = None
        self._unsaved_swears: tuple[dict[int, dict[int, int]], int, set[int], dict[int, int]] | None = None
        # Where each channel stands in the saved run, so a checkpoint writes only the ones that moved.
        self._saved_channels: dict[int, tuple[int | None, str]] = dict(record["channels"])

    def moved_channels(self) -> dict[int, tuple[int | None, str]]:
        """The channels that stand somewhere else than in the saved run, as {channel_id: (oldest message read, status)}. `confirm_saved` takes them once their write went through."""
        now = {cid: (before, "reading") for cid, before in self.cursors.items()}
        now.update((cid, (self.cursors.get(cid), status)) for cid, status in self.finished.items())
        return {cid: state for cid, state in now.items() if self._saved_channels.get(cid) != state}

    def confirm_saved(self, channels: Mapping[int, tuple[int | None, str]]) -> None:
        """Notes that the last `flush`, `flush_swears` and `channels` are saved, so nothing puts those counts back or writes those channels again."""
        self._saved_channels.update(channels)
        self._unsaved = self._unsaved_swears = None

    @property
    def counts_swears(self) -> bool:
        return self.kind == "swears"

    def author(self, message: discord.Message) -> Author:
        """Who sent a message, for the counting rules. Discord doesn't say the roles, so they are known only for a member in the cache and for `target`."""
        sender = message.author
        if self.target is not None and sender.id == self.target.id and not isinstance(sender, discord.Member):
            sender = self.target
        return author_of(sender, message.webhook_id is not None)

    def add_swears(self, user_id: int, channel_id: int, content: str) -> None:
        found = self.matcher.find(content) if self.matcher else []
        if found:
            # A message counts at most MAX_FINED_PER_MESSAGE swears, the same cap the live swear jar uses.
            self.swears[user_id][channel_id] += min(len(found), MAX_FINED_PER_MESSAGE)

    def flush_swears(self) -> dict[int, dict[int, int]]:
        flushed, self.swears = self.swears, defaultdict(lambda: defaultdict(int))
        before = {user_id: self._swear_shares.get(user_id, 0) for user_id in flushed}
        self._unsaved_swears = (flushed, self.swear_total, set(self.swear_members), before)
        for user_id, channels in flushed.items():
            found = sum(channels.values())
            self.swear_total += found
            self._swear_shares[user_id] = before[user_id] + found
            self.swear_members.add(user_id)
        return {user_id: dict(channels) for user_id, channels in flushed.items()}

    def kept_swears(self) -> int:
        """`swear_total` without the swears of members whose data was deleted while the run was going."""
        return self.swear_total - sum(
            self._swear_shares[user_id] for user_id in self.forgotten & self._swear_shares.keys()
        )

    def swear_history(self) -> list[tuple[int, int, int]]:
        """What the swear counts hold of each channel and thread a finished run read, as (channel_id, started, ended): everything up to the command, since what it didn't read was counted already, or down to where it was given up or stopped being listed. One that couldn't be read at all isn't in it, so a later run counts it."""
        reached = {channel_id: 0 for channel_id, status in self.finished.items() if status == "done"}
        return [(channel_id, started, self.cutoff) for channel_id, started in {**self.cursors, **reached}.items()]

    def live_swears(self) -> tuple[int, int]:
        """(swears, members) found so far, without the members whose data was deleted while the run was going."""
        pending = {
            user_id: sum(channels.values())
            for user_id, channels in self.swears.items()
            if user_id not in self.forgotten
        }
        return self.kept_swears() + sum(pending.values()), len((self.swear_members | set(pending)) - self.forgotten)

    def tally(self, user_id: int) -> Tally:
        tally = self.tallies.get(user_id)
        if tally is None:
            tally = self.tallies[user_id] = Tally()
        return tally

    def flush(self) -> dict[int, Any]:
        """Hands over the counts not saved yet as {user_id: activity} and folds them into `totals`, so `state()` taken afterwards includes them. Members with no counted message are left out."""
        flushed, self.tallies = self.tallies, {}
        before = {user_id: self._shares[user_id] for user_id in flushed.keys() & self._shares.keys()}
        self._unsaved = (flushed, self.totals, set(self.credited), before)
        self.totals = combine([self.totals, *flushed.values()])
        for user_id, tally in flushed.items():
            if tally.has_counts:
                self._shares[user_id] = tally.share(before.get(user_id))
        self.credited.update(user_id for user_id, tally in flushed.items() if tally.has_counts)
        return {user_id: tally.activity for user_id, tally in flushed.items() if tally.has_counts}

    def restore(self) -> None:
        """Undoes the last `flush` and `flush_swears` when their write failed before anything could be saved: their counts go back among the unsaved ones, added to whatever was counted since, and the totals are what they were, so the next write saves them all, once."""
        if self._unsaved is not None:
            flushed, totals, credited, shares = self._unsaved
            for user_id, tally in flushed.items():
                self.tally(user_id).merge(tally)
                self._shares.pop(user_id, None)
            self._shares |= shares
            self.totals, self.credited, self._unsaved = totals, credited, None
        if self._unsaved_swears is not None:
            flushed_swears, total, members, swear_shares = self._unsaved_swears
            for user_id, channels in flushed_swears.items():
                for channel_id, count in channels.items():
                    self.swears[user_id][channel_id] += count
            self._swear_shares |= swear_shares
            self.swear_total, self.swear_members, self._unsaved_swears = total, members, None

    def kept_totals(self) -> Tally:
        """`totals` without what was counted for members whose data was deleted while the run was going."""
        gone = self.forgotten & self._shares.keys()
        if not gone:
            return self.totals
        kept = combine([self.totals])
        for messages, words, attachments, emojis, keywords in (self._shares[user_id] for user_id in gone):
            kept.messages -= messages
            kept.words -= words
            kept.attachments -= attachments
            kept.emojis -= emojis
            for keyword, count in keywords.items():
                kept.keywords[keyword] -= count
        return kept

    def live_totals(self) -> Tally:
        """What was counted so far, saved or not, without the members `kept_totals` leaves out."""
        return combine(
            [self.kept_totals(), *(tally for user_id, tally in self.tallies.items() if user_id not in self.forgotten)]
        )

    def kept_authors(self) -> set[int]:
        """The members this run counts whose stored data wasn't deleted while it was going."""
        return self.authors - self.forgotten

    def nobody_left(self) -> bool:
        """Whether every member the run counts had their data deleted, so there is nothing left to read. A swear run counts whoever it finds and has no members of its own."""
        # Asked for every message, so it stops at the first member who is left.
        return not self.counts_swears and self.authors <= self.forgotten

    def credited_count(self) -> int:
        """How many members had something counted, without those whose data was deleted while the run was going."""
        counted = {user_id for user_id, tally in self.tallies.items() if tally.has_counts}
        return len((self.credited | counted) - self.forgotten)

    def state(self) -> str:
        """The running totals as the JSON saved in analysis_runs.totals, which `__init__` reads back on a resume. `credited` and `swear_members` list user IDs, which `stored_data.ID_LISTS` finds and removes for the owner's data commands, and `left_out` lists those a deletion notes in a swears run, so a change to these names or this format must change it too."""
        state: dict[str, Any] = {
            **self.kept_totals().totals(),
            "credited": sorted(self.credited - self.forgotten),
            "swears": self.kept_swears(),
            "swear_members": sorted(self.swear_members - self.forgotten),
        }
        if self.counts_swears:
            state["left_out"] = sorted(self.forgotten)
        return json.dumps(state)


class AnalyzeConfirmView(ConfirmPanel):
    """The Start and Cancel card shown before an analysis. Start hands over to the cog's `run_swears`, `run_member` or `run_server`, and that card is then edited into the progress card."""

    cancelled = "Analysis cancelled"

    def __init__(
        self,
        cog: AnalyzeChat,
        author_id: int,
        keywords: list[str],
        coverage: LiveCoverage,
        *,
        target: discord.Member | None = None,
        pending: int = 0,
        already_done: int = 0,
        swears: bool = False,
        keywords_on: bool = True,
        keywords_elsewhere: bool = False,
        in_thread: bool = False,
    ) -> None:
        """`keywords_on` is whether the server counts keywords at all, and `keywords_elsewhere` whether one of them also counts in channels an analysis doesn't read. `in_thread` is whether the card is in a thread, which can close while the analysis runs."""
        if not keywords_on:
            keyword_text = "Keywords are turned off in `/settings`, so none are counted."
        elif keywords:
            keyword_text = ", ".join(code_span(k) for k in keywords[:LIST_LIMIT])
            if len(keywords) > LIST_LIMIT:
                keyword_text += f" and {len(keywords) - LIST_LIMIT} more"
            if keywords_elsewhere:
                keyword_text += (
                    "\n-# Past messages are only read in tracked channels, also for keywords that count in other ones."
                )
        else:
            keyword_text = "None set. Keywords only count in old messages if they exist before you start, so add them in `/settings` first if you want them."

        if swears:
            title = "Count past swears"
            description = "Reads every channel the swear jar listens in and adds past swears to the Swears leaderboard. Past swears aren't fined, and swears the jar already counted are skipped."
            fields = [("Words", "The swear jar's word list for this server, including your changes.")]
            footer = "Big servers can take a while. Progress is saved, so a restart picks up where it left off."
        elif target is not None:
            title = "Count past messages"
            description = f"Reads {target.mention}'s older messages and adds them to their stats. Each member can only be analyzed once."
            fields = [("Keywords", keyword_text)]
            footer = "Usually takes a few minutes."
        else:
            title = "Count past messages for the whole server"
            description = "Reads every tracked channel and thread and adds older messages to each member's stats."
            members = f"{pending:,} to analyze"
            if already_done:
                members += f", {already_done:,} already done and skipped"
            fields = [("Members", members), ("Keywords", keyword_text)]
            footer = "Big servers can take a while. Progress is saved, so a restart picks up where it left off."

        if in_thread:
            footer += (
                " If this thread closes meanwhile, this card can't show the result, so a channel is a better place."
            )

        if coverage.tracking_since is not None:
            # The newest reset of everything the run counts. What was counted live before it is gone, whenever tracking started.
            reset = max(coverage.resets.get((0, 0), 0), coverage.resets.get((target.id, 0), 0) if target else 0)
            since = max(reset, coverage.tracking_since)
            when = f"<t:{int(discord.utils.snowflake_time(since).timestamp())}:D>"
            if since == reset:
                description += f"\n-# Counts were reset {when}. Older messages are counted again, and ones counted live since then are skipped."
            else:
                started = "The swear jar started" if swears else "Tracking started"
                description += f"\n-# {started} {when}. Messages counted live since then are skipped."
            if any(at > since for at in coverage.resets.values()):
                description += " What a later reset deleted is counted again."
            if coverage.widened > since:
                description += " Channels that began to count later are counted up to when they did."

        super().__init__(
            title,
            description,
            author_id=author_id,
            confirm_label="Start",
            confirm_style=discord.ButtonStyle.success,
            fields=fields,
            footer=footer,
            color=WARNING_COLOR,
            denied_message="Only the person who ran this command can use these buttons.",
            needs_manager=True,
        )
        self.cog = cog
        self.target = target
        self.swears = swears

    def refusal(self, interaction: discord.Interaction) -> str | None:
        """Claims the server for this analysis when it can start."""
        guild = interaction.guild
        if self.cog._closed:
            return "WordCounter is restarting. Try again in a minute."
        if guild is not None and self.cog._guild_blocked(guild.id):
            return "This server can't run an analysis right now."
        if guild is not None and not self.cog._reserve(guild.id):
            return "An analysis is already running in this server. Wait for it to finish."
        return None

    async def confirmed(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        try:
            # The button press must be answered within 3 seconds, and the run takes far longer, so edit the card first and start the run after.
            await interaction.response.edit_message(
                view=create_v2_view("Starting", "Getting the channel list ready.", color=WARNING_COLOR)
            )
            # The question is off the message now, and the run can go on for hours.
            self.stop()
            if self.swears:
                await self.cog.run_swears(interaction, reserved=True)
            elif self.target is not None:
                await self.cog.run_member(interaction, self.target, reserved=True)
            else:
                await self.cog.run_server(interaction, reserved=True)
        except BaseException:
            if guild is not None:
                self.cog._finished(guild.id)
            raise

    async def grey_out(self, message: Any, interaction: discord.Interaction | None) -> None:
        """Says that the question ran out and what to do about it, in place of its greyed out buttons."""
        if message is None:
            return
        with contextlib.suppress(*DISCORD_REST_ERRORS):
            await message.edit(
                view=create_v2_view(
                    "Confirmation expired",
                    "Nothing was changed. Run the command again to start.",
                    color=NEUTRAL_COLOR,
                )
            )


def tracked(method):
    """Registers the task that runs an analysis in `self._tasks` for the whole call, so `cog_unload` can cancel it even while it is still loading members or saving the run, and in `self._reading` with its server, so leaving the server can. The method's first argument is the server or the interaction. A call made after the cog was unloaded is refused by cancelling it."""

    @functools.wraps(method)
    async def wrapper(self, where, *args, **kwargs):
        if self._closed:
            raise asyncio.CancelledError
        task = asyncio.current_task()
        added = task is not None and task not in self._tasks
        if added:
            self._tasks.add(task)
        # Only the outermost of these calls takes the server out again.
        first = task not in self._reading
        if first:
            self._reading[task] = (getattr(where, "guild", None) or where).id
        try:
            return await method(self, where, *args, **kwargs)
        finally:
            if added:
                self._tasks.discard(task)
            if first:
                del self._reading[task]

    return wrapper


class AnalyzeChat(commands.Cog):
    # Discord's default permission only, which server admins can change, so every command also checks Manage Server itself.
    analyze_chat = app_commands.Group(
        name="analyze_chat",
        description="Count messages sent before tracking started",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Servers with an analysis running in this process, whether it is searching or reading history, each with the IDs that run leaves out: whose stored data the owner deleted, or who were banned, since it started. A set goes with its run (`_finished`), because a later one starts from the database, where they are gone. Other cogs read the servers through server_settings.analysis_state.
        self.running_guilds: dict[int, set[int]] = {}
        # When the last search request that was given a turn starts, by time.monotonic(). It can be still to come.
        self.last_search = 0.0
        self.crawl_slots = asyncio.Semaphore(CRAWL_CONCURRENCY)
        # on_ready can fire again after a reconnect, and start-up must only run once.
        self._started_up = False
        # References to background tasks, because asyncio only keeps weak ones and could drop a task mid-run.
        self._tasks: set[asyncio.Task] = set()
        # The tasks that are running an analysis now, each with its server, for `on_guild_remove`.
        self._reading: dict[asyncio.Task, int] = {}
        # Servers whose saved run goes on by itself when Discord has them again: the ones in an outage, and the ones WordCounter was removed from.
        self._away: set[int] = set()
        self._closed = False

    async def cog_load(self) -> None:
        # When the cog is loaded after the bot is already ready, on_ready won't fire for it, so start up now.
        if self.bot.is_ready():
            self._spawn(self._startup())

    async def cog_unload(self) -> None:
        # Cancels every analysis, whether this cog spawned it or a button press is running it, even one still loading members, and refuses new ones. Then it waits for them to stop. What a crawl counted since its last checkpoint is read again when the run resumes. Without the wait, a reloaded cog could resume the run while the old crawl is still saving, and count a message twice.
        self._closed = True
        await background.close_all(self._tasks, "analysis", UNLOAD_WAIT)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Spawned, so cog_unload cancels a start-up that is still waiting for the database.
        self._spawn(self._startup())

    async def _startup(self) -> None:
        """Runs start-up once per process, trying again while it fails, because a reconnect that resumes the session never fires on_ready again: a start during a database outage would otherwise never resume the interrupted runs."""
        if self._started_up:
            return
        self._started_up = True
        wait = STARTUP_RETRY_SECONDS
        while not self._closed:
            try:
                await self._start_up_once()
                return
            except Exception as error:
                log.warning(
                    "AnalyzeChat start-up failed (%s: %s); trying again in %.0f s",
                    type(error).__name__,
                    error,
                    wait,
                    exc_info=wait == STARTUP_RETRY_SECONDS,
                )
                await asyncio.sleep(wait)
                wait = min(wait * 2, STARTUP_RETRY_MAX_SECONDS)

    async def _start_up_once(self) -> None:
        # A server with tracking on needs an open tracking period, because the crawl skips messages inside one as already counted live. Checked in bulk here at launch, starting when the bot joined, for any server that has none.
        began = time.monotonic()
        guild_starts = {
            guild.id: discord.utils.time_snowflake(guild.me.joined_at)
            for guild in self.bot.guilds
            if guild.me is not None and guild.me.joined_at is not None
        }
        await self.bot.db.ensure_tracking_periods(guild_starts)
        resumed = 0
        for guild_id in await self.bot.db.list_analysis_runs():
            if guild_id in blacklist.ids(self.bot):
                # A ban deletes the server's data, so this one was saved around it.
                await self.bot.db.finish_analysis_run(guild_id, {}, ())
                continue
            if self._resume_when_there(guild_id):
                resumed += 1
        log.info(
            "AnalyzeChat start-up checked %d servers and resumed %d runs in %.1f s",
            len(guild_starts),
            resumed,
            time.monotonic() - began,
        )

    def _unreachable(self, guild_id: int) -> bool:
        """Whether Discord has nothing to read of this server right now: WordCounter isn't in it, it is in an outage, or its member list doesn't have the bot yet. Its channels would all look gone or closed."""
        guild = self.bot.get_guild(guild_id)
        return guild is None or guild.unavailable or guild.me is None

    async def _was_removed(self, guild_id: int) -> bool:
        """Asks Discord whether WordCounter is still in the server. After a removal every channel refuses it, which can be answered before the gateway says so."""
        try:
            await self.bot.fetch_guild(guild_id, with_counts=False)
        except discord.Forbidden, discord.NotFound:
            return True
        except DISCORD_REST_ERRORS:
            return False
        return False

    def _resume_when_there(self, guild_id: int) -> bool:
        """Goes on with a server's saved run, or leaves it for `on_guild_available` or `on_guild_join` while the server can't be reached. Returns whether it went on."""
        if self._unreachable(guild_id):
            self._away.add(guild_id)
            return False
        if not self._reserve(guild_id):
            return False
        self._away.discard(guild_id)
        log.info("Resuming interrupted analysis in guild %s", guild_id)
        # Spawned instead of awaited: a crawl can run for hours, and each server's run must go on alongside the others.
        self._spawn(self._resume(self.bot.get_guild(guild_id)))
        return True

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        # Also sent for every server at start-up, so only those known to be waiting read the database.
        if guild.id in self._away and not self._closed:
            self._resume_when_there(guild.id)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.on_guild_available(guild)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # Every channel left to read would be refused now, and the run would end with its members marked analyzed unread. Stopped here, a saved run stays at its last checkpoint and goes on if WordCounter is invited back.
        for task in [task for task, guild_id in self._reading.items() if guild_id == guild.id]:
            self._away.add(guild.id)
            task.cancel()

    def _reserve(self, guild_id: int) -> bool:
        """Synchronously claims `guild_id` in `running_guilds` before any await, returning False if already running."""
        if guild_id in self.running_guilds:
            return False
        self.running_guilds[guild_id] = set()
        return True

    def _forgotten(self, guild_id: int) -> set[int]:
        """The IDs this server's running analysis leaves out, or an empty set when none runs."""
        return self.running_guilds.get(guild_id, set())

    def _guild_blocked(self, guild_id: int) -> bool:
        """Whether this server's data was deleted during its run or the server is blacklisted."""
        return guild_id in self._forgotten(guild_id) or guild_id in blacklist.ids(self.bot)

    def _stop_if_over(self, guild_id: int, user_id: int) -> None:
        """Raises AnalysisCancelled when this member's or their server's data was deleted during the server's run, or the server was banned."""
        if user_id in self._forgotten(guild_id) or self._guild_blocked(guild_id):
            raise AnalysisCancelled

    def _still_counted(self, guild_id: int, user_ids: Iterable[int]) -> Iterator[int]:
        """The members whose data wasn't deleted during this server's run and who aren't banned. A generator, so a database write asks once it holds the flush lock, which a deletion holds too."""
        forgotten = self._forgotten(guild_id)
        return (user_id for user_id in user_ids if user_id not in forgotten and user_id not in blacklist.ids(self.bot))

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """Makes every running analysis drop a user, or a server's own analysis stop: the counts it holds in memory for that id aren't saved, and it stops counting that user's messages. A data deletion (`stored_data.delete`) calls it before the delete. A write that already took its counts and is waiting for the database's flush lock (which the deletion holds too) checks again when it gets the lock (`WithoutForgotten`, and the checkpoint's totals). An interrupted run isn't running, so it has nothing in memory to drop and this does nothing: the data deletion takes the ID out of its saved row and notes it there for a swears run (`stored_data.ID_LISTS`), and calls this again after it, in case the run was resumed in between from the row as it was before."""
        for guild_id, forgotten in self.running_guilds.items():
            # A swears run saves this set, so a server's ID goes only into its own run's, which is over.
            if kind == "user" or guild_id == target_id:
                forgotten.add(target_id)

    def _finished(self, guild_id: int) -> None:
        """Marks a server's analysis as over, with the IDs it left out."""
        self.running_guilds.pop(guild_id, None)

    async def _resume(self, guild: discord.Guild) -> None:
        """Continues an interrupted run after a restart. Only the saved message IDs survive a restart, so progress is shown by editing that message."""
        self._reserve(guild.id)
        try:
            try:
                record = await self.bot.db.get_analysis_run(guild.id)
            except Exception as error:
                if not goes_on_after(error):
                    raise
                # Nothing can be said on the card, because only the saved run knows which message that is.
                resilience.tracker("database").record_failure(error, "resuming an analysis")
                self._spawn(self._resume_later(guild.id))
                return
            if record is None:
                return
            channel = guild.get_channel_or_thread(record["status_channel_id"] or 0)
            message = None
            if channel is not None and record["status_message_id"] and hasattr(channel, "get_partial_message"):
                message = channel.get_partial_message(record["status_message_id"])
            await self._run_crawl(guild, StatusMessage(message), record)
        finally:
            self._finished(guild.id)

    async def _resume_later(self, guild_id: int) -> None:
        """Goes on with a server's saved run once the database answers again, unless it is gone by then or somebody's command went on with it."""
        backoff = resilience.Backoff(CRAWL_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
        while not self._closed:
            await asyncio.sleep(backoff.next_delay())
            try:
                saved = await self.bot.db.saved_analysis(guild_id)
            except Exception as error:
                if not goes_on_after(error):
                    raise
                resilience.tracker("database").record_failure(error, "resuming an analysis")
                continue
            if saved is not None:
                self._resume_when_there(guild_id)
            return

    async def _blocked_reason(self, interaction: discord.Interaction) -> str | None:
        """Returns why the command can't run (not a manager, tracking is off, nothing is counted, or an analysis is already running), or None when it can."""
        reason = manager_check_error(interaction)
        if reason:
            return reason
        reason = await self._off_reason(interaction.guild.id, "server")
        if reason:
            return reason
        if interaction.guild.id in self.running_guilds:
            return "An analysis is already running in this server. Wait for it to finish."
        return None

    async def _off_reason(self, guild_id: int, kind: str) -> str | None:
        """Why a run of this kind has nothing to read: tracking is off or no kind of count is on, or for swears the jar is off. None when it has."""
        if kind == "swears":
            return None if (await self.bot.db.jar_settings(guild_id))["enabled"] else JAR_OFF_MESSAGE
        if not await self.bot.db.has_tracking_enabled(guild_id):
            return TRACKING_OFF_MESSAGE
        # Members analyzed while nothing counts would be left out of the next analysis, with nothing counted for them.
        return None if (await self.bot.db.get_rules(guild_id)).counts_anything() else NOTHING_COUNTED_MESSAGE

    async def _begin(self, interaction: discord.Interaction) -> bool:
        """The start of every analysis command. Someone who isn't a manager is turned away at once, with no database read, and so is a command in a channel where the bot couldn't keep its card up to date. Everyone else's interaction is deferred, because the checks that follow read the database and can wait behind a running analysis' saves, which would push the first answer past Discord's 3 seconds. Returns False after refusing."""
        reason = manager_check_error(interaction) or card_refusal(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return False
        await interaction.response.defer()
        return True

    async def _send(self, interaction: discord.Interaction, view: discord.ui.LayoutView) -> discord.Message:
        """Replies to the command and returns the sent message. An interaction that was already deferred can only be answered with a follow-up."""
        if interaction.response.is_done():
            return await interaction.followup.send(view=view, wait=True)
        await interaction.response.send_message(view=view)
        return await interaction.original_response()

    @tracked
    async def _resume_interrupted(
        self, interaction: discord.Interaction, expected_kind: str, target_id: int | None = None
    ) -> bool:
        """Every command calls this after its checks and before starting a run. A run that was interrupted in this server is continued here when it is of `expected_kind` and, for one member, of `target_id`; another one is explained instead. Returns False when nothing stands in the way of a new run, which includes a run with no member left to count, which is removed, and a swear run whose jar was turned off, which is ended with what it has counted."""
        # Asked before the server is claimed, so somebody else's command in that moment isn't told that an analysis is running.
        if interaction.guild.id not in self.running_guilds and not await self.bot.db.saved_analysis(
            interaction.guild.id
        ):
            return False
        if not self._reserve(interaction.guild.id):
            await private_followup(
                interaction,
                error_view("An analysis is already running in this server. Wait for it to finish."),
            )
            return True
        guild = interaction.guild
        try:
            record = await self.bot.db.get_analysis_run(guild.id)
            if record is None:
                return False
            kind = record["kind"]
            left = record["members"] - blacklist.ids(self.bot)
            if kind != "swears" and not left:
                await self.bot.db.finish_analysis_run(guild.id, {}, ())
                return False
            member_id = next(iter(left)) if kind == "member" else None
            # Someone who left can't be picked in the command, so their run goes on whoever was asked for, or it would stand in the way for good.
            if kind != expected_kind or (member_id not in (None, target_id) and guild.get_member(member_id)):
                off = await self._off_reason(guild.id, kind) if kind != expected_kind else None
                if off and kind == "swears":
                    # Its own command is refused while the jar is off, so it would stand in the way for good. What it read is noted, so a later swear run counts the rest and nothing twice.
                    read = CrawlRun(guild.id, record, LiveCoverage([], {}, record["cutoff"]), set()).swear_history()
                    await self.bot.db.finish_analysis_run(guild.id, {}, (), None, read)
                    return False
                await private_followup(interaction, interrupted_view(kind, member_id, off))
                return True
            label = run_label(kind, member_id)
            sent = await self._send(
                interaction,
                create_v2_view(
                    "Resuming",
                    f"An earlier analysis of {label} in this server was interrupted. Picking it up where it stopped.",
                    color=WARNING_COLOR,
                ),
            )
            # The sent message itself can only be edited while the interaction lasts, 15 minutes, and one looked up in its channel for as long as it exists.
            channel = interaction.channel or sent.channel
            message = channel.get_partial_message(sent.id) if hasattr(channel, "get_partial_message") else None
            if message is not None:
                try:
                    # Saved before the run starts, so a resume after another restart edits this message and not the old one.
                    await self.bot.db.set_analysis_run_message(guild.id, message.channel.id, message.id)
                except Exception:
                    # Only that restart would miss it. The run itself says on this message when the database can't be used.
                    log.warning(
                        "Could not save the status message of the analysis in guild %s", guild.id, exc_info=True
                    )
            await self._run_crawl(guild, StatusMessage(message, interaction), record)
            return True
        finally:
            self._finished(guild.id)

    async def _load_members(self, guild: discord.Guild, user_ids: Collection[int] | None = None) -> discord.Guild:
        """Has Discord send the server's members, or only those of `user_ids` that the cache doesn't hold. Returns the server's object that has them. When Discord doesn't answer, the run goes on with the members there are."""
        for _ in range(2):
            missing = [user_id for user_id in user_ids or () if guild.get_member(user_id) is None]
            if missing or (user_ids is None and not guild.chunked):
                try:
                    if missing and len(missing) <= MEMBERS_PER_QUERY:
                        await guild.query_members(user_ids=missing, limit=len(missing), cache=True)
                    else:
                        await guild.chunk()
                except (TimeoutError, discord.ClientException) as error:
                    log.warning("Could not load the member list for guild %s: %s", guild.id, error)
            current = self.bot.get_guild(guild.id)
            if current is None or current is guild:
                break
            # A new gateway session replaced the server, and a list that was still coming stopped there. Members missing from it would be left out of the analysis without a word, so the new one is asked, once.
            guild = current
        return guild

    async def _with_roles(self, guild: discord.Guild, user_ids: Collection[int]) -> discord.Guild:
        """Loads the members to count when the server's rules go by roles. A past message says who wrote it but not which roles they have, so someone missing from the cache would be counted as having none, as somebody who left the server is. Returns the server's object that has them."""
        if (await self.bot.db.get_rules(guild.id)).uses_roles:
            return await self._load_members(guild, user_ids)
        return guild

    async def _pending_members(self, guild: discord.Guild) -> tuple[list[discord.Member], int]:
        """Returns the members still to analyze and how many humans were skipped as already analyzed. Bots, banned members and members the server ignores are never counted: marked as analyzed, one who isn't ignored any more could not be counted later."""
        # Every member has to be cached to know who is pending. Loading a big server's list can take longer than 3 seconds, which is why `whole_server` defers first.
        guild = await self._load_members(guild)
        analyzed = await self.bot.db.get_analyzed_users(guild.id)
        settings = (await self.bot.db.get_rules(guild.id)).settings
        banned = blacklist.ids(self.bot)
        humans = [
            member
            for member in guild.members
            if not member.bot and member.id not in banned and not ignored_reason(settings, author_of(member))
        ]
        pending = [member for member in humans if member.id not in analyzed]
        return pending, len(humans) - len(pending)

    async def _load_scope(self, guild: discord.Guild) -> tuple[ChannelScope, list[str]]:
        # Taken before the lists are read, so a list changed at the same moment counts as changed after.
        read_at = now_snowflake()
        watched, ignored = await self.bot.db.get_guild_tracking_config(guild.id)
        scope = ChannelScope(guild, watched, ignored)
        scope.read_at = read_at
        scope.rules = await self.bot.db.get_rules(guild.id)
        return scope, [rule.keyword for rule in scope.rules.keywords if scope.rules.settings.track_keywords]

    async def _load_jar_scope(self, guild: discord.Guild) -> tuple[ChannelScope, dict[str, Any]]:
        """Returns where the server's swear jar listens, and the jar as read for it (`jar_bundle`)."""
        jar = await self.bot.db.jar_bundle(guild.id, include_tracking=True)
        skips = bool(jar["settings"]["skip_age_restricted"])
        return ChannelScope(guild, jar["watched"], jar["ignored"], jar["rules"], skips), jar

    async def _coverage(self, scope: ChannelScope, cutoff: int, authors: Collection[int]) -> LiveCoverage:
        periods, resets, scope.lists = await self.bot.db.get_settled_history(scope.guild.id)
        # A reset this waited for is one the analysis comes after.
        scope.read_at = max([scope.read_at, *(at + 1 for at in resets.values())])
        return LiveCoverage(periods, resets, cutoff, authors=authors, left_out=scope.left_out, widened=scope.widened())

    async def _jar_coverage(self, scope: ChannelScope, cutoff: int) -> LiveCoverage:
        """A swear run skips what is counted already, live or by an earlier run, and has no reset markers."""
        periods, history, scope.lists = await self.bot.db.jar_counted(scope.guild.id)
        return LiveCoverage(periods, {}, cutoff, history=history, left_out=scope.left_out, widened=scope.widened())

    def _pause_if_unreachable(self, guild_id: int) -> None:
        if self._unreachable(guild_id):
            raise AnalysisPaused(UNREACHABLE_MESSAGE, waits=True)

    @contextlib.asynccontextmanager
    async def _live_status(
        self, status: StatusMessage, render: Callable[[], discord.ui.LayoutView]
    ) -> AsyncGenerator[None]:
        """Edits the progress message every PROGRESS_INTERVAL seconds while the block runs. `render` builds a fresh view each time. The refresh task is stopped however the block ends. A card that can't be drawn is logged once and tried again at the next edit, because the numbers it shows are only for looking at: an error raised here would make a run that was saved look failed."""

        async def refresh() -> None:
            logged = False
            while True:
                try:
                    await status.refresh(render())
                except Exception:
                    if not logged:
                        log.exception("Could not show the progress of an analysis")
                    logged = True
                await asyncio.sleep(PROGRESS_INTERVAL)

        task = asyncio.create_task(refresh())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _save_when_it_can(
        self,
        save: Callable[[], Awaitable[bool]],
        progress: Progress,
        what: str,
        undo: Callable[[], None] = lambda: None,
    ) -> bool:
        """Runs the last write of an analysis and returns what it returns. While the database can't be reached it is tried again, after a wait that doubles from CRAWL_RETRY_SECONDS to CRAWL_RETRY_MAX_SECONDS, for as long as it takes; `undo` is called after each failure, and `what` names the write in the log. A write that may have been saved isn't tried again (`resilience.is_transient_error`)."""
        backoff = resilience.Backoff(CRAWL_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
        while True:
            try:
                return await save()
            except Exception as error:
                if not resilience.is_transient_error(error):
                    raise
                undo()
                resilience.tracker("database").record_failure(error, what)
                progress.note = "Waiting for the database to save the results."
                await asyncio.sleep(backoff.next_delay())

    async def _search_turn(self) -> None:
        """Waits for this request's turn to search. The turns of all servers are SEARCH_INTERVAL apart and given out in the order they are asked for, with no lock held, so a request that takes long or waits out a rate limit holds up only its own server."""
        now = time.monotonic()
        self.last_search = max(now, self.last_search + SEARCH_INTERVAL)
        await asyncio.sleep(self.last_search - now)

    async def _search(self, guild_id: int, author_id: int, before: int, progress: Progress) -> dict[str, Any]:
        """Asks Discord's message search for one page of a member's messages older than the snowflake `before`, newest first, and returns the response. It raises SearchUnavailable when the request is rejected, keeps failing, or the search index isn't ready, and AnalysisCancelled when the member's or the server's data is deleted meanwhile."""
        # discord.py has no method for searching a server's messages, so the request is made by hand through its HTTP client.
        route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id)
        params = {
            "author_id": author_id,
            "max_id": before,
            "sort_by": "timestamp",
            "sort_order": "desc",
            "limit": SEARCH_PAGE_SIZE,
            "include_nsfw": "true",
        }
        waited = 0.0
        backoff = resilience.Backoff(SEARCH_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
        while True:
            asked_at = time.monotonic()
            try:
                await self._search_turn()
                self._stop_if_over(guild_id, author_id)
                # Not given a time limit of its own: discord.py waits out a rate limit in here, and one for the whole bot stays on for good when its wait is cancelled.
                data = await self.bot.http.request(route, params=params)
            except DISCORD_REST_ERRORS as error:
                # A refusal won't fix itself, so give up on search. Rate limits, server errors and lost connections are retried with a growing delay.
                if not can_pass(error):
                    raise SearchUnavailable(f"search was rejected: {error}") from error
                if backoff.tries + 1 >= SEARCH_MAX_FAILURES:
                    raise SearchUnavailable(f"search kept failing: {error}") from error
                self._stop_if_over(guild_id, author_id)
                await asyncio.sleep(wait_after(error, backoff, "searching a member's messages"))
                continue
            answered(backoff)

            # A response without a `messages` field, or with doing_deep_historical_index set, means Discord is still building the index. Wait and ask again.
            if isinstance(data, dict) and "messages" in data and not data.get("doing_deep_historical_index"):
                progress.note = ""
                progress.searching += time.monotonic() - asked_at
                return data

            delay = max(5.0, float(data.get("retry_after") or 0)) if isinstance(data, dict) else 5.0
            waited += delay
            if waited > INDEX_WAIT_LIMIT:
                raise SearchUnavailable("the search index is not ready")
            progress.note = "Discord is still indexing this server's messages. Waiting before trying again."
            self._stop_if_over(guild_id, author_id)
            await asyncio.sleep(delay)

    @staticmethod
    def _author_hits(data: dict[str, Any], author_id: int, before: int) -> dict[int, dict[str, Any]]:
        """Returns {message_id: payload} for the real hits in a search response that were written by `author_id` and are older than `before`."""
        author = str(author_id)
        hits: dict[int, dict[str, Any]] = {}
        # Each group can hold messages from around a hit, marked hit False or not marked at all. One taken for a hit would move the search past everything sent between the two, so in a group where anything is marked only what is marked True counts.
        for group in data.get("messages") or []:
            marked = any("hit" in payload for payload in group)
            for payload in group:
                if (marked and payload.get("hit") is not True) or payload.get("author", {}).get("id") != author:
                    continue
                message_id = int(payload["id"])
                if message_id < before:
                    hits[message_id] = payload
        return hits

    async def _search_window(
        self,
        guild: discord.Guild,
        author: Author,
        before: int,
        seen: set[int],
        tally: Tally,
        coverage: LiveCoverage,
        scope: ChannelScope,
        progress: Progress,
    ) -> tuple[dict[int, dict[str, Any]], int]:
        """Fetches one search page and tallies the hits not seen before. Returns the page's hits and how many were new. `author` is the member with the roles they have now, because a search result doesn't say them. `seen` holds the message IDs already handled, so windows that overlap don't count a message twice."""
        author_id = author.user_id
        self._stop_if_over(guild.id, author_id)
        data = await self._search(guild.id, author_id, before, progress)
        self._stop_if_over(guild.id, author_id)
        progress.pages += 1
        if not progress.total:
            progress.total = int(data.get("total_results") or 0)
        scope.learn_threads(data.get("threads") or [])
        hits = self._author_hits(data, author_id, before)
        new = 0
        for message_id, payload in hits.items():
            if message_id in seen:
                continue
            seen.add(message_id)
            new += 1
            if payload.get("type", 0) not in COUNTED_MESSAGE_TYPES:
                continue
            found_in = int(payload["channel_id"])
            channel_id = await scope.resolve(found_in)
            # A message the live counter already counted isn't missing, so it doesn't list its thread.
            if (
                found_in in scope.unknown
                and found_in not in progress.unreadable
                and coverage.counts(author_id, found_in, message_id)
            ):
                progress.unreadable.append(found_in)
            if channel_id is None or not coverage.counts(author_id, channel_id, message_id, sent_in=found_in):
                continue
            files = len(payload.get("attachments") or [])
            stickers = len(payload.get("sticker_items") or payload.get("stickers") or [])
            heard = message_id if coverage.heard(author_id, channel_id, message_id, sent_in=found_in) else 0
            stats = scope.measure(payload.get("content") or "", files, stickers, found_in, author, heard)
            sent = discord.utils.snowflake_time(message_id)
            tally.add(channel_id, sent, stats, scope.day_of(sent))
        progress.found = len(seen)
        return hits, new

    async def _search_member(
        self,
        guild: discord.Guild,
        author: Author,
        coverage: LiveCoverage,
        tally: Tally,
        scope: ChannelScope,
        progress: Progress,
    ) -> None:
        """Counts one member's past messages with search, paging back from `coverage.scan_before`. A page that comes back short while the search's total says more exist is searched again, up to SEARCH_RECHECKS more passes and MAX_RECHECK_WINDOWS per sweep. An empty page is searched again only when at least a page's worth is missing: a spurious empty page partway back leaves that much uncounted, while a total that is merely a little high would cost two more searches for nothing."""
        seen: set[int] = set()
        starts = [coverage.scan_before]
        for sweep in range(1 + SEARCH_RECHECKS):
            short_windows: list[int] = []
            for cursor in starts:
                while True:
                    hits, new = await self._search_window(guild, author, cursor, seen, tally, coverage, scope, progress)
                    # Remember where this window started, capping recheck breadth.
                    missing = progress.total - len(seen)
                    if (
                        len(hits) < SEARCH_PAGE_SIZE
                        and missing > 0
                        and (hits or missing >= SEARCH_PAGE_SIZE)
                        and len(short_windows) < MAX_RECHECK_WINDOWS
                    ):
                        short_windows.append(cursor)
                    # In a recheck pass a window stops as soon as a page brings nothing new.
                    if not hits or (sweep and not new):
                        break
                    cursor = min(hits)
            if not short_windows or len(seen) >= progress.total:
                return
            starts = short_windows

    async def _crawl_targets(
        self, guild: discord.Guild, scope: ChannelScope, progress: Progress
    ) -> list[HistoryChannel]:
        """Lists every channel and thread to read: the tracked channels the bot can read and their active and archived threads, without the kinds the server doesn't count. Tracked channels it can't read are added to `progress.unreadable`, or to `progress.hidden` when Discord hides them from the bot and no manager put the channel itself on a list, and so are threads it can't read in a channel it can. Channels whose threads couldn't all be listed are added to `progress.unlisted` when Discord refused it, and to `progress.failed` when it kept failing: neither is saved, because a run that is resumed lists them all again. Raises AnalysisCancelled when the server's data was deleted or it was banned meanwhile."""
        me = guild.me
        if me is None:
            return []
        targets: list[HistoryChannel] = []
        parents: list[discord.TextChannel | discord.ForumChannel] = []
        listed_ids = scope.watched | set(scope.jar_rules or ())
        for channel in guild.channels:
            if not isinstance(channel, TRACKABLE_TYPES) or not scope.check(channel)[0]:
                continue
            if is_hidden(channel) and channel.id not in listed_ids:
                progress.hidden.add(channel.id)
                continue
            if not can_read(channel, me):
                progress.unreadable.append(channel.id)
                continue
            if isinstance(channel, HISTORY_CHANNEL_TYPES):
                targets.append(channel)
            if isinstance(channel, discord.ForumChannel) or (
                isinstance(channel, discord.TextChannel) and scope.counts_kind("thread")
            ):
                parents.append(channel)

        # The cache only has threads the bot has seen, so ask Discord for the active ones too. Archived threads are listed per channel below.
        threads: dict[int, discord.Thread] = {thread.id: thread for thread in guild.threads}
        # One clock for all the listings, started again whenever one gets on, so an outage is waited out once and not once per channel.
        working_at = time.monotonic()
        # How many listings in a row were given up.
        given_up = 0

        def missed(ids: list[int], parent_ids: Iterable[int]) -> None:
            ids.extend(parent_id for parent_id in parent_ids if parent_id not in ids)

        async def listed(read: Callable[[], Awaitable[None]], where: str) -> bool | None:
            """Runs one listing, tried again as a channel's read is while the error can pass. Returns True when it was read to its end, None when Discord refused it and False when Discord kept failing. Raises AnalysisCancelled when the server's data was deleted or it was banned."""
            nonlocal working_at, given_up
            backoff = resilience.Backoff(CRAWL_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
            while True:
                if self._guild_blocked(guild.id):
                    raise AnalysisCancelled
                got_on_at = working_at
                try:
                    await read()
                except DISCORD_REST_ERRORS as error:
                    if not can_pass(error):
                        log.warning("Discord refused to list %s: %s", where, error)
                        return None
                    failing_for = time.monotonic() - working_at
                    if failing_for >= CRAWL_GIVE_UP_SECONDS:
                        log.warning("Giving up on listing %s after %.0f s: %s", where, failing_for, error)
                        given_up += 1
                        return False
                    if working_at != got_on_at:
                        answered(backoff)
                    await asyncio.sleep(wait_after(error, backoff, f"listing {where}"))
                else:
                    answered(backoff)
                    working_at, given_up = time.monotonic(), 0
                    return True

        async def active() -> None:
            threads.update((thread.id, thread) for thread in await guild.active_threads())

        async def archived(parent: discord.TextChannel | discord.ForumChannel, options: dict[str, Any]) -> None:
            """Lists a channel's archived threads, newest first. `options` keeps the last one it got to, so the next try goes on from there."""
            nonlocal working_at
            async for thread in parent.archived_threads(limit=None, **options):
                threads[thread.id] = thread
                # Discord pages the joined private threads by their ids, and all others by when they were archived.
                options["before"] = thread if options.get("joined") else thread.archive_timestamp
                working_at = time.monotonic()

        threads_count = scope.counts_kind("thread") or scope.counts_kind("forum_post")
        if threads_count and await listed(active, f"active threads in guild {guild.id}") is False:
            missed(progress.failed, (parent.id for parent in parents))

        for number, parent in enumerate(parents):
            if given_up >= LISTINGS_GIVEN_UP:
                missed(progress.failed, (left.id for left in parents[number:]))
                break
            listings: list[dict[str, Any]] = [{}]
            # An announcement channel is a TextChannel too, but has no private threads.
            if isinstance(parent, discord.TextChannel) and not parent.is_news():
                # Private archived threads are only all listed with Manage Threads. Without it Discord lists the ones the bot has joined.
                listings.append({"private": True, "joined": not parent.permissions_for(me).manage_threads})
            for options in listings:
                outcome = await listed(
                    functools.partial(archived, parent, options), f"archived threads in channel {parent.id}"
                )
                if outcome is None:
                    missed(progress.unlisted, [parent.id])
                elif not outcome:
                    missed(progress.failed, [parent.id])
                    break

        closed = progress.hidden.union(progress.unreadable)
        for thread in threads.values():
            if not scope.check(thread)[0]:
                continue
            if can_read(thread, me):
                targets.append(thread)
            elif thread.parent_id not in closed:
                progress.unreadable.append(thread.id)
                # Whether anything in it is left to count is asked by its id, which the cache may not know.
                scope.thread_parents[thread.id] = thread.parent_id
                scope.left_out(thread)
        return targets

    async def _crawl_channel(
        self,
        channel: HistoryChannel,
        run: CrawlRun,
        scope: ChannelScope,
        progress: Progress,
    ) -> None:
        """Reads the part of one channel's history that needs counting (`LiveCoverage.reads`), from its end or from the channel's saved cursor back to its oldest message, and tallies into `run`. The outcome is done, unreadable or failed. A cancel leaves it unset, so the channel isn't marked finished and resumes from its last checkpointed cursor."""
        # Threads are credited to their parent channel.
        effective_id = scope.check(channel)[1]
        oldest, end = run.coverage.reads(effective_id, sent_in=channel.id) or (run.cutoff, run.cutoff)
        before: discord.abc.Snowflake = discord.Object(id=run.cursors.get(channel.id, end))
        outcome: str | None = None
        progress.active.add(channel.id)
        try:
            attempt = 0
            backoff = resilience.Backoff(CRAWL_RETRY_SECONDS, 2.0, CRAWL_RETRY_MAX_SECONDS)
            failing_since: float | None = None
            while not run.nobody_left():
                await run.may_read.wait()
                attempt += 1
                started_from = before.id
                try:
                    # One of the slots all servers share is held for one page at a time, never while waiting to try again.
                    async with self.crawl_slots:
                        room = HISTORY_PAGE_SIZE
                        let_go = time.monotonic()
                        async for message in channel.history(limit=HISTORY_PAGE_SIZE, before=before):
                            if run.nobody_left():
                                return
                            if message.id < oldest:
                                break
                            # The cursor moves and the message is tallied with no await in between, so a checkpoint never sees one without the other. A retry and the next page also continue from here.
                            before = discord.Object(id=message.id)
                            run.cursors[channel.id] = message.id
                            progress.read += 1
                            room -= 1
                            self._count_message(channel, effective_id, message, run, scope)
                            # discord.py hands over a page's messages with no await in between, so a page of long ones would hold up everything else the bot does.
                            if time.monotonic() - let_go >= CRAWL_BUSY_SECONDS:
                                await asyncio.sleep(0)
                                let_go = time.monotonic()
                    answered(backoff)
                    if room:
                        # A page that isn't full is the last one.
                        outcome = "done"
                        return
                    attempt, failing_since = 0, None
                except discord.Forbidden, discord.NotFound:
                    # Access was lost or the channel was deleted during the run, so it isn't retried, unless WordCounter was removed from the whole server.
                    if await self._was_removed(run.guild_id):
                        raise AnalysisPaused(UNREACHABLE_MESSAGE, waits=True) from None
                    outcome = "unreadable"
                    progress.unreadable.append(channel.id)
                    return
                except DISCORD_REST_ERRORS as error:
                    now = time.monotonic()
                    if before.id != started_from:
                        # Messages were read before this failure, so the clock and the wait start again.
                        answered(backoff)
                        failing_since, attempt = None, 1
                    failing_since = now if failing_since is None else failing_since
                    passes = can_pass(error)
                    if (now - failing_since >= CRAWL_GIVE_UP_SECONDS) if passes else attempt >= CRAWL_ATTEMPTS:
                        log.warning(
                            "Reading channel %s failed; giving up on it after %.0f s (%s)",
                            channel.id,
                            now - failing_since,
                            error,
                        )
                        outcome = "failed"
                        progress.failed.append(channel.id)
                        return
                    if passes:
                        wait = wait_after(error, backoff, f"reading channel {channel.id}")
                    else:
                        wait = backoff.next_delay()
                        log.warning(
                            "Discord refused to have channel %s read (attempt %s): %s; trying again in %.0f s",
                            channel.id,
                            attempt,
                            error,
                            wait,
                        )
                    await asyncio.sleep(wait)
        finally:
            progress.active.discard(channel.id)
            # A cancelled task leaves outcome as None, so the channel isn't marked finished and resumes from its last checkpointed cursor.
            if outcome is not None:
                if outcome == "done":
                    run.cursors.pop(channel.id, None)
                run.finished[channel.id] = outcome
                progress.channels_done += 1

    def _count_message(
        self,
        channel: HistoryChannel,
        effective_id: int,
        message: discord.Message,
        run: CrawlRun,
        scope: ChannelScope,
    ) -> None:
        """Tallies one message of a channel's history into `run`, under the channel `effective_id`, when it counts for this run."""
        author_id = message.author.id
        if author_id in blacklist.ids(self.bot) or author_id in run.forgotten:
            return
        if run.counts_swears:
            if (
                not message.author.bot
                and not posted_by_discord(message)
                and run.coverage.counts(0, effective_id, message.id, sent_in=channel.id)
            ):
                run.add_swears(author_id, effective_id, message.content)
            return
        # Only the members this run is analyzing are counted. Anyone analyzed earlier isn't in `authors`, so they aren't counted twice.
        if (
            author_id not in run.authors
            or posted_by_discord(message)
            or not run.coverage.counts(author_id, effective_id, message.id, sent_in=channel.id)
        ):
            return
        heard = run.coverage.heard(author_id, effective_id, message.id, sent_in=channel.id)
        stats = scope.measure(
            message.content,
            len(message.attachments),
            len(message.stickers),
            channel,
            run.author(message),
            message.id if heard else 0,
        )
        run.tally(author_id).add(effective_id, message.created_at, stats, scope.day_of(message.created_at))

    async def _load_jar_matcher(self, guild_id: int, jar: dict[str, Any] | None = None) -> SwearMatcher:
        """Builds or fetches the cached swear matcher for a server's current word list and languages, from `jar` (`jar_bundle`) when the caller has just read it."""
        jar = jar or await self.bot.db.jar_bundle(guild_id)
        # Built in a thread so it can't hold up the event loop.
        return await asyncio.to_thread(matcher_for, tuple(jar["overrides"]), languages_for(jar["settings"]))

    async def _checkpoint(self, run: CrawlRun, progress: Progress) -> None:
        """Saves the crawl's progress. Raises AnalysisCancelled when the run was deleted, and AnalysisPaused with nothing saved while the server can't be reached, since its channels may only look closed. Either stops the crawl."""
        # flush() folds the unsaved counts into the totals, so it has to come before state() is read. Where the channels stand is copied in the same call, with no await in between, so it matches the counts saved with it. `state` is passed as a function so the write reads it when it has the database lock, as it does for the counts, and a member forgotten while it waited isn't saved in the totals either.
        if self._guild_blocked(run.guild_id):
            raise AnalysisCancelled
        self._pause_if_unreachable(run.guild_id)
        results = WithoutForgotten(run.flush(), run.forgotten)
        swears = WithoutForgotten(run.flush_swears(), run.forgotten)
        channels = run.moved_channels()
        try:
            saved = await self.bot.db.checkpoint_analysis_run(
                run.guild_id,
                results,
                channels,
                progress.read,
                run.state,
                swears,
                should_skip=lambda: self._guild_blocked(run.guild_id),
            )
        except Exception as error:
            if not resilience.is_transient_error(error):
                raise
            # The database can't be reached and nothing was saved (a failed COMMIT is CommitOutcomeUnknown, which isn't transient), so the counts go back into the run and the crawl reads on, until CHECKPOINTS_MISSED of them failed; the next checkpoint, CHECKPOINT_INTERVAL later, saves them with everything read since.
            run.restore()
            resilience.tracker("database").record_failure(error, "an /analyze_chat checkpoint")
            run.missed_checkpoints += 1
            if run.missed_checkpoints >= CHECKPOINTS_MISSED:
                run.may_read.clear()
                progress.note = "Waiting for the database to save what was read so far."
            return
        if not saved:
            raise AnalysisCancelled
        run.confirm_saved(channels)
        if run.missed_checkpoints:
            run.missed_checkpoints, progress.note = 0, ""
            run.may_read.set()
        if run.counts_swears:
            try:
                run.matcher = await self._load_jar_matcher(run.guild_id)
            except Exception as error:
                # The checkpoint is saved; the matcher that was read before keeps counting until the next one.
                if not resilience.is_transient_error(error):
                    raise
                resilience.tracker("database").record_failure(
                    error, "reloading the swear words of an /analyze_chat run"
                )

    async def _crawl(
        self,
        guild: discord.Guild,
        run: CrawlRun,
        scope: ChannelScope,
        progress: Progress,
    ) -> None:
        """Reads every target channel and thread, up to CRAWL_CONCURRENCY side by side, and saves a checkpoint every CHECKPOINT_INTERVAL seconds until they are all done. The caller makes the final write."""
        progress.used_history = True
        progress.note = "Listing channels and threads."
        listed = await self._crawl_targets(guild, scope, progress)
        for channel in listed:
            # The coverage asks by id, which isn't enough for an archived thread the first time.
            scope.left_out(channel)
        # A channel or thread with nothing left to count isn't read, and isn't missed when it can't be.
        targets = [
            channel
            for channel in listed
            if channel.id in run.finished or run.coverage.reads(scope.check(channel)[1], sent_in=channel.id)
        ]
        progress.unreadable = [
            channel_id
            for channel_id in progress.unreadable
            if channel_id in run.finished
            or run.coverage.reads(scope.thread_parents.get(channel_id, channel_id), sent_in=channel_id)
        ]
        progress.note = ""
        # Unreadable channels are recorded as finished, so a resumed run skips them.
        for channel_id in progress.unreadable:
            run.finished.setdefault(channel_id, "unreadable")
        # A channel the run was done with before Discord hid it wasn't left out. The others are looked for again after a restart, so nothing is saved for them.
        progress.hidden -= run.finished.keys()
        # Channels finished before a restart are skipped. The ones still being read continue from their saved cursor.
        remaining = [channel for channel in targets if channel.id not in run.finished]
        progress.channels_total = len(targets)
        progress.channels_done = len(targets) - len(remaining)

        waiting = iter(remaining)

        async def read_on() -> None:
            # Shared by the tasks, so each takes the next channel nobody has taken yet. A big server can have thousands of threads, too many for a task each.
            for channel in waiting:
                await self._crawl_channel(channel, run, scope, progress)

        tasks = [asyncio.create_task(read_on()) for _ in range(min(CRAWL_CONCURRENCY, len(remaining)))]
        reading = set(tasks)
        try:
            while reading:
                # Wakes every CHECKPOINT_INTERVAL seconds to save, and at once when a task fails.
                ended, reading = await asyncio.wait(
                    reading, timeout=CHECKPOINT_INTERVAL, return_when=asyncio.FIRST_EXCEPTION
                )
                for task in ended:
                    task.result()
                if reading:
                    await self._checkpoint(run, progress)
        finally:
            # When a task or a checkpoint raises, such as AnalysisCancelled, or the run itself is cancelled, the tasks still reading are stopped and waited for, so none goes on counting into a run that is over. An error one of them ends with then doesn't take the place of what stopped the crawl.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _progress_view(
        self,
        guild: discord.Guild,
        kind: str,
        authors: set[int],
        totals: Tally,
        credited: int,
        progress: Progress,
        swears: tuple[int, int] | None = None,
        target: discord.Member | None = None,
    ) -> discord.ui.LayoutView:
        """The card shown while a run goes on. `target` is the member of a one-member run as the command gave them, for when the cache doesn't have them."""
        lines: list[str] = []
        thumbnail = None
        if kind == "member":
            member_id = next(iter(authors))
            member = guild.get_member(member_id) or target
            thumbnail = member.display_avatar.url if member else None
            lines.append(f"<@{member_id}>")

        footer = f"Running for {format_duration(progress.elapsed)}"
        if progress.used_history:
            if progress.channels_total:
                lines.append(f"Channels and threads: **{progress.channels_done:,}** of **{progress.channels_total:,}**")
            lines.append(f"Messages read: **{progress.read:,}**")
            if progress.active:
                lines.append(f"Reading now: {mention_list(sorted(progress.active))}")
        elif progress.found > progress.total or not progress.total:
            # Discord's total is an estimate, and a search can find more than it.
            lines.append(f"Found **{progress.found:,}** messages")
        else:
            percent = progress.found * 100 // progress.total
            lines.append(f"Found **{progress.found:,}** of **{progress.total:,}** messages ({percent}%)")
            if progress.pages >= 2 and progress.total > progress.found:
                pages_left = math.ceil((progress.total - progress.found) / SEARCH_PAGE_SIZE)
                footer += f" · about {format_duration(pages_left * progress.searching / progress.pages)} left"

        if swears is not None:
            lines.append(f"Past swears found: **{swears[0]:,}** from {swears[1]:,} member(s)")
        else:
            counted = tally_line(totals, "nothing yet")
            lines.append(
                f"Counted for {credited:,} member(s): {counted}" if kind == "server" else f"Counted: {counted}"
            )
        if progress.note:
            lines.append(f"-# {progress.note}")
        return create_v2_view(
            "Counting past swears" if swears is not None else "Counting past messages",
            "\n".join(lines),
            thumbnail_url=thumbnail,
            footer=footer,
            color=WARNING_COLOR,
        )

    def _summary_view(
        self,
        guild: discord.Guild,
        kind: str,
        authors: set[int],
        totals: Tally,
        credited: int,
        keywords: list[str],
        progress: Progress,
        swears: tuple[int, int] | None = None,
        target: discord.Member | None = None,
    ) -> discord.ui.LayoutView:
        """The card of a finished run. `target` is as in `_progress_view`."""
        thumbnail = None
        if swears is not None:
            description = f"Added **{swears[0]:,}** past swears from {swears[1]:,} member(s) to the Swears leaderboard. Nobody was fined."
            fields = []
        elif kind == "member":
            member_id = next(iter(authors))
            member = guild.get_member(member_id) or target
            thumbnail = member.display_avatar.url if member else None
            description = f"<@{member_id}> is now marked as analyzed."
        else:
            description = (
                f"{len(authors):,} members are now marked as analyzed. {credited:,} of them had past messages."
            )

        if swears is None:
            nothing = (
                "Only the keywords below." if any(totals.keywords.values()) else "Nothing that wasn't counted already."
            )
            fields = [("Added", tally_line(totals, nothing))]
        if keywords and swears is None:
            fields.append(("Keywords", keyword_summary((k, totals.keywords.get(k, 0)) for k in keywords)))
        if progress.used_history:
            fields.append(
                ("Read", f"{progress.read:,} messages across {progress.channels_total:,} channels and threads")
            )
        if swears is not None:
            again = "run this again to add the swears there."
        else:
            again = "press **Allow re-analysis** in `/settings` → Data & Reset Tools and run this again to count what is missing."
        closed = progress.unreadable + progress.unlisted
        if closed and progress.used_history:
            needs = "The bot needs View Channel and Read Message History there, plus Connect for voice channels."
            fields.append(("Couldn't read", f"{mention_list(closed)}\n-# {needs} Once it has them, {again}"))
        elif progress.unreadable:
            fields.append(
                (
                    "Not counted",
                    f"{mention_list(progress.unreadable)}\n-# These were deleted or are closed to the bot, so the server's thread, forum and ignore settings can't be checked for them.",
                )
            )
        if progress.hidden:
            count = len(progress.hidden)
            fields.append(("Skipped", f"{count:,} channel{'' if count == 1 else 's'} WordCounter can't view"))
        if progress.failed:
            fields.append(
                (
                    "Stopped early",
                    f"{mention_list(progress.failed)}\n-# Discord kept returning errors for these, so some of their messages may be missing. Later, {again}",
                )
            )
        if progress.rules_changed:
            fields.append(
                (
                    "Settings changed",
                    "What this server counts was changed after this analysis began, and it was interrupted. What it read before the interruption is counted by the settings of that time, and the rest by the ones since.",
                )
            )
        if not progress.used_history and progress.found < progress.total:
            fields.append(
                (
                    "Not returned by Discord",
                    f"Search listed {progress.total:,} messages but returned {progress.found:,}. The gap is usually messages deleted during the run or in channels the bot can't see.",
                )
            )
        return create_v2_view(
            "Past swears added" if swears is not None else "Past messages added",
            description,
            fields=fields,
            thumbnail_url=thumbnail,
            footer=f"Took {format_duration(progress.elapsed)}",
            color=SUCCESS_COLOR,
        )

    @tracked
    async def _run_crawl(
        self,
        guild: discord.Guild,
        status: StatusMessage,
        record: dict[str, Any] | None = None,
        target: discord.Member | None = None,
    ) -> None:
        """Runs the saved analysis for a server to the end and shows the result. What it counts comes from the saved run's `record`, read here unless the caller has just read it, so a new run and a resume after a restart take the same path. `target` is the member of a new one-member run, as the command gave them."""
        self._reserve(guild.id)
        # Whether the run stopped for something Discord will say when it is over, whether the server was already out of reach then, and whether it stopped because the database can't be reached.
        waits = was_gone = database_gone = False
        try:
            record = record or await self.bot.db.get_analysis_run(guild.id)
            if record is None:
                return
            if self._guild_blocked(guild.id):
                raise AnalysisCancelled
            self._pause_if_unreachable(guild.id)
            # A reconnect replaces every server's object, and only the newest is kept up to date.
            guild = self.bot.get_guild(guild.id)
            if record["kind"] == "swears":
                scope, jar = await self._load_jar_scope(guild)
                keywords = []
                off = None if jar["settings"]["enabled"] else JAR_OFF_MESSAGE
            else:
                off = await self._off_reason(guild.id, record["kind"])
            if off:
                raise AnalysisPaused(
                    f"{off} Everything counted up to the last checkpoint is saved. Once it is on again, run `{RUN_COMMAND[record['kind']]}` to go on."
                )
            if record["kind"] == "swears":
                coverage = await self._jar_coverage(scope, record["cutoff"])
            else:
                guild = await self._with_roles(guild, record["members"])
                scope, keywords = await self._load_scope(guild)
                coverage = await self._coverage(scope, record["cutoff"], record["members"])
            # Someone banned while the run was interrupted is left out like someone whose data is deleted while it goes on.
            forgotten = self._forgotten(guild.id)
            forgotten |= record["members"] & blacklist.ids(self.bot)
            run = CrawlRun(guild.id, record, coverage, forgotten)
            run.target = target
            # A deletion takes the member out of the saved run too, so a run resumed after one has nobody left in it.
            who = f"<@{next(iter(run.authors))}>" if run.authors else "This member"
            if run.kind == "member" and not run.kept_authors():
                await self.bot.db.finish_analysis_run(guild.id, {}, ())
                await status.show(member_deleted_view(who))
                return
            if run.counts_swears:
                run.matcher = await self._load_jar_matcher(guild.id, jar)
            # The clock starts where the run first began, so a resumed run shows its full running time.
            progress = Progress(
                started=time.monotonic() - max(0.0, time.time() - record["started_at"]),
                read=record["messages_read"],
                used_history=True,
            )
            progress.unreadable = [cid for cid, outcome in run.finished.items() if outcome == "unreadable"]
            progress.failed = [cid for cid, outcome in run.finished.items() if outcome == "failed"]
            # The rules are read once for a run, so a change can only fall between two parts of one that was interrupted.
            progress.rules_changed = bool(record["channels"]) and scope.changed_since(record["cutoff"])
            if run.counts_swears:
                log.info("Reading channel history for past swears in guild %s", guild.id)
            else:
                log.info("Reading channel history for %s member(s) in guild %s", len(run.authors), guild.id)

            def render() -> discord.ui.LayoutView:
                swears = run.live_swears() if run.counts_swears else None
                return self._progress_view(
                    guild, run.kind, run.authors, run.live_totals(), run.credited_count(), progress, swears, target
                )

            async with self._live_status(status, render):
                await self._crawl(guild, run, scope, progress)
                if self._guild_blocked(guild.id):
                    raise AnalysisCancelled

                async def finish() -> bool:
                    if self._guild_blocked(guild.id):
                        raise AnalysisCancelled
                    self._pause_if_unreachable(guild.id)
                    try:
                        return await self.bot.db.finish_analysis_run(
                            guild.id,
                            WithoutForgotten(run.flush(), run.forgotten),
                            self._still_counted(guild.id, run.authors),
                            WithoutForgotten(run.flush_swears(), run.forgotten),
                            run.swear_history() if run.counts_swears else (),
                            should_skip=lambda: self._guild_blocked(guild.id),
                            # A whole-server run that started after a server-wide reset is the re-analysis the update note asks for, and hides it.
                            reanalysis_since=record["started_at"] if record["kind"] == "server" else None,
                            read_at=scope.read_at,
                        )
                    except CommitOutcomeUnknown:
                        # The run is deleted in the same transaction, so whether it is still there says whether the rest was saved.
                        if await self._save_when_it_can(
                            still_there, progress, "looking up whether an analysis was saved"
                        ):
                            raise
                        return not self._guild_blocked(guild.id)

                async def still_there() -> bool:
                    return await self.bot.db.saved_analysis(guild.id) is not None

                # Whatever is still unsaved goes in with this write, which also marks the members analyzed. A swear run records what it read of each channel too, so later runs skip it. Stopping the bot while the write waits for the database leaves the run to resume from its last checkpoint.
                if not await self._save_when_it_can(finish, progress, "the final /analyze_chat write", run.restore):
                    raise AnalysisCancelled

            log.info(
                "Finished guild %s: read %s messages in %s channels in %s",
                guild.id,
                progress.read,
                progress.channels_total,
                format_duration(progress.elapsed),
            )
            if run.kind == "member" and not run.kept_authors():
                # Their data was deleted during the read, and the final write left them out.
                await status.show(member_deleted_view(who))
                return
            left_out = progress.unreadable or progress.unlisted or progress.failed or progress.hidden
            if run.counts_swears and not (progress.channels_total or left_out):
                await status.show(
                    create_v2_view(
                        "Nothing to do",
                        "The past swears in every channel the jar listens in are already counted.",
                        color=NEUTRAL_COLOR,
                    )
                )
                return
            # Everything is saved by now, so these are the final numbers.
            swears = run.live_swears() if run.counts_swears else None
            await status.show(
                self._summary_view(
                    guild,
                    run.kind,
                    run.kept_authors(),
                    run.kept_totals(),
                    run.credited_count(),
                    keywords,
                    progress,
                    swears,
                    target,
                )
            )
        except AnalysisCancelled:
            await status.show(analysis_stopped_view())
        except AnalysisPaused as paused:
            log.info("Paused the analysis in guild %s", guild.id)
            waits, was_gone = paused.waits, self._unreachable(guild.id)
            await status.show(create_v2_view("Analysis paused", str(paused), color=NEUTRAL_COLOR))
        except Exception as error:
            # The run stays saved, so it resumes from its last checkpoint.
            database_gone = goes_on_after(error)
            if database_gone:
                resilience.tracker("database").record_failure(error, "running an analysis")
                paused_view = create_v2_view("Analysis paused", DATABASE_GONE_MESSAGE, color=NEUTRAL_COLOR)
                await status.show(paused_view)
            else:
                log.exception("Analysis in guild %s failed", guild.id)
                await status.show(
                    error_view(
                        "The analysis hit an unexpected error. Everything up to the last checkpoint is saved, and it picks up from there when the bot restarts or you run the command again."
                    )
                )
        finally:
            self._finished(guild.id)
            if database_gone and not self._closed:
                self._spawn(self._resume_later(guild.id))
            if waits:
                self._away.add(guild.id)
                if was_gone and not self._closed:
                    # It may have come back while the card was edited, and Discord says that only once.
                    self._resume_when_there(guild.id)

    @tracked
    async def run_member(
        self, interaction: discord.Interaction, target: discord.Member, *, reserved: bool = False
    ) -> None:
        """Counts one member, trying message search first. When search isn't available it saves a run and hands over to the history crawl. With search nothing is written until it finishes, so one that a restart ends says on its card to run it again."""
        guild = interaction.guild
        status = StatusMessage(interaction.message, interaction)
        members = {target.id}
        # Whether the results are being written, whether they were, and whether a saved run took over: they decide what the card says when this ends early.
        saving = saved = crawls = False
        if not reserved and not self._reserve(guild.id):
            await private_followup(
                interaction, error_view("An analysis is already running in this server. Wait for it to finish.")
            )
            return
        forgotten = self._forgotten(guild.id)
        try:
            if await self._stop_if_blocked(status, guild.id):
                return
            if target.id in blacklist.ids(self.bot):
                # Banned after the command was run: nothing is read or saved for them.
                await status.show(
                    error_view(f"{target.mention} is banned from using WordCounter, so their messages aren't counted.")
                )
                return
            if await self.bot.db.is_user_analyzed(guild.id, target.id):
                await status.show(error_view(f"{target.mention} has already been analyzed in this server."))
                return
            if await self._stop_if_not_startable(status, guild.id, "member"):
                return

            guild = await self._with_roles(guild, members)
            scope, keywords = await self._load_scope(guild)
            author = author_of(guild.get_member(target.id) or target)
            if ignored := ignored_reason(scope.rules.settings, author):
                # Ignored after the question was asked.
                await status.show(error_view(ignored))
                return
            coverage = await self._coverage(scope, discord.utils.time_snowflake(interaction.created_at), members)
            tally, progress = Tally(), Progress()
            scope.stop_if_over = lambda: self._stop_if_over(guild.id, target.id)
            log.info("Searching past messages of a member in guild %s", guild.id)

            def render() -> discord.ui.LayoutView:
                return self._progress_view(
                    guild, "member", members, tally, int(tally.has_counts), progress, target=target
                )

            async def save() -> bool:
                nonlocal saving
                self._stop_if_over(guild.id, target.id)
                saving = True
                # Who is left out is read when the write holds the flush lock, so an ID forgotten while it waited is too.
                wrote = await self.bot.db.save_retroactive_results(
                    guild.id,
                    WithoutForgotten({target.id: tally.activity} if tally.has_counts else {}, forgotten),
                    self._still_counted(guild.id, members),
                    should_skip=lambda: self._guild_blocked(guild.id),
                    read_at=scope.read_at,
                )
                # Deleted while the write waited for the database, which left them out.
                self._stop_if_over(guild.id, target.id)
                return wrote

            def not_saved() -> None:
                nonlocal saving
                saving = False

            try:
                async with self._live_status(status, render):
                    await self._search_member(guild, author, coverage, tally, scope, progress)
                    saved = await self._save_when_it_can(
                        save, progress, "the results of an /analyze_chat search", not_saved
                    )
                if not saved:
                    raise AnalysisCancelled
            except AnalysisCancelled:
                if target.id in forgotten and not self._guild_blocked(guild.id):
                    await status.show(member_deleted_view(target.mention))
                else:
                    await status.show(analysis_stopped_view())
                return
            except SearchUnavailable as reason:
                if await self._stop_if_blocked(status, guild.id):
                    return
                if target.id not in forgotten:
                    log.info("Search unavailable in guild %s (%s); reading channel history instead", guild.id, reason)
                    # Saving a run first lets the history crawl checkpoint and resume like a server run.
                    if not await self._start_run(status, guild.id, "member", coverage.cutoff, members):
                        return
                    if target.id not in forgotten:
                        crawls = True
                        await self._run_crawl(guild, status, target=target)
                        return
                    # Their data was deleted while the run was being saved, so the run goes too: resumed after a restart, which knows nothing of the deletion, it would count them again.
                    await self.bot.db.finish_analysis_run(guild.id, {}, ())
                    if await self._stop_if_blocked(status, guild.id):
                        return
                await status.show(member_deleted_view(target.mention))
                return
            await status.show(
                self._summary_view(
                    guild, "member", members, tally, int(tally.has_counts), keywords, progress, target=target
                )
            )
        except asyncio.CancelledError:
            if self._closed and not crawls and not saved:
                # Nothing is saved that a restart could go on with, and nothing else would ever edit this card again.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        status.show(search_cut_off_view(target.mention, saving)), UNLOAD_WAIT * UNLOAD_CARD_SHARE
                    )
            raise
        except Exception as error:
            log.exception("Analysis of %s in guild %s failed", target.id, guild.id)
            if saved:
                message = f"{target.mention}'s past messages were saved, but the summary couldn't be shown. Check `/stats user`."
            else:
                message = stopped_text(error)
            await status.show(error_view(message))
        finally:
            self._finished(guild.id)

    async def _stop_if_blocked(self, status: StatusMessage, guild_id: int) -> bool:
        """Shows a stopped card and returns True when the server's data was deleted or it was banned."""
        if not self._guild_blocked(guild_id):
            return False
        await status.show(analysis_stopped_view())
        return True

    async def _stop_if_not_startable(self, status: StatusMessage, guild_id: int, kind: str) -> bool:
        """Shows why a run of this kind can't start any more, and returns True, when it has nothing to read any more (`_off_reason`) or another run was saved after its question was asked. The question can wait for minutes, and somebody else's can be open beside it."""
        reason = await self._off_reason(guild_id, kind)
        saved = None if reason else await self.bot.db.saved_analysis(guild_id)
        if reason is None and saved is None:
            return False
        await status.show(error_view(reason) if reason else interrupted_view(saved))
        return True

    async def _start_run(
        self, status: StatusMessage, guild_id: int, kind: str, cutoff: int, user_ids: Iterable[int]
    ) -> bool:
        """Saves a new run, without the members whose data was deleted or who were banned until the moment it is written. Returns False after showing why when it can't start any more."""
        if await self.bot.db.start_analysis_run(
            guild_id,
            kind,
            cutoff,
            *status.ids,
            self._still_counted(guild_id, user_ids),
            should_skip=lambda: self._guild_blocked(guild_id),
        ):
            return True
        if not await self._stop_if_blocked(status, guild_id):
            await self._stop_if_not_startable(status, guild_id, kind)
        return False

    @tracked
    async def run_server(self, interaction: discord.Interaction, *, reserved: bool = False) -> None:
        guild = interaction.guild
        status = StatusMessage(interaction.message, interaction)
        if not reserved and not self._reserve(guild.id):
            await private_followup(
                interaction, error_view("An analysis is already running in this server. Wait for it to finish.")
            )
            return
        try:
            try:
                if await self._stop_if_blocked(status, guild.id) or await self._stop_if_not_startable(
                    status, guild.id, "server"
                ):
                    return
                pending, _ = await self._pending_members(guild)
                if not pending:
                    await status.show(
                        create_v2_view(
                            "Nothing to do",
                            "Everyone who is counted here has already been analyzed.",
                            color=NEUTRAL_COLOR,
                        )
                    )
                    return
                if await self._stop_if_blocked(status, guild.id):
                    return
                # The members to count are saved with the run, so a resume after a restart covers the same people.
                members = [member.id for member in pending]
                cutoff = discord.utils.time_snowflake(interaction.created_at)
                if not await self._start_run(status, guild.id, "server", cutoff, members):
                    return
            except Exception as error:
                log.exception("Server analysis setup in guild %s failed", guild.id)
                await status.show(error_view(stopped_text(error)))
                return
            await self._run_crawl(guild, status)
        finally:
            self._finished(guild.id)

    @tracked
    async def run_swears(self, interaction: discord.Interaction, *, reserved: bool = False) -> None:
        guild = interaction.guild
        status = StatusMessage(interaction.message, interaction)
        if not reserved and not self._reserve(guild.id):
            await private_followup(
                interaction, error_view("An analysis is already running in this server. Wait for it to finish.")
            )
            return
        try:
            try:
                if await self._stop_if_blocked(status, guild.id) or await self._stop_if_not_startable(
                    status, guild.id, "swears"
                ):
                    return
                cutoff = discord.utils.time_snowflake(interaction.created_at)
                if not await self._start_run(status, guild.id, "swears", cutoff, []):
                    return
            except Exception as error:
                log.exception("Swears analysis setup in guild %s failed", guild.id)
                await status.show(error_view(stopped_text(error)))
                return
            await self._run_crawl(guild, status)
        finally:
            self._finished(guild.id)

    @analyze_chat.command(
        name="swears",
        description="Add past swears to the Swears leaderboard (nobody is fined)",
        extras={
            "details": "Reads past messages for swears and adds them to the Swears leaderboard. Nobody is fined, and wallets, debts and streaks don't change. Channels it can't read are listed at the end. Running it again reads only what isn't counted yet, such as those channels once it can, or the older messages of a channel the jar began to listen in later.",
            "user_perms": ("Manage Server"),
            "bot_perms": (
                "Read Message History in the channels it counts, View Channel and Send Messages where you run it"
            ),
        },
    )
    async def swears(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        reason = await self._off_reason(interaction.guild.id, "swears")
        if reason is None and interaction.guild.id in self.running_guilds:
            reason = "An analysis is already running in this server. Wait for it to finish."
        if reason:
            await private_followup(interaction, error_view(reason))
            return
        if await self._resume_interrupted(interaction, "swears"):
            return
        scope, _ = await self._load_jar_scope(interaction.guild)
        coverage = await self._jar_coverage(scope, discord.utils.time_snowflake(interaction.created_at))
        view = AnalyzeConfirmView(
            self,
            interaction.user.id,
            [],
            coverage,
            swears=True,
            in_thread=isinstance(interaction.channel, discord.Thread),
        )
        view.message = await self._send(interaction, view)

    @analyze_chat.command(
        name="single_user",
        description="Count one member's past messages",
        extras={
            "details": "Counts one member's past messages using Discord's message search, usually in a few minutes. If search isn't available for the server or Discord keeps failing to answer, it reads channel history instead. A thread that was deleted or is closed to the bot isn't counted and is listed at the end. Messages already counted live are skipped, and gaps when tracking was off and the older messages of channels added later are filled in, so nothing is counted twice, and each member is analyzed once (Allow re-analysis in /settings clears them first to redo it). Set keywords in /settings first if they should count in old messages. A progress card shows how far it's got.",
            "user_perms": ("Manage Server"),
            "bot_perms": (
                "Read Message History in the channels it counts, View Channel and Send Messages where you run it"
            ),
        },
    )
    @app_commands.describe(target="The member whose past messages to count")
    async def single_user(self, interaction: discord.Interaction, target: discord.Member) -> None:
        if not await self._begin(interaction):
            return
        reason = await self._blocked_reason(interaction)
        if reason is None and target.bot:
            reason = "Bots aren't counted."
        if reason is None and target.id in blacklist.ids(self.bot):
            reason = f"{target.mention} is banned from using WordCounter, so their messages aren't counted."
        if reason is None:
            settings = (await self.bot.db.get_rules(interaction.guild.id)).settings
            reason = ignored_reason(settings, author_of(target)) or None
        if reason is None and await self.bot.db.is_user_analyzed(interaction.guild.id, target.id):
            reason = (
                f"{target.mention} has already been analyzed in this server.\n"
                "-# To run it again, unlock them in `/settings` → Data & Reset Tools."
            )
        if reason:
            await private_followup(interaction, error_view(reason))
            return
        if await self._resume_interrupted(interaction, "member", target.id):
            return

        scope, keywords = await self._load_scope(interaction.guild)
        coverage = await self._coverage(scope, discord.utils.time_snowflake(interaction.created_at), {target.id})
        view = AnalyzeConfirmView(
            self,
            interaction.user.id,
            keywords,
            coverage,
            target=target,
            keywords_on=scope.rules.settings.track_keywords,
            keywords_elsewhere=scope.keywords_elsewhere(),
            in_thread=isinstance(interaction.channel, discord.Thread),
        )
        view.message = await self._send(interaction, view)

    @analyze_chat.command(
        name="whole_server",
        description="Count every member's past messages",
        extras={
            "details": "Reads every tracked channel, voice chat and thread, active and archived, once, and credits each past message to its author, for every member who hasn't been analyzed yet and isn't ignored in /settings. Messages already counted live are skipped, and gaps when tracking was off and the older messages of channels added later are filled in, so nothing is counted twice. Progress is saved every minute, so if WordCounter restarts mid-run it picks up where it stopped on its own. Channels it can't read are listed at the end so you know what was left out, and private ones it can't view are only counted. One analysis runs in a server at a time.",
            "user_perms": ("Manage Server"),
            "bot_perms": (
                "Read Message History in the channels it counts, View Channel and Send Messages where you run it"
            ),
        },
    )
    async def whole_server(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        reason = await self._blocked_reason(interaction)
        if reason:
            await private_followup(interaction, error_view(reason))
            return
        if await self._resume_interrupted(interaction, "server"):
            return

        pending, already_done = await self._pending_members(interaction.guild)
        if not pending:
            await self._send(
                interaction,
                create_v2_view(
                    "Nothing to do", "Everyone who is counted here has already been analyzed.", color=NEUTRAL_COLOR
                ),
            )
            return

        scope, keywords = await self._load_scope(interaction.guild)
        cutoff = discord.utils.time_snowflake(interaction.created_at)
        coverage = await self._coverage(scope, cutoff, {member.id for member in pending})
        view = AnalyzeConfirmView(
            self,
            interaction.user.id,
            keywords,
            coverage,
            pending=len(pending),
            already_done=already_done,
            keywords_on=scope.rules.settings.track_keywords,
            keywords_elsewhere=scope.keywords_elsewhere(),
            in_thread=isinstance(interaction.channel, discord.Thread),
        )
        view.message = await self._send(interaction, view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AnalyzeChat(bot))
