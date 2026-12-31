"""The /help guide, the /ad poster and the welcome message sent when the bot joins a server.

All three are Components v2 with a pixel-art banner from `assets/` attached as a file. The guide's text lives in `HELP_PAGES` and is shown with the shared paginator, with a menu of its pages and the link buttons on every page. Command names in the guide and the welcome are mentions that open the command (`read_mentions`). In a server WordCounter is in, /ad's card is a message WordCounter posts in the channel itself, for anyone who could post it there; elsewhere it is the user's own reply. In a server WordCounter is in, both commands read its rules (kept in memory) for where public answers may go: /help is private wherever a lookup would be, and /ad isn't posted outside the command channels.
"""

from __future__ import annotations
import asyncio
import logging
import re
import time
from collections.abc import Iterable
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands, tasks
from cogs.utils import background, cards, discord_shims, resilience
from cogs.utils.components import (
    ATTACH_FILES_NEEDED,
    BRAND_COLOR,
    SUCCESS_COLOR,
    can_attach,
    create_v2_container,
    create_v2_view,
    error_view,
    is_member_timed_out,
    explain_private,
    make_button,
    public_places,
    reply_privately,
    rules_in_time,
    send_ephemeral,
)
from cogs.utils.config import BOTZILLA_URL, PRIVACY_URL, SITE_URL, SUPPORT_EMAIL, SUPPORT_URL, TERMS_URL, invite_url
from cogs.utils.jar import ACTIVE_DAY_MESSAGES, CLEAN_DAY_CREDIT, REPEAT_BONUS_EVERY, SPAM_NOTE, credit_for
from cogs.utils.resilience import DISCORD_REST_ERRORS, describe
from cogs.utils.stored_data import Kind
from cogs.utils.swear_filter import MAX_FINED_PER_MESSAGE
from paginator import ButtonPaginator

log = logging.getLogger(__name__)
clock = time.monotonic

ASSETS = Path(__file__).resolve().parent.parent / "assets"
GAME_URL = f"{BOTZILLA_URL}/game"
NO_PINGS = discord.AllowedMentions.none()
# The welcome is Components v2 with a picture, which shows without Embed Links.
WELCOME_NEEDS = ("view_channel", "send_messages", "attach_files")
# Seconds in which a server that removes WordCounter and adds it again gets no second welcome.
WELCOME_COOLDOWN = 600
# Seconds between two /ad posts in one channel, the same in Botzilla's /ad, so nobody can flood a channel with WordCounter's posts.
AD_COOLDOWN = 60
AD_DETAILS = (
    "Posts a card about WordCounter for anyone to see: a pixel-art poster of WordCounter over Earth with signs for what it counts, a short pitch, a line on each part of it, and Add to server, Support server and Website buttons. Anyone can post it, to show a friend or a server what WordCounter does. "
    "In a server WordCounter is in, WordCounter posts the card in the channel itself, without the \"used /ad\" line, and tells only you that it's up. You need Send Messages (Send Messages in Threads in a thread) and Attach Files in that channel yourself, so nobody can use it to post where they couldn't, and a timed-out member can't use it. "
    "In a DM, a group DM or a server that only has your user-installed WordCounter, it can't post on its own, so the card is your reply to the command and Discord shows who posted it. "
    "Where the server keeps public answers in its command channels (/settings > Replies & Display), only members with Manage Server can post it anywhere else. "
    "It can be posted once a minute in each channel and three times in five minutes by one person, and a try that's refused or doesn't go out doesn't count. Nobody is pinged."
)
# Each channel's /ad turn (the person's own when Discord doesn't say which channel). It is taken by hand once every check has passed (a cooldown decorator runs before them), so a refused or failed try doesn't use up the channel's minute; reading the mapping drops every channel whose minute is over, so it only holds channels used in the last minute.
AD_COOLDOWNS = commands.CooldownMapping.from_cooldown(
    1, AD_COOLDOWN, lambda interaction: interaction.channel_id or interaction.user.id
)
# How many cards one person can have posted in how many seconds, so nobody can go through a server's channels with them. AD_POSTS holds when each person's last ones were, by Discord's time of the command, and nobody whose last one is older than that.
AD_PER_PERSON = app_commands.Cooldown(3, 300)
AD_POSTS: dict[int, list[float]] = {}

