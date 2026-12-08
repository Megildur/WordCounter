"""/count, the one lookup for any number WordCounter keeps.

Pick what (a metric or a keyword, with autocomplete), where (a channel, a category or the whole server), who (one member or everyone), when (a time frame or your own dates) and how (a total, top members or top channels). The answer is a card whose buttons and menus switch the place, time frame and ranking in place. Global numbers appear only when asked for. The data comes from cogs/utils/lookup.py, which the website uses too.
"""

from __future__ import annotations
from dataclasses import replace
from typing import List, Optional, Union

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils import lookup
from cogs.utils.components import (
    BRAND_COLOR,
    SERVER_ONLY_MESSAGE,
    TRACKING_OFF_MESSAGE,
    AuthorOnlyView,
    acknowledge,
    channel_family,
    clip_text,
    code_span,
    error_view,
    make_button,
    private_followup,
    rank_prefix,
    reply_privately,
    safe_name,
)
from cogs.utils.rules import TIMEFRAMES, ServerRules

PER_PAGE = 10
LookupChannel = Union[discord.TextChannel, discord.VoiceChannel, discord.ForumChannel, discord.StageChannel, discord.CategoryChannel, discord.Thread]


def resolve_metric(rules: ServerRules, text: str) -> Optional[str]:
    """Turns what was typed or picked into a lookup metric: an autocomplete value as it is, a metric's name, or a tracked keyword in any case. None when it is neither."""
    cleaned = (text or "").strip()
    if cleaned in lookup.METRICS or (cleaned.startswith(lookup.KEYWORD_PREFIX) and rules.keyword(cleaned[len(lookup.KEYWORD_PREFIX):])):
        return cleaned
    lowered = cleaned.casefold()
    for metric, label in lookup.METRIC_LABELS.items():
        if lowered in (metric, label.casefold()):
            return metric
    for rule in rules.keywords:
        if rule.keyword.casefold() == lowered:
            return lookup.KEYWORD_PREFIX + rule.keyword
    return None


def effective_channel(guild: discord.Guild, channel: Optional[discord.abc.GuildChannel]) -> Optional[int]:
    """The channel a lookup for 'this channel' reads: a thread's counts are kept under its parent."""
    if channel is None:
        return None
    effective_id, _ = channel_family(guild, channel)
    return effective_id


