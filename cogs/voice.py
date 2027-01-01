"""Tracks how many seconds members spend in voice and stage channels alongside message counts.

Voice time only runs when a server enables **Voice time** in /settings (`track_voice`, off by default). It skips the AFK channel, bots, and ignored channels, roles or members; per-server voice settings control whether muted, deafened or solo members count (rules and open stretches live in cogs/utils/voice_time.py). Any join, leave, move, mute or deafen settles that server's channels, and open stretches are queued via `bot.db.queue_activity(voice=...)` when they close and every CHECKPOINT_SECONDS while active so leaderboards stay current and crashes lose at most one interval.

Settings, channel and ignore changes take effect as soon as they are saved. Every new gateway session and periodic checkpoint re-settles active servers to cover missed events. If a server's rules can't be read during an outage, nobody new starts counting while existing stretches continue under the last known rules; unavailable servers close their stretches until they return, and servers that removed WordCounter while offline close theirs when the new session starts. On shutdown, main.py unloads cogs first so all open stretches queue before the final database flush. Offline time is never counted, and only duration per channel is stored, never audio.
"""

from __future__ import annotations
import logging
import time
from collections import defaultdict
from collections.abc import Set
from typing import NamedTuple

import discord
from discord.ext import commands, tasks

from cogs.utils import background, config, resilience
from cogs.utils.components import place_of
from cogs.utils.rules import GuildRules
from cogs.utils.stored_data import Kind
from cogs.utils.voice_time import CHECKPOINT_SECONDS, Credit, Ledger, Listener, Room, counted, on_calendar, pieces

log = logging.getLogger(__name__)

# Monotonic clock for measuring stretches without host clock jumps; aliased here so tests can swap it.
clock = time.monotonic

# How many times one settle reads a server's rules when something is deleted or reset while it reads them.
READ_TRIES = 3


def place_and_sound(state: discord.VoiceState) -> tuple[int, bool, bool, bool, bool, bool]:
    """Returns the voice-state fields that affect counting so two states can be compared. Uses `id(state.channel)` instead of the channel itself because an outage creates a new channel object that still compares equal to the old one."""
    return id(state.channel), state.self_mute, state.mute, state.suppress, state.self_deaf, state.deaf


def listener(member: discord.Member) -> Listener:
    state = member.voice
    return Listener(
        member.id,
        frozenset(role.id for role in member.roles),
        member.bot,
        # Discord mutes a stage's audience with `suppress` alone.
        bool(state and (state.self_mute or state.mute or state.suppress)),
        bool(state and (state.self_deaf or state.deaf)),
    )


def people_in(channel: discord.VoiceChannel | discord.StageChannel) -> list[discord.Member]:
    """Returns members currently in `channel`. Filters out stale entries left in `channel.members` after a guild outage, when discord.py replaces the channel object but leaves departed members' voice states pointing at the old one."""
    return [member for member in channel.members if member.voice is not None and member.voice.channel is channel]


def someone_in_voice(guild: discord.Guild) -> bool:
    return any(map(people_in, (*guild.voice_channels, *guild.stage_channels)))


class VoiceRules(NamedTuple):
    """Cached tracking config (`get_guild_tracking_config`) and settings that decide who counts in a server. Defaults to counting nobody."""

    watched: Set[int] = frozenset()
    ignored: Set[int] = frozenset()
    settings: GuildRules = GuildRules()


