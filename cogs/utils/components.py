"""Shared Components v2 helpers.

The accent colours, the container and view builders every reply uses, button and tab helpers, display-name lookup, the `can_attach` check, and the channel rules that decide what is tracked (`check_channel_with_config`, and `place_of` and `author_of`, which describe a message for the counting rules). Nearly every cog imports from here, so a change affects every reply.
"""

from __future__ import annotations
import asyncio
from collections import OrderedDict
import hashlib
import logging
import os
import re
import time
from typing import Any
from collections.abc import Awaitable, Callable, Container, Iterable, Sequence
import weakref
import discord
from cogs.utils import background, discord_shims
from cogs.utils.resilience import DISCORD_REST_ERRORS
from cogs.utils.rules import Author, GuildRules, Place, ServerRules

log = logging.getLogger(__name__)

# Accent colours for container stripes, taken from the bot avatar's palette.
BRAND_COLOR = discord.Colour(0xF08A3A)
WARNING_COLOR = discord.Colour(0xFBBF24)
NEUTRAL_COLOR = discord.Colour(0x8C96AC)
SUCCESS_COLOR = discord.Colour(0x5FAE5A)
ERROR_COLOR = discord.Colour(0xE04B3C)

# A Components v2 message holds 4000 characters of text in all, so one container keeps its text under this.
TEXT_BUDGET = 3800
# A mention, timestamp, custom emoji, command or bracketed link: "<#123>", "</settings:123>".
DISCORD_TOKEN = re.compile(r"<[^<>\n]{1,150}>")
MAX_CUSTOM_ID = 100
# Kept free at the end of a steady ID for the number that tells controls with the same name apart.
STEADY_COUNT_ROOM = 3
TRACKING_OFF_MESSAGE = "Tracking is off in this server. Someone with Manage Server can turn it on in `/settings`."
SERVER_ONLY_MESSAGE = "This command only works in a server."
# How long a panel or a form waits for someone, in seconds. Discord takes changes to a private message for only 15 minutes after the press that made it, so a panel has to grey its buttons out before that.
PANEL_TIMEOUT = 840.0
# How long a question about something that can't be taken back waits: what it says about the stored data or the channels should still be true when it is answered.
CONFIRM_TIMEOUT = 180.0
# Discord's code for an interaction that has an answer already.
ALREADY_ANSWERED = 40060
# How long a lookup waits for the server's rules before it answers without them. It hasn't been deferred yet, and Discord drops a command that isn't answered within 3 seconds.
RULES_WAIT = 1.2

Callback = Callable[[discord.Interaction], Awaitable[None]]
# The longest label Discord takes on a button.
BUTTON_LABEL = 80
SELECT_TYPES = (
    discord.ui.Select,
    discord.ui.ChannelSelect,
    discord.ui.RoleSelect,
    discord.ui.UserSelect,
    discord.ui.MentionableSelect,
)


def make_button(
    label: str,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    callback: Callback | None = None,
    *,
    disabled: bool = False,
    url: str | None = None,
    key: str | None = None,
) -> discord.ui.Button:
    """Builds a button, its label cut to the BUTTON_LABEL characters Discord takes. With `url` it is a link button, which has no callback and ignores `style` and `disabled`. `key` names the button for `SteadyIds`, where its callback and label don't: one of several alike, or one whose label changes while it stays the same button."""
    label = clip_text(label, BUTTON_LABEL)
    if url:
        return discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url)
    button = discord.ui.Button(label=label, style=style, disabled=disabled)
    button.steady_key = key
    if callback is not None:
        button.callback = callback
    return button


def toggle_button(on: bool, callback: Callback, *, key: str, disabled: bool = False) -> discord.ui.Button:
    """The button for an on/off setting, beside a line that says what the setting is: a grey "Turn off" or a green "Turn on".

    `callback` saves the opposite of what the button showed. `key` names the setting for `SteadyIds`, and each way has an ID of its own, so a late second click on "Turn on" never presses the "Turn off" that took its place.
    """
    label, style = ("Turn off", discord.ButtonStyle.secondary) if on else ("Turn on", discord.ButtonStyle.success)
    return make_button(label, style, callback, disabled=disabled, key=f"{key}_{'off' if on else 'on'}")


MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def rank_prefix(rank: int) -> str:
    return MEDALS.get(rank, f"**{rank}.**")


YOU = " ← you"


def you(user_id: int, viewer: int) -> str:
    """The mark on the viewer's own line of a ranking."""
    return YOU if user_id == viewer else ""


FORMER_MEMBER = "Former member"
NAME_TTL = 3600.0
NAME_WAIT = 1.5
NAME_CACHE_LIMIT = 5000
FETCH_CONCURRENCY = 4
# The most lookups one page starts. More than this wouldn't be answered within NAME_WAIT, and would hold up the next page's.
MAX_MISSING_FETCHES = 20
# Names fetched from Discord for people no cache knows: user id to (time fetched, name). Entries last NAME_TTL seconds and evict oldest first beyond NAME_CACHE_LIMIT.
_fetched_names: OrderedDict[int, tuple[float, str]] = OrderedDict()
# In-flight user lookups keyed by user id so concurrent callers share one Discord fetch.
_fetching: dict[int, asyncio.Task] = {}
# Holds the lookup tasks until they finish, and logs what one raised.
_name_lookups = background.Background()
_fetch_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _fetch_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _fetch_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(FETCH_CONCURRENCY)
        _fetch_semaphores[loop] = sem
    return sem


def cached_name(user_id: int) -> str | None:
    """The name kept from an earlier lookup of this person, or None when there is none or it is too old."""
    entry = _fetched_names.get(user_id)
    if entry is None:
        return None
    if time.monotonic() - entry[0] < NAME_TTL:
        _fetched_names.move_to_end(user_id)
        return entry[1]
    _fetched_names.pop(user_id, None)
    return None


def forget_name(user_id: int) -> None:
    """Drops the name kept for someone whose data is deleted, and stops a lookup under way from keeping it again."""
    _fetched_names.pop(user_id, None)
    task = _fetching.pop(user_id, None)
    if task is not None:
        task.cancel()


async def cancel_name_lookups() -> None:
    """Stops the lookups still waiting for Discord. The shutdown calls it while the HTTP session they use is open."""
    await _name_lookups.close_all()


