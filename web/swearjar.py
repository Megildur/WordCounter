"""The swear jar page of the dashboard, at /dashboard/{guild_id}/swearjar, for members with Manage Server.

The page shows the jar's settings, words, channel rules, roles and goal. One POST route handles every form on it, picking what to do from the `action` field, and redirects back with a `msg` code for the alert box. It uses the same database methods and rules (cogs/utils/jar.py) as /swearjar settings in Discord.
"""

from __future__ import annotations
from typing import Any, NamedTuple
from collections.abc import Awaitable, Callable
import discord
from aiohttp import web
from cogs.utils import resets
from cogs.utils.jar import (
    AMOUNT_LENGTH,
    GOAL_LABEL_LIMIT,
    OWN_WORDS_LIMIT,
    SAME_ROLE,
    SPAM_NOTE,
    WORDS_LENGTH,
    WORD_TABS,
    WordEdit,
    can_ping_everyone,
    default_counts,
    goal_channel_fits,
    goal_input,
    goal_percent,
    is_replaced,
    listed_words,
    money,
    moved_words,
    parse_amount,
    parse_prices,
    parse_tier,
    parse_tokens,
    parse_unit_cents,
    picked_changes,
    prices,
    removed_words,
    role_problem,
    saved_role_problem,
    tab_counts,
    tab_name,
    typed_name,
    utc_day,
    week_index,
    word_changes,
    word_tab,
    words_in_use,
)
from cogs.utils.rules import whole_number
from cogs.utils.server_settings import analysis_state, parse_keywords
from cogs.utils.swear_filter import DEFAULT_KEYS, Override, languages_for
from cogs.utils.swear_store import ROLE_COLUMNS
from cogs.utils.swear_words import LANGUAGE_COLUMNS, LANGUAGES, TIER_NAMES
from web.core import done, render
from web.dashboard import (
    channel_groups,
    channel_label,
    guild_context,
    manager_only,
    member_access,
    read_form,
    run_reset,
    save_jar,
    valid_channel,
)

routes = web.RouteTableDef()

# Form action to the kind of word change it makes. WORD_RESULTS gives the msg code shown after each kind.
WORD_ACTIONS = {"words_add": "add", "words_move": "tier", "words_drop": "remove", "words_back": "back"}
WORD_RESULTS = {"add": "words_saved", "tier": "words_moved", "remove": "words_dropped", "back": "words_back"}
RULE_ACTIONS = {"rule_include": "include", "rule_exclude": "exclude"}


def word_lists(settings: dict[str, Any], overrides: list[Override], tab: str) -> dict[str, Any]:
    """Builds what the Words tab shows for one language tab: each tier's price and words, the removed words, the tab and language switches, and the totals. `total` counts the words of languages that are on plus the server's own."""
    listed = listed_words(overrides, tab)
    tiers = [
        {"tier": tier, "name": TIER_NAMES[tier], "price": price, "money": money(settings, price), "words": listed[tier]}
        for tier, price in prices(settings).items()
    ]
    counts = tab_counts(overrides)
    sizes = default_counts()
    on = set(languages_for(settings))
    return {
        "tiers": tiers,
        "removed": removed_words(overrides, tab),
        "total": words_in_use(settings, counts),
        "added": sum(not gone and key not in DEFAULT_KEYS for key, _, gone in overrides),
        "moved": len(moved_words(overrides)),
        "tab": tab,
        "tab_name": tab_name(tab),
        "tab_off": tab in LANGUAGES and tab not in on,
        "tabs": [
            {"key": key, "name": tab_name(key), "count": counts[key], "off": key in LANGUAGES and key not in on}
            for key in WORD_TABS
        ],
        "languages": [
            {"code": code, "name": name, "on": code in on, "size": sizes[code]} for code, (name, _) in LANGUAGES.items()
        ],
    }


def role_options(
    guild: discord.Guild,
    member: discord.Member | None = None,
    *,
    single_holder: bool = False,
) -> list[dict[str, Any]]:
    roles = sorted(
        (role for role in guild.roles if role_problem(guild, role, member, single_holder=single_holder) is None),
        key=lambda role: -role.position,
    )
    return [{"id": role.id, "label": f"@{role.name}"} for role in roles]