# (file in assets/, filename it is attached under, alt text).
Picture = tuple[str, str, str]
HELP_BANNER: Picture = (
    "help.png",
    "wordcounter_help.png",
    "WordCounter, an orange flip counter showing 02, floating above Earth beside its name",
)
WELCOME_BANNER: Picture = (
    "welcome.png",
    "wordcounter_welcome.png",
    "WordCounter floating above Earth beside its name, thanking the server for adding it",
)
AD_POSTER: Picture = (
    "advertisement.png",
    "wordcounter_ad.png",
    "WordCounter floating above Earth beside its name and the words Who talks the most, with chat bubbles rising toward it, above signs for words, emojis, files, keywords, ranks, history, swears and stats",
)

ABOUT_TEXT = "WordCounter counts words, messages, attachments, emojis and the keywords you choose, for every member and channel, and, if you turn it on, the time members spend in voice channels. It keeps a monthly history, can count messages sent before it joined, and can run a swear jar."
BOTZILLA_TEXT = (
    "### Meet Specimen 01\n"
    "WordCounter comes from the same lab as **Botzilla**, one bot for your whole server: moderation and AutoMod, welcome cards, levels, an economy, pixel-art pets and games with friends."
)
GAME_TEXT = "**Botzilla: Specimen 01** is a free pixel adventure about how Botzilla began, on a research station in orbit. WordCounter is in it too, as the station's archivist. Play in your browser, on Discord or on Android."
AD_PITCH = "See who talks the most in your server. WordCounter counts words, messages, attachments, emojis and your own keywords for every member and channel, and turns them into leaderboards."
AD_FEATURES = (
    "### What it does\n"
    "- **Any number:** `/count` looks up words, messages, emojis or a keyword, for a channel, a member or everyone, over any dates.\n"
    "- **Leaderboards:** `/leaderboard` ranks words, messages, attachments, emojis, voice time, overall activity, keywords and swears, for the whole server or one channel.\n"
    "- **Member stats:** `/stats user` shows anyone's totals, month by month and channel by channel.\n"
    "- **Keywords:** count an inside joke or a catchphrase and see who says it most.\n"
    "- **Voice time:** see how long everyone spends in voice channels, if the server turns it on.\n"
    "- **Past messages:** `/analyze_chat` counts what was said before WordCounter joined.\n"
    "- **Swear jar:** every swear costs, debt is paid back with clean streaks, and the server can save up for a goal.\n"
    "- **Server banner:** `/banner` keeps the server's banner showing its top members.\n"
    "- **Website:** see your stats in every server you share with WordCounter. For servers you manage, there are analytics charts and every setting."
)