async def _fetch_name(client: discord.Client, user_id: int) -> None:
    try:
        async with _fetch_semaphore():
            user = await client.fetch_user(user_id)
    except discord.NotFound:
        name = FORMER_MEMBER
    except DISCORD_REST_ERRORS:
        # Not cached, so a temporary Discord error is tried again on the next call.
        return
    else:
        name = user.display_name
    if user_id not in _fetched_names:
        while len(_fetched_names) >= NAME_CACHE_LIMIT:
            _fetched_names.popitem(last=False)
    _fetched_names[user_id] = (time.monotonic(), name)
    _fetched_names.move_to_end(user_id)


# A private-use character that stands in for the backslash while escape_markdown runs, because a real one would be escaped itself.
_LINK_BREAK = ""


# Characters that don't show but turn the direction of the text after them, or pad a name to look empty. The joiners that emojis and Persian are written with aren't among them.
_HIDDEN_CHARACTERS = re.compile(
    "[\u00ad\u061c\u115f\u1160\u180e\u200b\u200e\u200f\u2028-\u202e\u2060\u2066-\u2069\u2800\u3164\ufeff\uffa0]"
)
# The start of anything Discord reads between "<" and ">", apart from a custom emoji, which a server may use as the name of its swear jar tokens.
_LIVE_BRACKET = re.compile(r"<(?!a?:\w{2,32}:\d{17,20}>)")


def one_line(text: str) -> str:
    """Typed text on one line, with single spaces and without hidden characters: a line break in it would start a line of its own (a heading, a made-up row of a list), and a right-to-left override would turn the rest of the line around."""
    return " ".join(_HIDDEN_CHARACTERS.sub("", " ".join(text.split())).split())


def safe_name(name: str) -> str:
    """Escapes markdown and mentions, so a display name shows as typed and can't format the message around it, hold a link or look like a ping, a channel or a time. A custom emoji still shows. The "](" every link needs is broken up before escape_markdown runs: its own link pattern runs from the first "[" to the last ")" on a line, escapes only the "[" and leaves everything in between (bold, a spoiler, a code fence) live."""
    broken = (one_line(name) or "Unnamed").replace("](", "]" + _LINK_BREAK + "(")
    escaped = discord.utils.escape_markdown(broken, ignore_links=False).replace("]" + _LINK_BREAK + "(", "]\\(")
    return discord.utils.escape_mentions(_LIVE_BRACKET.sub(r"\\<", escaped.replace("://", "\\://")))


async def member_names(client: discord.Client, guild: discord.Guild, user_ids: Iterable[int]) -> dict[int, str]:
    """Same as `display_names`, with each name passed through `safe_name` so it can go straight into a message."""
    return {user_id: safe_name(name) for user_id, name in (await display_names(client, guild, user_ids)).items()}


async def display_names(client: discord.Client, guild: discord.Guild, user_ids: Iterable[int]) -> dict[int, str]:
    """Returns {user id: display name} for every id.

    Looks in the guild's members, then the bot's user cache, then the fetched-name cache, and fetches the rest from Discord together, at most MAX_MISSING_FETCHES of them, waiting at most NAME_WAIT seconds in all. Anyone still unknown is called "Former member". Fetches that miss the wait keep running and fill the cache for next time, when the ones over the limit get their turn.
    """
    names: dict[int, str] = {}
    missing: list[int] = []
    for user_id in dict.fromkeys(user_ids):
        member = guild.get_member(user_id)
        user = member or client.get_user(user_id)
        if user is not None:
            names[user_id] = user.display_name
            continue
        cached = cached_name(user_id)
        if cached is not None:
            names[user_id] = cached
        else:
            missing.append(user_id)
    if missing:
        lookups: list[asyncio.Task] = []
        for user_id in missing[:MAX_MISSING_FETCHES]:
            task = _fetching.get(user_id)
            if task is None or task.done():
                task = _name_lookups.spawn(_fetch_name(client, user_id))
                _fetching[user_id] = task

                def _done(done_task: asyncio.Task, uid: int = user_id) -> None:
                    if _fetching.get(uid) is done_task:
                        _fetching.pop(uid, None)

                task.add_done_callback(_done)
            lookups.append(task)
        await asyncio.wait(lookups, timeout=NAME_WAIT)
        for user_id in missing:
            names[user_id] = cached_name(user_id) or FORMER_MEMBER
    return names


ATTACH_FILES_NEEDED = "WordCounter needs the Attach Files permission in this channel to post its picture. Ask a server admin to allow it, or try another channel."


async def can_attach(interaction: discord.Interaction, title: str) -> bool:
    """Returns True when WordCounter may attach files in this channel.

    When it can't, this answers the interaction with a private explanation titled `title` and returns False. So call it before deferring, and just return when it is False.
    """
    if interaction.app_permissions.attach_files:
        return True
    await send_ephemeral(interaction, error_view(ATTACH_FILES_NEEDED, title=title))
    return False


async def make_room(interaction: discord.Interaction) -> None:
    """Sees to it that a slash command's next follow-up can be private: one that fills a public "thinking" message is seen by everyone.

    The message is deleted, or filled with a line that says nothing when Discord doesn't delete it. Raises what Discord raises when neither works, and then nothing private may be sent.
    """
    try:
        await interaction.delete_original_response()
        return
    except discord.NotFound:
        return
    except DISCORD_REST_ERRORS:
        log.debug("Could not delete the thinking message, so it is filled instead", exc_info=True)
    try:
        await interaction.edit_original_response(
            view=create_v2_view(
                "Answered privately",
                "Only the person who used this command can see the answer.",
                color=NEUTRAL_COLOR,
            )
        )
    except discord.NotFound:
        # A delete whose answer was lost on the way can have worked.
        pass


async def loads_in_public(interaction: discord.Interaction) -> bool:
    """Whether a slash command's answer is, at Discord, still a "thinking" message everyone sees. A message Discord won't give back counts as no."""
    try:
        message = await interaction.original_response()
    except DISCORD_REST_ERRORS:
        return False
    return message.flags.loading and not message.flags.ephemeral


async def private_followup(
    interaction: discord.Interaction, view: discord.ui.LayoutView, *, public_defer: bool = True
) -> bool:
    """Answers privately once the interaction has been deferred. After a public `defer()` the first follow-up replaces the "thinking" message and can't be private, so with `public_defer` that message is taken away first (`make_room`), and when it can't be, nothing is sent. Pass False after `defer(ephemeral=True)`. Returns whether the answer went out; a failure is logged."""
    if public_defer:
        try:
            await make_room(interaction)
        except DISCORD_REST_ERRORS as error:
            log.warning("Could not answer privately: the public thinking message can't be taken away (%r)", error)
            return False
    return await send_ephemeral(interaction, view)