class CountView(AuthorOnlyView):
    """The /count card. The person who asked can switch between the whole server, the channel it was asked in and (when the server offers it) every server, pick a time frame and a ranking, and page through rankings."""

    def __init__(self, bot: commands.Bot, guild: discord.Guild, author_id: int, query: lookup.Query, *, place_label: str, here_id: Optional[int], show_global: bool, member_label: str = "", extra_note: str = "", include_left: bool = True) -> None:
        super().__init__(author_id=author_id, denied_message="Only the person who asked can change this lookup. Run /count for your own.")
        self.bot, self.guild, self.query = bot, guild, query
        self.place_label, self.here_id, self.show_global = place_label, here_id, show_global
        self.member_label, self.extra_note, self.include_left = member_label, extra_note, include_left
        self.result: Optional[lookup.Result] = None
        self.page = 0
        self.message: Optional[discord.Message] = None

    async def load(self) -> None:
        self.result = await lookup.run(self.bot.db, self.query)
        if not self.include_left and self.query.view == "members":
            self.result.rows = [(uid, amount) for uid, amount in self.result.rows if self.guild.get_member(uid) is not None]
        self.page = 0
        self.build()

    def _rows_text(self) -> str:
        rows = self.result.rows[self.page * PER_PAGE:(self.page + 1) * PER_PAGE]
        lines = []
        for rank, (key, amount) in enumerate(rows, start=self.page * PER_PAGE + 1):
            if self.query.view == "members":
                member = self.guild.get_member(key)
                who = member.mention if member is not None else f"<@{key}> (left)"
            else:
                who = f"<#{key}>"
            lines.append(f"{rank_prefix(rank)} {who}: **{amount:,}**")
        return "\n".join(lines) or "Nobody yet."

    def build(self) -> None:
        self.clear_items()
        result, query = self.result, self.query
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        title = f"### {lookup.metric_label(query.metric)} · {result.window.label}"
        if query.scope == "global":
            where = "across every server that shares its numbers" + (f" ({result.servers:,} servers)" if result.servers else "")
        else:
            where = f"in {self.place_label}"
        who = f" by {self.member_label}" if self.member_label else ""
        if result.refused:
            body = result.refused
        else:
            body = f"# {result.total:,}\n{lookup.unit(query.metric, result.total)} {where}{who}"
        container.add_item(discord.ui.TextDisplay(clip_text(f"{title}\n{body}", 1500)))
        if query.view != "total" and query.scope != "global":
            container.add_item(discord.ui.Separator())
            heading = "Top members" if query.view == "members" else "Top channels"
            container.add_item(discord.ui.TextDisplay(clip_text(f"**{heading}**\n{self._rows_text()}", 1800)))
        notes = " ".join(note for note in (result.note, self.extra_note) if note)
        footer = f"{notes} · " if notes else ""
        pages = max(1, -(-len(result.rows) // PER_PAGE)) if query.view != "total" else 1
        page_text = f"Page {self.page + 1} of {pages} · " if pages > 1 else ""
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(clip_text(f"-# {footer}{page_text}{safe_name(self.guild.name)}", 600)))

        scope_buttons = [
            make_button("Whole server", discord.ButtonStyle.primary if query.scope == "server" and not query.channel_ids else discord.ButtonStyle.secondary, self._to_server, disabled=query.scope == "server" and not query.channel_ids),
        ]
        if self.here_id is not None:
            here = query.scope == "server" and query.channel_ids == (self.here_id,)
            scope_buttons.append(make_button("This channel", discord.ButtonStyle.primary if here else discord.ButtonStyle.secondary, self._to_here, disabled=here))
        if self.show_global or query.scope == "global":
            scope_buttons.append(make_button("Global", discord.ButtonStyle.primary if query.scope == "global" else discord.ButtonStyle.secondary, self._to_global, disabled=query.scope == "global"))
        container.add_item(discord.ui.ActionRow(*scope_buttons))

        if query.scope == "server":
            timeframe = discord.ui.Select(placeholder="Time frame", options=[
                discord.SelectOption(label=label, value=key, default=query.timeframe == key and query.start is None and query.end is None) for key, label in TIMEFRAMES.items()
            ])
            timeframe.callback = self._on_timeframe
            container.add_item(discord.ui.ActionRow(timeframe))
            ranking = discord.ui.Select(placeholder="Show", options=[
                discord.SelectOption(label=label, value=key, default=query.view == key) for key, label in lookup.VIEWS.items()
                if not (key == "members" and query.user_id is not None)
            ])
            ranking.callback = self._on_view
            container.add_item(discord.ui.ActionRow(ranking))
        if pages > 1:
            container.add_item(discord.ui.ActionRow(
                make_button("Previous", discord.ButtonStyle.secondary, self._previous, disabled=self.page == 0),
                make_button("Next", discord.ButtonStyle.secondary, self._next, disabled=self.page >= pages - 1),
            ))
        self.add_item(container)

    async def _redraw(self, interaction: discord.Interaction, query: Optional[lookup.Query] = None) -> None:
        await acknowledge(interaction, "a press on a /count card")
        if query is not None:
            self.query = query
            try:
                await self.load()
            except ValueError as error:
                await interaction.followup.send(view=error_view(str(error)), ephemeral=True)
                return
        else:
            self.build()
        await interaction.edit_original_response(view=self)

    async def _to_server(self, interaction: discord.Interaction) -> None:
        self.place_label = "the whole server"
        await self._redraw(interaction, replace(self.query, scope="server", channel_ids=()))

    async def _to_here(self, interaction: discord.Interaction) -> None:
        self.place_label = f"<#{self.here_id}>"
        await self._redraw(interaction, replace(self.query, scope="server", channel_ids=(self.here_id,)))

    async def _to_global(self, interaction: discord.Interaction) -> None:
        await self._redraw(interaction, replace(self.query, scope="global"))

    async def _on_timeframe(self, interaction: discord.Interaction) -> None:
        await self._redraw(interaction, replace(self.query, timeframe=interaction.data["values"][0], start=None, end=None))

    async def _on_view(self, interaction: discord.Interaction) -> None:
        await self._redraw(interaction, replace(self.query, view=interaction.data["values"][0]))

    async def _previous(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        await self._redraw(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        await self._redraw(interaction)

    async def on_timeout(self) -> None:
        message, self.message = self.message, None
        if message is None:
            return
        for item in self.walk_children():
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        try:
            await message.edit(view=self)
        except discord.HTTPException:
            pass


async def metric_choices(bot: commands.Bot, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
    """Autocomplete for 'what': the four metrics, then the server's keywords, filtered by what has been typed. Discord shows 25 at most."""
    typed = (current or "").casefold()
    choices = [app_commands.Choice(name=label, value=metric) for metric, label in lookup.METRIC_LABELS.items() if typed in label.casefold()]
    if interaction.guild_id is not None:
        try:
            rules = await bot.db.get_rules(interaction.guild_id)
        except Exception:
            rules = ServerRules()
        for rule in rules.keywords:
            if typed in rule.keyword.casefold():
                choices.append(app_commands.Choice(name=f"Keyword: {rule.keyword}"[:100], value=(lookup.KEYWORD_PREFIX + rule.keyword)[:100]))
    return choices[:25]


class Count(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="count",
        description="Count a word, keyword or stat for a channel, a member or the whole server",
        extras={
            "details": "One lookup for any number WordCounter keeps. Pick what (words, messages, attachments, emojis or one of the server's keywords, suggested as you type), and optionally a channel or category, a member, a time frame (today, the last 7 or 30 days, this or last month, this year or all time) or your own dates, and whether to show a total, the top members or the top channels. For example `/count what:bruh channel:#general` answers how many times bruh was said in #general, and nothing else. Buttons on the answer switch between the whole server and this channel, and menus change the time frame and the ranking. Global numbers (every server that shares them) appear only when you pick scope Global, or as a button when the server offers them. Answers are public unless you set private, or the server makes lookups private or keeps public answers in its command channels. Day-by-day counts go back 120 days; older time frames use whole months.",
        },
    )
    @app_commands.describe(
        what="Words, messages, attachments, emojis or a keyword (suggested as you type)",
        channel="Only this channel, or every channel in this category",
        member="Only this member",
        timeframe="When (all time if left out, or the server's default)",
        start="Your own start date, as YYYY-MM-DD",
        end="Your own end date, as YYYY-MM-DD (today if left out)",
        show="A total, the top members or the top channels",
        scope="This server, or every server that shares its numbers",
        private="Only you see the answer",
    )
    @app_commands.rename(start="from", end="to")
    @app_commands.choices(
        timeframe=[app_commands.Choice(name=label, value=key) for key, label in TIMEFRAMES.items()],
        show=[app_commands.Choice(name=label, value=key) for key, label in lookup.VIEWS.items()],
        scope=[app_commands.Choice(name=label, value=key) for key, label in lookup.SCOPES.items()],
    )
    async def count(
        self,
        interaction: discord.Interaction,
        what: str,
        channel: Optional[LookupChannel] = None,
        member: Optional[discord.User] = None,
        timeframe: Optional[str] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        show: Optional[str] = None,
        scope: Optional[str] = None,
        private: Optional[bool] = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        guild = interaction.guild
        try:
            rules = await self.bot.db.get_rules(guild.id)
        except Exception:
            rules = ServerRules()
        metric = resolve_metric(rules, what)
        if metric is None:
            await interaction.response.send_message(view=error_view(f"{code_span(what[:100])} isn't a stat or a tracked keyword here. Pick one from the list as you type, or ask staff to track it in `/settings`."), ephemeral=True)
            return
        try:
            start_day, end_day = lookup.parse_day(start), lookup.parse_day(end)
            lookup.window(timeframe or "all", rules.settings.utc_offset, start=start_day, end=end_day)
        except ValueError as error:
            await interaction.response.send_message(view=error_view(str(error)), ephemeral=True)
            return
        hidden, why = await reply_privately(self.bot, interaction, private)
        await interaction.response.defer(ephemeral=hidden, thinking=True)
        if scope != "global" and not await self.bot.db.has_tracking_enabled(guild.id):
            await private_followup(interaction, error_view(TRACKING_OFF_MESSAGE), public_defer=not hidden)
            return

        channel_id = effective_channel(guild, channel) if not isinstance(channel, discord.CategoryChannel) else (channel.id if channel else None)
        channel_ids, place_label = lookup.expand_channels(guild, channel_id)
        notes = [why] if why else []
        if isinstance(channel, discord.Thread):
            notes.append("Threads count under their channel, so this is the whole channel.")
        query = lookup.Query(
            guild.id, metric, channel_ids, member.id if member else None,
            timeframe or rules.settings.default_timeframe, start_day, end_day,
            scope or "server", show or "total", rules.settings.utc_offset,
        )
        view = CountView(
            self.bot, guild, interaction.user.id, query,
            place_label=place_label, here_id=effective_channel(guild, interaction.channel),
            show_global=rules.settings.show_global, member_label=member.mention if member else "",
            extra_note=" ".join(notes), include_left=rules.settings.include_left,
        )
        try:
            await view.load()
        except ValueError as error:
            await private_followup(interaction, error_view(str(error)), public_defer=not hidden)
            return
        view.message = await interaction.followup.send(view=view, wait=True)

    @count.autocomplete("what")
    async def _what(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await metric_choices(self.bot, interaction, current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Count(bot))
