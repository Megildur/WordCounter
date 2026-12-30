"""What WordCounter does when a tracked keyword is said: reacts, posts when the server's total reaches a milestone, or replies each time with a cooldown, as each keyword's rule says (rules.KeywordRule).

The counter calls `KeywordAlerts.heard` after counting a new message, and the work runs in a task of its own so counting never waits for Discord. A milestone needs the keyword's server total: it is read from the database the first time a keyword is heard and then kept in memory and added to (messages heard while it is read each add their own hits once, in turn), and read again TOTAL_SECONDS after it was last read, or as soon as the server's counts are deleted (a reset, a re-analysis, a wipe or a data deletion: `database.counts_version`) or /analyze_chat adds old ones (`database.counts_added`). An edit or a deleted message changes it only at that next read, so deleting a message and sending it again doesn't post the same milestone each time. Nobody is pinged: replies use no mentions.
"""

from __future__ import annotations
import asyncio
import contextlib
import logging
import time
import weakref
from collections import Counter, OrderedDict, deque
from collections.abc import Mapping

import discord

from cogs.utils import background
from cogs.utils.components import BRAND_COLOR, can_post_in, code_span, create_v2_view, own_permissions
from cogs.utils.resilience import DISCORD_REST_ERRORS, GuildBackoff, is_transient_error
from cogs.utils.rules import KeywordRule, ServerRules

log = logging.getLogger(__name__)

# The keywords of a message that have an alert, each with how often the message says it.
type Wanted = list[tuple[KeywordRule, int]]

# How long a keyword's server total kept in memory is trusted before it is read again.
TOTAL_SECONDS = 600.0
# The most (server, keyword) totals and cooldowns kept at once.
MAX_KEPT = 5000
# The most messages of one server whose alerts run at once, and the most that wait for one of those to end.
MAX_RUNNING, MAX_QUEUED = 100, 1000
# How long a channel that refused a post is left alone: this many seconds, twice as long after each refusal in a row, up to the most.
FIRST_WAIT, MAX_WAIT = 300.0, 3600.0