def activity_line(words: int, messages: int, attachments: int, emojis: int, *, bold: bool = True) -> str:
    mark = "**" if bold else ""
    parts = ((words, "words"), (messages, "messages"), (attachments, "attachments"), (emojis, "emojis"))
    return " · ".join(f"{mark}{value:,}{mark} {label}" for value, label in parts)


def code_span(text: str) -> str:
    """Puts text a member typed, such as a keyword, in an inline code span, on one line. A backtick can't be escaped inside one, so it would end the span early and leave the rest of the text live (a link, bold), so it is swapped for a look-alike. Text with nothing to show reads "(empty)", because two backticks with nothing between them show as backticks."""
    shown = one_line(text).replace("`", "ˋ")
    return f"`{shown}`" if shown else "(empty)"


def code_list(names: Iterable[str], limit: int = 1500) -> str:
    """Joins names as code spans with commas, in at most `limit` characters. What doesn't fit is left out by whole names and counted ("and 3 more"), because half a code span would turn the text after it into code. The first name always shows."""
    spans = [code_span(name) for name in names]
    text = ", ".join(spans)
    if len(text) <= limit:
        return text
    room = limit - len(f" and {len(spans):,} more")
    text, shown = spans[0], 1
    while shown < len(spans) and len(text) + 2 + len(spans[shown]) <= room:
        text += f", {spans[shown]}"
        shown += 1
    return f"{text} and {len(spans) - shown:,} more" if shown < len(spans) else text


def packed(lines: Iterable[str], most: int, room: int) -> list[list[str]]:
    """Puts lines on pages in their order, each page with at most `most` of them in about `room` characters, so none is cut off or left out. A line longer than that gets a page of its own, and no lines at all make one empty page."""
    pages: list[list[str]] = [[]]
    used = 0
    for line in lines:
        if pages[-1] and (len(pages[-1]) == most or used + len(line) + 1 > room):
            pages.append([])
            used = 0
        pages[-1].append(line)
        used += len(line) + 1
    return pages


def keyword_summary(
    counts: Iterable[tuple[str, int]], most: int = 20, room: int = 500, unnamed: Container[str] = ()
) -> str:
    """Keywords with their counts on one line, the most used first: at most `most` of them, in at most `room` characters, then how many more there are. The first always shows. A line of any length could push everything below it out of a reply (`fit_container_text`). The ones in `unnamed`, said only in channels the readers can't see, are never named and only add to how many more there are."""
    parts, hidden = [], 0
    for keyword, count in sorted(counts, key=lambda pair: pair[1], reverse=True):
        if keyword in unnamed:
            hidden += 1
        else:
            parts.append(f"{code_span(keyword)} {count:,}")
    if hidden and not parts:
        return f"{hidden:,} said only in other channels"
    room -= len(f" · and {len(parts) + hidden:,} more")
    text, shown = "".join(parts[:1]), 1
    while shown < min(most, len(parts)) and len(text) + 3 + len(parts[shown]) <= room:
        text += f" · {parts[shown]}"
        shown += 1
    left = len(parts) + hidden - shown
    return f"{text} · and {left:,} more" if left > 0 else text


def is_member_timed_out(member: Any) -> bool:
    """Whether `member` is currently timed out (False for non-members or partial test doubles without `timed_out_until`)."""
    timed_out = getattr(member, "is_timed_out", None)
    if not callable(timed_out):
        return False
    try:
        return timed_out() is True
    except AttributeError:
        return False


def manager_check_error(interaction: discord.Interaction) -> str | None:
    """Returns why the user can't manage this server's settings (not in a server, timed out, or no Manage Server permission), or None when they can."""
    if interaction.guild is None:
        return SERVER_ONLY_MESSAGE
    if is_member_timed_out(interaction.user):
        return "You can't change server settings while you're timed out."
    if not getattr(getattr(interaction.user, "guild_permissions", None), "manage_guild", False):
        return "You need the Manage Server permission to do this."
    return None


def clip_text(text: str, limit: int) -> str:
    """Shortens text to `limit` characters or fewer, ending with an ellipsis.

    It cuts at the last line break that fits, or else between two items of a list or two words, whichever comes first in that order and keeps at least half of what fits: a heading's line break must not cost the long line under it. A mention, timestamp, emoji or code span is kept whole or left out, because half of one shows as raw text or turns the rest into code.
    """
    if len(text) <= limit:
        return text
    if limit < 2:
        return "…"[: max(0, limit)]
    for separator, ending in (("\n", "\n…"), (" · ", " · …"), (", ", ", …"), (" ", " …")):
        cut = text.rfind(separator, 0, limit - 1)
        if cut >= limit // 2:
            break
    else:
        cut, ending = limit - 1, "…"
    for token in DISCORD_TOKEN.finditer(text):
        if token.start() < cut < token.end():
            cut = token.start()
            break
    kept = text[:cut]
    if kept.count("`") % 2:
        kept = kept[: kept.rfind("`")]
    kept = kept.rstrip(" ·,\n")
    return kept + ending if kept else "…"


def fitting(items: Sequence[str], room: int, sep: str = ", ") -> list[str]:
    """The first of `items` that fit in `room` characters with `sep` between them, and always one. A list that is cut between two items and says how many are left out reads better than one `fit_container_text` cuts, and leaves the lines under it alone."""
    used = 0
    for number, item in enumerate(items):
        used += len(item) + (len(sep) if number else 0)
        if number and used > room:
            return list(items[:number])
    return list(items)


def summarize_channels(
    guild: discord.Guild,
    channel_ids: Iterable[int],
    viewer: Any = None,
    *,
    limit: int,
    sep: str,
    empty: str,
    prefix: str = "",
    room: int = TEXT_BUDGET,
) -> str:
    """The first `limit` channels and categories in text, named for `viewer` (format_channel_or_category), or as many of them as fit in `room` characters, then how many more there are."""
    sorted_ids = sorted(channel_ids)
    if not sorted_ids:
        return empty
    shown = fitting(
        [f"{prefix}{format_channel_or_category(guild, cid, viewer)}" for cid in sorted_ids[:limit]], room, sep
    )
    remaining = len(sorted_ids) - len(shown)
    if remaining > 0:
        shown.append(f"{prefix}and {remaining} more")
    return sep.join(shown)


def summarize_roles(guild: discord.Guild, role_ids: Iterable[int], *, limit: int = 10) -> str:
    """The first `limit` roles in text, then how many more there are, or "none". @everyone comes first and as plain text, because its mention shows as "@@everyone"."""
    ids = sorted(role_ids, key=lambda role_id: (role_id != guild.id, role_id))
    shown = ["@everyone" if role_id == guild.id else f"<@&{role_id}>" for role_id in ids[:limit]]
    more = f" and {len(ids) - limit} more" if len(ids) > limit else ""
    return ", ".join(shown) + more if shown else "none"