class VoiceTime(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.ledger = Ledger()
        # Last known rules per active server, used during database outages and for the server's UTC offset when saving stretches.
        self._known: dict[int, VoiceRules] = {}
        # Incremented on every deletion, reset or settings change so an in-flight settle knows its DB read may be stale.
        self._changes = 0
        self._unloaded = False
        # The servers about to be settled because their settings changed, and the tasks that do it.
        self._changed: set[int] = set()
        self._tasks = background.Background()

    async def cog_load(self) -> None:
        self.bot.db.forget_listeners.append(self._settings_changed)
        self.checkpoint.start()

    async def cog_unload(self) -> None:
        # Events still being handled outlive the unload. From here on they change nothing, or a member would count in this cog and in the one loaded after it.
        self._unloaded = True
        if self._settings_changed in self.bot.db.forget_listeners:
            self.bot.db.forget_listeners.remove(self._settings_changed)
        # The checkpoint and the settles cut off mid-run end first, so the stretches they were settling are in the ledger when they are all closed and queued here.
        await background.cancel_loop(self.checkpoint)
        await self._tasks.close_all()
        await background.hand_over(self._save(self.ledger.close_all(clock())), "voice time")

    def _settings_changed(self, guild_id: int | None) -> None:
        """Re-settles a server right after its settings, tracked channels or ignore lists change so time after disabling tracking never counts. Registered as a database listener; when called with None (multi-server change), the next checkpoint handles it."""
        self._changes += 1
        guild = None if guild_id is None else self.bot.get_guild(guild_id)
        if guild is None or guild.id in self._changed:
            return
        if guild.id in self.ledger.guilds() or someone_in_voice(guild):
            self._changed.add(guild.id)
            self._tasks.spawn(self._settle_changed(guild))

    async def _settle_changed(self, guild: discord.Guild) -> None:
        # Taken out first, so a change made while this one is being settled is settled after it.
        self._changed.discard(guild.id)
        await self.settle(guild)

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """Drops open stretches for a deleted user or server without saving them (called by `stored_data.delete` before and after the deletion). Members still in voice start a fresh stretch at the next settle unless they are now banned or excluded."""
        self._changes += 1
        self.ledger.forget(target_id)
        if kind != "user":
            self._known.pop(target_id, None)

    def forget_where(self, guild_id: int, user_id: int | None = None, channel_id: int | None = None) -> None:
        """Drops open stretches covered by a count reset (`Ledger.forget_where`) without saving them; called by `voice_time.forget_voice`."""
        self._changes += 1
        self.ledger.forget_where(guild_id, user_id, channel_id)

    async def _read(self, guild_id: int) -> VoiceRules:
        watched, ignored = await self.bot.db.get_guild_tracking_config(guild_id)
        if not watched:
            return VoiceRules()
        return VoiceRules(watched, ignored, (await self.bot.db.get_rules(guild_id)).settings)

    def _rooms(self, guild: discord.Guild, known: VoiceRules) -> dict[int, set[int]]:
        """{channel: who counts there now} for each voice and stage channel with someone in it."""
        watched, ignored, settings = known
        if not watched or not settings.track_voice:
            return {}
        afk = guild.afk_channel.id if guild.afk_channel else None
        blocked = self.bot.blacklisted
        rooms: dict[int, set[int]] = {}
        for channel in (*guild.voice_channels, *guild.stage_channels):
            members = people_in(channel)
            if not members:
                continue
            place = place_of(guild, channel, watched, ignored)
            room = Room(
                channel.id, tuple(listener(m) for m in members), place.tracked and place.server_on, channel.id == afk
            )
            rooms[channel.id] = counted(settings, room, blocked)
        return rooms

    async def settle(self, guild: discord.Guild, *, read: bool = True) -> Exception | None:
        """Syncs one server's open stretches with who is currently in voice and queues any stretches that closed. Does nothing after unload. Returns a transient database error if reading the rules failed; pass `read=False` to reuse the last known rules without querying the database after an earlier outage."""
        if self._unloaded:
            return None
        if guild.id in self.bot.blacklisted:
            self.ledger.forget_where(guild.id)
            return None
        if guild.unavailable:
            return None
        outage = None
        for _ in range(READ_TRIES):
            changes = self._changes
            found, outage = None, None
            if read:
                try:
                    found = await self._read(guild.id)
                except Exception as error:
                    log.warning("Couldn't read the counting rules for voice time", exc_info=error)
                    outage = error if resilience.is_transient_error(error) else None
            if self._unloaded:
                return outage
            if self.bot.get_guild(guild.id) is not guild or guild.unavailable:
                # While the rules were read, WordCounter was removed from the server, an outage began or a new session replaced it. Its stretches were closed then, and this old view of who is in voice mustn't open them again.
                return outage
            if guild.id in self.bot.blacklisted:
                # Banned while the rules were read: its stretches were dropped then, and this must not open them again.
                return outage
            if changes == self._changes:
                break
        else:
            # Something was deleted, reset or changed during every try. The next event or checkpoint settles the server.
            return outage
        if found is not None:
            rooms = self._rooms(guild, found)
            if found.watched and found.settings.track_voice:
                self._known[guild.id] = found
        else:
            # The rules can't be read, so nobody new starts, and by the last ones known who already counted goes on or stops.
            there = self.ledger.open_in(guild.id)
            rooms = {
                channel_id: {user_id for user_id in counting if there.get(user_id) == channel_id}
                for channel_id, counting in self._rooms(guild, self._known.get(guild.id, VoiceRules())).items()
            }
        # No await between reading the channels and changing the ledger, so two events can't interleave here.
        await self._save(self.ledger.settle_guild(guild.id, rooms, clock()))
        return outage

    async def _save(self, credits: list[Credit]) -> None:
        """Queues finished stretch durations into the database's pending activity buffer, skipping banned servers and users. When `ACTIVITY_FLUSH_SECONDS <= 0`, flushes immediately in one batch; if shutdown or reload interrupts the flush, the queued durations remain for the next flush or final shutdown write."""
        banned = self.bot.blacklisted
        credits = [credit for credit in credits if credit.guild_id not in banned and credit.user_id not in banned]
        if not credits:
            return
        totals: dict[tuple[int, int, int, int, int, int], int] = defaultdict(int)
        now, wall = clock(), time.time()
        for credit in credits:
            started, ended = on_calendar(credit, now, wall)
            offset = self._known.get(credit.guild_id, VoiceRules()).settings.utc_offset
            for year, month, day, seconds in pieces(started, ended, offset):
                totals[(credit.guild_id, credit.user_id, credit.channel_id, year, month, day)] += seconds
        for (guild_id, user_id, channel_id, year, month, day), seconds in totals.items():
            if seconds > 0:
                try:
                    await self.bot.db.queue_activity(
                        guild_id, user_id, channel_id, year, month, day=day, voice=seconds, hold=True
                    )
                except Exception as error:
                    log.error("Couldn't queue voice time", exc_info=error)
        if config.ACTIVITY_FLUSH_SECONDS <= 0:
            try:
                await self.bot.db.flush_activity()
            except Exception as error:
                log.warning("Couldn't write voice time now, what still waits goes with the next write", exc_info=error)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        # A bot never counts and is no company, and Discord sends this for a stream or a camera too, which changes nobody's time.
        if not member.bot and place_and_sound(before) != place_and_sound(after):
            await self.settle(member.guild)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # A new gateway session: voice changes during the gap weren't sent.
        await self._settle_all()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        await self.settle(guild)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        # An outage hides who leaves, so the stretches close now and start again from on_guild_available.
        await self._save(self.ledger.close_guild(guild.id, clock()))

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self._save(self.ledger.close_guild(guild.id, clock()))
        self._known.pop(guild.id, None)

    async def _settle_all(self) -> Exception | None:
        """Re-settles every relevant server after closing stretches for servers that are unavailable or no longer in `bot.guilds` (Discord sends no `on_guild_remove` if the bot was kicked during a disconnect). Because most servers leave voice time off, one query checks which servers with active voice users have it enabled, and only those plus servers with open stretches are settled. If a database read hits an outage, the remaining servers settle using their last known rules and the error is returned."""
        guilds = list(self.bot.guilds)
        busy = self.ledger.guilds()
        here = {guild.id for guild in guilds}
        hidden = busy - {guild.id for guild in guilds if not guild.unavailable}
        # All closed before the first await, so a server that comes back meanwhile keeps the stretches it starts again.
        now = clock()
        await self._save([credit for guild_id in hidden for credit in self.ledger.close_guild(guild_id, now)])
        for guild_id in set(self._known) - here:
            self._known.pop(guild_id, None)
        due, outage = busy, None
        idle = [guild.id for guild in guilds if guild.id not in busy and someone_in_voice(guild)]
        if idle:
            try:
                due = busy | await self.bot.db.voice_servers(idle)
            except Exception as error:
                # Nobody new starts in them until that can be read.
                log.warning("Couldn't read which servers count voice time", exc_info=error)
                outage = error if resilience.is_transient_error(error) else None
        for guild in guilds:
            if guild.id in due:
                outage = await self.settle(guild, read=outage is None) or outage
        return outage

    @tasks.loop(seconds=CHECKPOINT_SECONDS)
    @resilience.keep_running
    async def checkpoint(self) -> None:
        # Settling first applies what changed since the last event, such as a role given or taken; then the time so far is saved, during an outage too.
        outage = await self._settle_all()
        await self._save(self.ledger.checkpoint(clock()))
        if outage is not None:
            # keep_running counts it and says when the database is back.
            raise outage

    @checkpoint.before_loop
    async def _before_checkpoint(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceTime(bot))
