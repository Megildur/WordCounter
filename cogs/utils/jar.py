"""The swear jar's rules and helpers that need neither Discord events nor the database.

It holds what a clean day pays and the spam limits, the maths for days and weeks, unit and money conversion, parsing of what admins type, the word lists shown in settings, which channels and pings a goal can have, and the check for where the jar listens. The cog (cogs/swear_jar.py) and the dashboard (web/swearjar.py) both use it, so Discord and the website follow the same rules. Balances, fines and prices are stored in whole units, and money() turns units into dollars or tokens only for display.
"""

from __future__ import annotations
import re
import time
from typing import Any, NamedTuple
from collections.abc import Collection, Iterable, Mapping, Sequence
import discord
from cogs.utils.components import channel_family, family_tracked, member_can_see, one_line
from cogs.utils.swear_filter import (
    ALL_LANGUAGES,
    DEFAULT_ENTRIES,
    DEFAULT_LANGUAGE,
    INVISIBLE,
    OWN,
    build_entries,
    custom_key,
    default_keys_for,
    fold,
    languages_for,
    own_key,
)
from cogs.utils.swear_words import EXPLICIT, LANGUAGES, MILD, SLUR

# Messages a member must send, in channels the jar listens in, for a day to count as active and be paid back.
ACTIVE_DAY_MESSAGES = 5
CLEAN_DAY_CREDIT = 1
# Extra units paid on the day a clean streak reaches exactly this many days.
STREAK_BONUSES = {7: 3, 30: 10}
# After day 30, every 30th day of a streak (60, 90 and so on) pays REPEAT_BONUS extra.
REPEAT_BONUS_EVERY = 30
REPEAT_BONUS = 10
CLEAN_ROLE_STREAK = 14
# Maximum members an existing role may have when picked or rotated as the single-holder Potty Mouth role, stopping mass role stripping.
POTTY_ROLE_MAX_HOLDERS = 10
# Moderator permissions that Discord doesn't ask two-factor authentication for, so `discord.Permissions.elevated()` leaves them out: they still reach other members or the whole server, and the Potty Mouth role goes to whoever swears the most.
_WIDER_POWERS = frozenset(
    {
        "mention_everyone",
        "view_audit_log",
        "move_members",
        "mute_members",
        "deafen_members",
        "manage_nicknames",
        "manage_events",
        "create_events",
        "create_expressions",
        "view_guild_insights",
        "pin_messages",
        "bypass_slowmode",
    }
)
# More than SPAM_LIMIT fined messages within SPAM_WINDOW seconds multiplies that member's fines by SPAM_MULTIPLIER for SPAM_PENALTY seconds, starting with that message.
SPAM_WINDOW = 60.0
SPAM_LIMIT = 3
SPAM_PENALTY = 600.0
SPAM_MULTIPLIER = 2
DAY_SECONDS = 86400
# Ten years. How many days a longer debt takes isn't worked out.
CLEAR_DAYS_LIMIT = 3650
# The largest goal a server can set, in units.
AMOUNT_LIMIT = 10_000_000
# Room for the largest goal as money() writes it, $10,000,000,000.00.
AMOUNT_LENGTH = 18
BAD_GOAL = "Give the goal a name and an amount above zero, like 50 or 1,000."
NO_GOAL = "Nothing changed, because no goal is running any more."
SAME_ROLE = "Potty Mouth and the clean streak need two different roles."

JAR_OFF_MESSAGE = (
    "The swear jar is off in this server. Someone with Manage Server can turn it on in `/swearjar settings`."
)
# The most words of its own a server can add to its list. A list that is longer already keeps its words.
OWN_WORDS_LIMIT = 500
# How many characters of words one form takes.
WORDS_LENGTH = 2000
WORDS_FULL = f"Nothing was added, because a server can have at most {OWN_WORDS_LIMIT} words of its own. Take some off the list first."
SPAM_NOTE = "Spamming swears isn't appreciated. More than 3 fined messages in a minute doubles fines for 10 minutes."

Channel = discord.abc.GuildChannel | discord.Thread | int
Override = tuple[str, int, bool]
ListedWord = tuple[str, str, str]