def fit_container_text(container: discord.ui.Container | discord.ui.LayoutView, budget: int = TEXT_BUDGET) -> None:
    """Clips the text in `container`, or in all of a view, so its total stays within Discord's 4,000-character Components v2 ceiling. Only the longest parts are cut, all to the same length, so headings and footers stay whole."""
    displays = [item for item in container.walk_children() if isinstance(item, discord.ui.TextDisplay)]
    remaining = budget
    for position, length in enumerate(sorted(len(display.content) for display in displays)):
        share = remaining // (len(displays) - position)
        if length > share:
            for display in displays:
                display.content = clip_text(display.content, share)
            return
        remaining -= length


def create_v2_container(
    title: str,
    description: str = "",
    *,
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str | None = None,
    thumbnail_url: str | None = None,
    color: discord.Colour | int | None = BRAND_COLOR,
    action_rows: Sequence[discord.ui.ActionRow] | None = None,
) -> discord.ui.Container:
    """Builds the standard reply container: a header with a title and description (and an optional thumbnail), then the fields, a footer line and any action rows, each part under a separator.

    The text is clipped to TEXT_BUDGET in total, its longest parts first, so long text is cut instead of the message failing.
    """
    container = discord.ui.Container(accent_colour=color)
    header = f"### {title}\n{description}" if description else f"### {title}"
    if thumbnail_url:
        container.add_item(
            discord.ui.Section(discord.ui.TextDisplay(header), accessory=discord.ui.Thumbnail(thumbnail_url))
        )
    else:
        container.add_item(discord.ui.TextDisplay(header))

    if fields:
        body = "\n\n".join(f"**{name}**\n{value}" for name, value in fields)
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(body))

    if footer:
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {footer}"))
    fit_container_text(container)

    if action_rows:
        container.add_item(discord.ui.Separator())
        for row in action_rows:
            container.add_item(row)

    return container


def create_v2_view(
    title: str,
    description: str = "",
    *,
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str | None = None,
    thumbnail_url: str | None = None,
    color: discord.Colour | int | None = BRAND_COLOR,
    action_rows: Sequence[discord.ui.ActionRow] | None = None,
    timeout: float | None = 180.0,
) -> discord.ui.LayoutView:
    """Wraps `create_v2_container` in a LayoutView. A view with nothing that sends the bot a press, which link buttons don't, is stopped at once."""
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(
        create_v2_container(
            title=title,
            description=description,
            fields=fields,
            footer=footer,
            thumbnail_url=thumbnail_url,
            color=color,
            action_rows=action_rows,
        )
    )
    if not view.is_dispatchable():
        view.stop()
    return view


def error_view(
    description: str, title: str = "Something went wrong", footer: str | None = None
) -> discord.ui.LayoutView:
    return create_v2_view(title=title, description=description, footer=footer, color=ERROR_COLOR)


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _id_words(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(text)).strip("_")


def _action_name(item: discord.ui.Item) -> str:
    """What the control does: the key it was given, else its callback's name with the words on it.

    The words tell "Turn on" from "Turn off" when one callback does both, so a double click can't undo itself. Their numbers are left out, because a count changes while the button stays the same one.
    """
    key = getattr(item, "steady_key", None)
    if key:
        return _id_words(key) or short_hash(str(key))
    name = getattr(getattr(item, "callback", None), "__name__", "")
    parts = [] if name in ("", "callback", "<lambda>") else [_id_words(name)]
    said = getattr(item, "label", None) or getattr(item, "placeholder", None) or getattr(item, "emoji", None)
    if said:
        # A label with no words in it (an emoji, a number to pick) is told apart by all of it.
        parts.append(_id_words(re.sub(r"\d+", "", str(said))) or short_hash(str(said)))
    return "_".join(filter(None, parts)) or type(item).__name__


class SteadyIds:
    """Keeps each control's custom_id the same when a view redraws itself.

    discord.py gives every control a random custom_id. When a view swaps in fresh controls (a settings menu after a change, a paginator after Next), a second press made before the new drawing shows still carries the old id, and with random ids it reaches nothing. Here each id is built from what the control does (`_action_name`), after a short code made once per message, so ids stay put across redraws and never clash between messages. A button that now does something else ("Turn on" that became "Turn off") has another id, so a second click meant for the old one never does the new thing; `expired.py` answers that click without a word. Controls given their own custom_id are left alone.

    Several controls with the same callback name and the same words (a "Remove" on every line) are only numbered in the order they stand in, which shifts when one goes, so each needs a name of its own: `key=` on `make_button` and `toggle_button`, `steady_key` on any other control, or a callback with its own `__name__`.

    Put it before LayoutView in the bases. A view that replaces another one on the same message calls steady_ids_from(old_view) before it's shown.
    """

    # Tells apart two views of the same class.
    id_scope: str = ""
    _steady_prefix: str | None = None

    def steady_ids_from(self, other: Any) -> None:
        prefix = getattr(other, "_steady_prefix", None)
        if not prefix or prefix == self._steady_prefix:
            return
        self._steady_prefix = prefix
        # A view whose components were built already (to measure it, say) has ids under its own code, which nobody has pressed yet.
        for item in self.walk_children():  # type: ignore[attr-defined]
            given = getattr(item, "steady_id", None)
            if given and given == item.custom_id:
                item.steady_id = ""

    def to_components(self) -> list[dict[str, Any]]:
        self._assign_steady_ids()
        return super().to_components()  # type: ignore[misc]

    def _assign_steady_ids(self) -> None:
        if self._steady_prefix is None:
            self._steady_prefix = os.urandom(4).hex()
        base = f"{self._steady_prefix}:{type(self).__name__}"
        if self.id_scope:
            base += f":{_id_words(self.id_scope)[:30]}"
        # Link buttons aren't dispatchable; a provided id is already steady.
        controls = [item for item in self.walk_children() if item.is_dispatchable()]  # type: ignore[attr-defined]
        # discord.py calls a control persistent when its id was given, which a DynamicItem's always is, and counts an id given here too. `steady_id` says it's ours, and it is empty when the id has to be made again.
        unnamed = [item for item in controls if not item.is_persistent() or getattr(item, "steady_id", None) == ""]
        taken = {item.custom_id for item in controls if item not in unnamed}
        for item in unnamed:
            name = f"{base}:{_action_name(item)}"
            if len(name) > MAX_CUSTOM_ID - STEADY_COUNT_ROOM:
                # Cut, but still different from another long name that starts the same way.
                name = f"{name[: MAX_CUSTOM_ID - STEADY_COUNT_ROOM - 13]}_{short_hash(name)}"
            custom_id, count = name, 0
            while custom_id in taken:
                count += 1
                custom_id = f"{name}:{count}"
            taken.add(custom_id)
            item.custom_id = item.steady_id = custom_id


