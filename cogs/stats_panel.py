"""The live stats panel: /owner stats_panel posts it in a channel, and a loop edits it every few minutes.

The owner picks the channel (one panel per server). The loop reads every figure from memory and the database totals, draws the card once, or keeps the last one while its numbers are the same, and edits each panel's message, uploading the card only when the message doesn't have it yet, and stops the pass at the first 429, server error or lost connection. A server whose panel can't be updated is tried again after a wait of its own: RATE_LIMITED_WAIT or what Discord asks for after a 429, otherwise one that doubles from FIRST_BACKOFF up to MAX_BACKOFF. A panel whose message was deleted is posted again in the same channel. One whose channel is deleted (also while the bot was offline, noticed once it's back, unless Discord has the server unavailable), or whose server the bot has left, is forgotten.
"""

from __future__ import annotations
import asyncio
import logging
import math
import time
import weakref
from dataclasses import dataclass
from typing import NamedTuple
import discord
from discord import app_commands
from discord.ext import commands, tasks
from cogs.utils import background, cards, people, resilience
from cogs.utils.components import BRAND_COLOR, ERROR_COLOR, NEUTRAL_COLOR, create_v2_view, send_ephemeral
from cogs.utils.discord_shims import is_obfuscated_channel
from cogs.utils.mysql import DatabaseError, LostCommit
from cogs.utils.resilience import DISCORD_REST_ERRORS
from cogs.utils.stored_data import Kind

log = logging.getLogger(__name__)

NO_PINGS = discord.AllowedMentions.none()

UPDATE_MINUTES = 5
# In seconds: the first wait after a failed update, doubled each time up to MAX_BACKOFF. Two updates long, so at least one pass always leaves the panel out.
FIRST_BACKOFF = 2 * UPDATE_MINUTES * 60
MAX_BACKOFF = 3600
# A 429 that reaches the code means Discord is blocking this address for a while, so the panel waits this long, or longer if Discord asks for it.
RATE_LIMITED_WAIT = 1800
# Discord's codes on a 404.
UNKNOWN_CHANNEL = 10003
UNKNOWN_MESSAGE = 10008
# The card is a file, so its channel needs Attach Files too.
PANEL_NEEDS = ("view_channel", "send_messages", "attach_files")
NEEDS_NAMES = {"view_channel": "View Channel", "send_messages": "Send Messages", "attach_files": "Attach Files"}


@dataclass(frozen=True)
class Figures:
    servers: int
    people: int  # each person once, however many servers they share with the bot, bots left out
    people_complete: bool  # false while some server's member list isn't fully loaded, so `people` is a floor
    commands: int  # slash commands, the same count as the home page
    words: int | None  # None while the database can't be read
    messages: int | None
    latency_ms: int | None  # to Discord's gateway, None while it's disconnected
    started_at: int | None  # when the bot started, in Unix seconds


class Answer(NamedTuple):
    """What /owner stats_panel says when it's done."""

    title: str
    body: str
    color: discord.Colour = BRAND_COLOR


def short(number: int | None) -> str:
    """A count with thousands separators, written short from a billion up, or a dash when it isn't known."""
    if number is None:
        return "–"
    # A count that one decimal would round up to 1000.0B is written as 1.0T.
    for start, size, suffix in ((999_950_000_000, 10**12, "T"), (10**9, 10**9, "B")):
        if number >= start:
            return f"{number / size:.1f}{suffix}"
    return f"{number:,}"


def slash_commands(bot: commands.Bot) -> int:
    """How many slash commands people can use, each subcommand by itself and /owner's left out, as the home page counts them."""
    return sum(not isinstance(command, app_commands.Group) for command in bot.tree.walk_commands())


def latency_text(latency_ms: int | None) -> str:
    return f"{latency_ms} ms" if latency_ms is not None else "offline"


def up_for(seconds: int) -> str:
    """How long, to the minute: "12 minutes", "3 hours 4 minutes". Written here at every update instead of by Discord's relative time, which the app only redraws now and then."""
    seconds = max(60, round(seconds / 60) * 60)
    parts = []
    for size, name in ((604800, "week"), (86400, "day"), (3600, "hour"), (60, "minute")):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {name}{'s' if count != 1 else ''}")
        if len(parts) == 2:
            break
    return " ".join(parts)


