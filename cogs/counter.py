"""The live counter and /stats.

Counts each message's words, messages, attachments, emojis and keywords as it is sent, edited or deleted, by the server's counting rules (cogs/utils/rules.py: which metrics, where, whose messages, each keyword's own rule), and hands the change to `bot.db.queue_activity`, which writes it to MySQL with the next batch a moment later (the all-time count tables, `monthly_user_stats`, the daily tables and the hourly message counts). Keyword alerts (cogs/utils/alerts.py) start from here, and old daily counts are pruned every six hours. Also holds /stats user and its User Stats menu, which read the same tables back. The Message Stats menu, which measures one message, is in cogs/count.py.
"""

from __future__ import annotations
import asyncio
import calendar
import datetime
import functools
import logging
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any
import discord
from discord import app_commands
from discord.ext import commands, tasks
from cogs.utils.components import (
    explain_private,
    BRAND_COLOR,
    SERVER_ONLY_MESSAGE,
    TRACKING_OFF_MESSAGE,
    activity_line,
    author_of,
    can_attach,
    create_v2_container,
    error_view,
    family_tracked,
    find_channel,
    keyword_summary,
    member_can_see,
    place_of,
    posted_by_discord,
    private_followup,
    reply_privately,
    safe_name,
)
from cogs.analyze_chat import LiveCoverage, within
from cogs.utils import background, blacklist, cards, lookup, resilience
from cogs.utils.analytics_store import ANALYTICS_KEEP_DAYS, ANALYTICS_TABLES
from cogs.utils.alerts import KeywordAlerts
from cogs.utils.counting import NOTHING, MessageStats
from cogs.utils.database import DAILY_KEEP_DAYS, DAILY_TABLES
from cogs.utils.mysql import now_snowflake
from cogs.utils.rules import Place, ServerRules, day_number, folded, hour_number
from cogs.utils.stored_data import Kind
from cogs.utils.voice_time import duration, with_voice_months
from paginator import ButtonPaginator

log = logging.getLogger(__name__)

MonthRecord = dict[str, Any]
# The most messages `Counter.counted_as` and `Counter.zones` hold. discord.py only reports edits and deletes of the last 1,000 messages it saw, so older ones aren't needed.
MAX_COUNTED_AS = 1000
# The most texts of one message it holds: past them one from the middle goes, never the first or the last.
MAX_TEXTS = 20
# The most messages `Counter.left_out` holds: those 1,000 twice, since a data deletion puts older ones after the newest.
MAX_LEFT_OUT = 2 * MAX_COUNTED_AS
# How long after a start the first prune of old daily rows runs.
PRUNE_AFTER_SECONDS = 300
NO_BOT_STATS = "Bots don't have stats."
# What a month or a channel holds, in the order `activity_line` takes it.
COUNTED = ("words", "messages", "attachments", "emojis")
# The characters a month's channel lines may take, so they leave room for the totals above them and the footer.
CHANNELS_ROOM = 2000
# Words, messages, attachments, emojis, then (keyword, count) pairs: the shape `get_user_full_stats` returns.
OverallStats = tuple[int, int, int, int, list[tuple[str, int]]]