async def acknowledge(interaction: discord.Interaction, what: str = "a press") -> None:
    """Answers a press with a defer unless it was answered already, also when only Discord knows that it was (ALREADY_ANSWERED), and carries on if the 3-second window already expired (10062)."""
    extras = getattr(interaction, "extras", None)
    if interaction.response.is_done() or (extras is not None and extras.get("answered_too_late")):
        return
    try:
        await interaction.response.defer()
    except discord.InteractionResponded:
        return
    except discord.HTTPException as error:
        if error.code == ALREADY_ANSWERED:
            return
        if error.code != 10062:
            raise
        if extras is not None:
            extras["answered_too_late"] = True
        log.warning("%s was already too late to answer", what[:1].upper() + what[1:])


async def send_ephemeral(interaction: discord.Interaction, view: discord.ui.LayoutView) -> bool:
    """Tells the person who pressed something privately, whether or not the press was answered already. Returns False when Discord wouldn't take it, which is logged. After a public `defer()` a follow-up isn't private: use `private_followup` there."""
    try:
        if not interaction.response.is_done():
            try:
                await interaction.response.send_message(view=view, ephemeral=True)
                return True
            except discord.InteractionResponded:
                pass
            except discord.HTTPException as error:
                if error.code != ALREADY_ANSWERED:
                    raise
            # An earlier answer reached Discord but its reply was lost on the way back, so discord.py still thinks there was none.
            if interaction.type is discord.InteractionType.application_command and await loads_in_public(interaction):
                await make_room(interaction)
        await interaction.followup.send(view=view, ephemeral=True)
    except DISCORD_REST_ERRORS as error:
        log.info("Could not send someone a private notice: %s", error)
        return False
    return True


def listen_before_edit(interaction: discord.Interaction, view: discord.ui.LayoutView, message: Any = None) -> None:
    """Has `view` answer presses on the message that was pressed (or on `message`) before the edit that shows it, because people can press its buttons a moment before discord.py hears that the edit went through. Without it those presses get no answer. The view's custom_ids must be final."""
    message_id = getattr(getattr(interaction, "message", None), "id", None) or getattr(message, "id", None)
    if message_id is None or view.is_finished() or not view.is_dispatchable():
        return
    try:
        discord_shims.listen_on_message(interaction, view, message_id)
    except Exception:
        # The edit itself registers the view too, only a moment later.
        log.debug("Could not listen to a view before its edit", exc_info=True)


async def edit_shown(
    interaction: discord.Interaction, view: discord.ui.LayoutView, message: Any = None, **kwargs: Any
) -> None:
    """Edits the message a press was on through the press, or through `message` when the press was too late to answer (10062)."""
    extras = getattr(interaction, "extras", None)
    if message is None or not (extras is not None and extras.get("answered_too_late")):
        try:
            await interaction.edit_original_response(view=view, **kwargs)
            return
        except discord.NotFound as error:
            if error.code != 10062 or message is None:
                raise
            if extras is not None:
                extras["answered_too_late"] = True
            # The first try read each new file to its end.
            for file in kwargs.get("attachments", ()):
                if isinstance(file, discord.File):
                    file.reset()
    await message.edit(view=view, **kwargs)


