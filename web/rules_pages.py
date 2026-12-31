"""The dashboard's counting-rule pages: What's counted, Who & where, Voice time and Replies & display (`/rules/{page}`), the keyword rules (`/keywords`), the quick setups (`/presets`), the count lookup (`/count`) and the counting settings, lists and keyword rules as JSON (`/api/settings`).

They read and save through the same database calls as /settings in Discord (`get_rules`, `save_settings`, `save_keyword_rule`, `apply_preset`), so a change made in one shows in the other at once. `dashboard_guard` has already checked, before any handler here runs, that the person may manage the server (Manage Server, checked live) and, for a POST, its CSRF token, and each handler checks Manage Server again with `manager_access`, as every dashboard page does. A POST answers the dashboard's script with JSON (each problem next to its field, `json_answer` in web/core.py for the rest) and a browser without the script with a redirect, or with the page again holding what was typed and what was wrong.
"""

from __future__ import annotations
import json
import re
from dataclasses import fields, replace
from typing import Any
from collections.abc import Collection, Iterable, Sequence
from urllib.parse import quote, urlencode

import discord
from aiohttp import web

from cogs.utils import lookup
from cogs.utils.components import can_post_in, member_can_see
from cogs.utils.emoji import is_emoji, qualify_emoji
from cogs.utils.rules import (
    ALERT_COOLDOWN_RANGE,
    ALERT_MODES,
    ALERT_STEP_RANGE,
    CHANNEL_MODES,
    EVERYONE_IGNORED,
    EVERYONE_PICKED,
    GROUPS,
    KEPT_FIELDS,
    KEYWORDS_PER_SERVER,
    LISTED_CHANNEL_MODES,
    MATCH_MODES,
    MAX_RULE_TARGETS,
    OPPOSITE_MODES,
    PEOPLE_MODES,
    PRESETS,
    SETTING_BY_NAME,
    SETTINGS,
    TIMEFRAMES,
    GuildRules,
    KeywordChange,
    KeywordRule,
    ServerRules,
    format_utc_offset,
    on_off,
    preset_changes,
    rule_badges,
    setting_value,
    turned_around,
    validate_keyword_rule,
    whole_number,
)
from cogs.utils.server_settings import parse_keywords
from web.core import MESSAGES, done, post_form, problem, render
from web.dashboard import (
    HIDDEN_CHANNELS,
    category_heading,
    channel_gone,
    channel_groups,
    channel_label,
    guild_context,
    is_unseen,
    manager_access,
    person,
    role_options,
    valid_channel,
)

routes = web.RouteTableDef()

# Each settings page: its title, the setting groups it shows (rules.GROUPS), its introduction, and the lists it edits.
PAGES: dict[str, tuple[str, tuple[str, ...], str, tuple[str, ...]]] = {
    "counted": (
        "What's counted",
        ("counted", "words"),
        "Turn each kind of count on or off, and choose what counts as a word. A change counts from now on; what was already counted stays.",
        (),
    ),
    "who": (
        "Who & where",
        ("where", "who", "edits"),
        "Which messages count at all, before any keyword's own rule.",
        ("ignored_roles", "ignored_users"),
    ),
    "voice": (
        "Voice time",
        ("voice",),
        "Count how long members spend in voice channels: only the time, never what is said. The AFK channel, bots, and the channels, categories and roles the server doesn't track are left out.",
        (),
    ),
    "display": (
        "Replies & display",
        ("display", "global"),
        "How lookups answer, where, and what they show. Counting isn't affected.",
        ("command_channels",),
    ),
}
# The time zones offered, every quarter hour from UTC-12 to UTC+14.
UTC_OFFSETS = tuple(range(SETTING_BY_NAME["utc_offset"].low, SETTING_BY_NAME["utc_offset"].high + 1, 15))
# The most members a lookup page lists.
COUNT_ROWS = 50
ALERT_CHANNEL_TYPES = (discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.voice)
MENTION = re.compile(r"^<@!?(\d{15,20})>$")
EMOJI_CODE = re.compile(r"<a?:(\w+):\d+>")
# The least number taken for a typed user ID: 15 digits without zeros in front, less than any ID Discord has given out.
FIRST_ID = 10**14
# The most characters of members or new keywords a form takes at once.
TYPED_LENGTH = 2000


def seen_text(saved: GuildRules | KeywordRule, names: Iterable[str]) -> str:
    """What a form was opened with, sent back in its hidden `seen` field, so a save can tell what was changed on the page from what was changed meanwhile somewhere else."""
    values = {name: getattr(saved, name) for name in names}
    return json.dumps(
        {name: sorted(value) if isinstance(value, frozenset) else value for name, value in values.items()},
        separators=(",", ":"),
    )


def seen_in[T: (GuildRules, KeywordRule)](form, saved: T, names: Iterable[str]) -> T | None:
    """`saved` with what the form's `seen` field says it was opened with, or None when it holds nothing usable. It comes from the browser, so it only tells what was changed on the page: which channels may be picked goes by what is saved, never by this."""
    try:
        values = json.loads(str(form.get("seen", "")))
    except ValueError, RecursionError:
        return None
    names = tuple(names)
    if not isinstance(values, dict) or set(values) != set(names):
        return None
    seen: dict[str, Any] = {}
    for name in names:
        value, kind = values[name], type(getattr(saved, name))
        if kind is frozenset:
            if not isinstance(value, list) or not all(type(item) is int for item in value):
                return None
            value = frozenset(value)
        elif type(value) is not kind:
            return None
        seen[name] = value
    return replace(saved, **seen)


