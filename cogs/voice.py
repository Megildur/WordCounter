"""Voice time: how long members spend in the server's voice and stage channels, counted in seconds beside the message counts.

It counts only where the server turned **Voice time** on in /settings (`track_voice`, off by default) and only in channels the server counts, never the AFK channel, never bots, and never the roles and members the server doesn't count; the voice settings decide whether muted, deafened or lone members count (cogs/utils/voice_time.py has the rules and the open stretches). Each time someone joins, leaves, moves, or is muted or deafened, that server's channels are settled; a stretch is queued with `bot.db.queue_activity(voice=...)` when it closes and every CHECKPOINT_SECONDS while it runs, so leaderboards stay close to live and a crash loses at most that much. A change of the server's settings, tracked channels or ignore lists is applied as soon as it is saved. After each new gateway session, and at every checkpoint, the servers that count voice time are settled again, since events may have been missed. While a server's rules can't be read nobody new starts counting, and the last rules known decide who of the others goes on; a server that becomes unavailable has its stretches closed at once, and they start again when it comes back; one WordCounter was removed from while it wasn't connected has its stretches closed as the new session begins. At shutdown every open stretch is queued before the database writes what is waiting and closes (main.py unloads the cogs first). The time WordCounter is offline isn't counted. Only how long someone was in which channel is kept, never audio or anything said.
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

# What stretches are measured with: it only goes forward, at the same pace, whatever happens to the host's clock. A name of its own so the checks can set it.
clock = time.monotonic

# How many times one settle reads a server's rules when something is deleted or reset while it reads them.
READ_TRIES = 3


def place_and_sound(state: discord.VoiceState) -> tuple[int, bool, bool, bool, bool, bool]:
    """What of a voice state decides whether its member counts, to compare two states by. The channel goes in as the object it is: after an outage a channel has a new one, which equals the old."""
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
    """Who is in a voice or stage channel now. `channel.members` also lists those who left it during an outage: the server comes back with new channel objects, and discord.py never takes out the voice state that still points at the old one."""
    return [member for member in channel.members if member.voice is not None and member.voice.channel is channel]


def someone_in_voice(guild: discord.Guild) -> bool:
    return any(map(people_in, (*guild.voice_channels, *guild.stage_channels)))


class VoiceRules(NamedTuple):
    """What decides who counts in a server: its tracked and ignored channels (`get_guild_tracking_config`) and its settings. As it starts out nobody counts."""

    watched: Set[int] = frozenset()
    ignored: Set[int] = frozenset()
    settings: GuildRules = GuildRules()


class VoiceTime(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.ledger = Ledger()
        # The last rules read of each server that counts voice time. They decide who goes on counting while the rules can't be read, and their time zone the day a stretch is saved under.
        self._known: dict[int, VoiceRules] = {}
        # Moves on with every deletion, reset and change of settings, so a settle that was reading a server's rules then knows they may be from before it.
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
        """Settles a server as soon as its settings, tracked channels or ignore lists are saved, so time from after voice time or tracking was turned off never counts. The database calls it for every write to those, with None when it may have been any server's: the next checkpoint settles them then."""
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
        """Drops the open stretches of a user or a server without saving them, for a data deletion (`stored_data.delete`, which calls it before the delete and again after it). A member still in a call starts a new stretch at the next settle, unless they are now banned or no longer counted."""
        self._changes += 1
        self.ledger.forget(target_id)
        if kind != "user":
            self._known.pop(target_id, None)

    def forget_where(self, guild_id: int, user_id: int | None = None, channel_id: int | None = None) -> None:
        """Drops the open stretches a reset of counts clears (`Ledger.forget_where`) without saving them. `voice_time.forget_voice` calls it for the resets."""
        self._changes += 1
        self.ledger.forget_where(guild_id, user_id, channel_id)

    async def _read(self, guild_id: int) -> VoiceRules:
        """The server's rules now."""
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
        """Brings one server's open stretches in line with who is in its voice channels now and saves the ones that closed. After the unload it does nothing. Returns the error when an outage kept the rules from being read; `read` False goes by the last rules known without asking the database, for a caller that has just met one."""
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
        """Puts the time of these stretches with the database's waiting counts, leaving out banned servers and members. With ACTIVITY_FLUSH_SECONDS at 0 nothing writes those soon, so it then writes them itself, every member in one go: a stop or a reload that cuts the write off leaves the time waiting, for the next write or, at shutdown, the database's last one."""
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
        """Settles every server, and first closes the stretches of each one that can't be seen: those in an outage, and those WordCounter is no longer in. One that removed it while the gateway was down is only missing from the new session's servers, with no on_guild_remove, so nothing else would ever close its stretches. Voice time is off in most servers, so one read says which of those with people in voice count it, and only they and the servers with an open stretch are settled. Once a read finds the database out of reach nothing more is read, the servers left are settled by the last rules known, and the error is returned."""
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