TIER_INPUTS = {"1": MILD, "2": EXPLICIT, "3": SLUR, "mild": MILD, "explicit": EXPLICIT, "slur": SLUR, "slurs": SLUR}
SHORT_TIER_NAMES = {MILD: "Mild", EXPLICIT: "Explicit", SLUR: "Slurs"}
DEFAULT_TIERS = {entry.key: entry.tier for entry in DEFAULT_ENTRIES}
PRICE_LIMIT = 1000
CENTS_LIMIT = 100_000
TOKENS_LIMIT = 10_000
NAME_LIMIT = 30
GOAL_LABEL_LIMIT = 100
# A whole number, with or without a comma before every three digits, and an amount of dollars to the cent. The limit on digits is far above every amount the jar takes, and keeps int() under Python's own.
_WHOLE = re.compile("[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4}")
_DOLLARS = re.compile(rf"\$? ?(?=\.?[0-9])({_WHOLE.pattern}|)(?:\.([0-9]{{0,2}}))?")


def credit_for(streak: int) -> int:
    """Returns the units paid for the clean active day that takes a streak to `streak` days: 1 unit, plus a bonus on days 7 and 30 and on every 30th day after that."""
    bonus = STREAK_BONUSES.get(streak, 0)
    if streak > REPEAT_BONUS_EVERY and streak % REPEAT_BONUS_EVERY == 0:
        bonus = REPEAT_BONUS
    return CLEAN_DAY_CREDIT + bonus


def days_to_clear(debt: int, streak: int) -> str:
    """Returns how many more clean active days it takes to pay off `debt` units from a streak of `streak` days, bonuses included, as people read it. It stops counting at CLEAR_DAYS_LIMIT and says "3,650+" for anything longer."""
    days = 0
    while debt > 0:
        if days == CLEAR_DAYS_LIMIT:
            return f"{days:,}+"
        streak += 1
        debt -= credit_for(streak)
        days += 1
    return f"{days:,}"