def current_role_info(
    guild: discord.Guild, settings: dict[str, Any], column: str, member: discord.Member | None = None
) -> dict[str, Any] | None:
    """Describes the role saved in `column` (of `ROLE_COLUMNS`) so the UI can display and preserve it even when it is currently absent from `role_options`, which `assignable` says."""
    role_id = settings[column]
    if not role_id:
        return None
    role = guild.get_role(role_id)
    problem = saved_role_problem(guild, settings, column, member)
    label = f"@{role.name}" if role is not None else f"Deleted role ({role_id})"
    if problem and role is not None:
        problem = problem.replace(role.mention, label)
    # A role that is only in both places is still on the list to pick from.
    return {"id": role_id, "label": label, "problem": problem, "assignable": problem in (None, SAME_ROLE)}


def goal_channels(guild: discord.Guild, member: discord.Member, goal: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The channels `member` can pick for the goal's announcement. The saved one is always listed, by its ID when they or WordCounter can't see it, so the form can keep it."""
    channels = [channel for channel in guild.text_channels if goal_channel_fits(guild, member, goal, channel)]
    return [{"id": channel.id, "label": channel_label(guild, channel.id, member)} for channel in channels]


def goal_view(settings: dict[str, Any], goal: dict[str, Any] | None) -> dict[str, Any] | None:
    if goal is None:
        return None
    return {
        **goal,
        "progress_text": money(settings, goal["progress"]),
        "target_text": money(settings, goal["target"]),
        "target_input": goal_input(settings, goal),
        "percent": goal_percent(goal),
    }


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/swearjar")
async def swearjar(request: web.Request) -> web.Response:
    guild, member, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    bundle = await bot.db.jar_bundle(guild.id, include_goal=True)
    settings, overrides, rules, goal = (bundle[part] for part in ("settings", "overrides", "rules", "goal"))
    words = word_lists(settings, overrides, word_tab(request.query.get("lang")))
    analysis = await analysis_state(bot, guild.id)
    me = guild.me
    return render(
        request,
        "server_swearjar.html",
        "dashboard",
        jar=settings,
        tiers=words["tiers"],
        words=words,
        unit=money(settings, 1),
        has_overrides=bool(overrides),
        rules=[
            {"id": cid, "label": channel_label(guild, cid, member), "rule": rule} for cid, rule in sorted(rules.items())
        ],
        add_groups=channel_groups(guild, member, include_categories=True, exclude=tuple(rules)),
        potty_roles=role_options(guild, member, single_holder=True),
        clean_roles=role_options(guild, member),
        potty_current=current_role_info(guild, settings, "potty_role_id", member),
        clean_current=current_role_info(guild, settings, "clean_role_id", member),
        goal=goal_view(settings, goal),
        goal_channels=goal_channels(guild, member, goal),
        can_delete=bool(me and me.guild_permissions.manage_messages),
        can_manage_roles=bool(me and me.guild_permissions.manage_roles),
        analysis=analysis,
        spam_note=SPAM_NOTE,
        own_words_limit=OWN_WORDS_LIMIT,
        words_length=WORDS_LENGTH,
        goal_label_limit=GOAL_LABEL_LIMIT,
        amount_length=AMOUNT_LENGTH,
        **guild_context(guild, can_manage, "swearjar"),
    )


class Sent(NamedTuple):
    """A form that was sent from the page: by whom, in which server, and what is in it."""

    request: web.Request
    guild: discord.Guild
    member: discord.Member
    form: Any

    @property
    def db(self):
        return self.request.app["bot"].db

    async def saving[T](self, change: Awaitable[T], changed: Callable[[T], bool] = lambda _: True) -> T:
        """`save_jar` in this server. The goal is saved without it, because the jar keeps none of it in memory."""
        return await save_jar(self.request, self.guild.id, change, changed)


async def _switch(sent: Sent) -> str:
    today, turning_on = utc_day(), sent.form["action"] == "jar_on"
    await sent.saving(sent.db.jar_set_enabled(sent.guild.id, turning_on, today, week_index(today)))
    return "jar_on" if turning_on else "jar_off"


async def _mode(sent: Sent) -> str:
    delete = sent.form.get("mode") == "delete"
    if delete and not (sent.guild.me and sent.guild.me.guild_permissions.manage_messages):
        return "need_manage_messages"
    await sent.saving(sent.db.jar_update(sent.guild.id, delete_mode=int(delete)))
    return "jar_mode_saved"


async def _fines(sent: Sent) -> str:
    form = sent.form
    currency = form.get("currency")
    if currency not in ("money", "tokens"):
        currency = (await sent.db.jar_settings(sent.guild.id))["currency"]
    new_prices = parse_prices([str(form.get(f"tier{n}", "")) for n in (1, 2, 3)])
    if currency == "money":
        cents = parse_unit_cents(str(form.get("unit", "")))
        extra = {"unit_cents": cents} if cents else None
    else:
        extra = parse_tokens(
            str(form.get("token_name", "")), str(form.get("token_plural", "")), str(form.get("tokens_per_unit", ""))
        )
    if new_prices is None or extra is None:
        return "bad_fines"
    await sent.saving(sent.db.jar_update(sent.guild.id, currency=currency, **new_prices, **extra))
    return "fines_saved"


async def _language(sent: Sent) -> str:
    column = LANGUAGE_COLUMNS.get(sent.form.get("lang"))
    if column is None:
        return "bad_action"
    turning_on = sent.form.get("state") == "on"
    # At least one language has to stay on, checked under the server's database lock as in the Discord menu.
    if not await sent.saving(sent.db.jar_set_language(sent.guild.id, column, turning_on), bool):
        return "need_language"
    return "language_on" if turning_on else "language_off"


async def _words(sent: Sent) -> str:
    form = sent.form
    action = WORD_ACTIONS[form["action"]]
    tier = parse_tier(str(form.get("tier", ""))) if action in ("add", "tier") else None

    async def edit_words(plan) -> WordEdit:
        change = sent.db.jar_edit_words(sent.guild.id, plan)
        return await sent.saving(change, lambda edit: bool(edit.changes or edit.forget))

    if action == "add":
        if tier is None:
            return "bad_tier"
        words = parse_keywords(str(form.get("words", ""))[:WORDS_LENGTH])
        edit = await edit_words(
            lambda overrides, settings: word_changes(action, words, tier, overrides, languages_for(settings))
        )
        if edit.full:
            return "words_full"
        return "words_skipped" if edit.skipped else WORD_RESULTS[action]
    # Words arrive as list keys.
    keys = dict.fromkeys(form.getall("word", []))
    if not keys:
        return "no_words_selected"
    if action == "tier" and tier is None:
        return "bad_tier"
    edit = await edit_words(lambda overrides, _: picked_changes(action, keys, tier, overrides))
    return WORD_RESULTS[action] if len(edit.skipped) < len(keys) else "no_words_selected"


async def _restore_words(sent: Sent) -> str:
    if sent.form.get("confirm") != "yes":
        return "confirm_needed"
    await sent.saving(sent.db.jar_reset_words(sent.guild.id))
    return "words_restored"


async def _add_rules(sent: Sent) -> str:
    picked = (valid_channel(sent.guild, sent.member, value, True) for value in sent.form.getall("channel", []))
    ids = [cid for cid in picked if cid]
    if not ids:
        return "nothing_selected"
    await sent.saving(sent.db.jar_set_channel_rule(sent.guild.id, ids, RULE_ACTIONS[sent.form["action"]]))
    return "rules_saved"


async def _remove_rule(sent: Sent) -> str:
    # A channel that is gone or can't be seen any more is still taken off, so it only has to be a number.
    channel_id = whole_number(sent.form.get("channel"))
    if not channel_id:
        return "bad_action"
    await sent.saving(sent.db.jar_set_channel_rule(sent.guild.id, [channel_id], None))
    return "rules_saved"


async def _age_restricted(sent: Sent) -> str:
    skipped = (await sent.db.jar_settings(sent.guild.id))["skip_age_restricted"]
    await sent.saving(sent.db.jar_update(sent.guild.id, skip_age_restricted=int(not skipped)))
    return "rules_saved"


async def _roles(sent: Sent) -> str:
    guild = sent.guild
    updates: dict[str, int | None] = {}
    for column in ROLE_COLUMNS:
        raw = sent.form.get(column)
        # Missing field or explicit "keep" preserves the currently saved role (prevents saving one role from silently wiping an unassignable other role).
        if raw is None or raw == "keep":
            continue
        if raw == "":
            updates[column] = None
            continue
        role_id = whole_number(raw)
        if not role_id or role_problem(
            guild, guild.get_role(role_id), sent.member, single_holder=(column == "potty_role_id")
        ):
            return "role_problem"
        updates[column] = role_id
    if updates and not await sent.saving(sent.db.jar_set_roles(guild.id, **updates), bool):
        return "same_role"
    return "roles_saved"


async def _goal_update(sent: Sent) -> str:
    """Updates an active goal's announcement channel and @everyone ping without resetting progress."""
    _, guild, member, form = sent
    goal = await sent.db.jar_goal(guild.id)
    if not goal or goal.get("completed_at"):
        return "no_goal"
    raw_channel = form.get("channel")
    # A form without a channel leaves the goal's own as it is.
    picked: dict[str, int] = {}
    if raw_channel not in (None, ""):
        channel = guild.get_channel(whole_number(raw_channel) or 0)
        if not goal_channel_fits(guild, member, goal, channel):
            return "bad_goal_channel"
        picked["channel_id"] = channel.id
    else:
        channel = guild.get_channel(goal["channel_id"]) if goal.get("channel_id") else None
    ping = form.get("ping") == "yes"
    if ping and not can_ping_everyone(guild, channel):
        return "need_mention_everyone"
    return "goal_updated" if await sent.db.jar_update_goal(guild.id, **picked, ping=ping) else "no_goal"


async def _goal(sent: Sent) -> str:
    _, guild, member, form = sent
    settings, goal = await sent.db.jar_settings(guild.id), await sent.db.jar_goal(guild.id)
    label = typed_name(str(form.get("label", "")), GOAL_LABEL_LIMIT)
    target = parse_amount(settings, str(form.get("amount", "")))
    if not label or target is None:
        return "bad_goal"
    if is_replaced(goal) and form.get("confirm") != "yes":
        return "confirm_needed"
    raw_channel = form.get("channel")
    channel = None
    if raw_channel not in (None, ""):
        channel = guild.get_channel(whole_number(raw_channel) or 0)
        if not goal_channel_fits(guild, member, goal, channel):
            return "bad_goal_channel"
    ping = form.get("ping") == "yes"
    if ping and not can_ping_everyone(guild, channel):
        return "need_mention_everyone"
    # Saving a new goal starts from zero progress (explicitly confirmed above when replacing an active goal with progress).
    await sent.db.jar_set_goal(guild.id, label, target, channel.id if channel else None, ping)
    return "goal_saved"


async def _end_goal(sent: Sent) -> str:
    if sent.form.get("confirm") != "yes":
        return "confirm_needed"
    return "goal_ended" if await sent.db.jar_end_goal(sent.guild.id) else "no_goal"


async def _reset(sent: Sent) -> str:
    # What the jar keeps in memory is dropped by the reset itself.
    return await run_reset(sent.form, lambda: resets.reset_jar_all(sent.request.app["bot"], sent.guild.id), "jar_reset")


# What each form's `action` field does. Every one of these answers with the `msg` code to show.
ACTIONS: dict[str, Callable[[Sent], Awaitable[str]]] = {
    "jar_on": _switch,
    "jar_off": _switch,
    "mode": _mode,
    "fines": _fines,
    "language": _language,
    **dict.fromkeys(WORD_ACTIONS, _words),
    "words_restore": _restore_words,
    **dict.fromkeys(RULE_ACTIONS, _add_rules),
    "rule_remove": _remove_rule,
    "age_toggle": _age_restricted,
    "roles": _roles,
    "goal_update": _goal_update,
    "goal_set": _goal,
    "goal_end": _end_goal,
    "jar_reset": _reset,
}


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/swearjar")
async def swearjar_action(request: web.Request) -> web.Response:
    """Handles every form on the page. The `action` field picks what to do (`ACTIONS`), and the result code goes into the redirect as `msg`. A form with a bad CSRF token changes nothing and gets "expired_form"."""
    guild, member, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    form, csrf_ok = await read_form(request)
    result = "expired_form"
    if csrf_ok:
        action = ACTIONS.get(form.get("action"))
        result = "bad_action" if action is None else await action(Sent(request, guild, member, form))
    return done(request, guild.id, "swearjar", result, lang=word_tab(form.get("tab") if csrf_ok else None))