def page_fields(page: str) -> tuple[str, ...]:
    """The settings and lists a settings page edits."""
    _, groups, _, lists = PAGES[page]
    return (*(setting.name for setting in SETTINGS if setting.group in groups), *lists)


# The field of the keyword rule form that says, for a mode turned around on it, that every tick in its list was made after that.
FRESH = {"channel_mode": "channel_fresh", "people_mode": "people_fresh"}
# What the keyword rule form edits: everything but the keyword itself and the times the database keeps about it.
RULE_FIELDS = tuple(item.name for item in fields(KeywordRule) if item.name not in ("keyword", *KEPT_FIELDS))


def shown(name: str, value: Any) -> str:
    """A setting's value as the pages write it."""
    setting = SETTING_BY_NAME[name]
    if setting.kind == "bool":
        return on_off(value)
    if name == "utc_offset":
        return format_utc_offset(value)
    if setting.kind == "choice":
        return dict(setting.choices).get(value, str(value))
    return str(value) if value != "" else "none"


def setting_fields(
    settings: GuildRules, group: str, typed=None, errors: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """The fields of one settings group for the template, holding what was typed when the form comes back with a problem."""
    fields = []
    for setting in SETTINGS:
        if setting.group != group:
            continue
        value = getattr(settings, setting.name)
        if typed is not None:
            value = setting.name in typed if setting.kind == "bool" else typed.get(setting.name, value)
        choices: Sequence[tuple[Any, str]] = setting.choices
        kind = setting.kind
        if setting.name == "utc_offset":
            kind = "choice"
            try:
                minutes_now = int(value)
            except TypeError, ValueError:
                minutes_now = 0
            # A saved offset off the quarter hours (set by an older version or by hand) stays listed so saving doesn't change it.
            offsets = sorted({*UTC_OFFSETS, minutes_now}) if setting.low <= minutes_now <= setting.high else UTC_OFFSETS
            choices = tuple((str(minutes), format_utc_offset(minutes)) for minutes in offsets)
            value = str(value)
        fields.append(
            {
                "name": setting.name,
                "kind": kind,
                "label": setting.label,
                "help": setting.help,
                "value": value,
                "choices": choices,
                "low": setting.low,
                "high": setting.high,
                "max_length": setting.max_length,
                "error": (errors or {}).get(setting.name),
            }
        )
    return fields


def typed_people(text: str) -> list[str]:
    """What was typed for each member, separated by commas, spaces or new lines, each once."""
    return list(dict.fromkeys(token for token in re.split(r"[,\s]+", text) if token))


def members_named(guild: discord.Guild, names: Iterable[str]) -> dict[str, int]:
    """The IDs of the members with these names, by name: a username (a bot's with its tag, `name#1234`), then a bot's without the tag, then a nickname or display name, which anybody can set to somebody else's username. One that several members have in the same way is left out, because nobody can tell who was meant. All are looked up in one pass, because `Guild.get_member_named` goes through every member for each name while the whole bot waits."""
    wanted = {name for name in names if name}
    if not wanted:
        return {}
    by_kind: tuple[dict[str, set[int]], ...] = ({}, {}, {})
    for member in guild.members:
        for having, kind in zip(by_kind, ((str(member),), (member.name,), (member.nick, member.global_name))):
            for name in kind:
                if name in wanted:
                    having.setdefault(name, set()).add(member.id)
    found: dict[str, int] = {}
    for name in wanted:
        members = next((having[name] for having in by_kind if name in having), set())
        if len(members) == 1:
            found[name] = next(iter(members))
    return found


def find_people(guild: discord.Guild, typed: Iterable[str]) -> tuple[list[int], list[str]]:
    """Reads members typed as user IDs, mentions or names. Returns (their ids, what couldn't be found). An ID is taken as it is, so someone who has left can still be listed; `people_options` never says whose it is."""
    ids: dict[str, int | None] = {}
    for token in typed:
        mention = MENTION.match(token)
        digits = mention.group(1) if mention else token
        # whole_number, not str.isdigit: a digit like a superscript two would make int() fail, and a 20-digit number doesn't fit the database's BIGINT.
        number = whole_number(digits) if 15 <= len(digits) <= 20 else None
        ids[token] = number if number is not None and number >= FIRST_ID else None
    names = members_named(guild, [token.lstrip("@") for token, number in ids.items() if number is None])
    found: list[int] = []
    unknown: list[str] = []
    for token, number in ids.items():
        user_id = number or names.get(token.lstrip("@"))
        if user_id is None:
            unknown.append(token[:40])
        else:
            found.append(user_id)
    return list(dict.fromkeys(found)), unknown


def roles_to_pick(guild: discord.Guild, picked: Iterable[int]) -> list[dict[str, Any]]:
    """The server's roles, ticked when picked. @everyone, which can't be picked, is only there when an older version saved it, so it can be unticked."""
    chosen = set(picked)
    return role_options(guild, lambda role: not role.is_default() or role.id in chosen, chosen)


def people_options(guild: discord.Guild, picked: Iterable[int]) -> list[dict[str, Any]]:
    """The people picked, ticked. Any ID can be put in such a list, so someone who isn't in the server is shown by their ID alone, never by a name WordCounter knows from another server."""
    found = ((user_id, guild.get_member(user_id)) for user_id in sorted(picked))
    return [
        {
            "id": user_id,
            "label": member.display_name if member is not None else f"Not in this server ({user_id})",
            "checked": True,
        }
        for user_id, member in found
    ]


def channel_options(
    guild: discord.Guild, member: discord.Member, picked: Iterable[int], include_categories: bool
) -> list[dict[str, Any]]:
    """`channel_groups` with each option ticked when picked, and a picked channel that `member` or WordCounter can't see, or that no longer exists, kept at the end by its ID so it can be unticked."""
    chosen = set(picked)
    groups = channel_groups(guild, member, include_categories=include_categories)
    listed = set()
    for group in groups:
        for option in group["options"]:
            option["checked"] = option["id"] in chosen
            listed.add(option["id"])
    missing = sorted(chosen - listed)
    hidden = [
        cid
        for cid in missing
        if (channel := guild.get_channel(cid)) is not None and not member_can_see(member, channel)
    ]
    for label, ids in (
        ("Hidden from you or from WordCounter", hidden),
        ("No longer in the server", [cid for cid in missing if cid not in hidden]),
    ):
        if ids:
            options = [{"id": cid, "label": channel_label(guild, cid, member), "checked": True} for cid in ids]
            groups.append({"label": label, "options": options})
    return groups


def ticked(form, field: str) -> list[int | None]:
    """The IDs ticked in a list, each once, with None for a value that can't be an ID."""
    return list(dict.fromkeys(whole_number(value) or None for value in form.getall(field, [])))


def most_picked(known: Collection[int]) -> int:
    """How many entries a list may have: one that is longer already may stay so and get shorter, as `rules.with_lists` says."""
    return max(MAX_RULE_TARGETS, len(known))


def picked_roles(
    guild: discord.Guild, form, field: str, errors: dict[str, str], known: Collection[int], everyone: str
) -> list[int]:
    """The roles ticked, each checked to be in this server. One already saved (`known`) that has since been deleted may stay ticked, so saving doesn't fail over it. `everyone` says why @everyone can't be added."""
    ids = ticked(form, field)
    roles = [role_id for role_id in ids if role_id and (role_id in known or guild.get_role(role_id) is not None)]
    if guild.id in roles and guild.id not in known:
        errors[field] = everyone
    elif len(roles) != len(ids):
        errors[field] = "One of those roles isn't in the server any more. Refresh the page and pick again."
    elif len(roles) > most_picked(known):
        errors[field] = f"Pick at most {MAX_RULE_TARGETS} roles."
    return roles


def picked_people(
    guild: discord.Guild, form, kept_field: str, added_field: str, errors: dict[str, str], known: Collection[int]
) -> list[int]:
    """The members left ticked in `kept_field` ("" for none) with the ones typed in `added_field`. What is typed is only looked up when it isn't more than can be picked."""
    ids = ticked(form, kept_field) if kept_field else []
    kept = [user_id for user_id in ids if user_id]
    text = str(form.get(added_field, ""))
    typed = typed_people(text)
    too_many = f"Pick at most {MAX_RULE_TARGETS} members."
    if len(text) > TYPED_LENGTH:
        errors[added_field] = f"That's over {TYPED_LENGTH:,} characters. Add them in a few goes."
        return kept
    if len(typed) > MAX_RULE_TARGETS:
        errors[added_field] = too_many
        return kept
    added, unknown = find_people(guild, typed)
    people = list(dict.fromkeys([*kept, *added]))
    if unknown:
        errors[added_field] = (
            f"Couldn't find {', '.join(unknown[:5])}. Use their user ID, a mention or their exact username."
        )
    elif len(kept) != len(ids):
        errors[added_field] = "One of the members ticked isn't a user ID. Refresh the page and pick again."
    elif len(people) > most_picked(known):
        errors[added_field] = too_many
    return people


def picked_channels(
    guild: discord.Guild,
    member: discord.Member,
    form,
    field: str,
    include_categories: bool,
    errors: dict[str, str],
    known: Collection[int],
) -> list[int]:
    """The channels ticked, each checked to be in this server and seen by `member`. One already saved that has since been deleted, or that they can't see, may stay ticked (`known`, the list as it is saved now), so saving doesn't fail over it."""
    ids = ticked(form, field)
    channels = [cid for cid in ids if cid and (valid_channel(guild, member, cid, include_categories) or cid in known)]
    if len(channels) != len(ids):
        errors[field] = (
            "One of those channels isn't in the server any more, or you or WordCounter can't see it. Refresh the page and pick again."
        )
    elif len(channels) > most_picked(known):
        errors[field] = f"Pick at most {MAX_RULE_TARGETS} channels."
    return channels


# What's counted, Who & where, Replies & display.


def rules_page(
    request: web.Request,
    guild: discord.Guild,
    member: discord.Member,
    rules: ServerRules,
    page: str,
    typed=None,
    errors=None,
    notice=None,
    status: int = 200,
) -> web.Response:
    title, groups, intro, lists = PAGES[page]
    settings = rules.settings
    typed_ids = (
        (lambda field: [cid for cid in (whole_number(v) for v in typed.getall(field, [])) if cid])
        if typed is not None
        else None
    )
    context: dict[str, Any] = {
        "page": page,
        "title": title,
        "intro": intro,
        "errors": errors or {},
        # A page that comes back with a problem keeps what it was first opened with.
        "seen": typed.get("seen", "") if typed is not None else seen_text(settings, page_fields(page)),
        "groups": [
            {"key": group, "title": GROUPS[group], "fields": setting_fields(settings, group, typed, errors)}
            for group in groups
        ],
        "nothing_counted": page == "counted" and not settings.counts_anything(),
        "voice_counted": settings.track_voice,
    }
    if "ignored_roles" in lists:
        context["roles"] = roles_to_pick(guild, typed_ids("ignored_role") if typed_ids else settings.ignored_roles)
        context["people"] = people_options(guild, typed_ids("ignored_user") if typed_ids else settings.ignored_users)
        context["people_typed"] = typed.get("add_users", "") if typed is not None else ""
    if "command_channels" in lists:
        picked = typed_ids("command_channel") if typed_ids else settings.command_channels
        context["channels"] = channel_options(guild, member, picked, include_categories=False)
    return render(
        request,
        "server_rules.html",
        "dashboard",
        status=status,
        notice=notice,
        **context,
        **guild_context(guild, True, page),
    )


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/rules/{page:counted|who|voice|display}")
async def rules_get(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    rules = await request.app["bot"].db.get_rules(guild.id)
    return rules_page(request, guild, member, rules, request.match_info["page"])


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/rules/{page:counted|who|voice|display}")
async def rules_post(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    page = request.match_info["page"]
    db = request.app["bot"].db
    form = await post_form(request)
    _, groups, _, lists = PAGES[page]
    # The lists are looked at against what is saved. A page without any needs nothing read before the save, which reads the settings itself.
    rules = await db.get_rules(guild.id) if lists else None
    saved = rules.settings if rules else GuildRules()
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for setting in SETTINGS:
        if setting.group not in groups:
            continue
        raw = ("1" if setting.name in form else "0") if setting.kind == "bool" else form.get(setting.name, "")
        try:
            changes[setting.name] = setting_value(setting, raw)
        except ValueError as error:
            errors[setting.name] = str(error)
    opened = seen_in(form, saved, page_fields(page))
    if opened is not None:
        changes = {name: value for name, value in changes.items() if value != getattr(opened, name)}
    saved_lists: dict[str, list[int]] = {}
    if "ignored_roles" in lists:
        saved_lists["ignored_roles"] = picked_roles(
            guild, form, "ignored_role", errors, saved.ignored_roles, EVERYONE_IGNORED
        )
        saved_lists["ignored_users"] = picked_people(
            guild, form, "ignored_user", "add_users", errors, saved.ignored_users
        )
    if "command_channels" in lists:
        saved_lists["command_channels"] = picked_channels(
            guild, member, form, "command_channel", False, errors, known=saved.command_channels
        )
    if not errors:
        try:
            await db.save_settings(guild.id, changes, base=opened, **saved_lists)
        except ValueError as error:
            errors["_"] = str(error)
    if errors:
        rules = rules or await db.get_rules(guild.id)
        return problem(
            request,
            errors,
            lambda notice: rules_page(
                request, guild, member, rules, page, typed=form, errors=errors, notice=notice, status=400
            ),
        )
    return done(request, guild.id, f"rules/{page}", "counting_saved")


# Keyword rules.


def keyword_url(guild_id: int, keyword: str | None) -> str:
    return f"/dashboard/{guild_id}/keywords" + (
        f"?{urlencode({'keyword': keyword}, quote_via=quote)}#rule" if keyword else ""
    )


def fits_alerts(guild: discord.Guild, member: discord.Member, channel: Any) -> bool:
    """Whether `member` may pick `channel` for a keyword's alerts: they can see it, and WordCounter can post in it."""
    return channel.type in ALERT_CHANNEL_TYPES and member_can_see(member, channel) and can_post_in(channel, guild.me)


def alert_options(guild: discord.Guild, member: discord.Member, saved: int) -> list[dict[str, Any]]:
    """The channels `member` can pick for a keyword's alerts, by category. The saved one is there as well when it wouldn't be, by its ID when it is gone or they can't see it, so saving the rule for something else doesn't move its alerts."""
    groups = []
    for category, channels in guild.by_category():
        fitting = [
            {"id": channel.id, "label": channel_label(guild, channel.id, member)}
            for channel in channels
            if fits_alerts(guild, member, channel)
        ]
        if fitting:
            groups.append({"label": category_heading(category, member), "options": fitting})
    if saved and all(option["id"] != saved for group in groups for option in group["options"]):
        groups.insert(
            0, {"label": "Saved now", "options": [{"id": saved, "label": channel_label(guild, saved, member)}]}
        )
    return groups


def alert_problem(guild: discord.Guild, member: discord.Member, rule: KeywordRule) -> str:
    """Why a keyword's alerts aren't posted in the channel saved for them, or nothing."""
    channel_id = rule.alert_channel_id
    if not channel_id or rule.alert_mode == "off" or guild.me is None:
        return ""
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        return "The channel for these alerts was deleted, so they aren't sent. Pick another one."
    if can_post_in(channel, guild.me):
        return ""
    return f"WordCounter can't post in {channel_label(guild, channel_id, member)}, so these alerts aren't sent. Give it View Channel and Send Messages there, or pick another channel."


def turned_back(rule: KeywordRule, field: str, mode: str, form) -> bool:
    """Whether a mode was turned around on a page that came back with its list unticked, and then turned back to what `rule` has. That page didn't show the list, so it is kept beside what was ticked there: nobody chose to empty it."""
    return FRESH[field] in form and mode == getattr(rule, field) and mode in OPPOSITE_MODES[field]


def typed_rule(rule: KeywordRule, typed) -> tuple[KeywordRule, set[str]]:
    """The rule as a form that came back with a problem shows it, over the one it was opened with, and which modes were turned around on it (`rules.turned_around`). A list ticked before its mode was turned around isn't ticked any more, and is again once the mode is turned back (`turned_back`)."""

    def ids(field: str) -> frozenset[int]:
        return frozenset(value for value in ticked(typed, field) if value)

    modes = {name: str(typed.get(name, getattr(rule, name))) for name in OPPOSITE_MODES}
    turned = {name for name, mode in modes.items() if turned_around(rule, name, mode)}
    carried = {name for name in turned if FRESH[name] not in typed}
    channels_back, people_back = (
        turned_back(rule, name, modes[name], typed) for name in ("channel_mode", "people_mode")
    )
    alert_channel = whole_number(typed.get("alert_channel", ""))
    shown_rule = replace(
        rule,
        **modes,
        match_mode=typed.get("match_mode", rule.match_mode),
        case_sensitive="case_sensitive" in typed,
        once_per_message="once_per_message" in typed,
        alert_mode=typed.get("alert_mode", rule.alert_mode),
        alert_channel_id=alert_channel or 0,
        channels=ids("channel") - rule.channels
        if "channel_mode" in carried
        else ids("channel") | (rule.channels if channels_back else frozenset()),
        roles=ids("role") - rule.roles
        if "people_mode" in carried
        else ids("role") | (rule.roles if people_back else frozenset()),
        users=frozenset() if "people_mode" in carried else ids("user") | (rule.users if people_back else frozenset()),
    )
    return shown_rule, turned


def keyword_editor(guild: discord.Guild, member: discord.Member, rule: KeywordRule, typed=None) -> dict[str, Any]:
    """The rule builder's fields for one keyword, holding what was typed when the form comes back with a problem."""
    kept, turned = rule, set()
    seen = typed.get("seen", "") if typed is not None else seen_text(rule, RULE_FIELDS)
    if typed is not None:
        rule = seen_in(typed, rule, RULE_FIELDS) or rule
    # What the page's script compares a newly picked mode with.
    opened_modes = {name: getattr(rule, name) for name in OPPOSITE_MODES}
    if typed is not None:
        rule, turned = typed_rule(rule, typed)
    return {
        "rule": rule,
        "seen": seen,
        "own_rule": bool(rule_badges(kept)),
        "opened_modes": opened_modes,
        # The page comes back after a mode was turned around with the old ticks gone, so what is ticked when it is sent again was ticked after that.
        "turned": turned,
        "fresh": FRESH,
        "opposites": OPPOSITE_MODES,
        "match_modes": MATCH_MODES,
        "channel_modes": CHANNEL_MODES,
        "people_modes": PEOPLE_MODES,
        "alert_modes": ALERT_MODES,
        "channels": channel_options(guild, member, rule.channels, include_categories=True),
        "roles": roles_to_pick(guild, rule.roles),
        "people": people_options(guild, rule.users),
        "alert_channels": alert_options(guild, member, kept.alert_channel_id),
        "alert_problem": alert_problem(guild, member, kept),
        "alert_step": typed.get("alert_step", rule.alert_step) if typed is not None else rule.alert_step,
        "alert_cooldown": typed.get("alert_cooldown", rule.alert_cooldown)
        if typed is not None
        else rule.alert_cooldown,
        "alert_reaction": typed.get("alert_reaction", rule.alert_reaction)
        if typed is not None
        else rule.alert_reaction,
        "add_users": typed.get("add_users", "") if typed is not None else "",
        "step_range": ALERT_STEP_RANGE,
        "cooldown_range": ALERT_COOLDOWN_RANGE,
    }


def keywords_page(
    request: web.Request,
    guild: discord.Guild,
    member: discord.Member,
    rules: ServerRules,
    selected: str | None,
    typed=None,
    errors=None,
    notice=None,
    status: int = 200,
    add_typed: str = "",
) -> web.Response:
    rule = rules.keyword(selected) if selected else None
    rows = [
        {
            "keyword": item.keyword,
            # A server's own emoji is written by its name, as only Discord shows the picture for its code.
            "badges": [EMOJI_CODE.sub(r":\1:", badge) for badge in rule_badges(item)],
            "url": keyword_url(guild.id, item.keyword),
            "selected": rule is not None and item.keyword == rule.keyword,
        }
        for item in rules.keywords
    ]
    return render(
        request,
        "server_keywords.html",
        "dashboard",
        status=status,
        notice=notice,
        rows=rows,
        editor=keyword_editor(guild, member, rule, typed) if rule else None,
        errors=errors or {},
        add_typed=add_typed,
        keywords_per_server=KEYWORDS_PER_SERVER,
        keywords_on=rules.settings.track_keywords,
        missing=selected if selected and rule is None else None,
        **guild_context(guild, True, "keywords"),
    )


def whole_field(form, name: str, low: int, high: int, label: str, errors: dict[str, str], saved: int) -> int:
    """The number typed in a field, or `saved` with a problem in `errors` when it can't be used. A field that wasn't sent keeps what is saved: the script leaves out the ones the picked choice hides."""
    if name not in form:
        return saved
    number = whole_number(str(form[name]).replace(",", "").strip())
    if number is None:
        errors[name] = f"{label} must be a whole number."
    elif not low <= number <= high:
        errors[name] = f"{label} must be between {low:,} and {high:,}."
    else:
        return number
    return saved


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/keywords")
async def keywords_get(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    rules = await request.app["bot"].db.get_rules(guild.id)
    return keywords_page(request, guild, member, rules, request.query.get("keyword"))


async def add_typed_keywords(db: Any, guild_id: int, typed: str) -> tuple[str, KeywordChange | None]:
    """Adds the keywords typed in the "Add keywords" box. Returns (which of `MESSAGES` says what came of it, the change, or None when there was nothing to add)."""
    if len(typed) > TYPED_LENGTH:
        return "keywords_too_much", None
    keywords = parse_keywords(typed)
    if not keywords:
        return "no_keywords", None
    change = await db.add_keywords(guild_id, keywords)
    if change.added:
        if change.left_out():
            return "keywords_added_some", change
        return "keywords_added_new" if change.known else "keywords_added", change
    if change.no_room:
        return "keywords_full", change
    return "keywords_over_limit" if change.too_long else "keywords_known", change


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/keywords")
async def keywords_post(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    db = request.app["bot"].db
    form = await post_form(request)
    action = form.get("action")
    if action == "add":
        typed = str(form.get("keywords", ""))
        result, change = await add_typed_keywords(db, guild.id, typed)
        if change is not None and change.added:
            return done(request, guild.id, "keywords", result, anchor="rule", keyword=change.added[0])
        why = MESSAGES[result][1]
        errors = {"_": why, "keywords": why}
        rules_now = await db.get_rules(guild.id)
        return problem(
            request,
            errors,
            lambda notice: keywords_page(
                request, guild, member, rules_now, None, errors=errors, notice=notice, status=400, add_typed=typed
            ),
        )
    rules_now = await db.get_rules(guild.id)
    keyword = str(form.get("keyword", ""))
    current = rules_now.keyword(keyword)
    if current is None:
        return done(request, guild.id, "keywords", "keyword_gone")
    if action == "remove":
        # A keyword still under the default rule loses nothing with it.
        if rule_badges(current) and form.get("confirm") != "yes":
            return done(request, guild.id, "keywords", "confirm_rule", keyword=current.keyword)
        await db.remove_keywords(guild.id, [current.keyword])
        return done(request, guild.id, "keywords", "keyword_removed")
    if action != "rule":
        return done(request, guild.id, "keywords", "bad_action")
    # The form is read against the rule it was opened with; save_keyword_rule puts what was changed on it over the rule as it is saved now.
    opened = seen_in(form, current, RULE_FIELDS)
    kept = current
    current = opened or current
    errors: dict[str, str] = {}
    alert_mode = str(form.get("alert_mode", ""))
    # A number only matters to the choice that goes by it. Under another one it is saved when it can be, and holds nothing up when it can't.
    unused: dict[str, str] = {}
    step = whole_field(
        form,
        "alert_step",
        *ALERT_STEP_RANGE,
        "The milestone",
        errors if alert_mode == "milestone" else unused,
        current.alert_step,
    )
    cooldown = whole_field(
        form,
        "alert_cooldown",
        *ALERT_COOLDOWN_RANGE,
        "The cooldown",
        errors if alert_mode == "every" else unused,
        current.alert_cooldown,
    )
    picked_channel = str(form.get("alert_channel", current.alert_channel_id or "")).strip()
    alert_channel = whole_number(picked_channel or "0")
    if alert_channel is None or alert_channel not in (0, current.alert_channel_id, kept.alert_channel_id):
        channel = guild.get_channel(alert_channel or 0)
        if channel is None or not fits_alerts(guild, member, channel):
            errors["alert_channel"] = (
                "Pick a text, announcement or voice channel that you can see and WordCounter can post in, or the channel it was said in."
            )
    channel_mode = str(form.get("channel_mode", ""))
    switching_channels = turned_around(current, "channel_mode", channel_mode)
    # A list the picked mode doesn't go by is still in the form, only hidden, so what is in it isn't even looked at.
    channels = (
        frozenset(picked_channels(guild, member, form, "channel", True, errors, known=kept.channels))
        if channel_mode in LISTED_CHANNEL_MODES
        else frozenset()
    )
    if switching_channels and FRESH["channel_mode"] not in form:
        # Turned around, the ticks the form was opened with would mean the opposite, so only the ones made since count.
        channels -= current.channels
    elif turned_back(current, "channel_mode", channel_mode, form):
        channels |= current.channels
    people_mode = str(form.get("people_mode", ""))
    switching_people = turned_around(current, "people_mode", people_mode)
    if people_mode == "everyone":
        rule_roles = frozenset()
        rule_users = frozenset()
    elif switching_people and "people_fresh" not in form:
        # Switching between "only" and "ignore" drops the old mode's pre-ticked members and roles so a left-out member can't silently become a tracking target; only newly added members or newly ticked roles count.
        rule_roles = frozenset(picked_roles(guild, form, "role", errors, kept.roles, EVERYONE_PICKED)) - current.roles
        rule_users = frozenset(picked_people(guild, form, "", "add_users", errors, kept.users))
    else:
        # With people_fresh the old ticks were cleared at the switch (by the script, or on the page that came back), so every tick was made after it and is kept; save_keyword_rule still refuses a member moved straight from left out to counted.
        rule_roles = frozenset(picked_roles(guild, form, "role", errors, kept.roles, EVERYONE_PICKED))
        rule_users = frozenset(picked_people(guild, form, "user", "add_users", errors, kept.users))
        if turned_back(current, "people_mode", people_mode, form):
            rule_roles |= current.roles
            rule_users |= current.users
    rule = replace(
        current,
        match_mode=str(form.get("match_mode", "")),
        case_sensitive="case_sensitive" in form,
        once_per_message="once_per_message" in form,
        channel_mode=channel_mode,
        channels=channels,
        people_mode=people_mode,
        roles=rule_roles,
        users=rule_users,
        alert_mode=alert_mode,
        alert_step=step,
        alert_cooldown=cooldown,
        alert_reaction=qualify_emoji(str(form.get("alert_reaction", "")).strip()),
        alert_channel_id=alert_channel or 0,
    )
    if rule.alert_reaction and not is_emoji(rule.alert_reaction):
        errors["alert_reaction"] = "Type one emoji, or leave it empty for none."
    if channel_mode in LISTED_CHANNEL_MODES and not channels and "channel" not in errors:
        errors["channel"] = (
            "Switching between leaving channels out and counting only picked channels clears the previous list. Pick at least one channel or category and save again."
            if switching_channels
            else "Pick at least one channel or category to leave out, or count it wherever the server counts."
            if channel_mode == "exclude"
            else "Pick at least one channel or category to count it in, or count it wherever the server counts."
        )
    nobody = people_mode in OPPOSITE_MODES["people_mode"] and not (rule.roles or rule.users)
    if nobody and not {"role", "add_users"} & set(errors):
        errors["add_users"] = (
            "Switching between leaving members out and counting only picked members clears the previous list. Pick at least one role or member and save again."
            if switching_people
            else "Pick at least one role or member, or count everyone."
        )
    if not errors:
        trouble = validate_keyword_rule(rule)
        if trouble:
            errors["_"] = " ".join(trouble)
        else:
            saved = await db.save_keyword_rule(guild.id, rule, base=opened)
            if saved:
                errors["_"] = saved
    if errors:
        return problem(
            request,
            errors,
            lambda notice: keywords_page(
                request,
                guild,
                member,
                rules_now,
                current.keyword,
                typed=form,
                errors=errors,
                notice=notice,
                status=400,
            ),
        )
    return done(request, guild.id, "keywords", "keyword_rule_saved", anchor="rule", keyword=current.keyword)


# Quick setups.


def preset_preview(rules: ServerRules, key: str) -> dict[str, Any]:
    """What a quick setup would change from where the server is now: each setting's label with its value now and after, and how many keywords move to its channel mode. `pages` are the pages where what it sets can be changed."""
    title, text, wanted, channel_mode = PRESETS[key]
    changes, keywords = preset_changes(rules, key)
    groups = {SETTING_BY_NAME[name].group for name in wanted}
    pages = [(f"rules/{page}", name) for page, (name, shows, _, _) in PAGES.items() if groups & set(shows)]
    if channel_mode is not None:
        pages.append(("keywords", "Keywords"))
    return {
        "key": key,
        "title": title,
        "text": text,
        "changes": [
            {
                "label": SETTING_BY_NAME[name].label,
                "now": shown(name, getattr(rules.settings, name)),
                "after": shown(name, value),
            }
            for name, value in changes.items()
        ],
        "keywords": keywords,
        "same": not changes and not keywords,
        "pages": pages,
    }


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/presets")
async def presets_get(request: web.Request) -> web.Response:
    guild, _ = await manager_access(request)
    rules = await request.app["bot"].db.get_rules(guild.id)
    return render(
        request,
        "server_presets.html",
        "dashboard",
        presets=[preset_preview(rules, key) for key in PRESETS],
        **guild_context(guild, True, "presets"),
    )


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/presets")
async def presets_post(request: web.Request) -> web.Response:
    guild, _ = await manager_access(request)
    form = await post_form(request)
    key = form.get("preset")
    if key not in PRESETS:
        return done(request, guild.id, "presets", "bad_action")
    if form.get("confirm") != "yes":
        return done(request, guild.id, "presets", "confirm_needed")
    await request.app["bot"].db.apply_preset(guild.id, key)
    return done(request, guild.id, "presets", "preset_applied")


# Count lookup.


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/count")
async def count_get(request: web.Request) -> web.Response:
    """The website's /count: any stat or keyword, in the whole server, a channel or a category, for everyone or one member, over any time frame, as a total or the top members or channels. A lookup in a category reads only the channels this manager can see in it, and in a list of the server's channels the ones they can't see are one row. Read only, so it is a GET form that works without the script."""
    guild, viewer = await manager_access(request)
    bot = request.app["bot"]
    rules = await bot.db.get_rules(guild.id)
    settings = rules.settings
    query = request.query
    metrics = [{"value": key, "label": label} for key, label in lookup.METRIC_LABELS.items()]
    metrics += [
        {"value": lookup.KEYWORD_PREFIX + rule.keyword, "label": f"“{rule.keyword}”"} for rule in rules.keywords
    ]
    known = {item["value"] for item in metrics}
    form = {
        "what": query.get("what") if query.get("what") in known else "words",
        "channel": valid_channel(guild, viewer, query.get("channel"), include_categories=True),
        "member": str(query.get("member", ""))[:100].strip(),
        "timeframe": query.get("timeframe") if query.get("timeframe") in TIMEFRAMES else settings.default_timeframe,
        "start": query.get("from", "").strip()[:40],
        "end": query.get("to", "").strip()[:40],
        "view": query.get("view") if query.get("view") in lookup.VIEWS else "total",
        "scope": "global" if query.get("scope") == "global" else "server",
    }
    notice = None
    result = None
    member_id = None
    if query.get("what") and query["what"] not in known:
        what = (
            "That keyword isn't tracked any more"
            if query["what"].startswith(lookup.KEYWORD_PREFIX)
            else "That isn't something WordCounter counts"
        )
        notice = {"type": "error", "message": f"{what}, so nothing was looked up. Pick something else to count."}
    elif channel_gone(guild, viewer, query.get("channel"), include_categories=True):
        notice = {
            "type": "error",
            "message": "That channel isn't in this server any more, or you or WordCounter can't see it, so nothing was looked up. Pick another one.",
        }
    elif form["member"]:
        # One member, so the whole text is what was typed for them: a display name can have spaces.
        people, unknown = find_people(guild, [form["member"]])
        if unknown:
            notice = {
                "type": "error",
                "message": "Couldn't find that member. Use their user ID, a mention or their exact username.",
            }
        else:
            member_id = people[0]
    channel_ids, place = lookup.expand_channels(guild, form["channel"], escape=str, viewer=viewer)
    if notice is None:
        try:
            start, end = lookup.parse_day(form["start"] or None), lookup.parse_day(form["end"] or None)
            result = await lookup.run(
                bot.db,
                lookup.Query(
                    guild.id,
                    form["what"],
                    channel_ids,
                    member_id,
                    form["timeframe"],
                    start,
                    end,
                    form["scope"],
                    form["view"],
                    settings.utc_offset,
                ),
            )
        except ValueError as error:
            notice = {"type": "error", "message": str(error)}
    rows, more = [], ""
    if result is not None and not result.refused:
        found = result.rows
        if result.query.view == "members" and not settings.include_left:
            found = lookup.still_here(guild, found)
            if len(found) < len(result.rows):
                result.note = f"{result.note} {lookup.LEFT_UNRANKED}".strip()
        elif result.query.view == "channels":
            hidden = sum(amount for key, amount in found if is_unseen(guild, key, viewer))
            found = [(key, amount) for key, amount in found if not is_unseen(guild, key, viewer)]
            if hidden:
                found = sorted([*found, (None, hidden)], key=lambda row: -row[1])
        for rank, (key, amount) in enumerate(found[:COUNT_ROWS], start=1):
            if result.query.view == "members":
                row = {"member": person(guild, key, bot)}
            else:
                row = {"label": HIDDEN_CHANNELS if key is None else channel_label(guild, key, viewer)}
            rows.append({**row, "rank": rank, "amount": lookup.number(result.query.metric, amount)})
        if len(found) > COUNT_ROWS:
            # A ranking is read to its RANK_LIMIT, so one that long may have more.
            some = f"more than {len(found) - 1:,}" if len(result.rows) >= lookup.RANK_LIMIT else f"{len(found):,}"
            more = f"Top {COUNT_ROWS} of {some} {result.query.view}."
    who = None
    if result is not None and member_id is not None:
        # An ID can be typed for anyone, and only someone who is here or has something counted here is named, or this would look up the name of anybody WordCounter meets in other servers.
        counted_here = form["scope"] == "server" and result.total > 0
        known_here = counted_here or guild.get_member(member_id) is not None
        who = person(guild, member_id, bot)["name"] if known_here else str(member_id)
    picker = [{"label": None, "options": [{"id": "", "label": "The whole server"}]}] + channel_groups(
        guild, viewer, include_categories=True
    )
    return render(
        request,
        "server_count.html",
        "dashboard",
        notice=notice,
        form=form,
        metrics=metrics,
        timeframes=TIMEFRAMES,
        views=lookup.VIEWS,
        scopes=lookup.SCOPES,
        channel_picker=picker,
        result=result,
        rows=rows,
        more=more,
        who=who,
        tracking_off=form["scope"] == "server" and not await bot.db.has_tracking_enabled(guild.id),
        place="every server"
        if form["scope"] == "global"
        else (channel_label(guild, form["channel"], viewer) if place.startswith("<#") else place),
        left_out=form["scope"] != "global" and lookup.leaves_out(guild.get_channel(form["channel"] or 0), viewer),
        metric_label=lookup.metric_label(form["what"]),
        unit=lookup.unit,
        **guild_context(guild, True, "count"),
    )


# The counting settings as JSON.


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/api/settings")
async def settings_json(request: web.Request) -> web.Response:
    """The server's counting settings, lists and keyword rules, in the shape /settings and these pages read them, for scripts and for checking what is saved."""
    guild, _ = await manager_access(request)
    rules = await request.app["bot"].db.get_rules(guild.id)
    settings = rules.settings
    return web.json_response(
        {
            "guild_id": str(guild.id),
            "settings": {setting.name: getattr(settings, setting.name) for setting in SETTINGS},
            "lists": {
                name: [str(value) for value in sorted(getattr(settings, name))]
                for name in ("ignored_roles", "ignored_users", "command_channels")
            },
            "keywords": [
                {
                    "keyword": rule.keyword,
                    "match_mode": rule.match_mode,
                    "case_sensitive": rule.case_sensitive,
                    "once_per_message": rule.once_per_message,
                    "channel_mode": rule.channel_mode,
                    "channels": [str(c) for c in sorted(rule.channels)],
                    "people_mode": rule.people_mode,
                    "roles": [str(r) for r in sorted(rule.roles)],
                    "users": [str(u) for u in sorted(rule.users)],
                    "alert_mode": rule.alert_mode,
                    "alert_step": rule.alert_step,
                    "alert_cooldown": rule.alert_cooldown,
                    "alert_channel_id": str(rule.alert_channel_id) if rule.alert_channel_id else None,
                    "alert_reaction": rule.alert_reaction,
                }
                for rule in rules.keywords
            ],
        }
    )