# (page title, description, [(field name, field text)]). Each page becomes one container after the welcome page. A field about a command starts with the command and its options in their order, `<required>` or `[optional]`, and the ones about a page of /settings have that page's name.
HELP_PAGES: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "Stats and leaderboards",
        "Any number WordCounter keeps, for the whole server, a channel or a member. Turn `private` on in any of these commands to see the answer alone.",
        [
            (
                "/count <what> [channel] [member] [timeframe] [from] [to] [show] [scope] [private]",
                "One lookup for anything: words, messages, attachments, emojis, voice time or a keyword, in a channel, a category or the whole server, for one member or everyone, today, the last 7 or 30 days, this or last month, this year, all time or your own dates (`from` and `to`). For example `/count what:bruh channel:#general`. Buttons on the answer switch to this channel or the whole server, and menus change the time frame or show the top members or channels, as `show` does. Global numbers only show when you ask for them with `scope`.",
            ),
            (
                "/leaderboard [channel] [metric] [timeframe] [private]",
                "Rankings for words, messages, attachments, emojis, voice time, overall (a point per message and per minute in voice), keywords and swears. Pick a channel or a whole category, and a time frame like the last 7 days. A single channel also shows its month-by-month history.",
            ),
            (
                "/stats user [user] [private]",
                "Your totals, or a member's, with a month-by-month and channel-by-channel breakdown.",
            ),
            (
                "/keyword list [private]",
                "The keywords this server tracks, and what is special about how each one is counted.",
            ),
            (
                "Right-click menus",
                "Right-click a message, then Apps > Message Stats for what it counts for, or Track a Word to start counting a word in it (needs Manage Server).\n"
                "Right-click a member, then Apps > User Stats or Keyword Counts.",
            ),
        ],
    ),
    (
        "Settings: what's counted",
        "`/settings` controls what gets counted, and these are its first pages. You need the Manage Server permission.",
        [
            (
                "Channels & Categories",
                "Whole server mode counts every channel but the ones you add to the ignore list. Specific channels mode counts only the ones you pick. Tracking or ignoring a category applies to every channel inside it.",
            ),
            (
                "Keywords",
                "Words or phrases to count separately, like an inside joke or a catchphrase. Pick one to set its own rule: whole word, inside other words or a pattern, exact case, once per message, which channels (even ones nothing else is counted in), whose messages, and a milestone post, a reply or a reaction when it's said.",
            ),
            (
                "What's Counted",
                "Turn words, messages, files, stickers, links, emojis and keywords on or off one by one.",
            ),
            ("How Words Are Counted", "Skip links, mentions, custom emojis, code or short words."),
            (
                "Who & Where",
                "Count threads, forum posts, voice channel chats, bots and webhooks or not, follow edits and deletes, ignore roles or members, and skip messages that start with another bot's command prefix.",
            ),
        ],
    ),
    (
        "Settings: voice, replies and tools",
        "The other pages of `/settings`, and the server banner. You need the Manage Server permission.",
        [
            (
                "Voice Time",
                "Count how long members spend in voice and stage channels (off until you turn it on; only the time, never audio), and choose whether muted, deafened or lone members count. The AFK channel, bots and anything the server doesn't count are left out.",
            ),
            (
                "Replies & Display",
                "Answer lookups privately, keep public answers in command channels, pick the default time frame and your time zone, show members who left, and choose whether this server shares its totals with the global numbers and offers a Global button.",
            ),
            ("Quick Setups", "Keyword tracker, Full analytics or Silent tracking sets several of these in one press."),
            (
                "Data & Reset Tools",
                "Reset all counts for a member, a channel or both, re-analyze a member from scratch, or reset the whole server: its stats and settings, its swear jar, or both.",
            ),
            (
                "/banner",
                "Keep the server's Discord banner showing its top members and totals, updated by itself, with a preview. Discord shows banners from Server Boost Level 2, and both you and WordCounter need Manage Server.",
            ),
        ],
    ),
    (
        "Counting past messages",
        "`/analyze_chat` adds messages that weren't counted live. You need the Manage Server permission.",
        [
            (
                "/analyze_chat single_user <target>",
                "Counts one member's past messages using Discord's message search. Usually a few minutes.",
            ),
            (
                "/analyze_chat whole_server",
                "Reads every tracked channel and thread once and counts past messages for every member who hasn't been analyzed yet. Progress is saved as it goes, so a restart picks up where it left off.",
            ),
            (
                "Nothing counted twice",
                "Messages sent while tracking was on are already counted, so only older messages, any gaps when tracking was off, and the older messages of channels you added later are added. Each member is analyzed once.",
            ),
            (
                "Set keywords first",
                "Keywords only count in old messages if they're set in `/settings` before you run an analysis.",
            ),
        ],
    ),
    (
        "Swear jar",
        "Every swear costs. Debt is only paid back by not swearing. It's off until someone with Manage Server turns it on in `/swearjar settings`.",
        [
            (
                "How fines work",
                f"Swears are fined by tier: mild, explicit, and slurs or words your server adds. A message is fined for at most {MAX_FINED_PER_MESSAGE} swears. WordCounter reacts with 🫙, or deletes the message in delete mode.",
            ),
            (
                "Paying it off",
                f"Only clean streaks pay debt back. Every clean active day ({ACTIVE_DAY_MESSAGES} or more messages, no swears) pays back {CLEAN_DAY_CREDIT} unit, but {credit_for(7)} units on day 7 of a streak, {credit_for(30)} units on day 30 and {credit_for(60)} units every {REPEAT_BONUS_EVERY} days after that. Members who never swear build up a wallet instead.",
            ),
            ("Spamming", SPAM_NOTE),
            ("/swearjar wallet [member]", "A member's wallet or debt, clean streak and swears."),
            ("/swearjar top", "Who swears most, owes most, saved most and has the longest clean streak."),
            ("/swearjar goal", "What the jar is saving up for, like a movie night."),
            (
                "/swearjar settings",
                "Turn it on, pick money or tokens, set prices, edit the word list, choose channels, roles and a goal. Needs Manage Server.",
            ),
            (
                "/analyze_chat swears",
                "Adds past swears to the Swears leaderboard. They aren't fined. Needs Manage Server.",
            ),
            ("Right-click menu", "Right-click a message, then Apps > Swear Jar to see its fine."),
        ],
    ),
    (
        "About WordCounter",
        "Everything is grouped by month and channel, for live tracking and past messages alike.",
        [
            ("/ad", "Post a card about WordCounter with invite links."),
            (
                "Website",
                f"See your stats in every server you share with WordCounter: {SITE_URL}\n"
                "For servers where you have Manage Server, it also has the analytics charts, the leaderboards, a count lookup that works like `/count`, every setting, the swear jar and the server banner.",
            ),
            (
                "Your data",
                f"WordCounter stores counts, not message text. [Privacy Policy]({PRIVACY_URL}) · [Terms]({TERMS_URL})",
            ),
            (
                "/kept_data",
                "See, privately, what WordCounter keeps about you even after a deletion request: a server's choice not to count you, which its managers can undo in `/settings`, and a count of past swears that leaves you out until it ends.",
            ),
            (
                "From the same lab",
                f"WordCounter is Specimen 02. Specimen 01 is [Botzilla]({BOTZILLA_URL}), and its free game [Botzilla: Specimen 01]({GAME_URL}) has WordCounter in it as the station's archivist.",
            ),
        ],
    ),
]


