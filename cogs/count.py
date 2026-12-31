"""/count, the one lookup for any number WordCounter keeps.

Pick what (a metric or a keyword, with autocomplete), where (a channel, a category or the whole server), who (one member or everyone), when (a time frame or your own dates) and how (a total, top members or top channels). The answer is a card whose buttons and menus switch the place, time frame and ranking in place. Global numbers appear only when asked for. The data comes from cogs/utils/lookup.py, which the website uses too.

Also the lookup menus: Message Stats and Track a Word (staff) on a message, Keyword Counts on a member.
"""

from __future__ import annotations
import re
from dataclasses import replace
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils import lookup
from cogs.utils.components import (
    explain_private,
    BRAND_COLOR,
    FORMER_MEMBER,
    SERVER_ONLY_MESSAGE,
    SUCCESS_COLOR,
    TRACKING_OFF_MESSAGE,
    WARNING_COLOR,
    author_of,
    channel_family,
    clip_text,
    code_list,
    code_span,
    create_v2_view,
    error_view,
    make_button,
    manager_check_error,
    member_can_see,
    member_names,
    packed,
    pagination_row,
    place_of,
    posted_by_discord,
    private_followup,
    rank_prefix,
    reply_privately,
    rules_in_time,
    safe_name,
    send_ephemeral,
    short_hash,
    you,
)
from cogs.utils.counting import NOTHING, MessageStats
from cogs.utils.emoji import CUSTOM_EMOJI_PATTERN
from cogs.utils.redraw import RedrawnView
from cogs.utils.rules import (
    COMMAND_MENTION_PATTERN,
    MENTION_PATTERN,
    SETTINGS,
    TIMEFRAMES,
    Author,
    Place,
    ServerRules,
    folded,
    not_counted_reason,
)

PER_PAGE = 10
LookupChannel = (
    discord.TextChannel
    | discord.VoiceChannel
    | discord.ForumChannel
    | discord.StageChannel
    | discord.CategoryChannel
    | discord.Thread
)


# The most characters Discord takes in an autocomplete choice's name and value.
CHOICE_LIMIT = 100


def resolve_metric(rules: ServerRules, text: str) -> str | None:
    """Turns what was typed or picked into a lookup metric: a suggestion's value (`keyword_choice`), a metric's name, or a tracked keyword in any case, with or without KEYWORD_PREFIX. None when it is none of them."""
    cleaned = (text or "").strip()
    if cleaned in lookup.METRICS:
        return cleaned
    for rule in rules.keywords:
        if cleaned == keyword_choice(rule.keyword).value:
            return lookup.KEYWORD_PREFIX + rule.keyword
    asked = folded(cleaned)
    for metric, label in lookup.METRIC_LABELS.items():
        if asked in (metric, folded(label)):
            return metric
    for wanted in (asked, asked.removeprefix(lookup.KEYWORD_PREFIX)):
        for rule in rules.keywords:
            if folded(rule.keyword) == wanted:
                return lookup.KEYWORD_PREFIX + rule.keyword
    return None


def keyword_choice(keyword: str) -> app_commands.Choice[str]:
    """The suggestion for a keyword. Discord takes CHOICE_LIMIT characters of a name and of a value, so a longer keyword is named by its two ends, which is where long ones differ, and its value is a short code that only it has."""
    name, value = f"Keyword: {keyword}", lookup.KEYWORD_PREFIX + keyword
    if len(name) > CHOICE_LIMIT:
        half = (CHOICE_LIMIT - 1) // 2
        name = f"{name[:half]}…{name[-half:]}"
    return app_commands.Choice(name=name, value=value if len(value) <= CHOICE_LIMIT else f"kw#{short_hash(keyword)}")


def effective_channel(guild: discord.Guild, channel: discord.abc.GuildChannel | None) -> int | None:
    """The channel a lookup for 'this channel' reads: a thread's counts are kept under its parent."""
    if channel is None:
        return None
    effective_id, _ = channel_family(guild, channel)
    return effective_id