def in_turn(listener: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """For a listener whose first argument is a message: what happens to one message is worked through one event at a time, in the order Discord sent it. Each event runs in a task of its own and waits for the database, so a delete could otherwise finish before the edit it came after, and leave the edit's counts behind."""

    @functools.wraps(listener)
    async def run(self: Counter, message: discord.Message, *rest: Any) -> None:
        async with self.turns.setdefault(message.id, asyncio.Lock()):
            await listener(self, message, *rest)

    return run


def amounts(data: Mapping[str, Any]) -> tuple[int, ...]:
    """What was counted in a month or a channel, words first and keyword uses last, for putting them in order."""
    return *(data.get(name, 0) for name in COUNTED), sum(data.get("keywords", {}).values())


def with_listed_keywords(
    overall: OverallStats, months: list[MonthRecord], keywords: list[str]
) -> tuple[OverallStats, list[MonthRecord]]:
    """A member's totals and months with only the keywords on the server's list. One taken off the list keeps its counts, but no answer names it."""
    listed = lookup.all_folded(keywords)

    def only_listed(data: dict[str, Any]) -> dict[str, Any]:
        said = {word: count for word, count in data.get("keywords", {}).items() if folded(word) in listed}
        return {**data, "keywords": said}

    shown = [
        {**only_listed(month), "channels": {cid: only_listed(data) for cid, data in month["channels"].items()}}
        for month in months
    ]
    *amounts_said, said = overall
    return (*amounts_said, [(word, count) for word, count in said if folded(word) in listed]), shown


class UserStatsPaginator(lookup.SeenAtEachPress, ButtonPaginator):
    """One page per month, newest first, each under the member's all-time totals, and with two or more months a select to jump to one. Voice time (when the server counts it) shows beside the totals and on each month.

    `viewer` is the one person who sees the pages, or None when everyone in the channel does. A channel is named, with its numbers and keywords, only when they can see it (for None, when the whole server can); the others are added up on one line, without their keywords. The totals of all time and of a month hold every channel, but don't name a keyword that was said only in those others.
    """

    previous_label = "Newer"
    next_label = "Older"

    def __init__(
        self,
        guild: discord.Guild,
        member: discord.Member,
        author_id: int,
        overall: OverallStats,
        months: list[MonthRecord],
        voice: tuple[int, dict[tuple[int, int], int]] = (0, {}),
        viewer: discord.Member | None = None,
    ) -> None:
        # No monthly rows still gives one page, of None, which format_page shows as the all-time totals alone.
        super().__init__(months or [None], author_id=author_id)
        self.denied_message = "Only the person who opened these stats can change the month."
        self.guild = guild
        self.member = member
        self.viewer = viewer
        self.overall = overall
        self.months = months
        self.voice_total, self.voice_months = voice

    def _visible_channels(self) -> set[int]:
        """The channels of all the months that the readers can see now."""
        readers = self.viewer or self.guild.default_role
        channel_ids = {channel_id for month in self.months for channel_id in month["channels"]}
        return {
            channel_id
            for channel_id in channel_ids
            if member_can_see(readers, self.guild.get_channel_or_thread(channel_id))
        }

    @staticmethod
    def _unnamed_keywords(months: list[MonthRecord], visible: set[int]) -> set[str]:
        """The keywords that were said in these months only in channels outside `visible`. One no channel has (its counts can be older than the months) isn't among them."""
        named, unnamed = set(), set()
        for month in months:
            for channel_id, data in month["channels"].items():
                said = {keyword for keyword, count in data.get("keywords", {}).items() if count > 0}
                (named if channel_id in visible else unnamed).update(said)
        return unnamed - named

    def format_page(self, month: MonthRecord | None) -> discord.ui.Container:
        words, messages, attachments, emojis, keywords = self.overall
        visible = self._visible_channels()
        fields: list[tuple[str, str]] = [("All time", activity_line(words, messages, attachments, emojis))]
        if keywords:
            unnamed = self._unnamed_keywords(self.months, visible)
            fields.append(("Keywords", keyword_summary(keywords, unnamed=unnamed)))
        if self.voice_total:
            fields.append(("Voice time, all time", f"**{duration(self.voice_total)}** in voice channels"))

        footer = safe_name(self.guild.name)
        if month is not None:
            label = f"{calendar.month_name[month['month']]} {month['year']}"
            summary = [activity_line(month["words"], month["messages"], month["attachments"], month.get("emojis", 0))]
            month_keywords = [(k, v) for k, v in month.get("keywords", {}).items() if v > 0]
            if month_keywords:
                unnamed = self._unnamed_keywords([month], visible)
                summary.append(f"Keywords: {keyword_summary(month_keywords, unnamed=unnamed)}")
            month_voice = self.voice_months.get((month["year"], month["month"]), 0)
            if month_voice:
                summary.append(f"Voice time: {duration(month_voice)}")
            fields.append((label, "\n".join(summary)))

            channel_lines = []
            others: list[dict[str, Any]] = []
            for channel_id, data in sorted(month["channels"].items(), key=lambda item: amounts(item[1]), reverse=True):
                if channel_id not in visible:
                    others.append(data)
                    continue
                line = f"<#{channel_id}>: " + activity_line(
                    data["words"], data["messages"], data["attachments"], data.get("emojis", 0), bold=False
                )
                channel_keywords = [(k, v) for k, v in data.get("keywords", {}).items() if v > 0]
                if channel_keywords:
                    line += f"\n-# Keywords: {keyword_summary(channel_keywords, most=5, room=200)}"
                channel_lines.append(line)
            shown_channels, room = [], CHANNELS_ROOM
            for line in channel_lines[:20]:
                room -= len(line) + 1
                if room < 0:
                    break
                shown_channels.append(line)
            if len(channel_lines) > len(shown_channels):
                shown_channels.append(f"…and {len(channel_lines) - len(shown_channels)} more channel(s)")
            if others:
                added_up = [sum(data.get(name, 0) for data in others) for name in COUNTED]
                shown_channels.append(f"Other channels: {activity_line(*added_up, bold=False)}")
                shown_channels.append(f"-# {lookup.OTHERS_PRIVATE if self.viewer else lookup.OTHERS_PUBLIC}")
            if shown_channels:
                fields.append((f"Channels in {label}", "\n".join(shown_channels)))
            footer = f"Month {self.current_page + 1} of {len(self.months)}, newest first · {safe_name(self.guild.name)}"

        if words:
            headline = f"{self.member.mention} has written **{words:,}** words in this server."
        elif messages:
            headline = f"{self.member.mention} has sent **{messages:,}** messages in this server."
        elif self.voice_total:
            headline = f"{self.member.mention} has spent **{duration(self.voice_total)}** in voice channels here."
        else:
            headline = f"{self.member.mention}'s stats in this server."
        container = create_v2_container(
            title="User stats",
            description=headline,
            fields=fields,
            footer=footer,
            color=BRAND_COLOR,
        )
        # The card is attached once when the stats are first sent; later pages are edits that keep it, so each page only points at it by filename.
        picture = cards.gallery(
            cards.STATS_FILE, f"{self.member.display_name}'s stats card: {words:,} words on WordCounter's flip counter"
        )
        return discord.ui.Container(picture, *container.children, accent_colour=container.accent_colour)

    def _month_in_menu(self, month: MonthRecord) -> str:
        """A month's words and messages, or what it has when it has neither."""
        words, messages, attachments, emojis, hits = amounts(month)
        voice = self.voice_months.get((month["year"], month["month"]), 0)
        parts = [f"{value:,} {name}" for value, name in ((words, "words"), (messages, "messages")) if value]
        if not parts:
            parts = [
                f"{value:,} {name}"
                for value, name in ((attachments, "attachments"), (emojis, "emojis"), (hits, "keyword uses"))
                if value
            ]
            if voice:
                parts.append(f"{duration(voice)} in voice")
        return " · ".join(parts)[:100] or "Nothing counted"

    def extra_rows(self) -> list[discord.ui.ActionRow]:
        if len(self.months) < 2:
            return []
        # A select holds at most 25 options, so it lists a window of months around the current page.
        first = max(0, min(self.current_page - 12, len(self.months) - 25))
        select = discord.ui.Select(placeholder="Jump to a month", min_values=1, max_values=1)
        for index in range(first, min(first + 25, len(self.months))):
            month = self.months[index]
            select.add_option(
                label=f"{calendar.month_name[month['month']]} {month['year']}",
                value=str(index),
                description=self._month_in_menu(month),
                default=index == self.current_page,
            )

        async def on_select(interaction: discord.Interaction) -> None:
            await self.go_to(interaction, int(select.values[0]))

        select.callback = on_select
        return [discord.ui.ActionRow(select)]


class Counter(commands.Cog):
    stats = app_commands.Group(name="stats", description="User statistics commands")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.user_stats_menu = app_commands.ContextMenu(
            name="User Stats",
            callback=self.user_stats,
            extras={
                "details": "Right-click a member, then Apps > User Stats, for the same stats card, totals and monthly pages as /stats user.",
                "bot_perms": ("Attach Files, for the stats card"),
            },
        )
        self.bot.tree.add_command(self.user_stats_menu)
        self.alerts = KeywordAlerts(bot)
        # Message id to (when an edit changed its text, what the text counted for until then), the first edit first, for the messages edited while their server doesn't follow edits: their text no longer says what they counted for, and a delete or a later edit has to start from it.
        self.counted_as: OrderedDict[int, list[tuple[int, MessageStats]]] = OrderedDict()
        # Message id to whether its keywords were counted, for the messages whose counts didn't all reach the tables as they arrived, or were deleted with their author's or server's data: sent where the server's channel rules don't count (its keywords may count there all the same), while the database didn't answer, in a thread that couldn't be looked up, and so on. Channel rules can change later, so a message's channel no longer says it.
        self.left_out: OrderedDict[int, bool] = OrderedDict()
        # Message id to the time zone (minutes from UTC) its day and hour were counted in, so an edit or a delete changes those after the server set another one.
        self.zones: OrderedDict[int, int] = OrderedDict()
        # Message id to the lock its events take their turn with (`in_turn`), for as long as one of them runs.
        self.turns: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

    async def cog_load(self) -> None:
        self.prune_daily.start()

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.user_stats_menu.name, type=self.user_stats_menu.type)
        # The prune and the alerts still running end before the database closes, so none asks it for a connection afterwards.
        await background.cancel_loop(self.prune_daily)
        await self.alerts.close()

    async def _send_user_stats(
        self, interaction: discord.Interaction, user: discord.Member, private: bool | None = None
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        # WordCounter's own messages are never counted, and other bots' only where the server counts them (asked below).
        if user.bot and self.bot.user is not None and user.id == self.bot.user.id:
            await interaction.response.send_message(view=error_view(NO_BOT_STATS), ephemeral=True)
            return
        # can_attach answers the interaction itself when it fails, so it has to run before the defer.
        if not await can_attach(interaction, "Can't show the stats card here"):
            return

        # This waits RULES_WAIT for the database at most. A slash command must answer within 3 seconds and the database reads and card drawing below can take longer, so defer before any of them.
        hidden, why = await reply_privately(self.bot, interaction, private)
        await interaction.response.defer(ephemeral=hidden)
        if user.bot and not (await self.bot.db.get_rules(interaction.guild_id)).settings.count_bots:
            await private_followup(interaction, error_view(NO_BOT_STATS), public_defer=not hidden)
            return
        if not await self.bot.db.has_tracking_enabled(interaction.guild_id):
            await private_followup(interaction, error_view(TRACKING_OFF_MESSAGE), public_defer=not hidden)
            return
        overall, months, (voice_total, voice_months) = await self.bot.db.get_user_stats_with_monthly(
            interaction.guild_id, user.id
        )
        overall, months = with_listed_keywords(overall, months, await self.bot.db.get_keywords(interaction.guild_id))
        months = with_voice_months(months, voice_months)
        if not any(overall) and not voice_total:
            await private_followup(
                interaction,
                error_view(
                    f"{'You have' if user.id == interaction.user.id else user.mention + ' has'} no recorded activity in this server yet."
                ),
                public_defer=not hidden,
            )
            return

        words, messages, attachments, emojis, _ = overall
        # Pillow drawing blocks, so it runs in a thread to keep the bot's event loop free.
        picture = await asyncio.to_thread(
            cards.stats_card,
            user.display_name,
            interaction.guild.name,
            await cards.avatar(user, 256),
            words,
            messages,
            attachments,
            emojis,
        )
        await UserStatsPaginator(
            interaction.guild,
            user,
            interaction.user.id,
            overall,
            months,
            (voice_total, voice_months),
            viewer=interaction.user if hidden else None,
        ).start(
            interaction,
            file=cards.picture_file(picture, cards.STATS_FILE),
        )
        await explain_private(interaction, why)

    async def user_stats(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await self._send_user_stats(interaction, user)

    @stats.command(
        name="user",
        description="Show detailed statistics for a user",
        extras={
            "details": "Your stats card, or another member's when you pick one: their picture and name, their words on WordCounter's flip counter, and their messages, attachments and emojis. Leave the member out to see your own. A bot has stats only in a server that counts bots (/settings > Who & where). Under it come their totals (keywords too), then a page for each month with a channel-by-channel breakdown. Channels that not everyone in the server can see (in a private answer, the ones you can't see) are added up on one line, without their names or keywords, and the totals don't name a keyword that was said only there. Pick a month from the menu or page through with Newer and Older. Only you can use the controls. Set `private` to see them alone; the server can also make answers private or keep them in its command channels. It works once tracking is on in /settings.",
            "bot_perms": ("Attach Files, for the stats card"),
        },
    )
    @app_commands.describe(
        user="The member to show statistics for (you, if left out)", private="Only you see the stats"
    )
    async def user_stats_slash(
        self, interaction: discord.Interaction, user: discord.Member | None = None, private: bool | None = None
    ) -> None:
        await self._send_user_stats(interaction, user or interaction.user, private)

    async def _context(self, message: discord.Message) -> tuple[ServerRules, Place] | None:
        """Returns the server's rules and where the message was sent, or None when nothing in the server can be counted (no server, a system message, WordCounter's own message, tracking off).

        Direct messages and what Discord posts itself (joins, pins, boosts, thread renames, a poll's results: `posted_by_discord`) are never counted, the same messages `/analyze_chat` leaves out. A forwarded message is one message without words or attachments: what it carries (`message_snapshots`) is somebody else's and may have been counted for them. WordCounter's own messages are never counted either, and other bots and webhooks only when the server counts them (`/analyze_chat` counts members only, so their past messages aren't added). For a message in a thread the counts go under the thread's parent channel, and one in a thread that can't be looked up isn't counted (`find_channel`). Messages from banned users never get here, because `blacklist.screen`, called from the bot's `dispatch` in main.py, drops their events before this cog sees them. Only cogs with `acts_on_blacklisted`, like the swear jar, still get them.
        """
        if message.guild is None or posted_by_discord(message):
            return None
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return None
        watched, ignored = await self.bot.db.get_guild_tracking_config(message.guild.id)
        if not watched or not await find_channel(message):
            return None
        return await self.bot.db.get_rules(message.guild.id), place_of(message.guild, message.channel, watched, ignored)

    @staticmethod
    def _stats(rules: ServerRules, place: Place, message: discord.Message) -> MessageStats:
        """What the message counts for by the server's rules; NOTHING when it counts for nothing."""
        return (
            rules.measure(
                message.content,
                len(message.attachments),
                len(message.stickers),
                place,
                author_of(message.author, message.webhook_id is not None),
            )
            or NOTHING
        )

    async def _counted_at(self, message: discord.Message, place: Place) -> tuple[int, bool] | None:
        """Returns (when, everywhere) for a message whose counts the tables hold, or None when they don't hold it. `when` is 0 for one counted as it arrived, and the time (a snowflake) of the member's analysis for one that counted it later. `everywhere` is False when its channel wasn't counted as it arrived, so that only the keywords set to reach such channels were. A message sent while tracking was on was counted as it arrived, unless `left_out` has it. One from before tracking, from a gap while it was off, or from before a reset was counted only if `/analyze_chat` counted that member after it was sent (after the reset, for a reset message), because taking its counts out of a total that never held them would lower the totals of other messages. The same goes for one sent before its channel was added, which only an analysis after that counted in full, and for one in a channel that was left out when the analysis began. Only such an older message is looked up in the database; the rest are told apart by the server's kept tracking periods, resets and lists."""
        channel_id = place.channel_id
        periods, resets, lists = await self.bot.db.get_kept_history(message.guild.id)
        spans = lists.left_out(lambda then: family_tracked(place.related, then.watched, then.ignored), channel_id)
        # When the server began to count the channel this message was sent in, None while it still doesn't, and 0 for a message whose channel was counted all along.
        added = next((end for start, end in spans if within([(start, end)], message.id)), 0)
        coverage = LiveCoverage(periods, resets, message.id)
        if message.id >= coverage.reset_marker(message.author.id, channel_id) and not coverage.counts(
            message.author.id, channel_id, message.id
        ):
            if added == 0:
                return 0, True
            if added is None:
                return 0, False
        periods, resets, analyzed, analyzed_at = await self.bot.db.get_member_coverage(
            message.guild.id, message.author.id
        )
        coverage = LiveCoverage(periods, resets, message.id)
        reset_marker = coverage.reset_marker(message.author.id, channel_id)
        counted_live = not coverage.counts(message.author.id, channel_id, message.id)
        # An analysis passed over a channel that wasn't counted when it read the lists.
        read_at = analyzed_at if analyzed_at is not None and not within(spans, analyzed_at) else 0
        if added != 0:
            if added and read_at > max(reset_marker, added):
                return read_at, True
            return (0, False) if counted_live and message.id >= reset_marker else None
        if message.id < reset_marker:
            return (read_at, True) if read_at > reset_marker else None
        if counted_live:
            return 0, True
        # A member analyzed before the time was kept has none; the analysis is then taken to be later than the message, and 1 stands for a time before any edit seen since.
        if analyzed and analyzed_at is None:
            return 1, True
        return (read_at, True) if read_at > message.id else None

    async def _counted(
        self, rules: ServerRules, place: Place, message: discord.Message
    ) -> tuple[MessageStats, Place] | None:
        """Returns what the message counted for in the tables and the place it counted by, or None when they don't hold it. Both can differ from what its text and channel say now: the text may have been edited since (`counted_as`), and the channel may not have been counted yet when it was sent (`left_out`, and `_counted_at` for a message that isn't in it)."""
        counted = await self._counted_at(message, place)
        if counted is None:
            return None
        counted_at, everywhere = counted
        if counted_at == 0 and not self.left_out.get(message.id, True):
            return None
        if counted_at:
            # The analysis put it under the day of the time zone the server had by then.
            self.zones.pop(message.id, None)
        if not everywhere or (counted_at == 0 and message.id in self.left_out):
            place = replace(place, tracked=False)
        for changed_at, stats in self.counted_as.get(message.id, ()):
            if changed_at > counted_at:
                return stats, place
        return self._stats(rules, place, message), place

    def _leave_out(self, message_id: int, keywords_counted: bool = False) -> None:
        """Remembers that a message's counts didn't reach the tables, or only those of its keywords."""
        self.left_out[message_id] = keywords_counted
        if len(self.left_out) > MAX_LEFT_OUT:
            self.left_out.popitem(last=False)

    def _remember_text(self, rules: ServerRules, place: Place, before: discord.Message, changed_at: int) -> None:
        """Keeps what a message's text counts for before an edit that isn't followed."""
        texts = self.counted_as.setdefault(before.id, [])
        if not texts and self.left_out.get(before.id):
            # As it arrived it counted for its keywords only, while an analysis since (always later than 1) counted all of it.
            texts.append((1, self._stats(rules, replace(place, tracked=False), before)))
        texts.append((changed_at, self._stats(rules, place, before)))
        if len(texts) > MAX_TEXTS:
            del texts[MAX_TEXTS // 2]
        if len(self.counted_as) > MAX_COUNTED_AS:
            self.counted_as.popitem(last=False)

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """For a data deletion (`stored_data.delete`): the messages of a user or a server that can still be edited or deleted have no counts left to change, and a server's keyword totals go."""
        self.alerts.forget(target_id)
        for message in self.bot.cached_messages:
            if target_id in (message.author.id, message.guild and message.guild.id):
                self.counted_as.pop(message.id, None)
                self.zones.pop(message.id, None)
                self._leave_out(message.id)

    @staticmethod
    def _still_under_rules(rules: ServerRules, message: discord.Message, stats: MessageStats) -> MessageStats:
        """The part of a message's counts that was counted under the rules in force now, so an edit or a delete may change it. A message older than the server's last change to its counting rules was counted under other rules, so it is left alone entirely; a keyword whose rule changed (or that was added) after the message is left out."""
        if message.id < rules.settings.rules_at:
            return NOTHING
        keywords = {
            keyword: hits
            for keyword, hits in stats.keywords.items()
            if message.id >= getattr(rules.keyword(keyword), "rules_at", 0)
        }
        return MessageStats(stats.words, stats.attachments, stats.emojis, keywords, messages=stats.messages)

    def _zone_of(self, message_id: int, rules: ServerRules) -> int:
        """The time zone a message's day and hour go by: the one it was first counted in, and the server's own for one that wasn't counted yet, which is then kept."""
        zone = self.zones.setdefault(message_id, rules.settings.utc_offset)
        if len(self.zones) > MAX_COUNTED_AS:
            self.zones.popitem(last=False)
        return zone

    async def _apply(
        self, message: discord.Message, rules: ServerRules, channel_id: int, since: int | None = None, **changes: Any
    ) -> bool:
        """Puts a message's changes with the waiting counts. Returns False, with nothing counted, when its author or server was banned while the rules were read, since their data is being deleted by then, or when `queue_activity` turned them away (`since` is for an edit or a delete, see there)."""
        if blacklist.blocked_by(self.bot, (message,)):
            return False
        # The month (UTC) and the day and hour (in a time zone) are the ones the message was created in, so an edit or delete later adjusts the ones it was first counted in.
        created, zone = message.created_at, self._zone_of(message.id, rules)
        return await self.bot.db.queue_activity(
            message.guild.id,
            message.author.id,
            channel_id,
            created.year,
            created.month,
            day=day_number(created, zone),
            hour=hour_number(created, zone),
            message_id=message.id,
            since=since,
            **changes,
        )

    @commands.Cog.listener()
    @in_turn
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        # Until its counts are with the waiting ones the message isn't counted, whichever way this ends.
        counted, everywhere = False, False
        try:
            context = await self._context(message)
            if context is None:
                return
            rules, place = context
            stats, everywhere = self._stats(rules, place, message), place.tracked
            counted = stats == NOTHING or await self._apply(
                message,
                rules,
                place.channel_id,
                words=stats.words,
                messages=stats.messages,
                attachments=stats.attachments,
                emojis=stats.emojis,
                keywords=stats.keywords,
            )
        finally:
            if not counted or not everywhere:
                self._leave_out(message.id, keywords_counted=counted)
        if counted and stats.keywords:
            self.alerts.heard(message, rules, stats.keywords)

    # discord.py only calls this for a message still in its cache (1000 by default) and never for bulk deletes, so older or purged messages stay counted. A message whose counts the tables don't hold (see `_counted`) is left alone, and so is everything when the server doesn't follow deletes.
    @commands.Cog.listener()
    @in_turn
    async def on_message_delete(self, message: discord.Message) -> None:
        since = self.bot.db.counting_since()
        context = await self._context(message)
        if context is None:
            return
        rules, place = context
        counted = None
        # Read only for a message that can have something to take out.
        if (
            rules.settings.follow_deletes
            and message.id >= rules.settings.rules_at
            and (message.id in self.counted_as or self._stats(rules, place, message) != NOTHING)
        ):
            counted = await self._counted(rules, place, message)
        self.counted_as.pop(message.id, None)
        self.left_out.pop(message.id, None)
        stats = NOTHING if counted is None else self._still_under_rules(rules, message, counted[0])
        if stats == NOTHING:
            self.zones.pop(message.id, None)
            return
        await self._apply(
            message,
            rules,
            place.channel_id,
            since,
            words=-stats.words,
            messages=-stats.messages,
            attachments=-stats.attachments,
            emojis=-stats.emojis,
            keywords={keyword: -count for keyword, count in stats.keywords.items()},
        )
        self.zones.pop(message.id, None)

    # Also only called for cached messages. An edit adds the difference between the old and new text. The message itself counts in both, so its message count changes only when the edit adds or removes a command prefix the server ignores (`ignore_prefixes`). A message whose counts the tables don't hold (see `_counted`) is left alone, and so is everything when the server doesn't follow edits: what the message counted for is then kept (`counted_as`) if the server follows deletes, so a delete takes out that and not the new text's counts.
    @commands.Cog.listener()
    @in_turn
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        # Embed unfurls and pin toggles fire MESSAGE_UPDATE with unchanged text, attachments, and stickers.
        if (
            before.content == after.content
            and [a.id for a in before.attachments] == [a.id for a in after.attachments]
            and [s.id for s in before.stickers] == [s.id for s in after.stickers]
        ):
            return
        since, changed_at = self.bot.db.counting_since(), now_snowflake()
        context = await self._context(before)
        if context is None:
            return
        rules, place = context
        if not rules.settings.follow_edits:
            if rules.settings.follow_deletes:
                self._remember_text(rules, place, before, changed_at)
            return
        counted = None
        # Read only for a message whose counts can differ from its new text's.
        if before.id >= rules.settings.rules_at and (
            before.id in self.counted_as or self._stats(rules, place, before) != self._stats(rules, place, after)
        ):
            counted = await self._counted(rules, place, before)
        self.counted_as.pop(before.id, None)
        if counted is None:
            return
        old = self._still_under_rules(rules, before, counted[0])
        new = self._still_under_rules(rules, before, self._stats(rules, counted[1], after))
        if old == new:
            return
        await self._apply(
            before,
            rules,
            place.channel_id,
            since,
            words=new.words - old.words,
            messages=new.messages - old.messages,
            attachments=new.attachments - old.attachments,
            emojis=new.emojis - old.emojis,
            keywords={
                k: new.keywords.get(k, 0) - old.keywords.get(k, 0) for k in old.keywords.keys() | new.keywords.keys()
            },
        )

    @tasks.loop(hours=6)
    @resilience.keep_running
    async def prune_daily(self) -> None:
        """Deletes daily counts older than DAILY_KEEP_DAYS and the analytics tables' rows older than ANALYTICS_KEEP_DAYS (each a day more, for servers behind UTC); months and all-time totals stay. A table that fails doesn't keep the others from being pruned; its error is raised at the end, so the loop tries again."""
        now = discord.utils.utcnow()
        failed: Exception | None = None
        for tables, keep_days in ((DAILY_TABLES, DAILY_KEEP_DAYS), (ANALYTICS_TABLES, ANALYTICS_KEEP_DAYS)):
            before = day_number(now - datetime.timedelta(days=keep_days + 1), 0)
            for table in tables:
                try:
                    await self.bot.db.prune_daily(before, tables=(table,))
                except Exception as error:
                    if failed is None:
                        failed = error
                    else:
                        log.warning("Pruning %s failed too: %s", table, resilience.describe(error))
        if failed is not None:
            raise failed

    @prune_daily.before_loop
    async def _before_prune(self) -> None:
        """Waits until the reads and message bursts of a start are over, because a prune holds the flush lock while it looks through whole tables."""
        await self.bot.wait_until_ready()
        await asyncio.sleep(PRUNE_AFTER_SECONDS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Counter(bot))
