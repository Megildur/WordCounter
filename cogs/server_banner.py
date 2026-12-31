"""The server banner: a 960 x 540 picture of the server's top members and totals that WordCounter keeps as the server's Discord banner, where the server turns it on with /banner or on the dashboard.

Discord shows a server banner only from Server Boost Level 2 (the BANNER feature), and changing it needs Manage Server, so each update first checks both, and that the server's tracking is on, and otherwise marks the banner paused and sends nothing; it starts again by itself once everything is back. Every UPDATE_SECONDS the loop looks at each enabled banner whose refresh time has come, reads the numbers (cogs/utils/lookup.py, the same as /count), and sends a new picture only when its fingerprint differs from the last one sent. A refusal backs off, longer each time, from FIRST_BACKOFF up to MAX_BACKOFF; a 429 waits RATE_LIMITED_WAIT or what Discord asks for, and a 403 also pauses it like a lost permission. An error over one server's banner is logged, backs off the same way and leaves the other servers' banners alone, while an outage (a 5xx, a network error or a database that is away) also ends the pass, so it is counted and logged once for all of them. The preview draws the same picture without the checks, so a server below Level 2 can see it. Only members still in the server whom it counts are shown, by their server display name and avatar, and only what they did in channels that everyone in the server can see.
"""

from __future__ import annotations
import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from typing import Any, NamedTuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils import background, cards, lookup, people, resilience
from cogs.utils.components import (
    BRAND_COLOR,
    NEUTRAL_COLOR,
    AuthorOnlyView,
    ManagerModal,
    acknowledge,
    create_v2_view,
    error_view,
    make_button,
    manager_check_error,
    safe_name,
    send_ephemeral,
)
from cogs.utils.mysql import LostCommit
from cogs.utils.resilience import DISCORD_REST_ERRORS
from cogs.utils.server_banner import (
    ACCENTS,
    BANNER_TIMEFRAMES,
    PAUSED_PERMISSION,
    PAUSED_TRACKING,
    PER_BLOCK,
    PUBLIC_NOTE,
    REFRESH_CHOICES,
    TEXT_METRICS,
    TITLE_MAX,
    TURN_ON_NOTE,
    BannerData,
    BannerSettings,
    Block,
    Entry,
    Faces,
    gate,
    refresh_label,
    render,
    status_text,
)
from cogs.utils.stored_data import Kind
from cogs.utils.voice_time import duration

log = logging.getLogger(__name__)

UPDATE_SECONDS = 60
# The first wait after a refusal or an outage, doubled each time up to MAX_BACKOFF.
FIRST_BACKOFF = 300
MAX_BACKOFF = 3600
# A 429 that reaches the code means Discord is blocking this address for a while, so the banner waits at least this long.
RATE_LIMITED_WAIT = 1800
# Avatars kept in memory, by (user, avatar hash), so an unchanged banner doesn't download them again.
MAX_FACES = 512
# A preview reads the database, may fetch nine avatars and draws a picture, so the same one is given again for a moment, and only a few are made at a time.
PREVIEW_SECONDS = 20
PREVIEWS_AT_ONCE = 2
BANNER_FILE = "wordcounter_banner.png"
BLOCK_LABELS = {"text": "Text leaderboard", "voice": "Voice time", "overall": "Overall", "counters": "Server totals"}


class Preview(NamedTuple):
    until: float
    settings: BannerSettings
    png: bytes