class CountView(lookup.SeenAtEachPress, RedrawnView):
    """The /count card. The person who asked can switch between the whole server, the channel it was asked in and (when the server offers it) every server, pick a time frame and a ranking, and page through rankings."""

    SHOWN = ("query", "place_label", "place_note", "picked_id", "left_out", "result", "page")

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        author_id: int,
        query: lookup.Query,
        *,
        place_label: str,
        here_id: int | None,
        show_global: bool,
        member_label: str = "",
        extra_note: str = "",
        place_note: str = "",
        include_left: bool = True,
        viewer: discord.Member | None = None,
        picked_id: int | None = None,
    ) -> None:
        """`picked_id` is the channel or category that was picked and `place_note` is about it; both go once a button moves the lookup somewhere else. `viewer` is the member who alone sees the answer, or None when everybody can. A category counts the channels the readers can see, and a list of channels names those and adds the others up."""
        super().__init__(
            author_id=author_id,
            denied_message="Only the person who asked can change this lookup. Run /count for your own.",
        )
        self.viewer, self.picked_id = viewer, picked_id
        self.place_note = place_note
        # The note about a picked category's channels that aren't counted.
        self.left_out = ""
        self.bot, self.guild, self.query = bot, guild, query
        self.place_label, self.here_id, self.show_global = place_label, here_id, show_global
        self.member_label, self.extra_note, self.include_left = member_label, extra_note, include_left
        self.result: lookup.Result | None = None
        self.page = 0
        # The names of the listed members who left the server, whose mentions Discord can't show.
        self.names: dict[int, str] = {}

    async def read(self, query: lookup.Query, **moved: Any) -> dict[str, Any]:
        """What the card shows for `query`, read now. `moved` holds what else changes with it: another place's label, note and picked channel."""
        left_out = ""
        if moved.get("picked_id", self.picked_id) is not None:
            channel_ids, left_out = self.channels_now(query.channel_ids)
            query = replace(query, channel_ids=channel_ids)
        result = await lookup.run(self.bot.db, query)
        if query.view == "members":
            notes = [result.note, lookup.cut_note(result.rows)]
            if not self.include_left:
                staying = lookup.still_here(self.guild, result.rows)
                notes.append(lookup.LEFT_UNRANKED if len(staying) < len(result.rows) else "")
                result.rows = staying
            result.note = " ".join(note for note in notes if note)
        return {"query": query, "result": result, "left_out": left_out, "page": 0, **moved}

    async def load(self) -> None:
        self._set_shown(await self.read(self.query))
        await self.draw()

    async def draw(self) -> dict[str, Any]:
        if self.query.view == "members":
            left = [uid for uid, _ in self._on_page(self.result.rows) if self.guild.get_member(uid) is None]
            self.names |= await member_names(self.bot, self.guild, left)
        return await super().draw()

    def _on_page(self, rows: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """The rows of the page shown. A page past either end becomes the first or last one."""
        self.page = min(max(self.page, 0), max(1, -(-len(rows) // PER_PAGE)) - 1)
        return rows[self.page * PER_PAGE : (self.page + 1) * PER_PAGE]

    def _seen_channels(self) -> tuple[list[tuple[int, int]], int]:
        """Splits a list of channels into the ones the readers can see now and what the others add up to."""
        readers = self.viewer or self.guild.default_role
        # The channel the answer is in is seen by everybody who reads it, and one that was picked on its own is already named above the list.
        named = {self.here_id, *(self.query.channel_ids if len(self.query.channel_ids) == 1 else ())}
        others, seen = 0, []
        for channel_id, amount in self.result.rows:
            if channel_id in named or member_can_see(readers, self.guild.get_channel(channel_id)):
                seen.append((channel_id, amount))
            else:
                others += amount
        return seen, others

    def _rows_text(self, rows: list[tuple[int, int]], others: int) -> str:
        lines = []
        for rank, (key, amount) in enumerate(self._on_page(rows), start=self.page * PER_PAGE + 1):
            if self.query.view == "members":
                member = self.guild.get_member(key)
                who = member.mention if member is not None else f"{self.names.get(key, FORMER_MEMBER)} (left)"
            else:
                who = f"<#{key}>"
            mark = you(key, self.author_id) if self.query.view == "members" else ""
            lines.append(f"{rank_prefix(rank)} {who}: **{lookup.number(self.query.metric, amount)}**{mark}")
        if others and (self.page + 1) * PER_PAGE >= len(rows):
            lines.append(f"Other channels: **{lookup.number(self.query.metric, others)}**")
            lines.append(f"-# {lookup.OTHERS_PRIVATE if self.viewer else lookup.OTHERS_PUBLIC}")
        return "\n".join(lines) or ("Nobody yet." if self.query.view == "members" else "Nothing yet.")

    def build(self) -> None:
        self.clear_items()
        result, query = self.result, self.query
        rows, others = self._seen_channels() if query.view == "channels" else (result.rows, 0)
        pages = max(1, -(-len(rows) // PER_PAGE)) if query.view != "total" else 1
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        what = code_span(query.keyword) if query.keyword is not None else lookup.metric_label(query.metric)
        title = f"### {what} · {result.window.label}"
        if query.scope == "global":
            where = "across every server that shares its numbers" + (
                f" ({result.servers:,} server{'' if result.servers == 1 else 's'})" if result.servers else ""
            )
        else:
            where = f"in {self.place_label}"
        who = f" by {self.member_label}" if self.member_label and query.scope != "global" else ""
        if result.refused:
            body = result.refused
        else:
            body = f"# {result.figure()}\n{lookup.unit(query.metric, result.total)} {where}{who}"
        container.add_item(discord.ui.TextDisplay(clip_text(f"{title}\n{body}", 1500)))
        if query.view != "total" and query.scope != "global":
            container.add_item(discord.ui.Separator())
            heading = "Top members" if query.view == "members" else "Top channels"
            listed = self._rows_text(rows, others)
            container.add_item(discord.ui.TextDisplay(clip_text(f"**{heading}**\n{listed}", 1800)))
        about_place = (self.place_note, self.left_out) if query.scope == "server" else ()
        place = lookup.own_place(rows, self.author_id, self._on_page(rows)) if query.view == "members" else ""
        notes = " ".join(note for note in (place, result.note, self.extra_note, *about_place) if note)
        footer = f"{notes} · " if notes else ""
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(clip_text(f"-# {footer}{safe_name(self.guild.name)}", 600)))

        scope_buttons = [
            make_button(
                "Whole server",
                discord.ButtonStyle.primary
                if query.scope == "server" and not query.channel_ids
                else discord.ButtonStyle.secondary,
                self._to_server,
                disabled=query.scope == "server" and not query.channel_ids,
            ),
        ]
        if self.here_id is not None:
            here = query.scope == "server" and query.channel_ids == (self.here_id,)
            scope_buttons.append(
                make_button(
                    "This channel",
                    discord.ButtonStyle.primary if here else discord.ButtonStyle.secondary,
                    self._to_here,
                    disabled=here,
                )
            )
        if self.show_global or query.scope == "global":
            scope_buttons.append(
                make_button(
                    "Global",
                    discord.ButtonStyle.primary if query.scope == "global" else discord.ButtonStyle.secondary,
                    self._to_global,
                    disabled=query.scope == "global",
                )
            )
        container.add_item(discord.ui.ActionRow(*scope_buttons))

        if query.scope == "server":
            timeframe = discord.ui.Select(
                placeholder="Time frame",
                options=[
                    discord.SelectOption(
                        label=label,
                        value=key,
                        default=query.timeframe == key and query.start is None and query.end is None,
                    )
                    for key, label in TIMEFRAMES.items()
                ],
            )
            timeframe.callback = self._on_timeframe
            container.add_item(discord.ui.ActionRow(timeframe))
            ranking = discord.ui.Select(
                placeholder="Show",
                options=[
                    discord.SelectOption(label=label, value=key, default=query.view == key)
                    for key, label in lookup.VIEWS.items()
                    if not (key == "members" and query.user_id is not None)
                ],
            )
            ranking.callback = self._on_view
            container.add_item(discord.ui.ActionRow(ranking))
        if pages > 1:
            container.add_item(pagination_row(self.page, pages, self._previous, self._next))
        self.add_item(container)

    async def _look_up(self, interaction: discord.Interaction, changes: dict[str, Any], **moved: Any) -> None:
        """Shows the lookup with `changes` to its query, and `moved` as `read` takes it."""

        async def changed() -> dict[str, Any] | None:
            query = replace(self.query, **changes)
            # A card with global numbers opens while tracking is off here, and its buttons lead to this server's counts.
            if query.scope == "server" and not await self.bot.db.has_tracking_enabled(self.guild.id):
                await send_ephemeral(interaction, error_view(TRACKING_OFF_MESSAGE))
                return None
            try:
                return await self.read(query, **moved)
            except ValueError as error:
                await send_ephemeral(interaction, error_view(str(error)))
                return None

        await self.show_other(interaction, changed)

    async def _turn(self, interaction: discord.Interaction, by: int) -> None:
        async def turned() -> dict[str, Any]:
            return {"page": self.page + by}

        await self.show_other(interaction, turned)

    async def _to_server(self, interaction: discord.Interaction) -> None:
        moved = {"place_label": "the whole server", "place_note": "", "picked_id": None}
        await self._look_up(interaction, {"scope": "server", "channel_ids": ()}, **moved)

    async def _to_here(self, interaction: discord.Interaction) -> None:
        moved = {"place_label": f"<#{self.here_id}>", "place_note": "", "picked_id": None}
        await self._look_up(interaction, {"scope": "server", "channel_ids": (self.here_id,)}, **moved)

    async def _to_global(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, {"scope": "global"})

    async def _on_timeframe(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, {"timeframe": interaction.data["values"][0], "start": None, "end": None})

    async def _on_view(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, {"view": interaction.data["values"][0]})

    async def _previous(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, -1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, 1)


async def metric_choices(
    bot: commands.Bot, interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Autocomplete for 'what': the five metrics, then the server's keywords, filtered by what has been typed. Discord shows 25 at most. When the keywords can't be read in time, the metrics are suggested alone, because Discord takes no suggestions after 3 seconds."""
    typed = folded((current or "").strip())
    choices = [
        app_commands.Choice(name=label, value=metric)
        for metric, label in lookup.METRIC_LABELS.items()
        if typed in folded(label)
    ]
    if interaction.guild_id is not None:
        try:
            rules = await rules_in_time(bot, interaction.guild_id)
        except Exception:
            rules = ServerRules()
        wanted = typed.removeprefix(lookup.KEYWORD_PREFIX)
        choices += [
            keyword_choice(rule.keyword)
            for rule in rules.keywords
            if typed in folded(rule.keyword) or wanted in folded(rule.keyword)
        ]
    return choices[:25]


class KeywordCountsView(RedrawnView):
    """A member's count of every keyword, for the whole server or the channel it was opened in, over a time frame the person picks."""

    SHOWN = ("here", "timeframe", "window", "rows", "note")

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        author_id: int,
        member: discord.Member | discord.User,
        here_id: int | None,
        utc_offset: int,
        timeframe: str,
    ) -> None:
        super().__init__(author_id=author_id, denied_message="Only the person who opened this can change it.")
        self.bot, self.guild, self.member, self.here_id = bot, guild, member, here_id
        self.utc_offset, self.timeframe, self.here = utc_offset, timeframe, False
        self.window = lookup.window(timeframe, utc_offset)
        self.rows: list = []
        self.note = ""

    async def read(self, *, here: bool, timeframe: str) -> dict[str, Any]:
        """The counts for a place and a time frame, read now, as the attributes `SHOWN` names."""
        win = lookup.window(timeframe, self.utc_offset)
        channel_ids = (self.here_id,) if here and self.here_id is not None else ()
        board = await lookup.keyword_leaders(self.bot.db, self.guild.id, channel_ids, win, self.member.id)
        listed = lookup.all_folded(await self.bot.db.get_keywords(self.guild.id))
        rows = [(ranking.keyword, ranking.rows) for ranking in board.rankings if folded(ranking.keyword) in listed]
        return {"here": here, "timeframe": timeframe, "window": win, "rows": rows, "note": board.note}

    async def load(self) -> None:
        self._set_shown(await self.read(here=self.here, timeframe=self.timeframe))
        await self.draw()

    def build(self) -> None:
        self.clear_items()
        win = self.window
        where = f"<#{self.here_id}>" if self.here else "this server"
        counts = sorted(
            ((keyword, users[0][1]) for keyword, users in self.rows if users), key=lambda item: (-item[1], item[0])
        )
        listed = packed((f"- {code_span(keyword)}: **{amount:,}**" for keyword, amount in counts), 40, 3000)[0]
        lines = "\n".join(listed) or "None of the tracked keywords yet."
        if len(counts) > len(listed):
            lines += f"\n…and {len(counts) - len(listed)} more"
        if self.note:
            lines += f"\n-# {self.note}"
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        container.add_item(
            discord.ui.TextDisplay(
                clip_text(f"### Keyword counts · {win.label}\n{self.member.mention} in {where}\n\n{lines}", 3500)
            )
        )
        container.add_item(discord.ui.Separator())
        buttons = [
            make_button(
                "Whole server",
                discord.ButtonStyle.primary if not self.here else discord.ButtonStyle.secondary,
                self._server,
                disabled=not self.here,
            )
        ]
        if self.here_id is not None:
            buttons.append(
                make_button(
                    "This channel",
                    discord.ButtonStyle.primary if self.here else discord.ButtonStyle.secondary,
                    self._channel,
                    disabled=self.here,
                )
            )
        container.add_item(discord.ui.ActionRow(*buttons))
        timeframe = discord.ui.Select(
            placeholder="Time frame",
            options=[
                discord.SelectOption(label=label, value=key, default=key == self.timeframe)
                for key, label in TIMEFRAMES.items()
            ],
        )
        timeframe.callback = self._on_timeframe
        container.add_item(discord.ui.ActionRow(timeframe))
        self.add_item(container)

    async def _look_up(self, interaction: discord.Interaction, **changes: Any) -> None:
        """Shows the counts for another place (`here`) or time frame (`timeframe`)."""

        async def changed() -> dict[str, Any]:
            return await self.read(**{"here": self.here, "timeframe": self.timeframe, **changes})

        await self.show_other(interaction, changed)

    async def _server(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, here=False)

    async def _channel(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, here=True)

    async def _on_timeframe(self, interaction: discord.Interaction) -> None:
        await self._look_up(interaction, timeframe=interaction.data["values"][0])


# What a message holds that isn't a word anybody typed: mentions, custom emojis, timestamps and web addresses, with a named link's own words left in.
NOT_WORDS = re.compile(
    rf"{COMMAND_MENTION_PATTERN.pattern}|{MENTION_PATTERN.pattern}|{CUSTOM_EMOJI_PATTERN.pattern}|<t:-?[0-9]{{1,17}}(?::[a-z])?>|https?://[^\s<>()\[\]]*+",
    re.IGNORECASE,
)


def message_words(content: str) -> list[str]:
    """The distinct words of a message a member could start tracking, in order, cleaned of surrounding punctuation and formatting, up to Discord's 25 options."""
    seen: dict = {}
    for piece in NOT_WORDS.sub(" ", content or "").split():
        word = piece.strip(".,!?;:\"'()[]{}*_~<>|`")
        # A lone # or - is a heading's or a list's.
        said = not word.isascii() or any(map(str.isalnum, word))
        if word and said and len(word) <= CHOICE_LIMIT and folded(word) not in seen:
            seen[folded(word)] = word
    return list(seen.values())[:25]


class TrackWordView(RedrawnView):
    """Pick words from a message to start tracking them as keywords. Only the staff member who opened it can use it, and only while they still have Manage Server."""

    SHOWN = ("outcome",)

    def __init__(self, bot: commands.Bot, guild: discord.Guild, author_id: int, words: list[str]) -> None:
        super().__init__(author_id=author_id, needs_manager=True)
        self.bot, self.guild, self.words = bot, guild, words
        # What came of the pick and its color, once there was one.
        self.outcome: tuple[str, discord.Colour] | None = None
        self.build()

    def build(self) -> None:
        self.clear_items()
        if self.outcome is not None:
            text, color = self.outcome
            self.add_item(
                discord.ui.Container(discord.ui.TextDisplay(f"### Track a word\n{text}"), accent_colour=color)
            )
            return
        words = self.words
        container = discord.ui.Container(accent_colour=BRAND_COLOR)
        container.add_item(
            discord.ui.TextDisplay(
                "### Track a word\nPick the words to count from now on. Each starts as a whole-word keyword, any case, counted wherever the server counts, or in every channel when it counts only keywords. Change how one is counted in `/settings` › Keywords."
            )
        )
        select = discord.ui.Select(
            placeholder="Words to track",
            min_values=1,
            max_values=len(words),
            options=[discord.SelectOption(label=word[:100], value=word[:100]) for word in words],
        )
        select.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(select))
        self.add_item(container)

    def not_shown(self, shown: dict[str, Any]) -> discord.ui.LayoutView:
        # The words are saved by then, whatever this message still shows.
        text, color = shown["outcome"]
        return create_v2_view("Track a word", text, color=color)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        async def picked() -> dict[str, Any]:
            # Asked before the words are saved, so that a read that fails never answers for words that were.
            settings = (await self.bot.db.get_rules(self.guild.id)).settings
            paused = await lookup.keywords_paused(self.bot.db, self.guild.id, settings)
            change = await self.bot.db.add_keywords(self.guild.id, interaction.data["values"])
            parts = []
            if change.added:
                parts.append(f"Now tracking {code_list(change.added)}.")
            if change.known:
                parts.append(f"Already tracked: {code_list(change.known)}.")
            if left_out := change.left_out():
                parts.append(left_out)
            if paused:
                parts.append(f"No keyword is counted right now, because {paused}. Turn it on in `/settings`.")
            return {"outcome": (" ".join(parts), WARNING_COLOR if left_out else SUCCESS_COLOR)}

        await self.end_with(interaction, picked)


def showing_everything(rules: ServerRules) -> ServerRules:
    """The server's rules with every kind of count on, every keyword counted everywhere and for everyone, and nobody and nothing left out (ignored roles and members, command prefixes, bots), so Message Stats can show what a message holds besides what it counted for. How words and keywords are matched stays the server's."""
    every_count = {setting.name: True for setting in SETTINGS if setting.group == "counted"}
    settings = replace(
        rules.settings,
        **every_count,
        count_bots=True,
        count_webhooks=True,
        ignore_prefixes="",
        ignored_roles=frozenset(),
        ignored_users=frozenset(),
    )
    keywords = tuple(replace(rule, channel_mode="everywhere", people_mode="everyone") for rule in rules.keywords)
    return ServerRules(settings, keywords)


def amounts(stats: MessageStats) -> list[tuple[int, str]]:
    """How many words, attachments and emojis these are, each with its number written out."""
    counted = ((stats.words, "word"), (stats.attachments, "attachment"), (stats.emojis, "emoji"))
    return [(number, f"**{number:,}** {noun}{'' if number == 1 else 's'}") for number, noun in counted]


def not_counted(held: MessageStats, counted: MessageStats) -> str:
    """What is in a message that the server didn't count, in one line, or "" when it counted everything."""
    rest = MessageStats(
        words=held.words - counted.words,
        attachments=held.attachments - counted.attachments,
        emojis=held.emojis - counted.emojis,
        keywords={keyword: hits for keyword, hits in held.keywords.items() if keyword not in counted.keywords},
    )
    parts = [text for number, text in amounts(rest) if number > 0]
    if rest.keywords:
        parts.append(code_list(sorted(rest.keywords), 500))
    return ", ".join(parts)


class Menus:
    """The right-click menus that look things up: Message Stats and Track a Word on messages, Keyword Counts on members."""

    def __init__(self, cog: Count) -> None:
        self.cog = cog
        self.message_stats = app_commands.ContextMenu(
            name="Message Stats",
            callback=self.message_stats_callback,
            extras={
                "details": "Right-click a message, then Apps > Message Stats, to see how many words it has, whether it adds to the server's stats or why not (a bot, an ignored channel, role or member, a command prefix, or nothing in it that the server counts), and what it counts for: its words as the server counts them, its attachments and emojis, and the tracked keywords in it. What is in it but isn't counted here is listed apart. A forwarded message counts as one message; the words and files in it aren't counted again for whoever forwards it."
            },
        )
        self.track_word = app_commands.ContextMenu(
            name="Track a Word",
            callback=self.track_word_callback,
            extras={
                "details": "Right-click a message, then Apps > Track a Word, to pick words from it and start counting them as keywords. The answer says so when tracking or keywords are off in the server. Only for members with Manage Server."
            },
        )
        self.track_word.default_permissions = discord.Permissions(manage_guild=True)
        self.keyword_counts = app_commands.ContextMenu(
            name="Keyword Counts",
            callback=self.keyword_counts_callback,
            extras={
                "details": "Right-click a member, then Apps > Keyword Counts, to see how many times they said each tracked keyword, in the whole server or the channel you're in, over any time frame."
            },
        )
        for menu in (self.message_stats, self.track_word, self.keyword_counts):
            cog.bot.tree.add_command(menu)

    def remove(self) -> None:
        for menu in (self.message_stats, self.track_word, self.keyword_counts):
            self.cog.bot.tree.remove_command(menu.name, type=menu.type)

    async def message_stats_callback(self, interaction: discord.Interaction, message: discord.Message) -> None:
        bot = self.cog.bot
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        hidden, why = await reply_privately(bot, interaction)
        await interaction.response.defer(ephemeral=hidden)
        rules = await bot.db.get_rules(interaction.guild.id)
        watched, ignored = await bot.db.get_guild_tracking_config(interaction.guild.id)
        place = place_of(interaction.guild, message.channel, watched, ignored)
        author = author_of(message.author, message.webhook_id is not None)
        files, stickers = len(message.attachments), len(message.stickers)
        bot_user = getattr(bot, "user", None)
        if posted_by_discord(message):
            reason = "System messages aren't counted."
        elif bot_user is not None and message.author.id == bot_user.id:
            reason = "WordCounter never counts its own messages."
        else:
            reason = not_counted_reason(rules, author, message.content, place, files, stickers)
        # What the message holds, whoever wrote it wherever, and, when it was counted, what the server's rules made of it. Its plain word count (every word between spaces) is shown too, as Message Word Count showed it.
        anywhere = Place(place.channel_id, place.related, "text", True, True)
        anyone = Author(author.user_id, author.role_ids)
        held = showing_everything(rules).measure(message.content, files, stickers, anywhere, anyone) or NOTHING
        if reason:
            heading, shown = "What's in this message", held
        else:
            heading = "By this server's rules"
            shown = rules.measure(message.content, files, stickers, place, author) or NOTHING
        rest = not_counted(held, shown)
        written = len((message.content or "").split())
        keywords = (
            "\n".join(f"- {code_span(keyword)}: **{hits:,}**" for keyword, hits in sorted(shown.keywords.items()))
            or "None"
        )
        if reason:
            status = f"Not added to this server's stats: {reason}"
        elif not place.tracked:
            status = "Only the keywords set to reach this channel are added to this server's stats, because the channel itself isn't counted."
        else:
            status = "Added to this server's stats."
        fields = [
            (
                heading,
                " · ".join(text for _, text in amounts(shown))
                + (f"\n-# Also in it, but not counted here: {rest}" if rest else ""),
            ),
            ("Tracked keywords in it" if reason else "Keywords counted", keywords),
        ]
        view = create_v2_view(
            "Message stats",
            f"This message from {message.author.mention} has **{written:,}** words. {status}",
            fields=fields,
            footer=why or None,
            color=BRAND_COLOR,
        )
        await interaction.followup.send(view=view)

    async def track_word_callback(self, interaction: discord.Interaction, message: discord.Message) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        reason = manager_check_error(interaction)
        if reason:
            await interaction.response.send_message(view=error_view(reason), ephemeral=True)
            return
        words = message_words(message.content)
        if not words:
            await interaction.response.send_message(
                view=error_view("This message has no words to track."), ephemeral=True
            )
            return
        view = TrackWordView(self.cog.bot, interaction.guild, interaction.user.id, words)
        sent = await interaction.response.send_message(view=view, ephemeral=True)
        view.interaction, view.message = interaction, getattr(sent, "resource", None)

    async def keyword_counts_callback(
        self, interaction: discord.Interaction, member: discord.Member | discord.User
    ) -> None:
        bot = self.cog.bot
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        hidden, why = await reply_privately(bot, interaction)
        await interaction.response.defer(ephemeral=hidden)
        if not await bot.db.has_tracking_enabled(interaction.guild.id):
            await private_followup(interaction, error_view(TRACKING_OFF_MESSAGE), public_defer=not hidden)
            return
        settings = (await bot.db.get_rules(interaction.guild.id)).settings
        view = KeywordCountsView(
            bot,
            interaction.guild,
            interaction.user.id,
            member,
            effective_channel(interaction.guild, interaction.channel),
            settings.utc_offset,
            settings.default_timeframe,
        )
        await view.load()
        view.message = await interaction.followup.send(view=view, wait=True)
        await explain_private(interaction, why)


class Count(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.menus = Menus(self)

    async def cog_unload(self) -> None:
        self.menus.remove()

    @app_commands.command(
        name="count",
        description="Count a word, keyword or stat for a channel, a member or the whole server",
        extras={
            "details": "One lookup for any number WordCounter keeps. Pick what (words, messages, attachments, emojis, voice time or one of the server's keywords, suggested as you type), and optionally a channel or category, a member, a time frame (today, the last 7 or 30 days, this or last month, this year or all time) or your own dates, and whether to show a total, the top members or the top channels. For example `/count what:bruh channel:#general` answers how many times bruh was said in #general, and nothing else. Buttons on the answer switch between the whole server and this channel, and menus change the time frame and the ranking. A category counts the channels that whoever reads the answer can see, and a ranking of channels adds the others up in one line. A ranking of members names the first 1,000, with the ones who left by name unless the server hides them, marks your own line, and says your place when you're on another page. Global numbers (every server that shares them) appear only when you pick scope Global, or as a button when the server offers them. Answers are public unless you set private, or the server makes lookups private or keeps public answers in its command channels, and one about a channel not everyone in the server can see is always private, unless it is asked for where the same people read it. Day-by-day counts go back 120 days; older time frames use whole months, counted by UTC.",
        },
    )
    @app_commands.describe(
        what="Words, messages, attachments, emojis, voice time or a keyword (suggested as you type)",
        channel="Only this channel, or the channels in this category",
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
        channel: LookupChannel | None = None,
        member: discord.User | None = None,
        timeframe: str | None = None,
        start: str | None = None,
        end: str | None = None,
        show: str | None = None,
        scope: str | None = None,
        private: bool | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(view=error_view(SERVER_ONLY_MESSAGE), ephemeral=True)
            return
        guild = interaction.guild
        # Read once, for the keywords and for whether the answer is private. Without them there is no answer: defaults in their place would deny a keyword or answer in public.
        rules = await rules_in_time(self.bot, guild.id)
        metric = resolve_metric(rules, what)
        if metric is None:
            await interaction.response.send_message(
                view=error_view(
                    f"{code_span(what[:100])} isn't a stat or a tracked keyword here. Pick one from the list as you type, or ask staff to track it in `/settings`."
                ),
                ephemeral=True,
            )
            return
        try:
            start_day, end_day = lookup.parse_day(start), lookup.parse_day(end)
            lookup.window(timeframe or "all", rules.settings.utc_offset, start=start_day, end=end_day)
        except ValueError as error:
            await interaction.response.send_message(view=error_view(str(error)), ephemeral=True)
            return
        if channel is not None and not lookup.can_ask_about(interaction.user, channel):
            await interaction.response.send_message(view=error_view(lookup.CANT_ASK), ephemeral=True)
            return
        hidden, why = await lookup.answer_privately(self.bot, interaction, private, channel, rules)
        await interaction.response.defer(ephemeral=hidden, thinking=True)
        if scope != "global" and not await self.bot.db.has_tracking_enabled(guild.id):
            await private_followup(interaction, error_view(TRACKING_OFF_MESSAGE), public_defer=not hidden)
            return

        picked_id, place_note = lookup.picked_channel(channel)
        channel_ids, place_label = lookup.expand_channels(guild, picked_id)
        member_label = ""
        if member is not None:
            # Discord shows the mention of somebody outside the server as an unknown user.
            here = guild.get_member(member.id) is not None
            member_label = member.mention if here else safe_name(member.display_name)
            # A ranking of one member is their total, and the card's menu doesn't offer it either.
            if show == "members":
                show = "total"
        # The server's own time frame is for its counts: global numbers are all time, and say so only to somebody who picked another one.
        if timeframe is None:
            timeframe = "all" if scope == "global" else rules.settings.default_timeframe
        query = lookup.Query(
            guild.id,
            metric,
            channel_ids,
            member.id if member else None,
            timeframe,
            start_day,
            end_day,
            scope or "server",
            show or "total",
            rules.settings.utc_offset,
        )
        view = CountView(
            self.bot,
            guild,
            interaction.user.id,
            query,
            place_label=place_label,
            here_id=effective_channel(guild, interaction.channel),
            show_global=rules.settings.show_global,
            member_label=member_label,
            extra_note=why or "",
            place_note=place_note,
            include_left=rules.settings.include_left,
            viewer=interaction.user if hidden else None,
            picked_id=picked_id,
        )
        try:
            await view.load()
        except ValueError as error:
            await private_followup(interaction, error_view(str(error)), public_defer=not hidden)
            return
        view.message = await interaction.followup.send(view=view, wait=True)

    @count.autocomplete("what")
    async def _what(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await metric_choices(self.bot, interaction, current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Count(bot))