class AuthorOnlyView(SteadyIds, discord.ui.LayoutView):
    """A LayoutView that only `author_id` can press, or anyone when it is None. Anyone else gets `denied_message` as a private reply. With `needs_manager` the author must also still have Manage Server on every press, so someone who loses it while the menu is open can't go on using it.

    When nobody uses it for `timeout` seconds its buttons and menus are greyed out, which needs a way to edit the message: whoever sends the view sets `message` or `interaction`, and a view that changes its message sets `interaction` to the press it did it through.
    """

    # The message the view is on.
    message: Any = None
    # The last command or press that showed the view, which is used before `message`: a private message can only be edited through one, and only for 15 minutes after it.
    interaction: discord.Interaction | None = None

    def __init__(
        self,
        *,
        author_id: int | None,
        denied_message: str = "Only the person who opened this can use it.",
        timeout: float | None = PANEL_TIMEOUT,
        needs_manager: bool = False,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.denied_message = denied_message
        self.needs_manager = needs_manager
        # Held by whatever changes the message and by the timeout, so the two take turns.
        self._update_lock = asyncio.Lock()

    async def on_timeout(self) -> None:
        async with self._update_lock:
            message, self.message = self.message, None
            interaction, self.interaction = self.interaction, None
            await self.grey_out(message, interaction)

    async def grey_out(self, message: Any, interaction: discord.Interaction | None) -> None:
        """Disables every button and menu but the links, takes the bright edge off the card, and shows that through `interaction`, or on `message` without one. Does nothing when there is neither, or nothing to disable."""
        if message is None and interaction is None:
            return
        able = [
            item
            for item in self.walk_children()
            if isinstance(item, (discord.ui.Button, *SELECT_TYPES))
            and not item.disabled
            and getattr(item, "style", None) != discord.ButtonStyle.link
        ]
        if not able:
            return
        for item in able:
            item.disabled = True
        for item in self.children:
            if isinstance(item, discord.ui.Container) and item.accent_colour is not None:
                item.accent_colour = NEUTRAL_COLOR
        try:
            if interaction is not None:
                await interaction.edit_original_response(view=self)
            else:
                await message.edit(view=self)
        except DISCORD_REST_ERRORS as error:
            log.debug("Could not grey out %s after its time ran out: %s", type(self).__name__, error)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is not None and interaction.user.id != self.author_id:
            await send_ephemeral(interaction, error_view(self.denied_message))
            return False
        if self.needs_manager:
            reason = manager_check_error(interaction)
            if reason:
                await send_ephemeral(interaction, error_view(reason))
                return False
        return True


class ConfirmPanel(AuthorOnlyView):
    """Asks before something that can't be taken back: what will happen, a button that does it, and Cancel. Subclasses do the work in `confirmed`, which answers the press itself.

    The first press is the answer. The panel goes on listening until that is done, so a second click, or Cancel right after the button, is let go without a word instead of being told that the menu has expired. The question's time running out does nothing any more by then.
    """

    # The title of the card that Cancel leaves.
    cancelled = "Cancelled"

    def __init__(
        self,
        title: str,
        description: str,
        *,
        author_id: int,
        confirm_label: str,
        confirm_style: discord.ButtonStyle = discord.ButtonStyle.danger,
        fields: Sequence[tuple[str, str]] | None = None,
        footer: str | None = None,
        color: discord.Colour | int = ERROR_COLOR,
        denied_message: str = "Only the person who opened this can use it.",
        needs_manager: bool = False,
    ) -> None:
        super().__init__(
            author_id=author_id, denied_message=denied_message, timeout=CONFIRM_TIMEOUT, needs_manager=needs_manager
        )
        self._answered = False
        buttons = discord.ui.ActionRow(
            make_button(confirm_label, confirm_style, self._confirm), make_button("Cancel", callback=self._cancel)
        )
        self.add_item(
            create_v2_container(title, description, fields=fields, footer=footer, color=color, action_rows=[buttons])
        )

    def refusal(self, interaction: discord.Interaction) -> str | None:
        """Why it can't be done right now, which is told privately and leaves the question open, or None to go ahead. It runs in the same step as the press, so what `confirmed` needs can be claimed here."""
        return None

    async def confirmed(self, interaction: discord.Interaction) -> None:
        raise NotImplementedError

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if self._answered:
            await acknowledge(interaction, "a press on a question that was answered")
            return
        reason = self.refusal(interaction)
        if reason is not None:
            await send_ephemeral(interaction, error_view(reason))
            return
        self._answered = True
        try:
            await self.confirmed(interaction)
        finally:
            if self._answered:
                self.stop()

    async def _took_press(self, interaction: discord.Interaction) -> bool:
        """For a `confirmed` that writes something the person must hear about: defers, and returns whether Discord took it. When it didn't, they see that the press failed and couldn't be shown a result, so nothing may be written: the question is open again and its buttons go on working."""
        try:
            await acknowledge(interaction, "a press on a question")
        except DISCORD_REST_ERRORS as error:
            log.warning("Discord refused the answer to a press on %s: %r", type(self).__name__, error)
        else:
            if not interaction.extras.get("answered_too_late"):
                return True
        self._answered = False
        await send_ephemeral(
            interaction, error_view("Discord didn't accept that. Nothing was changed. Press the button again.")
        )
        return False

    async def _cancel(self, interaction: discord.Interaction) -> None:
        if self._answered:
            await acknowledge(interaction, "a press on a question that was answered")
            return
        self._answered = True
        try:
            await interaction.response.edit_message(
                view=create_v2_view(self.cancelled, "Nothing was changed.", color=NEUTRAL_COLOR)
            )
        except DISCORD_REST_ERRORS as error:
            if getattr(error, "code", None) != ALREADY_ANSWERED:
                # The question is still on the screen, so its buttons go on working.
                self._answered = False
                log.warning("Discord refused the Cancel of %s: %s", type(self).__name__, error)
                await send_ephemeral(
                    interaction, error_view("Discord didn't accept that. Nothing was changed. Press Cancel again.")
                )
        finally:
            if self._answered:
                self.stop()

    async def on_timeout(self) -> None:
        if not self._answered:
            await super().on_timeout()


class TimedModal(discord.ui.Modal):
    """A form that is forgotten after a while. Discord doesn't say when someone closes one without sending it, and discord.py keeps a form with no timeout, with everything it holds on to, until the bot restarts. A title longer than Discord takes is cut."""

    def __init__(self, title: str | None = None, *, timeout: float = PANEL_TIMEOUT) -> None:
        super().__init__(title=(title or self.title)[:45], timeout=timeout)


class ManagerModal(TimedModal):
    """A form that changes a server's settings. It can stay open long after the button that opened it was pressed, so Manage Server is checked again when it is sent. Subclasses save in `handle_submit`, which runs after the form was answered, because the database can take longer than the 3 seconds Discord gives."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        reason = manager_check_error(interaction)
        if reason:
            await send_ephemeral(interaction, error_view(reason))
        return reason is None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, f"the form {self.title!r}")
        await self.handle_submit(interaction)

    async def handle_submit(self, interaction: discord.Interaction) -> None:
        raise NotImplementedError


def tab_rows(tabs: dict[str, str], current: str, switch_to: Callable[[str], Callback]) -> list[discord.ui.ActionRow]:
    """Builds rows of tab buttons from {key: label}, five to a row as Discord allows. The current tab is highlighted and disabled, and `switch_to(key)` supplies each button's callback."""
    buttons = [
        make_button(
            label,
            discord.ButtonStyle.primary if key == current else discord.ButtonStyle.secondary,
            switch_to(key),
            disabled=key == current,
        )
        for key, label in tabs.items()
    ]
    return control_rows(buttons)


def control_rows(items: Iterable[discord.ui.Item]) -> list[discord.ui.ActionRow]:
    """Puts buttons and selects into rows in the order given: up to five buttons to a row, and each select in a row of its own, as Discord asks."""
    rows: list[discord.ui.ActionRow] = []
    row: list[discord.ui.Item] = []
    for item in items:
        alone = isinstance(item, SELECT_TYPES)
        if row and (alone or len(row) == 5):
            rows.append(discord.ui.ActionRow(*row))
            row = []
        if alone:
            rows.append(discord.ui.ActionRow(item))
        else:
            row.append(item)
    if row:
        rows.append(discord.ui.ActionRow(*row))
    return rows


def pagination_row(
    page: int,
    max_pages: int,
    on_previous: Callback,
    on_next: Callback,
    *,
    previous_label: str = "Previous",
    next_label: str = "Next",
    loop: bool = False,
) -> discord.ui.ActionRow:
    """The row that turns the pages of a list: Previous, which page this is, and Next. `page` counts from 0. The buttons stop at the first and last page unless the list goes round (`loop`)."""
    counter = make_button(f"{page + 1}/{max_pages}", disabled=True)
    # Its label changes on every page, so the ID can't be made from it.
    counter.custom_id = "page_counter"
    return discord.ui.ActionRow(
        make_button(previous_label, callback=on_previous, disabled=not loop and page <= 0),
        counter,
        make_button(next_label, callback=on_next, disabled=not loop and page >= max_pages - 1),
    )


def channel_family(
    guild: discord.Guild,
    channel_or_id: discord.abc.GuildChannel | discord.Thread | int,
    thread_parent_map: dict[int, int] | None = None,
) -> tuple[int, set[int]]:
    """Returns (effective channel id, related ids) for a channel or an id.

    For a thread the effective id is its parent channel. The related ids are the channel, its parent and the category, which is what the watch and ignore lists are matched against. `thread_parent_map` gives the parents of threads the guild cache doesn't hold, which `/analyze_chat` learns from message history.
    """
    if isinstance(channel_or_id, int):
        channel_id = channel_or_id
        channel = guild.get_channel_or_thread(channel_id)
    else:
        channel = channel_or_id
        channel_id = channel.id

    parent_id: int | None = None
    category_id: int | None = None
    effective_id = channel_id

    if isinstance(channel, discord.Thread):
        parent_id = channel.parent_id
    elif channel is not None:
        category_id = getattr(channel, "category_id", None)
    elif thread_parent_map:
        parent_id = thread_parent_map.get(channel_id)

    if parent_id:
        effective_id = parent_id
        parent = guild.get_channel(parent_id)
        category_id = getattr(parent, "category_id", None)

    return effective_id, {channel_id, effective_id, parent_id, category_id} - {None}


def check_channel_with_config(
    guild: discord.Guild,
    channel_or_id: discord.abc.GuildChannel | discord.Thread | int,
    watched_ids: set[int],
    ignored_ids: set[int],
    thread_parent_map: dict[int, int] | None = None,
) -> tuple[bool, int]:
    """Returns (is it tracked, the effective channel id the counts are stored under).

    Nothing is tracked while the watch list is empty. Channel id 1 in the watch list stands for the whole server, and only then does the ignore list leave channels out: with picked channels it isn't shown on any page, so what is still on it changes nothing.
    """
    effective_id, related = channel_family(guild, channel_or_id, thread_parent_map)
    return family_tracked(related, watched_ids, ignored_ids), effective_id


def family_tracked(related: set[int], watched_ids: set[int], ignored_ids: set[int]) -> bool:
    """Whether the watch and ignore lists count a channel, by the related ids `channel_family` gives for it (the rules are `check_channel_with_config`'s)."""
    if 1 in watched_ids:
        return not related & ignored_ids
    return bool(related & watched_ids)


def place_of(
    guild: discord.Guild,
    channel_or_id: discord.abc.GuildChannel | discord.Thread | int,
    watched_ids: set[int],
    ignored_ids: set[int],
    thread_parent_map: dict[int, int] | None = None,
) -> Place:
    """Where a message was sent, for the counting rules (`rules.Place`): the channel its counts go under, the ids a rule can name (channel, parent, category), the kind of channel, whether the server's channel rules count there, and whether tracking is on at all."""
    effective_id, related = channel_family(guild, channel_or_id, thread_parent_map)
    tracked = family_tracked(related, watched_ids, ignored_ids)
    channel = guild.get_channel_or_thread(channel_or_id) if isinstance(channel_or_id, int) else channel_or_id
    raw_id = channel_or_id if isinstance(channel_or_id, int) else channel_or_id.id
    if isinstance(channel, discord.Thread):
        # discord.py's ForumChannel stands for media channels too. Discord doesn't mark a post as one, so without its parent it counts as a thread.
        kind = "forum_post" if isinstance(channel.parent, discord.ForumChannel) else "thread"
    elif isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        kind = "voice"
    elif channel is None and raw_id != effective_id:
        # A thread the cache doesn't hold, known only from its parent.
        parent = guild.get_channel(effective_id)
        kind = "forum_post" if isinstance(parent, discord.ForumChannel) else "thread"
    else:
        kind = "text"
    return Place(effective_id, frozenset(related), kind, tracked, bool(watched_ids))


# Channels Discord was asked about, each as (when to ask again, the channel or None), and one lock per channel being asked about, so a burst in one thread asks once.
looked_up: OrderedDict[int, tuple[float, Any]] = OrderedDict()
_lookups: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
MAX_LOOKED_UP = 500
LOOKED_UP_SECONDS = 60.0
LOOKUP_WAIT = 10.0


async def find_channel(message: discord.Message) -> bool:
    """Makes sure a server message carries its real channel, for the rules that go by a thread's parent, its category or the kind of channel. discord.py gives a message from a thread it doesn't hold (one that was archived, or that opened during a reconnect) a stand-in with nothing but the ID, so the thread is looked up and put on the message, where a later edit or delete finds it too.

    Returns False when Discord doesn't say what the channel is; leave the message out then, because nothing tells whether the server's rules allow it. That answer is kept for LOOKED_UP_SECONDS too.
    """
    if not isinstance(message.channel, discord.PartialMessageable):
        return True
    channel_id = message.channel.id
    lock = _lookups.get(channel_id)
    if lock is None:
        lock = _lookups[channel_id] = asyncio.Lock()
    async with lock:
        channel = message.guild.get_channel_or_thread(channel_id)
        if channel is None:
            ask_again, channel = looked_up.get(channel_id, (0.0, None))
            if time.monotonic() >= ask_again:
                channel = None
                try:
                    async with asyncio.timeout(LOOKUP_WAIT):
                        channel = await message.guild.fetch_channel(channel_id)
                except (*DISCORD_REST_ERRORS, discord.InvalidData) as error:
                    log.info(
                        "Channel %s couldn't be looked up, so its messages are left out for a minute: %s",
                        channel_id,
                        error,
                    )
                looked_up[channel_id] = (time.monotonic() + LOOKED_UP_SECONDS, channel)
                looked_up.move_to_end(channel_id)
                while len(looked_up) > MAX_LOOKED_UP:
                    looked_up.popitem(last=False)
    if channel is None:
        return False
    message.channel = channel
    return True


# What Discord posts under a member's name though they didn't send it: a poll's results, and the message a thread was started from. discord.py doesn't call these system messages.
POSTED_FOR_MEMBERS = frozenset({discord.MessageType.poll_result, discord.MessageType.thread_starter_message})


def posted_by_discord(message: discord.Message) -> bool:
    """Whether Discord posted the message itself (a join, a pin, a boost, a poll's results), so it is nobody's to count."""
    return message.is_system() or getattr(message, "type", None) in POSTED_FOR_MEMBERS


def author_of(user: discord.Member | discord.User | discord.abc.User, webhook: bool = False) -> Author:
    """Who sent a message, for the counting rules: their id, role ids (none outside the member cache) and whether they are a bot or a webhook."""
    roles = getattr(user, "roles", None) or ()
    return Author(user.id, frozenset(role.id for role in roles), bool(getattr(user, "bot", False)), webhook)


async def rules_in_time(bot: Any, guild_id: int) -> ServerRules:
    """The server's rules, for a command that needs them before its first answer. Raises TimeoutError when the database takes longer than RULES_WAIT, while Discord still takes an answer that says so."""
    return await asyncio.wait_for(bot.db.get_rules(guild_id), RULES_WAIT)


def public_places(interaction: discord.Interaction, settings: GuildRules) -> str:
    """The server's command channels, as mentions, when it picked some and this channel isn't one of them (or a thread or channel inside one), so nothing public may be posted here for this person. Otherwise "", also for members who can manage the server (`manager_check_error`), who are never confined."""
    if not settings.command_channels or not manager_check_error(interaction):
        return ""
    if interaction.channel is not None:
        _, related = channel_family(interaction.guild, interaction.channel)
        if related & settings.command_channels:
            return ""
    places = ", ".join(f"<#{channel_id}>" for channel_id in sorted(settings.command_channels)[:5])
    more = len(settings.command_channels) - 5
    return f"{places} and {more} more" if more > 0 else places


async def reply_privately(
    bot: Any, interaction: discord.Interaction, private: bool | None = None, rules: ServerRules | None = None
) -> tuple[bool, str]:
    """Decides whether a lookup answers only the person who asked, and returns (private, why) where `why` is a line to show when it was made private for them.

    The person's own choice wins, then the server's `private_replies` setting. Where the server's command channels don't allow a public answer (`public_places`), it is always private and `why` points to them. A caller that has the server's `rules` already passes them. When they can't be read in time, the person's choice or a public answer is used, so a database outage never stops a lookup.
    """
    if interaction.guild is None:
        return bool(private), ""
    try:
        settings = (rules or await rules_in_time(bot, interaction.guild.id)).settings
    except Exception:
        return bool(private), ""
    places = public_places(interaction, settings)
    if places:
        return True, f"Answered privately: this server keeps WordCounter's public answers in {places}."
    return (settings.private_replies if private is None else private), ""


async def explain_private(interaction: discord.Interaction, why: str) -> None:
    """Sends `why` (from reply_privately) as a short private line after an answer whose own layout has no room for it, so the person knows why only they can see it. Nothing is sent when there is no reason."""
    if not why:
        return
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(f"-# {why}"))
    view.stop()
    await send_ephemeral(interaction, view)


