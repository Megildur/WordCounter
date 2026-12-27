"""What WordCounter does when a tracked keyword is said: reacts, posts when the server's total reaches a milestone, or replies each time with a cooldown, as each keyword's rule says (rules.KeywordRule).

The counter calls `KeywordAlerts.heard` after counting a new message, and the work runs in a task of its own so counting never waits for Discord. A milestone needs the keyword's server total: it is read from the database the first time a keyword is heard and then kept in memory and added to (messages heard while it is read each add their own hits once, in turn), and read again TOTAL_SECONDS after it was last read, or as soon as the server's counts are deleted (a reset, a re-analysis, a wipe or a data deletion: `database.counts_version`). An edit or a deleted message changes it only at that next read, so deleting a message and sending it again doesn't post the same milestone each time. Nobody is pinged: replies use no mentions.
"""

from __future__ import annotations
import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping

import discord

from cogs.utils import background
from cogs.utils.components import BRAND_COLOR, code_span, create_v2_view
from cogs.utils.rules import KeywordRule, ServerRules

log = logging.getLogger(__name__)

# How long a keyword's server total kept in memory is trusted before it is read again.
TOTAL_SECONDS = 600.0
# The most (server, keyword) totals and cooldowns kept at once.
MAX_KEPT = 5000


class KeywordAlerts:
    def __init__(self, bot: discord.Client) -> None:
        self.bot = bot
        # (server, keyword) to (time read, total, the server's counts_version when it was read).
        self.totals: OrderedDict[tuple[int, str], tuple[float, int, tuple[int, int]]] = OrderedDict()
        self.last_reply: OrderedDict[tuple[int, str], float] = OrderedDict()
        self.tasks: set[asyncio.Task] = set()
        # One lock per server and keyword, so two messages heard together add to the total one after the other.
        self.locks: dict[tuple[int, str], asyncio.Lock] = {}
        # (server, keyword) to the hits, by message, of the messages heard whose turn in `_total` hasn't come. They are counted already, so a total read meanwhile holds them.
        self.waiting: dict[tuple[int, str], dict[int, int]] = {}

    def heard(self, message: discord.Message, rules: ServerRules, hits: Mapping[str, int]) -> None:
        """Starts the alerts for the keywords a new message counted, if any keyword has one."""
        wanted = [
            (rule, hits[rule.keyword])
            for rule in rules.keywords
            if rule.keyword in hits and (rule.alert_mode != "off" or rule.alert_reaction)
        ]
        if not wanted:
            return
        for rule, count in wanted:
            if rule.alert_mode != "off":
                self.waiting.setdefault((message.guild.id, rule.keyword), {})[message.id] = count
        task = asyncio.get_running_loop().create_task(self._run(message, wanted))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self, timeout: float | None = None) -> None:
        """Cancels the alerts still running and waits up to `timeout` (background.STOP_SECONDS when None) for them to end, so none reads the database after it closes."""
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await background.wait_ended(tasks, "keyword alert", timeout)

    def forget(self, guild_id: int | None = None) -> None:
        """Drops kept totals (for one server, or all), so the next milestone reads the database again. A reset or a deletion needs no call: `_total` sees the server's counts_version change."""
        for key in [key for key in self.totals if guild_id is None or key[0] == guild_id]:
            del self.totals[key]

    async def _run(self, message: discord.Message, wanted) -> None:
        for rule, hits in wanted:
            try:
                await self._alert(message, rule, hits)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("A keyword alert failed in one server: %s", type(error).__name__)
            finally:
                key = (message.guild.id, rule.keyword)
                if self._turn_taken(key, message.id):
                    # It failed before it was added to the total, so the total kept is short of it and has to be read again.
                    self.totals.pop(key, None)

    def _turn_taken(self, key: tuple[int, str], message_id: int) -> bool:
        """Stops waiting for a message's hits. Returns whether they were still waited for."""
        messages = self.waiting.get(key, {})
        waited = messages.pop(message_id, None) is not None
        if not messages:
            self.waiting.pop(key, None)
        return waited

    async def _total(self, guild_id: int, rule: KeywordRule, hits: int, message_id: int) -> tuple[int, int]:
        """Returns (total before this message, total after it)."""
        key = (guild_id, rule.keyword)
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            self._turn_taken(key, message_id)
            kept = self.totals.get(key)
            version = self.bot.db.counts_version(guild_id)
            if kept is None or time.monotonic() - kept[0] > TOTAL_SECONDS or kept[2] != version:
                total = await self.bot.db.get_keyword_total(guild_id, rule.keyword)
                # The total holds every message counted until now. The ones still waiting for their turn come after this one and add their own hits then, so they are left out here: a burst that arrives before or during the read passes a milestone once and isn't counted twice.
                read_at = time.monotonic()
                after = max(0, total - sum(self.waiting.get(key, {}).values()))
                before = max(0, after - hits)
            else:
                read_at, before, after = kept[0], kept[1], kept[1] + hits
            self.totals[key] = (read_at, after, version)
            self.totals.move_to_end(key)
            while len(self.totals) > MAX_KEPT:
                old_key, _ = self.totals.popitem(last=False)
                self.locks.pop(old_key, None)
            return before, after

    async def _alert(self, message: discord.Message, rule: KeywordRule, hits: int) -> None:
        guild = message.guild
        me = guild.me
        if rule.alert_reaction and message.channel.permissions_for(me).add_reactions:
            try:
                await message.add_reaction(discord.PartialEmoji.from_str(rule.alert_reaction))
            except discord.HTTPException:
                pass
        if rule.alert_mode == "off":
            return
        before, after = await self._total(guild.id, rule, hits, message.id)
        if rule.alert_mode == "milestone":
            step = max(1, rule.alert_step)
            if before // step == after // step:
                return
            reached = after // step * step
            text = f"{code_span(rule.keyword)} has now been said **{reached:,}** times in this server. {message.author.mention} said number {reached:,}."
            title = "Keyword milestone"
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
        if channel is None:
            return
        perms = channel.permissions_for(me)
        # Posting inside a thread or forum post requires Send Messages in Threads rather than Send Messages.
        if not (perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages):
            return
        await channel.send(
            view=create_v2_view(title, text, color=BRAND_COLOR), allowed_mentions=discord.AllowedMentions.none()
        )