class KeywordAlerts:
    def __init__(self, bot: discord.Client) -> None:
        self.bot = bot
        # (server, keyword) to (time read, total, the server's counts_version when it was read, its counts_added just before).
        self.totals: OrderedDict[tuple[int, str], tuple[float, int, tuple[int, int], tuple[int, int]]] = OrderedDict()
        self.last_reply: OrderedDict[tuple[int, str], float] = OrderedDict()
        # The channels Discord refused a post in (AutoMod, a permission lost), each left alone for a while. The waits are by channel ID here.
        self.refused = GuildBackoff(FIRST_WAIT, MAX_WAIT)
        self.tasks: set[asyncio.Task] = set()
        # How many of the tasks are for each server.
        self.running: Counter[int] = Counter()
        # The messages of each server that wait for one of its tasks to end, the first heard first.
        self.queued: dict[int, deque[tuple[discord.Message, Wanted]]] = {}
        self.closed = False
        # One lock per server and keyword, so two messages heard together add to the total one after the other. A lock lives for as long as somebody holds it or waits for it.
        self.locks: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = weakref.WeakValueDictionary()
        # (server, keyword) to (hits, the server's counts_version then), by message, of the messages heard whose turn in `_total` hasn't come. They are counted already, so a total read meanwhile holds them, unless the counts were deleted since.
        self.waiting: dict[tuple[int, str], dict[int, tuple[int, tuple[int, int]]]] = {}

    def heard(self, message: discord.Message, rules: ServerRules, hits: Mapping[str, int]) -> None:
        """Starts the alerts for the keywords a new message counted, if any keyword has one, or has them wait while MAX_RUNNING of the server's are still running. Nothing starts once the alerts are closed. When MAX_QUEUED already wait, the message only adds to the totals kept and gets no alert, so a milestone it passes isn't posted."""
        wanted = [
            (rule, hits[rule.keyword])
            for rule in rules.keywords
            if rule.keyword in hits and (rule.alert_mode != "off" or rule.alert_reaction)
        ]
        if not wanted or self.closed:
            return
        guild_id = message.guild.id
        busy = self.running[guild_id] >= MAX_RUNNING
        if busy and len(self.queued.get(guild_id, ())) >= MAX_QUEUED:
            for rule, count in wanted:
                if (kept := self.totals.get((guild_id, rule.keyword))) is not None:
                    self.totals[(guild_id, rule.keyword)] = (kept[0], kept[1] + count, *kept[2:])
            return
        version = self.bot.db.counts_version(guild_id)
        for rule, count in wanted:
            if rule.alert_mode != "off":
                self.waiting.setdefault((guild_id, rule.keyword), {})[message.id] = (count, version)
        if busy:
            self.queued.setdefault(guild_id, deque()).append((message, wanted))
        else:
            self._start(message, wanted)

    def _start(self, message: discord.Message, wanted: Wanted) -> None:
        """Runs a message's alerts in a task, which starts those of the server's next waiting message when it ends."""
        guild_id = message.guild.id
        task = asyncio.get_running_loop().create_task(self._run(message, wanted))
        self.tasks.add(task)
        self.running[guild_id] += 1

        def done(task: asyncio.Task) -> None:
            self.tasks.discard(task)
            self.running[guild_id] -= 1
            if not self.running[guild_id]:
                del self.running[guild_id]
            if queue := self.queued.get(guild_id):
                following = queue.popleft()
                if not queue:
                    del self.queued[guild_id]
                self._start(*following)

        task.add_done_callback(done)

    async def close(self, timeout: float | None = None) -> None:
        """Cancels the alerts still running, drops those that wait, lets none start any more and waits up to `timeout` (background.STOP_SECONDS when None) for them to end, so none reads the database after it closes."""
        self.closed = True
        self.queued.clear()
        await background.close_all(self.tasks, "keyword alert", timeout)
        self.waiting.clear()

    def forget(self, guild_id: int | None = None) -> None:
        """Drops the totals and cooldowns kept (for one server, or all), so the next milestone reads the database again. Only a data deletion has to call it, so nothing of the server stays in memory: `_total` sees the server's counts_version change with any deletion of counts."""
        for kept in (self.totals, self.last_reply):
            for key in [key for key in kept if guild_id is None or key[0] == guild_id]:
                del kept[key]

    async def _run(self, message: discord.Message, wanted: Wanted) -> None:
        for rule, hits in wanted:
            try:
                await self._alert(message, rule, hits)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("A keyword alert failed in one server: %s", type(error).__name__, exc_info=error)
            finally:
                key = (message.guild.id, rule.keyword)
                if self._turn_taken(key, message.id) is not None:
                    # It failed before it was added to the total, so the total kept is short of it and has to be read again.
                    self.totals.pop(key, None)

    def _turn_taken(self, key: tuple[int, str], message_id: int) -> tuple[int, int] | None:
        """Stops waiting for a message's hits. Returns the server's counts_version when it was heard, or None when nothing waited for it."""
        messages = self.waiting.get(key, {})
        _, heard_at = messages.pop(message_id, (0, None))
        if not messages:
            self.waiting.pop(key, None)
        return heard_at

    async def _total(self, guild_id: int, rule: KeywordRule, hits: int, message_id: int) -> tuple[int, int]:
        """Returns (total before this message, total after it). Both are the same when counts were deleted since it was heard, since its own may be among them."""
        key = (guild_id, rule.keyword)
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            version = self.bot.db.counts_version(guild_id)
            heard_at = self._turn_taken(key, message_id) or version
            # Taken before the read, so counts added while it runs have the total read once more.
            added = self.bot.db.counts_added(guild_id)
            kept = self.totals.get(key)
            if kept is None or time.monotonic() - kept[0] > TOTAL_SECONDS or kept[2:] != (version, added):
                total = await self.bot.db.get_keyword_total(guild_id, rule.keyword)
                # The total holds every message counted until now. The ones still waiting for their turn come after this one and add their own hits then, so they are left out here: a burst that arrives before or during the read passes a milestone once and isn't counted twice. One heard before counts were deleted adds nothing on its turn, so it isn't left out.
                read_at = time.monotonic()
                version = self.bot.db.counts_version(guild_id)
                later = sum(count for count, then in self.waiting.get(key, {}).values() if then == version)
                after = max(0, total - later)
                before = max(0, after - hits) if heard_at == version else after
            else:
                read_at, before = kept[0], kept[1]
                after = before + hits if heard_at == version else before
            self.totals[key] = (read_at, after, version, added)
            self.totals.move_to_end(key)
            while len(self.totals) > MAX_KEPT:
                self.totals.popitem(last=False)
            return before, after

    async def _alert(self, message: discord.Message, rule: KeywordRule, hits: int) -> None:
        guild = message.guild
        have = own_permissions(message.channel, guild.me)
        if rule.alert_reaction and have.add_reactions and have.read_message_history:
            with contextlib.suppress(*DISCORD_REST_ERRORS):
                await message.add_reaction(discord.PartialEmoji.from_str(rule.alert_reaction))
        if rule.alert_mode == "off":
            return
        before, after = await self._total(guild.id, rule, hits, message.id)
        if before == after:
            return
        if rule.alert_mode == "milestone":
            step = max(1, rule.alert_step)
            if before // step == after // step:
                return
            reached = after // step * step
            text = f"{code_span(rule.keyword)} has now been said **{reached:,}** times in this server. {message.author.mention} said number {reached:,}."
            title = "Keyword milestone"
        elif rule.alert_mode != "every":
            return
        else:
            key = (guild.id, rule.keyword)
            now = time.monotonic()
            if now - self.last_reply.get(key, float("-inf")) < rule.alert_cooldown:
                return
            self.last_reply[key] = now
            self.last_reply.move_to_end(key)
            while len(self.last_reply) > MAX_KEPT:
                self.last_reply.popitem(last=False)
            text = (
                f"{message.author.mention} said {code_span(rule.keyword)}. That's **{after:,}** times in this server."
            )
            title = "Keyword counted"
        channel = guild.get_channel_or_thread(rule.alert_channel_id) if rule.alert_channel_id else message.channel
        if not can_post_in(channel, guild.me) or not self.refused.due(channel.id):
            return
        try:
            await channel.send(
                view=create_v2_view(title, text, color=BRAND_COLOR), allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException as error:
            if not is_transient_error(error):
                self.refused.fail(channel.id)
                if len(self.refused.waits) > MAX_KEPT:
                    self.refused.prune(list(self.refused.waits)[MAX_KEPT // 2 :])
            raise
        self.refused.clear(channel.id)