_BANNER_BYTES: dict[str, bytes] = {}


def _load_banner_bytes(name: str) -> bytes:
    cached = _BANNER_BYTES.get(name)
    if cached is not None:
        return cached
    data = (ASSETS / name).read_bytes()
    _BANNER_BYTES[name] = data
    return data


def preload_banners() -> None:
    """Loads help, welcome and advertisement banner bytes into memory at startup."""
    for name, _, _ in (HELP_BANNER, WELCOME_BANNER, AD_POSTER):
        _load_banner_bytes(name)


def ad_refusal(interaction: discord.Interaction) -> tuple[str, str] | None:
    """Why /ad can't post its card in this server channel, as (title, text), or None when it can.

    WordCounter posts the card itself, so the invoker must be able to post it there too (Send Messages, or Send Messages in Threads in a thread, and Attach Files for the poster): a timed-out or read-only member can't use /ad to get past the channel's lock. Then WordCounter needs View Channel and the same send permission. Both are read from the permissions Discord sends with the interaction, channel overrides included.
    """
    in_thread = isinstance(interaction.channel, discord.Thread)
    send_attr, send_label = (
        ("send_messages_in_threads", "Send Messages in Threads") if in_thread else ("send_messages", "Send Messages")
    )
    if is_member_timed_out(interaction.user):
        return "Can't post the card here", "You're timed out, so you can't post the card."
    member = interaction.permissions
    if not getattr(member, "administrator", False):
        lacking = [
            label
            for attr, label in ((send_attr, send_label), ("attach_files", "Attach Files"))
            if not getattr(member, attr, False)
        ]
        if lacking:
            return "Can't post the card here", f"You need **{' and '.join(lacking)}** in this channel to post the card."
    bot = interaction.app_permissions
    missing = [
        label
        for attr, label in (("view_channel", "View Channel"), (send_attr, send_label))
        if not getattr(bot, attr, False)
    ]
    if missing:
        return "Missing permission", f"WordCounter needs **{' and '.join(missing)}** in this channel to post the card."
    return None


class AdTurn:
    """A channel's /ad turn and one of the person's cards, taken by `take_ad_turn`."""

    def __init__(self, bucket: app_commands.Cooldown, user_id: int, at: float) -> None:
        self.bucket, self.user_id, self.at = bucket, user_id, at
        # The start of the minute this turn opened; the next turn taken in the channel opens a new one.
        self.window = discord_shims.window_start(bucket)

    def give_back(self) -> None:
        """Takes the card off the person's count when it didn't go out, and frees the channel's turn, unless a later post has taken a turn since (this try failed after its minute was over), whose minute stands."""
        if discord_shims.window_start(self.bucket) == self.window:
            self.bucket.reset()
        posts = AD_POSTS.get(self.user_id, [])
        if self.at in posts:
            posts.remove(self.at)
        if not posts:
            AD_POSTS.pop(self.user_id, None)