def missing_in(channel: discord.abc.GuildChannel | discord.Thread) -> tuple[str, ...]:
    """The names of what the bot lacks in `channel` to post the panel, or nothing. It lacks everything in a channel it can't see: one Discord hides from it, even while the cache still says it's an administrator, as it does for a moment after losing that, a private one, and a thread whose channel isn't in memory. The same goes for a server whose own member isn't in memory (`guild.me` is None), as its permissions can't be read."""
    everything = tuple(NEEDS_NAMES[name] for name in PANEL_NEEDS)
    if channel.guild.me is None or is_obfuscated_channel(channel):
        return everything
    try:
        permissions = channel.permissions_for(channel.guild.me)
    except discord.ClientException:
        return everything
    # discord.py leaves a private category's other permissions as they are.
    if not permissions.view_channel:
        return everything
    return tuple(NEEDS_NAMES[name] for name in PANEL_NEEDS if not getattr(permissions, name))


def tiles_of(figures: Figures) -> tuple[tuple[str, str, str], ...]:
    """(label, value, caption) for the card's six plaques, in reading order."""
    return (
        ("Servers", short(figures.servers), "WordCounter is in"),
        (
            "Unique users",
            short(figures.people),
            "each person once" if figures.people_complete else "each person, at least",
        ),
        ("Commands", short(figures.commands), "slash commands"),
        ("Words", short(figures.words), "counted so far"),
        ("Messages", short(figures.messages), "counted so far"),
        ("Latency", latency_text(figures.latency_ms), "to Discord"),
    )


def panel_view(figures: Figures, updated_at: int) -> discord.ui.LayoutView:
    """The message: the card on top, the same numbers in text under it."""
    shown_people = short(figures.people) if figures.people_complete else f"at least {short(figures.people)}"
    lines = [
        f"**Servers:** {short(figures.servers)}",
        f"**Unique users:** {shown_people}",
        f"**Commands:** {short(figures.commands)} slash commands",
        f"**Words counted:** {short(figures.words)}",
        f"**Messages counted:** {short(figures.messages)}",
        f"**Latency:** {latency_text(figures.latency_ms)}",
    ]
    if figures.started_at:
        lines.append(f"**Online for:** {up_for(updated_at - figures.started_at)}, since <t:{figures.started_at}:F>")
    description = f"WordCounter's live numbers: {short(figures.servers)} servers, {shown_people} unique users, {short(figures.words)} words counted. The flip counter floats above Earth beside six lit plaques."
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.Container(
            discord.ui.TextDisplay("## WordCounter live stats"),
            cards.gallery(cards.BOT_STATS_FILE, description),
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# Updated <t:{updated_at}:R>, and again every {UPDATE_MINUTES} minutes."),
            accent_colour=BRAND_COLOR,
        )
    )
    return view


