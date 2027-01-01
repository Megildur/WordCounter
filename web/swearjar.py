"""The swear jar page of the dashboard, at /dashboard/{guild_id}/swearjar, for members with Manage Server.

The page shows the jar's settings, words, channel rules, roles and goal. One POST route handles every form on it, picking what to do from the `action` field. A saved form redirects back to the page with a `msg` code for the alert box, and one with a problem shows the page again with what was typed and what is wrong beside its field (the dashboard's script gets either as JSON). It uses the same database methods and rules (cogs/utils/jar.py) as /swearjar settings in Discord.
"""

from __future__ import annotations
import json
from typing import Any, NamedTuple
from collections.abc import Awaitable, Callable
import discord
from aiohttp import web
from cogs.utils import resets
from cogs.utils.jar import (
    AMOUNT_LENGTH,
    AMOUNT_LIMIT,
    GOAL_LABEL_LIMIT,
    OWN_WORDS_LIMIT,
    PRICE_LIMIT,
    SAME_ROLE,
    SPAM_NOTE,
    TOKENS_LIMIT,
    WORDS_FULL,
    WORDS_LENGTH,
    WORD_TABS,
    YOURS,
    WordEdit,
    can_announce,
    can_ping_everyone,
    default_counts,
    goal_channel_fits,
    goal_input,
    goal_percent,
    goal_problem,
    in_tab,
    is_replaced,
    listed_words,
    listens_in,
    money,
    moved_words,
    parse_amount,
    parse_price,
    parse_tier,
    parse_token_name,
    parse_tokens_per_unit,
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
from cogs.utils.server_settings import AnalysisState, analysis_running, parse_keywords
from cogs.utils.swear_filter import DEFAULT_KEYS, WORD_LIMIT, Override, languages_for
from cogs.utils.swear_store import ROLE_COLUMNS, SAME_START
from cogs.utils.swear_words import LANGUAGE_COLUMNS, LANGUAGES, TIER_NAMES
from web.core import done, post_form, problem, render, wants_json
from web.dashboard import (
    channel_groups,
    channel_label,
    guild_context,
    manager_access,
    role_options,
    run_reset,
    save_jar,
    valid_channel,
)

routes = web.RouteTableDef()

# Form action to the kind of word change it makes to the ticked words. WORD_RESULTS gives the msg code shown after each kind, and ADD_RESULTS the one after typed words: by whether any was added, and whether any was moved.
WORD_ACTIONS = {"words_move": "tier", "words_drop": "remove", "words_back": "back"}
WORD_RESULTS = {"tier": "words_moved", "remove": "words_dropped", "back": "words_back"}
ADD_RESULTS = {
    (True, False): "words_saved",
    (True, True): "words_saved_moved",
    (False, True): "words_retiered",
    (False, False): "words_known",
}
WORD_SHAPE = f"A word has to start with a letter, end with a letter or a digit (with or without a * after it) and be {WORD_LIMIT} characters or less."
# How many of the words that can't be used are named.
SKIPPED_NAMED = 10
PICK_TIER = "Pick a tier first."
RULE_ACTIONS = {"rule_include": "include", "rule_exclude": "exclude"}
ROLE_NAMES = {"potty_role_id": "Potty Mouth role", "clean_role_id": "Clean streak role"}

# The fields of the fines form: the setting each one is saved in, what reads it, and what is wrong when that finds nothing. FINE_COLUMNS holds what a unit is worth, by the currency it is for.
FineFields = dict[str, tuple[str, Callable[[str], Any], str]]
FINE_COLUMNS: dict[str, FineFields] = {
    "money": {"unit": ("unit_cents", parse_unit_cents, "Type an amount from 0.01 to 1,000, like 0.25.")},
    "tokens": {
        "tokens_per_unit": (
            "tokens_per_unit",
            parse_tokens_per_unit,
            f"Type a whole number from 1 to {TOKENS_LIMIT:,}.",
        ),
        "token_name": ("token_name", parse_token_name, "Type the name for one token."),
        "token_plural": ("token_plural", parse_token_name, "Type the name for more than one."),
    },
}
PRICE_COLUMNS: FineFields = {
    f"tier{tier}": (f"tier{tier}", parse_price, f"Type a whole number from 1 to {PRICE_LIMIT:,}.")
    for tier in TIER_NAMES
}
# What the fines form is opened with.
FINE_SETTINGS = (
    "currency",
    *(column for group in (*FINE_COLUMNS.values(), PRICE_COLUMNS) for column, *_ in group.values()),
)


def word_lists(settings: dict[str, Any], overrides: list[Override], tab: str) -> dict[str, Any]:
    """Builds what the Words tab shows for one language tab: each tier's price and words, the removed words, the tab and language switches, and the totals. `added`, `moved` and `taken_off` count the server's changes in every tab, and `total` counts the words of languages that are on plus the server's own."""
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
        "taken_off": len(removed_words(overrides)),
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


def role_named(problem: str, role: discord.Role | None) -> str:
    """A problem with a role as a page shows it: with the role's name in place of its mention, which only Discord shows as one. The name stands between the characters that set it apart (U+2068 and U+2069, what `<bdi>` does), so one written from right to left doesn't turn the sentence around it."""
    return problem if role is None else problem.replace(role.mention, f"\u2068@{role.name}\u2069")


def current_role_info(
    guild: discord.Guild, settings: dict[str, Any], column: str, member: discord.Member | None = None
) -> dict[str, Any] | None:
    """Describes the role saved in `column` (of `ROLE_COLUMNS`) so the page can show and keep it even when it can't be picked now, which `assignable` says."""
    role_id = settings[column]
    if not role_id:
        return None
    role = guild.get_role(role_id)
    problem = saved_role_problem(guild, settings, column, member)
    label = f"@{role.name}" if role is not None else f"Deleted role ({role_id})"
    if problem:
        problem = role_named(problem, role)
    # A role that is only in both places is still on the list to pick from.
    return {"id": role_id, "label": label, "problem": problem, "assignable": problem in (None, SAME_ROLE)}


def goal_channels(guild: discord.Guild, member: discord.Member, goal: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The channels `member` can pick for the goal's announcement. The saved one is always listed, by its ID when they or WordCounter can't see it, so the form can keep it."""
    channels = [channel for channel in guild.text_channels if goal_channel_fits(guild, member, goal, channel)]
    return [{"id": channel.id, "label": channel_label(guild, channel.id, member)} for channel in channels]


def counted_in(settings: dict[str, Any]) -> str:
    """What the jar's amounts are typed in."""
    return "dollars" if settings["currency"] == "money" else settings["token_plural"]


def goal_view(settings: dict[str, Any], goal: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the page shows of the server's goal. `opened` is what the form for its announcement is opened with."""
    if goal is None:
        return None
    return {
        **goal,
        "opened": seen_text({"channel_id": goal["channel_id"], "ping": bool(goal["ping"])}),
        "asks": is_replaced(goal),
        "progress_text": money(settings, goal["progress"]),
        "target_text": money(settings, goal["target"]),
        "target_input": goal_input(settings, goal),
        "percent": goal_percent(goal),
    }


def needs_attention(guild: discord.Guild, bundle: dict[str, Any]) -> list[tuple[str, str, str]]:
    """What keeps the jar from doing what it is set to do, for the top of the page: each as (what is wrong, the address of the place to put it right, that place's name). Whether the reader may change it plays no part."""
    settings, rules, goal = bundle["settings"], bundle["rules"], bundle["goal"]
    found = []
    if not bundle["watched"] and "include" not in rules.values():
        found.append(
            (
                f"{listens_in(bundle['watched'], bundle['ignored'], rules)}.",
                f"/dashboard/{guild.id}/settings",
                "Tracking & channels",
            )
        )
    if settings["delete_mode"] and guild.me and not guild.me.guild_permissions.manage_messages:
        lacks = "WordCounter can't delete messages, because it doesn't have the Manage Messages permission."
        found.append((lacks, "#jar-mode-title", "Reactions"))
    for column, name in ROLE_NAMES.items():
        if problem_text := saved_role_problem(guild, settings, column):
            told = role_named(problem_text, guild.get_role(settings[column]))
            found.append((f"{name}: {told}", "#jar-roles-title", "Roles"))
    if goal and not goal["completed_at"] and (trouble := goal_problem(guild, goal)):
        found.append((f"Goal: {trouble}", "#jar-goal-title", "Goal"))
    return found


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/swearjar")
async def swearjar(request: web.Request) -> web.Response:
    guild, member = await manager_access(request)
    return _page(request, guild, member, await _read(request, guild), word_tab(request.query.get("lang")))


async def _read(request: web.Request, guild: discord.Guild) -> dict[str, Any]:
    """What the page shows of the server's jar, read in one round trip: `jar_bundle` with the goal and the tracking settings, and with the server's analysis as an `AnalysisState`."""
    bot = request.app["bot"]
    bundle = await bot.db.jar_bundle(guild.id, include_goal=True, include_tracking=True, include_analysis=True)
    return bundle | {"analysis": AnalysisState(analysis_running(bot, guild.id), bundle["analysis"])}


def _page(
    request: web.Request,
    guild: discord.Guild,
    member: discord.Member,
    bundle: dict[str, Any],
    tab: str,
    *,
    typed: Any = None,
    errors: dict[str, str] | None = None,
    notice: dict[str, str] | None = None,
    status: int = 200,
) -> web.Response:
    """The page, with the word list `tab` open. `typed` is a form that comes back with `errors`, shown as it was sent."""
    settings, overrides, rules, goal = (bundle[part] for part in ("settings", "overrides", "rules", "goal"))
    words = word_lists(settings, overrides, tab)
    me = guild.me

    def form(*actions: str) -> FormShown:
        """What the form that sends one of these actions is filled in with."""
        back = typed is not None and typed.get("action") in actions
        return FormShown(typed, errors) if back else FormShown()

    return render(
        request,
        "server_swearjar.html",
        "dashboard",
        status,
        notice,
        form=form,
        jar=settings,
        fines_opened=seen_text({name: settings[name] for name in FINE_SETTINGS}),
        roles_opened=seen_text({column: settings[column] for column in ROLE_COLUMNS}),
        tiers=words["tiers"],
        words=words,
        unit=money(settings, 1),
        has_overrides=bool(overrides),
        rules=[
            {"id": cid, "label": channel_label(guild, cid, member), "rule": rule} for cid, rule in sorted(rules.items())
        ],
        add_groups=channel_groups(guild, member, include_categories=True, exclude=tuple(rules)),
        potty_roles=role_options(guild, lambda role: role_problem(guild, role, member, single_holder=True) is None),
        clean_roles=role_options(guild, lambda role: role_problem(guild, role, member) is None),
        potty_current=current_role_info(guild, settings, "potty_role_id", member),
        clean_current=current_role_info(guild, settings, "clean_role_id", member),
        goal=goal_view(settings, goal),
        goal_channels=goal_channels(guild, member, goal),
        goal_trouble=goal_problem(guild, goal) if goal and not goal["completed_at"] else None,
        counted_in=counted_in(settings),
        can_delete=bool(me and me.guild_permissions.manage_messages),
        can_manage_roles=bool(me and me.guild_permissions.manage_roles),
        analysis=bundle["analysis"],
        attention=needs_attention(guild, bundle),
        listens_in=listens_in(bundle["watched"], bundle["ignored"], rules),
        tracking=bool(bundle["watched"]),
        spam_note=SPAM_NOTE,
        own_words_limit=OWN_WORDS_LIMIT,
        words_length=WORDS_LENGTH,
        goal_label_limit=GOAL_LABEL_LIMIT,
        amount_length=AMOUNT_LENGTH,
        **guild_context(guild, True, "swearjar"),
    )


class Saved(NamedTuple):
    """What a form that was carried out answers when the page should open on another word list than it had: the `msg` code to show, and that list."""

    code: str
    tab: str


class Refused(NamedTuple):
    """Why nothing was saved: what is wrong, by the form's field, with "_" for the form as a whole. `fields` are what the script puts into the form for its next try: values that are out of date by now, such as which goal runs."""

    errors: dict[str, str]
    fields: dict[str, str] | None = None


class FormShown:
    """What a form on the page is filled in with: what was typed when it comes back with a problem, and what is saved otherwise."""

    def __init__(self, typed: Any = None, errors: dict[str, str] | None = None) -> None:
        self.typed, self.errors = typed, errors or {}

    def text(self, name: str, saved: Any) -> Any:
        return saved if self.typed is None else self.typed.get(name, "")

    def ticks(self, name: str) -> list[str]:
        return [] if self.typed is None else self.typed.getall(name, [])

    def picked(self, name: str, value: Any, saved: bool = False) -> bool:
        """Whether the box or the choice `value` of `name` is ticked."""
        return saved if self.typed is None else str(value) in self.typed.getall(name, [])


def seen_text(values: dict[str, Any]) -> str:
    """The saved values a form is opened with, for its hidden `seen` field. `_changed` reads it."""
    return json.dumps(values, separators=(",", ":"))


def _changed(form: Any, picked: dict[str, Any]) -> dict[str, Any]:
    """What to save of the values a form was sent with: those that were changed on the page, so what somebody else saved meanwhile stays. In a form that doesn't say what it was opened with, that is all of them. It comes from the browser, so it only tells what was changed, and nothing may be allowed because of it."""
    try:
        seen = json.loads(str(form.get("seen", "")))
    except ValueError, RecursionError:
        seen = None
    if not isinstance(seen, dict):
        seen = {}
    return {name: value for name, value in picked.items() if name not in seen or value != seen[name]}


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


async def _mode(sent: Sent) -> str | Refused:
    mode = sent.form.get("mode")
    if mode not in ("react", "delete"):
        return Refused({"mode": "Pick one of the two."})
    if mode == "delete" and not (sent.guild.me and sent.guild.me.guild_permissions.manage_messages):
        return Refused({"mode": "WordCounter needs the Manage Messages permission to delete messages."})
    await sent.saving(sent.db.jar_update(sent.guild.id, delete_mode=int(mode == "delete")))
    return "jar_deletes" if mode == "delete" else "jar_reacts"


async def _fines(sent: Sent) -> str | Refused:
    """Saves what was changed of the prices and of what a unit is worth, both in money and in tokens. A field of the one the fines don't show as is saved when it can be. When it can't, the rest is saved and the answer says so."""
    form = sent.form
    currency = form.get("currency")
    if currency not in FINE_COLUMNS:
        return Refused({"currency": "Pick money or tokens."})
    picked: dict[str, Any] = {"currency": currency}
    errors = {}
    code = "fines_saved"
    for shown_as, fields in (*FINE_COLUMNS.items(), (currency, PRICE_COLUMNS)):
        for name, (column, read, problem_text) in fields.items():
            value = read(str(form.get(name, "")))
            if value is not None:
                picked[column] = value
            elif shown_as == currency:
                errors[name] = problem_text
            elif name in form:
                code = "fines_saved_partly"
    if errors:
        return Refused(errors)
    if changes := _changed(form, picked):
        await sent.saving(sent.db.jar_update(sent.guild.id, **changes))
    return code


async def _language(sent: Sent) -> str:
    language, state = sent.form.get("lang"), sent.form.get("state")
    column = LANGUAGE_COLUMNS.get(language)
    if column is None or state not in ("on", "off"):
        return "bad_action"
    turning_on = state == "on"
    # At least one language has to stay on, checked under the server's database lock as in the Discord menu.
    if not await sent.saving(sent.db.jar_set_language(sent.guild.id, column, turning_on), bool):
        return "need_language"
    return f"{language}_{state}"


async def _edit_words(sent: Sent, plan: Callable[[list[Override], dict[str, Any]], WordEdit]) -> WordEdit:
    change = sent.db.jar_edit_words(sent.guild.id, plan)
    return await sent.saving(change, lambda edit: bool(edit.changes or edit.forget))


def _tab_with(edit: WordEdit, tab: str) -> str:
    """The word list that shows what was changed: the server's own words when one of them was, or else the one that was open, if anything in it was."""
    keys = [*(key for key, _, _ in edit.changes), *edit.forget]
    return next((shown for shown in (YOURS, tab, *WORD_TABS) if any(in_tab(key, shown) for key in keys)), tab)


async def _add_words(sent: Sent) -> Saved | Refused:
    """Adds the words that were typed, or moves the ones that are on the list. With one among them that can't be used nothing is saved, so the whole text stays in its box to be put right."""
    # A browser counts a new line as one character of the box and sends it as two.
    text = str(sent.form.get("words", "")).replace("\r\n", "\n")
    words, tier = parse_keywords(text), parse_tier(str(sent.form.get("tier", "")))
    errors = {}
    if len(text) > WORDS_LENGTH:
        errors["words"] = f"That is more than {WORDS_LENGTH:,} characters. Add the words in smaller parts."
    elif not words:
        errors["words"] = "Type at least one word first."
    if tier is None:
        errors["tier"] = PICK_TIER
    if errors:
        return Refused(errors)

    def plan(overrides: list[Override], settings: dict[str, Any]) -> WordEdit:
        edit = word_changes("add", words, tier, overrides, languages_for(settings))
        return edit._replace(changes=[], forget=[]) if edit.skipped else edit

    edit = await _edit_words(sent, plan)
    if edit.skipped:
        # What was typed can be one long word.
        named = ", ".join(
            f"{word[:WORD_LIMIT]}…" if len(word) > WORD_LIMIT else word for word in edit.skipped[:SKIPPED_NAMED]
        )
        more = f" and {len(edit.skipped) - SKIPPED_NAMED} more" if len(edit.skipped) > SKIPPED_NAMED else ""
        return Refused({"words": f"Nothing was added, because the jar can't match these: {named}{more}. {WORD_SHAPE}"})
    if edit.full:
        return Refused({"words": WORDS_FULL})
    code = ADD_RESULTS[bool(edit.added), bool(edit.moved)]
    return Saved(code, _tab_with(edit, word_tab(sent.form.get("tab"))))


async def _pick_words(sent: Sent) -> str | Refused:
    """Moves the words ticked in a list to another tier, takes them off it, or puts them back."""
    action = WORD_ACTIONS[sent.form["action"]]
    tier = parse_tier(str(sent.form.get("tier", ""))) if action == "tier" else None
    # Words arrive as list keys.
    keys = dict.fromkeys(sent.form.getall("word", []))
    errors = {}
    if not keys:
        errors["word"] = "Tick at least one word first."
    if action == "tier" and tier is None:
        errors["tier"] = PICK_TIER
    if errors:
        return Refused(errors)
    edit = await _edit_words(sent, lambda overrides, _: picked_changes(action, keys, tier, overrides))
    if len(edit.skipped) < len(keys):
        return WORD_RESULTS[action]
    where = "are on the list already" if action == "back" else "aren't on the list any more"
    return Refused(
        {"_": f"Nothing changed, because those words {where}. Load the page again to see the list as it is."}
    )


async def _restore_words(sent: Sent) -> str:
    if sent.form.get("confirm") != "yes":
        return "confirm_needed"
    await sent.saving(sent.db.jar_reset_words(sent.guild.id))
    return "words_restored"


async def _add_rules(sent: Sent) -> str | Refused:
    picked = dict.fromkeys(sent.form.getall("channel", []))
    if not picked:
        return Refused({"channel": "Tick at least one channel first."})
    ids = [valid_channel(sent.guild, sent.member, value, True) for value in picked]
    if None in ids:
        gone = "One of the channels you ticked was deleted, or you can't see it any more. Load the page again."
        return Refused({"channel": gone})
    rule = RULE_ACTIONS[sent.form["action"]]
    await sent.saving(sent.db.jar_set_channel_rule(sent.guild.id, ids, rule))
    return "rule_included" if rule == "include" else "rule_excluded"


async def _remove_rule(sent: Sent) -> str:
    # A channel that is gone or can't be seen any more is still taken off, so it only has to be a number.
    channel_id = whole_number(sent.form.get("channel"))
    if not channel_id:
        return "bad_action"
    await sent.saving(sent.db.jar_set_channel_rule(sent.guild.id, [channel_id], None))
    return "rule_removed"


async def _age_restricted(sent: Sent) -> str:
    # The form says which of the two it asks for, so sending it twice, or after somebody else did the same, never turns it back.
    state = sent.form.get("state")
    if state not in ("skip", "check"):
        return "bad_action"
    await sent.saving(sent.db.jar_update(sent.guild.id, skip_age_restricted=int(state == "skip")))
    return "age_skipped" if state == "skip" else "age_checked"


async def _roles(sent: Sent) -> str | Refused:
    """Saves the roles that were changed on the page. One that is left out, or picked as "keep" because it can't be handed out any more, stays as it is."""
    guild = sent.guild
    picked: dict[str, int | None] = {}
    for column in ROLE_COLUMNS:
        raw = sent.form.get(column)
        if raw not in (None, "keep"):
            # 0 is no role's id, so what isn't a number is a role that can't be found.
            picked[column] = (whole_number(raw) or 0) if raw else None
    changes = _changed(sent.form, picked)
    errors = {}
    for column, role_id in changes.items():
        role = guild.get_role(role_id or 0)
        reason = role_problem(guild, role, sent.member, single_holder=column == "potty_role_id")
        if role_id is not None and reason:
            errors[column] = role_named(reason, role)
    if errors:
        return Refused(errors)
    if changes and not await sent.saving(sent.db.jar_set_roles(guild.id, **changes), bool):
        return Refused({next(iter(changes)): SAME_ROLE})
    return "roles_saved"


def _same_goal(form: Any, goal: dict[str, Any]) -> bool:
    """Whether `goal` is the one the form was opened with, which its `started_at` field says, so a yes to ending or replacing one goal is never taken for another."""
    try:
        return abs(float(form.get("started_at", "")) - goal["started_at"]) < SAME_START
    except ValueError:
        return False


def _ask_about(settings: dict[str, Any], goal: dict[str, Any], question: str) -> Refused:
    """Asks for the form's yes, naming the goal it is about. The box is unticked, and the form's next send is about this goal."""
    named = f"{goal['label']}, {money(settings, goal['progress'])} of {money(settings, goal['target'])}"
    return Refused({"confirm": f"{question}: {named}."}, {"started_at": repr(goal["started_at"]), "confirm": ""})


def _picked_channel(sent: Sent, goal: dict[str, Any] | None) -> tuple[int | None, dict[str, str]]:
    """The channel a goal form picks for the announcement (None for no announcement), and what is wrong with it, by field. The one `goal` has already can always be picked again."""
    picked = sent.form.get("channel")
    if picked in (None, ""):
        return None, {}
    channel = sent.guild.get_channel(whole_number(picked) or 0)
    if goal_channel_fits(sent.guild, sent.member, goal, channel):
        return channel.id, {}
    problem = "That channel can't be used. Pick a text channel that you can see and WordCounter can send messages in."
    return None, {"channel": problem}


def _ping_problem(sent: Sent, channel_id: int | None) -> dict[str, str]:
    """What is in the way of pinging everyone from the goal's channel, by field."""
    channel = sent.guild.get_channel(channel_id or 0)
    if not can_announce(sent.guild, channel):
        return {
            "ping": "Without an announcement nobody is pinged. Pick a channel WordCounter can post in, or untick this."
        }
    if not can_ping_everyone(sent.guild, channel):
        where = channel_label(sent.guild, channel.id, sent.member)
        return {"ping": f"WordCounter needs the Mention Everyone permission in {where} to ping @everyone there."}
    return {}


def _quietly(sent: Sent, code: str, channel_id: int | None) -> str:
    """The `msg` code for a goal that was saved, which says so when reaching it won't be announced anywhere."""
    return code if can_announce(sent.guild, sent.guild.get_channel(channel_id or 0)) else f"{code}_quiet"


async def _goal_update(sent: Sent) -> str | Refused:
    """Changes where the running goal is announced and whether that pings everyone. Its progress stays."""
    form = sent.form
    goal = await sent.db.jar_goal(sent.guild.id)
    if not goal or goal["completed_at"]:
        return "no_goal"
    if "started_at" in form and not _same_goal(form, goal):
        return Refused(
            {
                "_": f"Nothing was saved, because another goal runs by now: {goal['label']}. Load the page again to see it."
            }
        )
    channel_id, errors = _picked_channel(sent, goal)
    picked: dict[str, Any] = {"ping": form.get("ping") == "yes"}
    # Without a pick, as when the saved channel was deleted, the goal keeps what it has.
    if "channel" in form:
        picked["channel_id"] = channel_id
    changes = _changed(form, picked)
    result = goal | changes
    if changes and result["ping"]:
        errors = errors or _ping_problem(sent, result["channel_id"])
    if errors:
        return Refused(errors)
    if changes and not await sent.db.jar_update_goal(sent.guild.id, goal["started_at"], **changes):
        return "no_goal"
    return _quietly(sent, "goal_updated", result["channel_id"])


async def _goal(sent: Sent) -> str | Refused:
    """Sets a goal, which starts from zero. Replacing one that has collected something needs a yes to that very goal, as in Discord."""
    form = sent.form
    found = await sent.db.jar_lookup(sent.guild.id, goal=True)
    settings, goal = found["settings"], found["goal"]
    fields = {}
    channel_id, errors = _picked_channel(sent, goal)
    ping = form.get("ping") == "yes"
    if ping and not errors:
        errors = _ping_problem(sent, channel_id)
    label = typed_name(str(form.get("label", "")), GOAL_LABEL_LIMIT)
    if not label:
        errors["label"] = "Give the goal a name."
    target = parse_amount(settings, str(form.get("amount", "")))
    if form.get("currency", settings["currency"]) != settings["currency"]:
        # The amount was typed for the other currency, where it is worth something else.
        errors["amount"] = f"The jar counts in {counted_in(settings)} by now. Check the amount."
        fields["currency"] = settings["currency"]
    elif target is None:
        errors["amount"] = f"Type an amount above zero and up to {money(settings, AMOUNT_LIMIT)}, like 50 or 1,000."
    if is_replaced(goal) and not (form.get("confirm") == "yes" and _same_goal(form, goal)):
        asked = _ask_about(settings, goal, "Saving this replaces the goal that runs now. Tick this to go on")
        errors |= asked.errors
        fields |= asked.fields or {}
    if errors:
        return Refused(errors, fields)
    over = goal["started_at"] if is_replaced(goal) else None
    if not await sent.db.jar_set_goal(sent.guild.id, label, target, channel_id, ping, over=over):
        # A goal nobody was asked about has collected something since the look above, so the next look asks about it.
        return await _goal(sent)
    return _quietly(sent, "goal_saved", channel_id)


async def _end_goal(sent: Sent) -> str | Refused:
    """Ends the goal the form was opened with. When another one runs by now, it asks about that one instead."""
    if sent.form.get("confirm") != "yes":
        return "confirm_needed"
    found = await sent.db.jar_lookup(sent.guild.id, goal=True)
    goal = found["goal"]
    if goal is None or goal["completed_at"]:
        return "no_goal"
    if not _same_goal(sent.form, goal):
        return _ask_about(
            found["settings"], goal, "Nothing was ended, because another goal runs by now. Tick this to end it"
        )
    return "goal_ended" if await sent.db.jar_end_goal(sent.guild.id, goal["started_at"]) else "no_goal"


async def _reset(sent: Sent) -> str:
    # What the jar keeps in memory is dropped by the reset itself.
    return await run_reset(sent.form, lambda: resets.reset_jar_all(sent.request.app["bot"], sent.guild.id), "jar_reset")


# What each form's `action` field does, and the part of the page it leads back to (the heading with the ID `jar-<part>-title`). A plain string that a form answers with is the `msg` code to show.
ACTIONS: dict[str, tuple[Callable[[Sent], Awaitable[str | Saved | Refused]], str]] = {
    "jar_on": (_switch, "status"),
    "jar_off": (_switch, "status"),
    "mode": (_mode, "mode"),
    "fines": (_fines, "fines"),
    "language": (_language, "words"),
    "words_add": (_add_words, "list"),
    **dict.fromkeys(WORD_ACTIONS, (_pick_words, "list")),
    "words_restore": (_restore_words, "words"),
    **dict.fromkeys(RULE_ACTIONS, (_add_rules, "channels")),
    "rule_remove": (_remove_rule, "channels"),
    "age_toggle": (_age_restricted, "channels"),
    "roles": (_roles, "roles"),
    "goal_update": (_goal_update, "goal"),
    "goal_set": (_goal, "goal"),
    "goal_end": (_end_goal, "goal"),
    "jar_reset": (_reset, "reset"),
}


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/swearjar")
async def swearjar_action(request: web.Request) -> web.Response:
    """Handles every form on the page, once `dashboard_guard` has checked its CSRF token. The `action` field picks what to do (`ACTIONS`), and the result code goes into the redirect as `msg`. A form with a problem changes nothing: the script gets each problem by its field, and a browser without it the page again with what was typed."""
    guild, member = await manager_access(request)
    form = await post_form(request)
    action, part = ACTIONS.get(form.get("action"), (None, ""))
    anchor = f"jar-{part}-title" if part else ""
    result = "bad_action" if action is None else await action(Sent(request, guild, member, form))
    tab = word_tab(form.get("tab"))
    if isinstance(result, Refused):
        bundle = None if wants_json(request) else await _read(request, guild)
        return problem(
            request,
            result.errors,
            lambda notice: _page(
                request, guild, member, bundle, tab, typed=form, errors=result.errors, notice=notice, status=400
            ),
            result.fields,
        )
    if isinstance(result, Saved):
        result, tab = result
    return done(request, guild.id, "swearjar", result, anchor=anchor, lang=tab)