def take_ad_turn(interaction: discord.Interaction) -> AdTurn:
    """Takes this channel's /ad turn and one of the person's cards, to `give_back()` when the card doesn't go out.

    Raises CommandOnCooldown, which Errors.py answers like any command's cooldown, while the channel's minute isn't over or the person has had as many posted as AD_PER_PERSON allows, and then takes neither. Timed by when Discord made the interaction, as discord.py's cooldown decorator is.
    """
    now, user_id = interaction.created_at.timestamp(), interaction.user.id
    for person, posts in list(AD_POSTS.items()):
        recent = [at for at in posts if now - at < AD_PER_PERSON.per]
        if recent:
            AD_POSTS[person] = recent
        else:
            del AD_POSTS[person]
    mine = AD_POSTS.get(user_id, [])
    if len(mine) >= AD_PER_PERSON.rate:
        raise app_commands.CommandOnCooldown(AD_PER_PERSON, min(mine) + AD_PER_PERSON.per - now)
    bucket = AD_COOLDOWNS.get_bucket(interaction, now)
    retry_after = bucket.update_rate_limit(now)
    if retry_after:
        raise app_commands.CommandOnCooldown(bucket, retry_after)
    AD_POSTS[user_id] = [*mine, now]
    return AdTurn(bucket, user_id, now)


def picture_file(picture: Picture) -> discord.File:
    """Builds a new discord.File from cached banner bytes. Make one for each message, because a File is used up once it has been sent."""
    name, filename, _ = picture
    return cards.picture_file(_load_banner_bytes(name), filename)


def gallery(picture: Picture) -> discord.ui.MediaGallery:
    """A media gallery showing the banner attached to the same message, found by its filename."""
    _, filename, description = picture
    return cards.gallery(filename, description)


def link_buttons(
    bot: commands.Bot, invite_label: str = "Add to server", support_label: str = "Support server"
) -> list[discord.ui.Button]:
    client_id = bot.user.id if bot.user else None
    return [
        make_button(invite_label, url=invite_url(client_id)),
        make_button(support_label, url=SUPPORT_URL),
        make_button("Website", url=SITE_URL),
    ]


def mentions_of(fetched: Iterable[app_commands.AppCommand]) -> dict[str, str]:
    """The mention people can press of each slash command Discord lists, by the command's full name. A group itself can't be run, so only the commands in it have one."""
    mentions = {}
    waiting: list[app_commands.AppCommand | app_commands.AppCommandGroup] = [
        command for command in fetched if command.type is discord.AppCommandType.chat_input
    ]
    while waiting:
        command = waiting.pop()
        inside = [option for option in command.options if isinstance(option, app_commands.AppCommandGroup)]
        if not inside:
            mentions[getattr(command, "qualified_name", command.name)] = command.mention
        waiting.extend(inside)
    return mentions


def clickable(text: str, mentions: dict[str, str]) -> str:
    """The text with every `/command` in it as its mention. One that has none, and one written with options, stay as they are."""
    return re.sub(r"`/([^`]+)`", lambda quoted: mentions.get(quoted[1], quoted[0]), text)


def clickable_heading(heading: str, mentions: dict[str, str]) -> str:
    """The heading of a command's part, `/command <option>`, with the command as its mention."""
    names = [name for name in mentions if f"{heading} ".startswith(f"/{name} ")]
    if not names:
        return heading
    name = max(names, key=len)
    return mentions[name] + heading[len(name) + 1 :]


def welcome_page(mentions: dict[str, str]) -> discord.ui.Container:
    pages = "\n".join(f"{number}. **{title}**" for number, (title, _, _) in enumerate(HELP_PAGES, start=2))
    return discord.ui.Container(
        gallery(HELP_BANNER),
        discord.ui.TextDisplay(f"# Welcome to WordCounter\n{ABOUT_TEXT}"),
        discord.ui.TextDisplay(
            "### Finding your way\n"
            "- **Flip through** the pages with Previous and Next, or jump to one with the menu.\n"
            "- **Everything is a slash command:** type `/` and pick WordCounter.\n"
            "- **Right-click menus** count one message or show a member's stats."
        ),
        discord.ui.TextDisplay(
            clickable(
                "### Good places to start\n"
                "**For everyone**\n"
                "- `/leaderboard` to see who talks the most\n"
                "- `/stats user` for anyone's totals and monthly history\n"
                "**With Manage Server**\n"
                "- `/settings` to choose what gets counted. Nothing is counted until you pick channels or turn on whole server mode.\n"
                "- `/analyze_chat whole_server` to count messages from before WordCounter joined",
                mentions,
            )
        ),
        discord.ui.Separator(),
        discord.ui.TextDisplay(f"### Pages\n{pages}"),
        accent_colour=BRAND_COLOR,
    )