class StatsPanel(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
        # Servers whose panel was posted, moved or forgotten since the last pass began.
        self._mutated: set[int] = set()
        # Servers /owner stats_panel is posting in right now. A deletion of a server's data takes it out, which tells `_post` not to keep the panel.
        self._posting: set[int] = set()
        # The channel of each server's panel, so events in every other server and channel don't reach the database. None before the first read, and for a server whose panel changed while the panels were being read. One that is gone may still be in here until the next read.
        self._places: dict[int, int | None] | None = None
        # The last card drawn and the numbers on it.
        self._card: tuple[tuple[tuple[str, str, str], ...], bytes] | None = None
        # The message of each server's panel and the card it shows, as far as Discord confirmed it.
        self._shown: dict[int, tuple[int, bytes]] = {}
        self._backoff = resilience.GuildBackoff(FIRST_BACKOFF, MAX_BACKOFF)

    async def cog_load(self) -> None:
        self.updates.start()

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.updates)

    def _lock(self, guild_id: int) -> asyncio.Lock:
        """Held while a server's panel is updated, posted, moved or forgotten, so these take turns there. A slow answer from Discord holds up that server's panel and no other."""
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = self._locks[guild_id] = asyncio.Lock()
        return lock

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """For a data deletion (`stored_data.delete`): a server's panel goes with its rows, so its wait ends, a pass under way looks the panel up again before it edits or reposts it, and a panel /owner stats_panel is posting there is taken back (`_post`). A user's ID is no server's, and changes nothing."""
        self._backoff.clear(target_id)
        self._mutated.add(target_id)
        self._posting.discard(target_id)
        self._shown.pop(target_id, None)

    async def figures(self) -> Figures:
        count, complete = people.unique_users(self.bot)
        try:
            messages, words = await self.bot.db.get_global_totals()
            resilience.tracker("database").record_recovery()
        except (DatabaseError, OSError) as error:
            # With the database down the panel still updates, with a dash where the totals go. The outage is counted with the others' failures instead of being logged at every update.
            if resilience.is_transient_error(error):
                resilience.tracker("database").record_failure(error, "reading the stats panel's totals")
            else:
                log.warning("Could not read the totals for the stats panel: %s", error)
            messages = words = None
        latency = self.bot.latency
        return Figures(
            servers=len(self.bot.guilds),
            people=count,
            people_complete=complete,
            commands=slash_commands(self.bot),
            words=words,
            messages=messages,
            latency_ms=round(latency * 1000) if math.isfinite(latency) else None,
            started_at=int(self.bot.started_at) if getattr(self.bot, "started_at", None) else None,
        )

    async def _draw(self) -> tuple[Figures, bytes]:
        """The numbers as they are now, and the card that shows them: the last one while nothing on it changed."""
        now = await self.figures()
        tiles = tiles_of(now)
        if self._card is None or self._card[0] != tiles:
            self._card = tiles, await asyncio.to_thread(cards.bot_stats_card, tiles)
        return now, self._card[1]

    async def _send(self, channel: discord.abc.Messageable, now: Figures, picture: bytes) -> discord.Message:
        return await channel.send(
            view=panel_view(now, int(time.time())),
            file=cards.picture_file(picture, cards.BOT_STATS_FILE),
            allowed_mentions=NO_PINGS,
        )

    async def _delete_message(self, channel: discord.abc.GuildChannel | None, message_id: int) -> None:
        if channel is None:
            return
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except DISCORD_REST_ERRORS:
            log.debug("Could not delete the stats panel message %s", message_id, exc_info=True)

    async def _refused(self, panel: tuple[int, int, int], error: Exception, doing: str) -> bool:
        """Handles an edit or a post of a panel that failed (one of DISCORD_REST_ERRORS). A deleted channel takes the panel's row along, and anything else makes the server wait. Returns what `refresh` does: False when Discord is down or out of reach or answered 429, as the other panels would fail too. The server waits then as well, so a panel that times out every time doesn't end every pass before the ones after it."""
        guild_id, channel_id, _ = panel
        guild = self.bot.get_guild(guild_id)
        if getattr(error, "code", None) == UNKNOWN_CHANNEL and self.bot.is_ready() and guild and not guild.unavailable:
            # The pass came between the channel's deletion and the event about it, or the event was missed.
            await self.bot.db.delete_stats_panel_channel(guild_id, channel_id)
            self._backoff.clear(guild_id)
            return True
        if isinstance(error, discord.RateLimited) or getattr(error, "status", None) == 429:
            wait = max(RATE_LIMITED_WAIT, resilience.retry_after(error))
            log.warning(
                "Discord turned down %s the stats panel in channel %s, which now waits %.0f s: %s",
                doing,
                channel_id,
                wait,
                resilience.describe(error),
            )
            self._backoff.fail(guild_id, wait)
            return False
        self._backoff.fail(guild_id)
        if isinstance(error, resilience.NETWORK_ERRORS) or resilience.is_transient_error(error):
            resilience.tracker("network").record_failure(error, f"{doing} a stats panel")
            return False
        log.warning(
            "Discord refused %s the stats panel in channel %s: %s", doing, channel_id, resilience.describe(error)
        )
        return True

    async def refresh(self, panel: tuple[int, int, int], now: Figures, picture: bytes) -> bool:
        """Show the current numbers on a panel, posting it again when its message is gone. A failure backs its server off, and an update that worked ends that. False when Discord answered 429 or a server error, or couldn't be reached, so the pass stops instead of asking again. A database error is raised, after a reposted panel that couldn't be saved is taken down again."""
        guild_id, channel_id, message_id = panel
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            if not self.bot.is_ready():
                # Only a connected bot's guild cache says it left: discord.py fills it from READY, where every server it is in is listed, unavailable ones too.
                return True
            # The bot left while it was offline, so no event said so.
            await self.bot.db.delete_stats_panel(guild_id)
            return True
        if guild_id in self.bot.blacklisted:
            # A ban deletes the panel's row, but one that broke off partway can leave it.
            return True
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            if self.bot.is_ready() and not guild.unavailable and guild.get_channel(channel_id) is None:
                # The channel was deleted while the bot was offline, so no event removed the row. A server Discord has unavailable (an outage) may have no channels loaded at all, so its panel is left alone.
                await self.bot.db.delete_stats_panel_channel(guild_id, channel_id)
            else:
                log.debug("The stats panel's channel %s isn't visible; leaving it for now", channel_id)
            return True
        # An edit without `attachments` leaves the message its card.
        files = {}
        if self._shown.get(guild_id) != (message_id, picture):
            # An upload that fails partway may have changed the card, so the next update sends it again.
            self._shown.pop(guild_id, None)
            files = {"attachments": [cards.picture_file(picture, cards.BOT_STATS_FILE)]}
        try:
            await channel.get_partial_message(message_id).edit(
                view=panel_view(now, int(time.time())), allowed_mentions=NO_PINGS, **files
            )
            self._shown[guild_id] = (message_id, picture)
            resilience.tracker("network").record_recovery()
            self._backoff.clear(guild_id)
            return True
        except DISCORD_REST_ERRORS as error:
            if getattr(error, "code", None) != UNKNOWN_MESSAGE:
                return await self._refused(panel, error, "updating")
            # Only the message is gone, so the panel is posted again.
        if guild.me is None:
            # A gap in the member cache, such as while a reconnect fills it: the permissions can't be read, which is no failure, so the next pass looks again.
            return True
        missing = missing_in(channel)
        if missing:
            log.warning("Can't post the stats panel in channel %s: it needs %s", channel_id, ", ".join(missing))
            self._backoff.fail(guild_id)
            return True
        try:
            message = await self._send(channel, now, picture)
        except DISCORD_REST_ERRORS as error:
            return await self._refused(panel, error, "posting")
        resilience.tracker("network").record_recovery()
        try:
            kept = await self.bot.db.set_stats_panel_message(guild_id, channel_id, message.id)
        except asyncio.CancelledError:
            # The bot is stopping. The next start posts the panel again, which would leave two.
            await self._delete_message(channel, message.id)
            raise
        except Exception as error:
            # A copy nobody edits would stay in the channel with frozen numbers, and the next pass would post another.
            await self._delete_message(channel, message.id)
            if resilience.is_transient_error(error):
                raise
            log.warning("Could not save the reposted stats panel in channel %s", channel_id, exc_info=True)
            self._backoff.fail(guild_id)
            return True
        if not kept:
            # The row went while the panel was being posted (the server's data was deleted, say), so nothing would ever update or delete this message.
            await self._delete_message(channel, message.id)
        else:
            self._shown[guild_id] = (message.id, picture)
        self._backoff.clear(guild_id)
        return True

    @tasks.loop(minutes=UPDATE_MINUTES)
    @resilience.keep_running
    async def updates(self) -> None:
        # Before the read, so what changes while it runs is noticed below.
        self._mutated.clear()
        panels = await self.bot.db.stats_panels()
        self._places = {guild_id: channel_id for guild_id, channel_id, _ in panels} | dict.fromkeys(self._mutated)
        self._shown = {guild_id: shown for guild_id, shown in self._shown.items() if guild_id in self._places}
        # A wait ends with its panel, also when no event said the panel is gone (its channel deleted, or the server left while the bot was offline).
        self._backoff.prune(panel[0] for panel in panels)
        panels = [panel for panel in panels if self._backoff.due(panel[0])]
        if not panels:
            return
        now, picture = await self._draw()
        for panel in panels:
            try:
                async with self._lock(panel[0]):
                    if panel[0] in self._mutated and await self.bot.db.stats_panel(panel[0]) != panel:
                        # It's gone, or was posted anew since the pass began, with newer numbers than these.
                        continue
                    if not await self.refresh(panel, now, picture):
                        break
            except Exception as error:
                # One panel's trouble waits by itself and doesn't keep the others from being updated. An outage concerns them all, so it ends the pass and `keep_running` counts it.
                self._backoff.fail(panel[0])
                if resilience.is_transient_error(error):
                    raise
                log.exception("The stats panel in channel %s failed to update", panel[1])

    @updates.before_loop
    async def before_updates(self) -> None:
        await self.bot.wait_until_ready()

    def _may_hold(self, guild_id: int, channel_id: int | None = None) -> bool:
        """Whether a server, or one channel of it, may have the panel, going by `_places`. Read under the server's lock, so a panel being posted there is in it."""
        if self._places is None:
            return True
        if guild_id not in self._places:
            return False
        return channel_id is None or self._places[guild_id] in (None, channel_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        # Waits for a post or a move in progress, so a channel deleted meanwhile doesn't get a row saved after it.
        async with self._lock(channel.guild.id):
            if not self._may_hold(channel.guild.id, channel.id):
                return
            try:
                await self.bot.db.delete_stats_panel_channel(channel.guild.id, channel.id)
                self._mutated.add(channel.guild.id)
            except Exception:
                log.warning("Could not forget the stats panel of deleted channel %s", channel.id, exc_info=True)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        async with self._lock(guild.id):
            self._backoff.clear(guild.id)
            if not self._may_hold(guild.id):
                return
            try:
                await self.bot.db.delete_stats_panel(guild.id)
                self._mutated.add(guild.id)
            except Exception:
                log.warning("Could not forget the stats panel of server %s", guild.id, exc_info=True)

    async def owner_panel(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None, remove: bool
    ) -> None:
        """Post the panel in `channel`, move it there, take it down, or say where it is."""
        guild = interaction.guild
        if guild is None:
            return
        if remove and channel is not None:
            await interaction.response.send_message(
                view=create_v2_view(
                    "Pick one",
                    "Use **channel** to post or move the panel, or **remove** to take it down, not both.",
                    color=NEUTRAL_COLOR,
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        async with self._lock(guild.id):
            # An error of Discord's is answered where it happens, or a timeout there would be blamed on the database here.
            try:
                current = await self.bot.db.stats_panel(guild.id)
                if remove:
                    answer = await self._remove(current)
                elif channel is None:
                    answer = self._where(current)
                else:
                    answer = await self._post(current, channel)
            except DatabaseError, OSError:
                log.warning("The stats panel command couldn't use the database", exc_info=True)
                answer = Answer("Couldn't do that", "The database didn't answer. Try again in a moment.", ERROR_COLOR)
        await send_ephemeral(interaction, create_v2_view(answer.title, answer.body, color=answer.color))

    @staticmethod
    def _where(current: tuple[int, int, int] | None) -> Answer:
        if current is None:
            return Answer("No stats panel here", "Pick a channel in **channel** to post one.", NEUTRAL_COLOR)
        guild_id, channel_id, message_id = current
        link = f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
        return Answer(
            "Stats panel",
            f"It's in <#{channel_id}> ([the message](<{link}>)) and updates every {UPDATE_MINUTES} minutes. Pick another channel in **channel** to move it, or turn on **remove** to take it down.",
            NEUTRAL_COLOR,
        )

    async def _remove(self, current: tuple[int, int, int] | None) -> Answer:
        if current is None:
            return Answer("Nothing to remove", "This server has no stats panel.", NEUTRAL_COLOR)
        await self.bot.db.delete_stats_panel(current[0])
        self._mutated.add(current[0])
        self._backoff.clear(current[0])
        await self._delete_message(self.bot.get_channel(current[1]), current[2])
        return Answer("Stats panel removed", "It's deleted and won't be posted again.")

    async def _save_place(self, place: tuple[int, int, int]) -> bool | None:
        """Save where a server's panel is now. True when it is saved, False when it isn't, and None when the database stopped answering before it said. When the save's answer was lost, what is saved now decides."""
        try:
            await self.bot.db.save_stats_panel(*place)
            saved = True
        except LostCommit:
            log.warning("The answer to saving the stats panel was lost", exc_info=True)
            try:
                saved = await self.bot.db.stats_panel(place[0]) == place
            except Exception:
                log.warning("Could not check whether the stats panel was saved", exc_info=True)
                saved = None
        except Exception:
            log.warning("Could not save the stats panel", exc_info=True)
            saved = False
        if saved is not False:
            self._mutated.add(place[0])
            if self._places is not None:
                # Saved for sure or only perhaps, when it may still be the old place.
                self._places[place[0]] = place[1] if saved else None
            # A new panel's message is fresh, whatever kept the old one from being updated.
            self._backoff.clear(place[0])
        return saved

    async def _post(self, current: tuple[int, int, int] | None, channel: discord.TextChannel) -> Answer:
        if channel.guild.me is None:
            return Answer(
                "Not ready yet", "WordCounter isn't ready in this server yet. Try again in a moment.", ERROR_COLOR
            )
        missing = missing_in(channel)
        if missing:
            needed = " and ".join(f"**{name}**" for name in missing)
            return Answer("Can't post there", f"WordCounter needs {needed} in {channel.mention}.", ERROR_COLOR)
        now, picture = await self._draw()
        self._posting.add(channel.guild.id)
        try:
            try:
                message = await self._send(channel, now, picture)
            except DISCORD_REST_ERRORS as error:
                log.warning("Could not post the stats panel in channel %s: %s", channel.id, resilience.describe(error))
                return self._not_posted(channel, error)
            try:
                saved = await self._save_place((channel.guild.id, channel.id, message.id))
            except asyncio.CancelledError:
                await self._delete_message(channel, message.id)
                raise
            deleted = channel.guild.id not in self._posting
        finally:
            self._posting.discard(channel.guild.id)
        if deleted:
            # The server's data was deleted meanwhile, so neither panel may stay, nor a row saved after the deletion.
            await self._delete_message(channel, message.id)
            if current is not None:
                await self._delete_message(self.bot.get_channel(current[1]), current[2])
            await self.bot.db.delete_stats_panel(channel.guild.id)
            return Answer(
                "Not posted",
                "This server's data was deleted while the panel was being posted, so WordCounter took the panel down again. Use the command again if you still want one here.",
                ERROR_COLOR,
            )
        if not saved:
            # A panel nobody updates is worse than saying it failed. If it was saved after all, the next update posts it again.
            await self._delete_message(channel, message.id)
            if saved is None:
                title = "Not sure it was saved"
                body = f"The database stopped answering, so WordCounter took the new panel down again. If it was saved, it's back in {channel.mention} within about {UPDATE_MINUTES} minutes. Use the command without a channel in a moment to see where the panel is."
            else:
                title = "Couldn't save it"
                body = "WordCounter took the new panel down again. The old one, if there was one, is still there. Try again in a moment."
            return Answer(title, body, ERROR_COLOR)
        self._shown[channel.guild.id] = (message.id, picture)
        if current is not None:
            await self._delete_message(self.bot.get_channel(current[1]), current[2])
        verb = "Moved to" if current is not None and current[1] != channel.id else "Posted in"
        return Answer("Stats panel is live", f"{verb} {channel.mention}. It updates every {UPDATE_MINUTES} minutes.")

    @staticmethod
    def _not_posted(channel: discord.TextChannel, error: Exception) -> Answer:
        """What to say after Discord didn't take the new panel."""
        if getattr(error, "code", None) == UNKNOWN_CHANNEL:
            return Answer("Can't post there", "That channel was deleted. Pick another one in **channel**.", ERROR_COLOR)
        if isinstance(error, resilience.NETWORK_ERRORS) or resilience.is_transient_error(error):
            return Answer(
                "Couldn't post it",
                f"Discord didn't answer, so nothing was changed. Try again in a moment. If a panel shows up in {channel.mention} anyway, delete it: it won't be updated.",
                ERROR_COLOR,
            )
        return Answer(
            "Can't post there",
            "Discord didn't accept the message. Check WordCounter's permissions in the channel.",
            ERROR_COLOR,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StatsPanel(bot))