class ServerBanner(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._faces: OrderedDict[tuple[int, str], bytes] = OrderedDict()
        self._fetching: dict[tuple[int, str], asyncio.Task[bytes | None]] = {}
        # How many times data was deleted, so a banner drawn from before one isn't sent after it.
        self._forgotten = 0
        # In memory only, by server: when the banner was last looked at (nothing after a refusal or an error, which its wait in `_backoff` times).
        self._tried: dict[int, float] = {}
        self._backoff = resilience.GuildBackoff(FIRST_BACKOFF, MAX_BACKOFF)
        self._busy: set[int] = set()
        # The last preview of each server, and the ones being drawn, by server and settings.
        self._previews: dict[int, Preview] = {}
        self._previewing: dict[tuple[int, BannerSettings], asyncio.Task[bytes]] = {}
        self._drawing = asyncio.Semaphore(PREVIEWS_AT_ONCE)

    async def cog_load(self) -> None:
        self.updates.start()

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.updates)
        await background.close_all([*self._previewing.values(), *self._fetching.values()], "server banner preview")

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """For a data deletion (`stored_data.delete`): drops the avatars kept for a user, or what is kept for a server, and has every banner looked at again on the next pass, so a deleted member leaves the banners at the next update rather than at their refresh time."""
        self._forgotten += 1
        for kept in (self._faces, self._fetching):
            for key in [key for key in kept if key[0] == target_id]:
                del kept[key]
        self._backoff.clear(target_id)
        self._tried.clear()
        # Any preview may show the person, also one that is being drawn.
        self._previews.clear()
        self._previewing.clear()

    def refresh_soon(self, guild_id: int) -> None:
        """Looks at this server's banner on the next pass, and draws its next preview afresh (after its settings changed or its counts were reset)."""
        self._tried.pop(guild_id, None)
        self._backoff.clear(guild_id)
        self._previews.pop(guild_id, None)
        for key in [key for key in self._previewing if key[0] == guild_id]:
            del self._previewing[key]

    async def _face(self, member: discord.Member) -> bytes | None:
        key = (member.id, member.display_avatar.key)
        if key in self._faces:
            self._faces.move_to_end(key)
            return self._faces[key]

        def keep(face: bytes | None) -> None:
            # An avatar that didn't arrive isn't kept, so the next banner asks for it again.
            if face is None or member.id in self.bot.blacklisted:
                return
            self._faces[key] = face
            while len(self._faces) > MAX_FACES:
                self._faces.popitem(last=False)

        return await self._shared(self._fetching, key, lambda: cards.avatar(member), keep)

    async def collect(self, guild: discord.Guild, settings: BannerSettings) -> tuple[BannerData, Faces]:
        """What the banner shows now, from the same lookups as /count, over the banner's time frame (its days in the server's time zone, its month in UTC). Anyone can see a server's banner, so only the channels everybody in the server can see count. Members who left, bots, members and roles the server doesn't count and banned users aren't shown; voice time, also in the overall points, only where the server counts it. The Members total counts people, bots left out."""
        rules = (await self.bot.db.get_rules(guild.id)).settings
        voice_on = rules.track_voice
        channels = lookup.public_channels(guild)

        def query(metric: str, view: str = "members") -> lookup.Query:
            return lookup.Query(
                guild.id, metric, channels, timeframe=settings.timeframe, view=view, utc_offset=rules.utc_offset
            )

        members: dict[int, discord.Member] = {}

        def left_out(member: discord.Member) -> bool:
            # The banner is public, so it also leaves out whoever the server no longer counts (by name or role) and banned users, whatever they counted before.
            if member.id in rules.ignored_users or member.id in self.bot.blacklisted:
                return True
            return any(role.id in rules.ignored_roles for role in getattr(member, "roles", ()))

        def top(rows: list[tuple[int, int]], metric: str) -> tuple[Entry, ...]:
            entries = []
            for user_id, count in rows:
                member = guild.get_member(user_id)
                if member is None or member.bot or count <= 0 or left_out(member):
                    continue
                members[user_id] = member
                entries.append(
                    Entry(user_id, member.display_name, lookup.amount(metric, count), member.display_avatar.key)
                )
                if len(entries) == PER_BLOCK:
                    break
            return tuple(entries)

        blocks: list[Block] = []
        if settings.show_text:
            result = await lookup.run(self.bot.db, query(settings.text_metric))
            blocks.append(Block(TEXT_METRICS[settings.text_metric], top(result.rows, settings.text_metric)))
        if settings.show_voice and voice_on:
            result = await lookup.run(self.bot.db, query("voice"))
            blocks.append(Block("Voice time", top(result.rows, "voice")))
        if settings.show_overall:
            # Without voice time a member's points are their messages.
            result = await (lookup.overall if voice_on else lookup.run)(self.bot.db, query("messages"))
            blocks.append(Block("Overall", top(result.rows, lookup.OVERALL)))
        counters: list[tuple[str, str]] = []
        if settings.show_counters:
            counters.append(("Members", f"{people.guild_counts(guild).humans:,}"))
            text_total = await lookup.run(self.bot.db, query(settings.text_metric, "total"))
            counters.append((TEXT_METRICS[settings.text_metric], f"{text_total.total:,}"))
            if voice_on:
                voice_total = await lookup.run(self.bot.db, query("voice", "total"))
                counters.append(("Voice time", duration(voice_total.total)))
        ids = list(members)
        pictures = await asyncio.gather(*(self._face(members[user_id]) for user_id in ids))
        data = BannerData(settings.heading(), tuple(blocks), tuple(counters), settings.accent)
        return data, Faces(dict(zip(ids, pictures)))

    async def picture(self, guild: discord.Guild, settings: BannerSettings) -> bytes:
        """The banner as it would look now, without the Level 2 and permission checks: the preview. It is kept for PREVIEW_SECONDS, and PREVIEWS_AT_ONCE are drawn at a time."""
        kept = self._previews.get(guild.id)
        if kept is not None and kept.settings == settings and resilience.clock() < kept.until:
            return kept.png

        async def draw() -> bytes:
            async with self._drawing:
                data, faces = await self.collect(guild, settings)
                return await asyncio.to_thread(render, data, faces)

        def keep(png: bytes) -> None:
            self._drop_old_previews()
            self._previews[guild.id] = Preview(resilience.clock() + PREVIEW_SECONDS, settings, png)

        return await self._shared(self._previewing, (guild.id, settings), draw, keep)

    def _drop_old_previews(self) -> None:
        now = resilience.clock()
        self._previews = {guild_id: kept for guild_id, kept in self._previews.items() if now < kept.until}

    async def _shared(
        self, going: dict[Any, asyncio.Task[Any]], key: Any, make: Callable[[], Any], keep: Callable[[Any], None]
    ) -> Any:
        """What `make` returns, made once for everyone who asks for `key` while it is being made, and then given to `keep`. Taking the key out of `going` meanwhile, as a deletion does, means that the result isn't kept and that whoever asks next has it made again."""
        task = going.get(key)
        if task is None:
            task = going[key] = asyncio.ensure_future(make())

            def ended(finished: asyncio.Task[Any]) -> None:
                # Read even when nobody waits any more, or asyncio logs the error as one nobody looked at.
                failed = finished.cancelled() or finished.exception() is not None
                if going.get(key) is not finished:
                    return
                del going[key]
                if not failed:
                    keep(finished.result())

            task.add_done_callback(ended)
        # Shielded, so one who goes away doesn't stop it for the others.
        return await asyncio.shield(task)

    def _wait(self, guild_id: int, seconds: float | None = None) -> None:
        """Backs a server's banner off after a refusal or an error, for `seconds` or a wait that doubles each time. It is tried again once that has passed, not at its refresh time, which can be a day away."""
        self._tried.pop(guild_id, None)
        self._backoff.fail(guild_id, seconds)

    async def update(self, guild: discord.Guild, row: Any) -> None:
        """Brings one enabled banner up to date: pauses it when the server can't have one, and sends a new picture when what it shows changed. Raises when Discord or the database can't be reached, for `updates` to wait and count the outage."""
        if guild.me is None:
            # A gap in the member cache, such as while a reconnect fills it: nothing says the permission was lost, so nothing is noted and the next pass looks again.
            return
        now = time.time()
        self._tried[guild.id] = now
        reason = gate(guild)
        if not reason and not await self.bot.db.has_tracking_enabled(guild.id):
            reason = PAUSED_TRACKING
        if reason:
            if row.paused != reason:
                await self.bot.db.note_banner_paused(guild.id, reason)
            return
        forgotten = self._forgotten
        data, faces = await self.collect(guild, row.settings)
        # What is noted is the banner as it was drawn, so one sent without an avatar is sent again once the avatar is there. One that has it stays up while the avatar can't be had.
        fingerprint = data.drawn(faces).fingerprint()
        if not row.paused and row.fingerprint in (fingerprint, data.fingerprint()):
            return
        png = await asyncio.to_thread(render, data, faces)
        # Drawing takes a moment, in which the banner may have been turned off or changed, or shown somebody whose data was deleted.
        saved = await self.bot.db.banner(guild.id)
        if saved.settings != row.settings or self._forgotten != forgotten:
            self._tried.pop(guild.id, None)
            return
        try:
            await guild.edit(banner=png, reason="WordCounter server banner (/banner)")
        except discord.Forbidden:
            # Waits too: WordCounter's own list of its permissions can be out of date, and then nothing else holds the next try back.
            self._wait(guild.id)
            if row.paused != PAUSED_PERMISSION:
                await self.bot.db.note_banner_paused(guild.id, PAUSED_PERMISSION)
            return
        except (discord.HTTPException, discord.RateLimited) as error:
            limited = isinstance(error, discord.RateLimited) or error.status == 429
            if not limited and resilience.is_transient_error(error):
                raise
            self._wait(guild.id, max(RATE_LIMITED_WAIT, resilience.retry_after(error)) if limited else None)
            log.warning("Discord refused a server banner (%s); trying again later", error)
            return
        await self.bot.db.note_banner_upload(guild.id, fingerprint, now)
        # Only once it is noted: a banner that went up but couldn't be noted is sent again, and that has to wait longer each time too.
        self._backoff.clear(guild.id)

    def _due(self, row: Any, now: float) -> bool:
        if not self._backoff.due(row.guild_id):
            return False
        # A banner not looked at since the start, since its settings changed or since a refusal or an error it has waited out is due at once.
        last = self._tried.get(row.guild_id)
        return last is None or now - last >= row.settings.refresh_minutes * 60

    @tasks.loop(seconds=UPDATE_SECONDS)
    @resilience.keep_running
    async def updates(self) -> None:
        now = time.time()
        self._drop_old_previews()
        for row in await self.bot.db.enabled_banners():
            guild = self.bot.get_guild(row.guild_id)
            if guild is None or guild.unavailable or row.guild_id in self.bot.blacklisted or row.guild_id in self._busy:
                continue
            if not self._due(row, now):
                continue
            self._busy.add(row.guild_id)
            try:
                await self.update(guild, row)
            except Exception as error:
                # One server's trouble waits by itself and doesn't keep the banners after it from being looked at. An outage concerns them all, so it ends the pass and `keep_running` counts it.
                self._wait(row.guild_id)
                if resilience.is_transient_error(error):
                    raise
                log.exception("The banner of server %s couldn't be updated; trying again later", row.guild_id)
            finally:
                self._busy.discard(row.guild_id)

    @updates.before_loop
    async def _before_updates(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        # Back at Level 2: the paused banner goes up on the next pass instead of at its next refresh.
        if "BANNER" in after.features and "BANNER" not in before.features:
            self.refresh_soon(after.id)

    @app_commands.command(
        name="banner",
        description="Show the server's top members and totals as its Discord banner, updated by itself",
        extras={
            "details": "Opens the server banner's settings privately. WordCounter draws a picture of the server's top members (by messages or words, by voice time and overall, each with their avatar and display name) and its totals, over a time frame you pick, and keeps it as the server's banner, updated every 15 minutes to once a day when the numbers change. Choose what it shows, the time frame, how often it updates, a colour and the title. Preview shows the picture now, even before the server can have a banner. Discord shows banners from Server Boost Level 2 (7 boosts); below it, without Manage Server or while the server's tracking is off, the banner waits and starts again by itself. Only channels that @everyone can see count, because anyone can see the banner. Members who left and the members and roles the server doesn't count aren't shown. Turning it on replaces the server's banner, and turning it off leaves the last one up. Only the person who opened it can press its buttons.",
            "user_perms": ("Manage Server"),
            "bot_perms": "Manage Server, to change the banner (from Server Boost Level 2)",
        },
    )
    @app_commands.default_permissions(manage_guild=True)
    async def banner_command(self, interaction: discord.Interaction) -> None:
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.banner(interaction.guild.id)
        tracking = await self.bot.db.has_tracking_enabled(interaction.guild.id)
        panel = BannerPanel(self, interaction.guild, interaction.user.id, row.settings, row.uploaded_at, tracking)
        panel.message = await interaction.followup.send(view=panel, ephemeral=True, wait=True)


class TitleModal(ManagerModal, title="Banner title"):
    text = discord.ui.TextInput(
        label="Title (empty for the default)",
        required=False,
        max_length=TITLE_MAX,
        placeholder="Top members · Last 7 days",
    )

    def __init__(self, panel: BannerPanel) -> None:
        super().__init__()
        self.panel = panel
        self.text.default = panel.settings.title

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.save(interaction, replace(self.panel.settings, title=self.text.value or ""), "Title saved.")


class BannerPanel(AuthorOnlyView):
    """The /banner settings: every change is saved at once and the panel redraws with what changed."""

    def __init__(
        self,
        cog: ServerBanner,
        guild: discord.Guild,
        author_id: int,
        settings: BannerSettings,
        uploaded_at: float | None,
        tracking: bool = True,
    ) -> None:
        super().__init__(author_id=author_id, needs_manager=True)
        self.cog, self.guild, self.settings, self.uploaded_at = cog, guild, settings, uploaded_at
        self.tracking = tracking
        self.banner = ""
        self.build()

    def build(self) -> None:
        self.clear_items()
        s = self.settings
        shows = [label for key, label in BLOCK_LABELS.items() if getattr(s, f"show_{key}")]
        lines = [
            "### Server banner",
            status_text(self.guild, s, self.uploaded_at, tracking=self.tracking),
            "",
            f"**Shows:** {', '.join(shows) or 'only the title'} · **Time frame:** {BANNER_TIMEFRAMES[s.timeframe]}",
            f"**Text leaderboard:** {TEXT_METRICS[s.text_metric]} · **Updates:** every {refresh_label(s.refresh_minutes)} · **Colour:** {ACCENTS[s.accent][0]}",
            f"**Title:** {safe_name(s.heading())}",
            f"-# {PUBLIC_NOTE}",
        ]
        if s.show_voice:
            lines.append("-# Voice time shows once the server counts it (/settings > Voice Time).")
        if not s.enabled:
            lines.append(f"-# {TURN_ON_NOTE}")
        if self.banner:
            lines.append(f"\n{self.banner}")
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(
            discord.ui.ActionRow(
                make_button(
                    "Turn off" if s.enabled else "Turn on",
                    discord.ButtonStyle.danger if s.enabled else discord.ButtonStyle.success,
                    self._toggle,
                ),
                make_button("Preview", discord.ButtonStyle.primary, self._preview),
                make_button("Title", discord.ButtonStyle.secondary, self._title),
            )
        )
        shows_select = discord.ui.Select(
            placeholder="What it shows",
            min_values=0,
            max_values=len(BLOCK_LABELS),
            options=[
                discord.SelectOption(label=label, value=key, default=getattr(s, f"show_{key}"))
                for key, label in BLOCK_LABELS.items()
            ],
        )
        shows_select.callback = self._shows
        container.add_item(discord.ui.ActionRow(shows_select))
        for name, options, current, label in (
            ("timeframe", BANNER_TIMEFRAMES, s.timeframe, "Time frame"),
            ("text_metric", TEXT_METRICS, s.text_metric, "Text leaderboard"),
            (
                "refresh_minutes",
                {str(m): f"Every {refresh_label(m)}" for m in REFRESH_CHOICES},
                str(s.refresh_minutes),
                "Updates",
            ),
            ("accent", {key: value[0] for key, value in ACCENTS.items()}, s.accent, "Colour"),
        ):
            select = discord.ui.Select(
                placeholder=label,
                options=[
                    discord.SelectOption(label=f"{label}: {text}", value=key, default=key == current)
                    for key, text in options.items()
                ],
            )
            select.callback = self._choose(name, select)
            container.add_item(discord.ui.ActionRow(select))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(make_button("Close", callback=self._close)))
        self.add_item(container)

    async def save(self, interaction: discord.Interaction, settings: BannerSettings, done: str) -> None:
        await acknowledge(interaction, "a banner settings change")
        try:
            self.settings = await self.cog.bot.db.save_banner_settings(self.guild.id, settings)
            self.cog.refresh_soon(self.guild.id)
            self.banner = done
        except LostCommit as error:
            log.warning("The answer to saving banner settings was lost: %s", error)
            self.cog.refresh_soon(self.guild.id)
            # Every press saves all the settings this panel holds, so one made from the old ones would undo a change that was saved.
            self.banner = "The database didn't answer, so that may or may not have been saved. Use /banner again to see before you change anything else."
        except Exception as error:
            log.warning("Couldn't save banner settings: %s", error)
            self.banner = "That couldn't be saved. Try again in a moment."
        async with self._update_lock:
            if not self.is_finished():
                self.build()
                await interaction.edit_original_response(view=self)
                self.interaction = interaction
                return
        # A change that finished, or a form that was sent, after the panel ended. Drawing the panel again would put buttons up that nobody listens to.
        await send_ephemeral(interaction, create_v2_view("Server banner", self.banner))

    async def _close(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, "a press on Close in the banner settings")
        async with self._update_lock:
            if self.is_finished():
                return
            closed = create_v2_view(
                "Server banner closed", "Run /banner to open its settings again.", color=NEUTRAL_COLOR
            )
            try:
                await interaction.edit_original_response(view=closed)
            except DISCORD_REST_ERRORS as error:
                log.warning("Discord refused to close the banner settings: %s", error)
                await send_ephemeral(interaction, error_view("Discord didn't accept that. Try again in a moment."))
                return
            self.stop()

    async def _toggle(self, interaction: discord.Interaction) -> None:
        on = not self.settings.enabled
        done = "The banner is on." if on else "The banner is off. The last one stays up until someone changes it."
        await self.save(interaction, replace(self.settings, enabled=on), done)

    async def _shows(self, interaction: discord.Interaction) -> None:
        picked = set(interaction.data.get("values", []))
        changes = {f"show_{key}": key in picked for key in BLOCK_LABELS}
        await self.save(interaction, replace(self.settings, **changes), "Saved what the banner shows.")

    def _choose(self, name: str, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            value: Any = select.values[0]
            if name == "refresh_minutes":
                value = int(value)
            await self.save(interaction, replace(self.settings, **{name: value}), "Saved.")

        callback.__name__ = f"choose_{name}"
        return callback

    async def _title(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TitleModal(self))

    async def _preview(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            png = await self.cog.picture(self.guild, self.settings)
        except Exception as error:
            log.warning("Couldn't draw a banner preview: %s", error)
            await interaction.followup.send(
                view=error_view("The preview couldn't be drawn. Try again in a moment."), ephemeral=True
            )
            return
        view = discord.ui.LayoutView()
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        container.add_item(
            discord.ui.TextDisplay(
                "### Banner preview\nThe banner as it would look now. Discord lays the server's name over the top."
            )
        )
        container.add_item(cards.gallery(BANNER_FILE, "A preview of the server banner"))
        view.add_item(container)
        await interaction.followup.send(view=view, file=cards.picture_file(png, BANNER_FILE), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerBanner(bot))