class HelpPaginator(ButtonPaginator):
    """The guide: the welcome page, then one page for each of HELP_PAGES, with a menu that goes straight to any of them and the link buttons under it."""

    def extra_rows(self) -> list[discord.ui.ActionRow]:
        select = discord.ui.Select(placeholder="Jump to a section")
        for index, title in enumerate(["Welcome", *(title for title, _, _ in HELP_PAGES)]):
            select.add_option(label=title, value=str(index), default=index == self.current_page)

        async def on_select(interaction: discord.Interaction) -> None:
            await self.go_to(interaction, int(select.values[0]))

        select.callback = on_select
        return [discord.ui.ActionRow(select), *super().extra_rows()]


def help_paginator(bot: commands.Bot, author_id: int, mentions: dict[str, str] | None = None) -> HelpPaginator:
    """The guide as one person opened it, with the commands in `mentions` (`mentions_of`) as mentions."""
    mentions = mentions or {}
    pages = [welcome_page(mentions)]
    for title, description, fields in HELP_PAGES:
        shown = [(clickable_heading(name, mentions), clickable(text, mentions)) for name, text in fields]
        pages.append(
            create_v2_container(
                title=title, description=clickable(description, mentions), fields=shown, color=BRAND_COLOR
            )
        )
    paginator = HelpPaginator(pages, author_id=author_id, custom_buttons=link_buttons(bot))
    paginator.denied_message = "Only the person who opened this help menu can change pages."
    return paginator


def welcome_view(bot: commands.Bot, mentions: dict[str, str]) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.Container(
            discord.ui.TextDisplay("## 👋 Thanks for adding WordCounter"),
            gallery(WELCOME_BANNER),
            discord.ui.TextDisplay(
                clickable(
                    f"{ABOUT_TEXT}\n\n"
                    f"- **Turn counting on:** nothing is counted until someone with Manage Server picks channels in `/settings` or on the [dashboard]({SITE_URL}/dashboard), or turns on whole server mode there.\n"
                    "- **Count the past:** `/analyze_chat whole_server` adds messages sent before WordCounter joined.\n"
                    "- **See who's on top:** `/leaderboard` and `/stats user`, or sign in on the website.\n"
                    "- **Start here:** `/help` explains every command.",
                    mentions,
                )
            ),
            discord.ui.Separator(),
            discord.ui.Section(
                discord.ui.TextDisplay(BOTZILLA_TEXT), accessory=make_button("Meet Botzilla", url=BOTZILLA_URL)
            ),
            discord.ui.Section(discord.ui.TextDisplay(GAME_TEXT), accessory=make_button("Play the game", url=GAME_URL)),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# Questions? The support server is one button away, or email {SUPPORT_EMAIL}."),
            discord.ui.ActionRow(*link_buttons(bot)),
            accent_colour=BRAND_COLOR,
        )
    )
    return view


def welcome_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Returns where to post the welcome: the system channel, otherwise the first text channel by position, age-restricted ones last, whichever first gives the bot every permission in WELCOME_NEEDS, otherwise None. A channel Discord hides from the bot is passed over, because an administrator's cached permissions there say yes to everything."""
    me = guild.me
    if me is None:
        return None
    candidates = [guild.system_channel] + sorted(guild.text_channels, key=lambda c: (c.is_nsfw(), c.position, c.id))
    for channel in candidates:
        if channel is None or discord_shims.is_obfuscated_channel(channel):
            continue
        if all(getattr(channel.permissions_for(me), name) for name in WELCOME_NEEDS):
            return channel
    return None