def utc_day(timestamp: float | None = None) -> int:
    """Returns the UTC day number (days since 1970-01-01) of a timestamp, or of now. The jar's days and weeks are all UTC."""
    return int((time.time() if timestamp is None else timestamp) // DAY_SECONDS)


def week_index(day: int) -> int:
    """Returns the number of the week a day is in. Weeks run Monday to Sunday (UTC), and day 0 was a Thursday, hence the +3."""
    return (day + 3) // 7


def week_start(day: int) -> float:
    """Returns the timestamp of the Monday 00:00 UTC that starts the week `day` is in."""
    return float((week_index(day) * 7 - 3) * DAY_SECONDS)


def prices(settings: Mapping[str, Any]) -> dict[int, int]:
    return {MILD: settings["tier1"], EXPLICIT: settings["tier2"], SLUR: settings["tier3"]}


def money(settings: Mapping[str, Any], units: int) -> str:
    """Formats an amount of units for display, with a leading minus if it is negative.

    In money mode a unit is worth `unit_cents` cents. In token mode it is `tokens_per_unit` tokens, named with the server's singular for exactly one and its plural otherwise.
    """
    sign = "-" if units < 0 else ""
    if settings["currency"] == "money":
        # Whole-number maths, because a float loses the cents of a very large amount.
        dollars, cents = divmod(abs(units) * settings["unit_cents"], 100)
        return f"{sign}${dollars:,}.{cents:02}"
    amount = abs(units) * settings["tokens_per_unit"]
    return f"{sign}{amount:,} {settings['token_name'] if amount == 1 else settings['token_plural']}"


def unit_label(settings: Mapping[str, Any]) -> str:
    return money(settings, 1)


def _whole_number(text: str) -> int | None:
    """Returns the whole number typed in `text`, or None when it isn't one written in ASCII digits."""
    text = text.strip()
    return int(text.replace(",", "")) if _WHOLE.fullmatch(text) else None


def _typed_cents(text: str) -> int | None:
    """Returns typed dollars like 0.25, $5 or 1,000.50 in cents, or None for anything else. More than two decimals are refused, because there is no telling which cent is meant."""
    match = _DOLLARS.fullmatch(text.strip())
    if match is None:
        return None
    dollars, cents = match.groups("")
    return int(dollars.replace(",", "") or 0) * 100 + int(cents.ljust(2, "0"))


def parse_amount(settings: Mapping[str, Any], text: str) -> int | None:
    """Reads a goal amount typed in the server's currency (dollars, or a whole number of tokens) and returns it in whole units, rounded up. Returns None if it can't be read, is zero, or is over AMOUNT_LIMIT units."""
    if settings["currency"] == "money":
        amount, worth = _typed_cents(text), settings["unit_cents"]
    else:
        amount, worth = _whole_number(text), settings["tokens_per_unit"]
    if not amount:
        return None
    units = (amount + worth - 1) // worth
    return units if units <= AMOUNT_LIMIT else None


def goal_percent(goal: Mapping[str, Any]) -> int:
    """How full a goal is, from 0 to 100."""
    return min(100, max(0, goal["progress"]) * 100 // max(1, goal["target"]))


def goal_input(settings: Mapping[str, Any], goal: Mapping[str, Any]) -> str:
    """A goal's amount the way an admin would type it into its form: money without the $, tokens without their name, and no commas."""
    return money(settings, goal["target"]).lstrip("$").split(" ")[0].replace(",", "")


def is_replaced(goal: Mapping[str, Any] | None) -> bool:
    """Returns True if saving a new goal would throw away what this one has collected, which has to be asked about first."""
    return goal is not None and not goal["completed_at"] and goal["progress"] > 0


def can_announce(guild: discord.Guild, channel: Any) -> bool:
    """Returns True if WordCounter can post a goal's announcement in `channel`, which has to be a text channel."""
    if not isinstance(channel, discord.TextChannel) or guild.me is None:
        return False
    perms = channel.permissions_for(guild.me)
    return perms.view_channel and perms.send_messages


def can_ping_everyone(guild: discord.Guild, channel: Any) -> bool:
    """Returns True if WordCounter may ping everyone in the goal's channel, or in the server while it has none."""
    if guild.me is None:
        return False
    if isinstance(channel, discord.TextChannel):
        return channel.permissions_for(guild.me).mention_everyone
    return guild.me.guild_permissions.mention_everyone


def goal_channel_fits(
    guild: discord.Guild, member: discord.Member, goal: Mapping[str, Any] | None, channel: Any
) -> bool:
    """Returns True if `member` may leave or put the goal's announcement in `channel`: the one that is saved, or one they can see and WordCounter can post in."""
    saved = goal is not None and channel is not None and channel.id == goal["channel_id"]
    return saved or (can_announce(guild, channel) and member_can_see(member, channel))


def goal_problem(guild: discord.Guild, goal: Mapping[str, Any]) -> str | None:
    """Returns what will go wrong with a running goal's announcement in the channel that is saved for it, or None. A goal without a channel has no problem here, and neither has one in a server that isn't loaded."""
    channel_id = goal["channel_id"]
    if not channel_id or guild.me is None:
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        return "The channel for the announcement was deleted, so nothing will be posted. Pick another one."
    if not can_announce(guild, channel):
        return "WordCounter can't send messages in the channel for the announcement, so nothing will be posted."
    if goal["ping"] and not can_ping_everyone(guild, channel):
        return "WordCounter doesn't have the Mention Everyone permission in the channel for the announcement, so nobody will be pinged."
    return None


def listens_in(watched: Collection[int], ignored: Collection[int], rules: Mapping[int, str]) -> str:
    """Says where the jar listens before its own exceptions (`rules`), by the server's tracking settings, for both settings pages. A sentence without its full stop, so each can add where those settings are."""
    if not watched:
        where = "only in the channels picked for it" if "include" in rules.values() else "nowhere"
        return f"Tracking is off in this server, so the jar listens {where}"
    # Channel id 1 stands for the whole server.
    whole = 1 in watched
    count = len(ignored if whole else watched)
    places = f"{count:,} channels and categories" if count != 1 else "1 channel or category"
    if whole:
        places = f"the whole server except {places}" if count else "the whole server"
    return f"The jar listens wherever WordCounter tracks messages: {places}"


def is_age_restricted(guild: discord.Guild, channel: Channel) -> bool:
    if isinstance(channel, int):
        channel = guild.get_channel_or_thread(channel)
    checker = getattr(channel, "is_nsfw", None)
    return bool(checker()) if callable(checker) else False


def jar_checks(
    guild: discord.Guild,
    channel: Channel,
    watched: set[int],
    ignored: set[int],
    rules: Mapping[int, str],
    skip_age_restricted: bool,
    thread_parents: dict[int, int] | None = None,
) -> tuple[bool, int]:
    """Returns (listens, channel id): whether the jar listens in a channel, and the id to count it under, which is the parent channel for a thread.

    The tracking settings (`watched` and `ignored`) decide first. The jar's own `rules` then add exceptions for the channel, its parent or its category. An "exclude" rule always wins, and so does an age-restricted channel when `skip_age_restricted` is set. An "include" rule listens even where tracking doesn't. `thread_parents` maps thread ids to their parent channel for ids that can't be looked up.
    """
    effective_id, related = channel_family(guild, channel, thread_parents)
    tracked = family_tracked(related, watched, ignored)
    rules_here = {rules.get(cid) for cid in related}
    # An archived thread is known by its id alone, so its parent is asked too.
    if "exclude" in rules_here or (
        skip_age_restricted and (is_age_restricted(guild, channel) or is_age_restricted(guild, effective_id))
    ):
        return False, effective_id
    return tracked or "include" in rules_here, effective_id


def parse_tier(text: str) -> int | None:
    return TIER_INPUTS.get(text.strip().lower())


def parse_unit_cents(text: str) -> int | None:
    """Reads what one unit is worth in dollars and returns it in cents, or None if it can't be read or is outside 1 to CENTS_LIMIT cents."""
    cents = _typed_cents(text)
    return cents if cents is not None and 1 <= cents <= CENTS_LIMIT else None


def typed_name(text: str, limit: int) -> str:
    """Returns a typed name on one line and cut to `limit` characters, or nothing when there is nothing in it to see."""
    name = one_line(text)[:limit].strip()
    return name if INVISIBLE.sub("", name).strip() else ""


def parse_token_name(text: str) -> str | None:
    """Reads a name for the server's tokens, cut to NAME_LIMIT characters, or returns None when there is nothing in it to see."""
    return typed_name(text, NAME_LIMIT) or None


def parse_tokens_per_unit(text: str) -> int | None:
    count = _whole_number(text)
    return count if count is not None and 1 <= count <= TOKENS_LIMIT else None


def parse_tokens(name: str, plural: str, per_unit: str) -> dict[str, Any] | None:
    """Returns the token settings as jar_settings columns, or None unless both names are filled in and tokens per unit is a whole number from 1 to TOKENS_LIMIT."""
    tokens = {
        "token_name": parse_token_name(name),
        "token_plural": parse_token_name(plural),
        "tokens_per_unit": parse_tokens_per_unit(per_unit),
    }
    return None if None in tokens.values() else tokens


def parse_price(text: str) -> int | None:
    """Reads a tier's price in units, or returns None if it isn't a whole number from 1 to PRICE_LIMIT."""
    price = _whole_number(text)
    return price if price is not None and 1 <= price <= PRICE_LIMIT else None


def parse_prices(values: Iterable[str]) -> dict[str, int] | None:
    """Returns the three tier prices as jar_settings columns, or None unless there are three and each is a price."""
    prices = [parse_price(value) for value in values]
    if len(prices) != 3 or None in prices:
        return None
    return {"tier1": prices[0], "tier2": prices[1], "tier3": prices[2]}


def shown_word(key: str) -> str:
    """Returns a list key as people read it: ~word becomes *word*, a leading = or + is dropped, and anything else is unchanged."""
    return f"*{key[1:]}*" if key.startswith("~") else key.removeprefix(OWN).removeprefix("=")


def moved_words(overrides: Iterable[Override]) -> dict[str, int]:
    """Returns {key: tier} for the default words a server has moved to a tier other than their default."""
    return {
        key: tier for key, tier, gone in overrides if not gone and key in DEFAULT_TIERS and tier != DEFAULT_TIERS[key]
    }


# The word list pages have a tab for each language plus this one, for the words a server added itself.
YOURS = "yours"
WORD_TABS = (*LANGUAGES, YOURS)


def word_tab(value: str | None) -> str:
    return value if value in WORD_TABS else next(iter(LANGUAGES))


def tab_name(tab: str) -> str:
    return LANGUAGES[tab][0] if tab in LANGUAGES else "Your words"


def in_tab(key: str, tab: str | None) -> bool:
    if tab is None:
        return True
    if tab == YOURS:
        return key not in DEFAULT_LANGUAGE
    return DEFAULT_LANGUAGE.get(key) == tab


def listed_words(overrides: Sequence[Override], tab: str | None = None) -> dict[int, list[ListedWord]]:
    """Returns a server's words grouped by tier, as (key, word as shown, note).

    The note says where a word came from: "yours" for the server's own, "moved from ..." for a default word in another tier, "this spelling only" for a spelling entry, or empty. `tab` limits the list to one language or to the server's own words.
    """
    moved = moved_words(overrides)
    tiers: dict[int, list[ListedWord]] = {MILD: [], EXPLICIT: [], SLUR: []}
    for entry in sorted(build_entries(overrides), key=lambda entry: fold(entry.word)):
        if not in_tab(entry.key, tab):
            continue
        if entry.key not in DEFAULT_TIERS:
            note = "yours"
        elif entry.key in moved:
            note = f"moved from {SHORT_TIER_NAMES[DEFAULT_TIERS[entry.key]]}"
        else:
            note = "this spelling only" if entry.kind == "spelling" else ""
        tiers[entry.tier].append((entry.key, shown_word(entry.key), note))
    return tiers


def removed_words(overrides: Iterable[Override], tab: str | None = None) -> list[ListedWord]:
    """Returns the default words a server removed, as (key, word as shown, default tier name)."""
    return [
        (key, shown_word(key), SHORT_TIER_NAMES[DEFAULT_TIERS[key]])
        for key, _, gone in overrides
        if gone and key in DEFAULT_TIERS and in_tab(key, tab)
    ]


def tab_counts(overrides: Sequence[Override]) -> dict[str, int]:
    counts = dict.fromkeys(WORD_TABS, 0)
    for entry in build_entries(overrides):
        counts[YOURS if entry.key not in DEFAULT_LANGUAGE else DEFAULT_LANGUAGE[entry.key]] += 1
    return counts


def words_in_use(settings: Mapping[str, Any], counts: Mapping[str, int]) -> int:
    """How many words the jar fines: those of the languages that are on and the server's own, out of `tab_counts`."""
    return sum(counts[tab] for tab in (*languages_for(settings), YOURS))


def default_counts() -> dict[str, int]:
    counts = dict.fromkeys(LANGUAGES, 0)
    for entry in DEFAULT_ENTRIES:
        counts[entry.language] += 1
    return counts


class WordEdit(NamedTuple):
    """What an edit of a server's word list saves, and what it comes to for the words somebody typed or picked.

    `changes` and `forget` are as in `key_changes`, without the rows that say so already. `skipped` are the words that couldn't be used. `added`, `removed` and `moved` are the words, as they were written, that the list has now and hadn't, that it had and hasn't, and that are in another tier. A word that was where it was asked to be is in none of them. `full` is set when nothing is saved because the server has no room for more words of its own.
    """

    changes: list[Override]
    forget: list[str]
    skipped: list[str]
    added: Sequence[str] = ()
    removed: Sequence[str] = ()
    moved: Sequence[str] = ()
    full: bool = False


def key_changes(action: str, keys: Iterable[str], tier: int | None) -> tuple[list[Override], list[str]]:
    """Turns a remove, add or tier change on list keys, or putting removed default words "back", into database changes. Returns (changes, forget).

    `changes` are (key, tier, removed) rows to save in jar_words. `forget` are keys whose row should be deleted instead: a server's own word that is being removed, or a default word that is back at its default tier.
    """
    changes: list[Override] = []
    forget: list[str] = []
    for key in keys:
        default = DEFAULT_TIERS.get(key)
        if action == "remove":
            if default is None:
                forget.append(key)
            else:
                changes.append((key, default, True))
        elif action == "back" or tier == default:
            forget.append(key)
        else:
            changes.append((key, tier, False))
    return changes, forget


def _word_edit(
    action: str,
    found: Mapping[str, Sequence[str]],
    tier: int | None,
    overrides: Sequence[Override],
    skipped: list[str],
) -> WordEdit:
    """The edit that does `action` to the list keys in `found`, {word as it was written: its keys}."""
    stored = {key: (saved_tier, gone) for key, saved_tier, gone in overrides}
    changes, forget = key_changes(action, dict.fromkeys(key for keys in found.values() for key in keys), tier)
    changes = [(key, new_tier, gone) for key, new_tier, gone in changes if stored.get(key) != (new_tier, gone)]
    forget = [key for key in forget if key in stored]
    if list_full(overrides, changes):
        return WordEdit([], [], skipped, full=True)
    before = {entry.key: entry.tier for entry in build_entries(overrides)}
    for key, new_tier, gone in changes:
        stored[key] = (new_tier, gone)
    for key in forget:
        del stored[key]
    after = {entry.key: entry.tier for entry in build_entries([(key, *row) for key, row in stored.items()])}
    added: list[str] = []
    removed: list[str] = []
    moved: list[str] = []
    counted: set[str] = set()
    for word, keys in found.items():
        # The same word typed twice, or in two of its forms, is one word.
        new = [key for key in keys if key not in counted]
        counted.update(new)
        if any(key in after and key not in before for key in new):
            added.append(word)
        elif any(key in before and key not in after for key in new):
            removed.append(word)
        elif any(before.get(key) != after.get(key) for key in new):
            moved.append(word)
    return WordEdit(changes, forget, skipped, added, removed, moved)


def picked_changes(action: str, keys: Iterable[str], tier: int | None, overrides: Sequence[Override]) -> WordEdit:
    """Works out what picking words of the list itself changes. `keys` are list keys, and those that aren't on the list any more (or, for "back", that nobody removed) are skipped."""
    if action == "back":
        known = {key for key, _, gone in overrides if gone and key in DEFAULT_TIERS}
    else:
        known = {entry.key for entry in build_entries(overrides)}
    keys = list(dict.fromkeys(keys))
    found = {key: (key,) for key in keys if key in known}
    return _word_edit(action, found, tier, overrides, [key for key in keys if key not in known])


def word_changes(
    action: str,
    words: Iterable[str],
    tier: int | None,
    overrides: Sequence[Override],
    languages: Iterable[str] = ALL_LANGUAGES,
) -> WordEdit:
    """Works out what typing `words` into the add, remove or tier form changes in a server that has `languages` on.

    A word that only a language that's off has is added as one of the server's own, because the default word isn't fined there. With that language on again, adding the word changes both, or the one in the higher tier would go on counting. Remove and tier look among the server's own words and those of its languages first, and only then in a language that's off.

    The edit skips the words that couldn't be used: not on the list (or taken off it already) for remove and tier, or not a word the jar can match for add.
    """
    languages = tuple(languages)
    listed = {entry.key for entry in build_entries(overrides)}
    keys: dict[str, list[str]] = {}
    skipped: list[str] = []
    for word in words:
        cleaned = custom_key(word)
        own = [own_key(cleaned)] if cleaned else []
        if action == "add":
            found = default_keys_for(word, languages)
            found = [*found, *(key for key in own if not found or (key in listed and key not in found))]
        else:
            found = [key for key in (*own, *default_keys_for(word, languages)) if key in listed]
            found = found or [key for key in default_keys_for(word) if key in listed]
        if found:
            keys[word] = found
        else:
            skipped.append(word)
    return _word_edit(action, keys, tier, overrides, skipped)


def list_full(overrides: Iterable[Override], changes: Iterable[Override]) -> bool:
    """Returns True if `changes` would add words of the server's own past OWN_WORDS_LIMIT. Moving words it has already is always allowed."""
    own = {key for key, _, _ in overrides if key not in DEFAULT_TIERS}
    added = {key for key, _, _ in changes if key not in DEFAULT_TIERS} - own
    return bool(added) and len(own) + len(added) > OWN_WORDS_LIMIT


def staff_powers(role: discord.Role) -> list[str]:
    """The moderator permissions a role carries, by name. Roles SwearJar gives out must have none.

    One of `_WIDER_POWERS` counts only when @everyone in the server doesn't have it already, because Discord can copy @everyone's permissions into a new role.
    """
    elevated = discord.Permissions.elevated()
    everyone = role.guild.default_role
    shared = everyone.permissions if everyone is not None else discord.Permissions.none()
    return [
        perm.replace("_", " ").title().replace("Guild", "Server")
        for perm, value in role.permissions
        if value and (getattr(elevated, perm, False) or (perm in _WIDER_POWERS and not getattr(shared, perm)))
    ]


def _unreachable(guild: discord.Guild, role: discord.Role | None) -> str | None:
    """Returns why WordCounter can neither give nor take `role`, in words for the person setting it up, or None if it can."""
    me = guild.me
    if role is None:
        return "That role no longer exists."
    if role.is_default() or role.managed:
        return f"{role.mention} can't be given out by bots."
    if me is None or not me.guild_permissions.manage_roles:
        return "WordCounter needs the Manage Roles permission to hand out roles."
    if role >= me.top_role:
        return f"Move WordCounter's role above {role.mention} so it can give that role out."
    return None


def left_alone(guild: discord.Guild, role: discord.Role | None) -> bool:
    """Returns True for a role the jar neither gives nor takes: one WordCounter can't reach, or one that makes its holders moderators, whom the jar must not strip of it. A role with another staff permission is still taken from whoever has it, so nobody keeps one they got from the jar."""
    if role is None or _unreachable(guild, role):
        return True
    return bool(role.permissions.value & discord.Permissions.elevated().value)


def role_problem(
    guild: discord.Guild,
    role: discord.Role | None,
    member: discord.Member | None = None,
    *,
    single_holder: bool = False,
) -> str | None:
    """Returns why WordCounter shouldn't hand out `role` (or why `member` can't pick it), in words for the person setting it up, or None if allowed."""
    problem = _unreachable(guild, role)
    if role is None or problem:
        return problem
    powers = staff_powers(role)
    if powers:
        shown = ", ".join(powers[:3])
        return f"{role.mention} has moderator permissions ({shown}), so WordCounter can't give it out automatically."
    if member is not None and getattr(member, "id", None) != guild.owner_id:
        top = getattr(member, "top_role", None)
        if top is None or role >= top:
            return f"{role.mention} is at or above your highest role, so you can't pick it."
    if single_holder and len(getattr(role, "members", ())) > POTTY_ROLE_MAX_HOLDERS:
        return (
            f"{role.mention} is held by too many members to use as the Potty Mouth role. Pick a dedicated role instead."
        )
    return None


def same_roles(settings: Mapping[str, Any]) -> bool:
    """Returns True if one role is both the Potty Mouth and the clean streak role, which nothing saves any more but a server can still have. The Potty Mouth role doesn't move then, because that would take the clean streak from everyone who earned it."""
    return bool(settings["potty_role_id"]) and settings["potty_role_id"] == settings["clean_role_id"]


def saved_role_problem(
    guild: discord.Guild, settings: Mapping[str, Any], column: str, member: discord.Member | None = None
) -> str | None:
    """Returns why the role that is saved in `column` isn't handed out as it should be (or why `member` couldn't pick it), or None when it is fine or there is none."""
    if not settings[column]:
        return None
    role = guild.get_role(settings[column])
    problem = role_problem(guild, role, member, single_holder=column == "potty_role_id")
    return problem or (SAME_ROLE if same_roles(settings) else None)