def is_hidden(channel: Any) -> bool:
    """Whether WordCounter can't see this channel, or the channel a thread is in, so its name here is one Discord made up."""
    is_obfuscated = discord_shims.is_obfuscated_channel
    return is_obfuscated(channel) or is_obfuscated(getattr(channel, "parent", None))


def member_can_see(member: Any, channel: Any) -> bool:
    """Whether Discord shows `channel` to this server member, for anything that would tell them its name or what is in it. A role can be given in place of a member: the server's @everyone role says what everybody sees.

    False wherever WordCounter can't tell: someone or somewhere outside the server, a channel Discord hides from WordCounter (from the owner and administrators too), or a thread whose channel isn't in memory. A private thread is seen by who manages threads and by the people WordCounter knows are in it.
    """
    guild = getattr(member, "guild", None)
    if channel is None or guild is None or channel.guild.id != guild.id or is_hidden(channel):
        return False
    try:
        have = channel.permissions_for(member)
    except discord.ClientException:
        return False
    if not have.view_channel:
        return False
    if not isinstance(channel, discord.Thread) or not channel.is_private() or have.manage_threads:
        return True
    return any(inside.id == member.id for inside in channel.members)


def own_permissions(channel: Any, me: discord.Member | None) -> discord.Permissions:
    """What WordCounter (`me`, the server's `guild.me`) may do in `channel`: nothing where it can't tell, which is a channel Discord hides from it, a thread whose channel isn't in memory, and a server whose member list doesn't hold it yet."""
    if channel is None or me is None or is_hidden(channel):
        return discord.Permissions.none()
    try:
        have = channel.permissions_for(me)
    except discord.ClientException:
        return discord.Permissions.none()
    # discord.py leaves the other permissions of a channel nobody lets it see as they are.
    return have if have.view_channel else discord.Permissions.none()