class AdvertisementView(discord.ui.LayoutView):
    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Container(
                gallery(AD_POSTER),
                discord.ui.TextDisplay(f"# WordCounter\n{AD_PITCH}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(AD_FEATURES),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "-# Specimen 02 from the Botzilla lab. After adding it, type `/help` to get started."
                ),
                discord.ui.ActionRow(*link_buttons(bot)),
                accent_colour=BRAND_COLOR,
            )
        )


class HelpCog(commands.Cog, name="Help"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # When each server got its welcome (`clock`), for WELCOME_COOLDOWN.
        self._welcomed: dict[int, float] = {}
        # Each command's mention (`mentions_of`), for the guide and the welcome. Empty until Discord's list has been read once, and then they show plain names.
        self._mentions: dict[str, str] = {}

    async def cog_load(self) -> None:
        self.read_mentions.start()

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.read_mentions)

    @tasks.loop(hours=1)
    @resilience.keep_running
    async def read_mentions(self) -> None:
        """Reads the commands' IDs from Discord by the hour, so /help never waits for them. They change only when a sync adds a command."""
        self._mentions = mentions_of(await self.bot.tree.fetch_commands())

    @read_mentions.before_loop
    async def before_read_mentions(self) -> None:
        await self.bot.wait_until_ready()

    async def forget_target(self, target_id: int, kind: Kind) -> None:
        """For a data deletion (`stored_data.delete`): drops when a person had cards posted, or when a server got its welcome."""
        (AD_POSTS if kind == "user" else self._welcomed).pop(target_id, None)

    def _in_server(self, interaction: discord.Interaction) -> bool:
        """Whether the command is used in a server WordCounter is really in. A user-installed command in any other server gets a stand-in guild."""
        return self.bot.get_guild(interaction.guild_id or 0) is not None

    async def _command_channels(self, interaction: discord.Interaction) -> str:
        """The server's command channels, when /ad's card may not be posted in this one (`public_places`). "" when it may, also while the server's rules can't be read in time."""
        try:
            rules = await rules_in_time(self.bot, interaction.guild_id)
        except Exception:
            return ""
        return public_places(interaction, rules.settings)

    @app_commands.command(
        name="help",
        description="How to use WordCounter",
        extras={
            "details": "Opens WordCounter's guide. It starts on a welcome page under WordCounter's banner: what it counts, how to find your way, and good commands to start with, for everyone and for members with Manage Server. Previous and Next flip through the pages on stats and leaderboards, settings, counting past messages, the swear jar and WordCounter itself, and a menu jumps to any of them. Press a command's name to use it. Every page has Add to server, Support server and Website buttons. Only you can turn the pages. Choose ephemeral to see it privately, which it already is where the server keeps lookups private (turn it off there to share it) and outside the server's command channels. When WordCounter joins a server, it posts a welcome with a picture of its own in the server's system channel, or else in the first channel where it can post one (an age-restricted channel only when there is no other), pointing to /settings and /help, with Botzilla and its game from the same lab. Nobody is pinged.",
            "bot_perms": ("Attach Files, for the banner (a private reply is tried without it)"),
        },
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(ephemeral="Only show the help menu to you")
    async def help_command(self, interaction: discord.Interaction, ephemeral: bool | None = None) -> None:
        why = ""
        if self._in_server(interaction):
            ephemeral, why = await reply_privately(self.bot, interaction, ephemeral)
        ephemeral = bool(ephemeral)
        # can_attach answers the interaction itself when it fails, so it runs before the first reply is sent. Nothing is deferred, so the reply can be private. A private reply isn't checked first: it is tried, and only Discord refusing it (403) gets the same explanation, so a channel where WordCounter can't post files doesn't turn away a guide only the user sees.
        if not ephemeral and not await can_attach(interaction, "Can't show the help here"):
            return
        try:
            await help_paginator(self.bot, interaction.user.id, self._mentions).start(
                interaction,
                ephemeral=ephemeral,
                file=picture_file(HELP_BANNER),
                allowed_mentions=NO_PINGS,
            )
        except discord.Forbidden:
            if not ephemeral or interaction.response.is_done():
                raise
            await interaction.response.send_message(
                view=error_view(ATTACH_FILES_NEEDED, title="Can't show the help here"), ephemeral=True
            )
            return
        await explain_private(interaction, why)

    @app_commands.command(
        name="ad",
        description="Post a card about WordCounter with invite links",
        extras={
            "details": AD_DETAILS,
            "user_perms": (
                "In a server WordCounter is in: Send Messages (Send Messages in Threads in a thread) and Attach Files in the channel, since WordCounter posts the card there for you"
            ),
            "bot_perms": (
                "Attach Files, for the poster; in a server it's in, also View Channel and Send Messages (Send Messages in Threads in a thread), since it posts the card itself"
            ),
        },
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def ad_command(self, interaction: discord.Interaction) -> None:
        channel = interaction.channel
        # Only a server WordCounter is in has a channel it can post in on its own; in a DM, a group DM or another server the card is the user's own reply, which Discord's own rules govern.
        if not self._in_server(interaction):
            await self._ad_as_reply(interaction)
            return
        if isinstance(channel, discord.abc.Messageable):
            refusal = ad_refusal(interaction)
        else:
            refusal = "Can't post the card here", "WordCounter can't tell which channel this is. Try another one."
        if refusal is not None:
            await send_ephemeral(interaction, error_view(refusal[1], title=refusal[0]))
            return
        if not await can_attach(interaction, "Can't post the card here"):
            return
        places = await self._command_channels(interaction)
        if places:
            await send_ephemeral(
                interaction,
                error_view(
                    f"This server keeps WordCounter's public posts in {places}. Use `/ad` there.",
                    title="Can't post the card here",
                ),
            )
            return
        turn = take_ad_turn(interaction)
        posted = False
        try:
            # Deferred privately so the only answer the invoker sees is the private confirmation, never a "used /ad" reply.
            await interaction.response.defer(ephemeral=True)
            try:
                await channel.send(
                    view=AdvertisementView(self.bot), file=picture_file(AD_POSTER), allowed_mentions=NO_PINGS
                )
            except discord.Forbidden:
                await send_ephemeral(
                    interaction,
                    error_view(
                        "WordCounter doesn't have permission to post in this channel.", title="Missing permission"
                    ),
                )
                return
            except DISCORD_REST_ERRORS as error:
                log.warning("Could not post the ad in %s: %s", interaction.channel_id, describe(error))
                # Without an answer, the card may be up all the same.
                reason = (
                    "Discord didn't take the post. Try again in a moment."
                    if isinstance(error, discord.HTTPException)
                    else "Discord didn't answer. If the card isn't in the channel, try again in a moment."
                )
                await send_ephemeral(interaction, error_view(reason, title="Couldn't post the ad"))
                return
            posted = True
        finally:
            if not posted:
                turn.give_back()
        await send_ephemeral(
            interaction,
            create_v2_view("Ad posted", f"Posted in <#{interaction.channel_id}>.", color=SUCCESS_COLOR),
        )

    async def _ad_as_reply(self, interaction: discord.Interaction) -> None:
        """/ad where WordCounter can't post by itself: the card is the user's own reply, with the user's own permissions."""
        if not interaction.app_permissions.attach_files:
            where = "in this channel " if interaction.guild_id else ""
            await send_ephemeral(
                interaction,
                error_view(f"You need **Attach Files** {where}to post the card.", title="Can't post the card here"),
            )
            return
        turn = take_ad_turn(interaction)
        posted = False
        try:
            await interaction.response.send_message(
                view=AdvertisementView(self.bot), file=picture_file(AD_POSTER), allowed_mentions=NO_PINGS
            )
            posted = True
        finally:
            if not posted:
                turn.give_back()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.id in self.bot.blacklisted:
            return
        now = clock()
        self._welcomed = {server: at for server, at in self._welcomed.items() if now - at < WELCOME_COOLDOWN}
        channel = welcome_channel(guild)
        if channel is None or guild.id in self._welcomed:
            return
        self._welcomed[guild.id] = now
        try:
            await channel.send(
                view=welcome_view(self.bot, self._mentions),
                file=picture_file(WELCOME_BANNER),
                allowed_mentions=NO_PINGS,
            )
        except DISCORD_REST_ERRORS as error:
            # A failed post is only logged: the welcome is optional, and the permission check above can already be out of date.
            self._welcomed.pop(guild.id, None)
            log.info("Could not post the welcome in %s: %s", guild.id, describe(error))


async def setup(bot: commands.Bot) -> None:
    await asyncio.to_thread(preload_banners)
    await bot.add_cog(HelpCog(bot))