def can_post_in(channel: Any, me: discord.Member | None) -> bool:
    """Whether WordCounter can send a message in `channel`: never in a category or a forum, and in a locked thread only as someone who manages threads. An archived thread opens again when a message is sent in it."""
    if not hasattr(channel, "send"):
        return False
    have = own_permissions(channel, me)
    if isinstance(channel, discord.Thread):
        return have.send_messages_in_threads and (have.manage_threads or not channel.locked)
    return have.send_messages


# What follows a category's name where a channel could stand as well.
CATEGORY_MARK = " (category)"


def channel_name(guild: discord.Guild, channel_id: int, viewer: Any = None) -> str:
    """A channel's or category's name for a menu option or a web page, where a mention can't be used. One that `viewer` or WordCounter can't see, or that is gone, is told by its ID. With no viewer it is named only when everyone in the server sees it."""
    channel = guild.get_channel(channel_id)
    if channel is None:
        return f"Deleted channel {channel_id}"
    is_category = isinstance(channel, discord.CategoryChannel)
    if not member_can_see(viewer or guild.default_role, channel):
        return f"Hidden {'category' if is_category else 'channel'} {channel_id}"
    return f"{channel.name}{CATEGORY_MARK}" if is_category else f"#{channel.name}"


def channel_option_label(guild: discord.Guild, channel_id: int, viewer: Any = None) -> str:
    """`channel_name` within the 100 characters Discord takes in a menu option. A long name is cut, never the words that say it's a category."""
    name = channel_name(guild, channel_id, viewer)
    if len(name) <= 100:
        return name
    mark = CATEGORY_MARK if name.endswith(CATEGORY_MARK) else ""
    return clip_text(name.removesuffix(mark), 100 - len(mark)) + mark


def format_channel_or_category(guild: discord.Guild, target_id: int, viewer: Any = None) -> str:
    """A channel or category in text: a mention for a channel, which Discord hides by itself, and the name for a category, or its ID when `viewer` or WordCounter can't see it. With no viewer a category is named only when everyone in the server sees it."""
    if target_id == 1:
        return "**Entire server**"
    channel = guild.get_channel(target_id)
    if isinstance(channel, discord.CategoryChannel):
        if not member_can_see(viewer or guild.default_role, channel):
            return f"**Hidden category** ({target_id})"
        return f"**{safe_name(channel.name)}**{CATEGORY_MARK}"
    return channel.mention if channel is not None else f"<#{target_id}>"
