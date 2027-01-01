"""/settings: every section and every page of a keyword's rule stays inside Discord's 40 components and 4,000 characters, shows its breadcrumb, and its buttons, selects and modals save through the same database calls the website uses (on SQLite), including the keyword channel mode that waits for its channels and the presets.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_settings_hub_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from live_message import Message, Shown, http_error  # noqa: E402
import wc_sqlite_db  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs.counter_cmds import SECTIONS, AddKeywordModal, SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils import settings_pages as P  # noqa: E402
from cogs.utils.components import SUCCESS_COLOR, TEXT_BUDGET, WARNING_COLOR, family_tracked  # noqa: E402
from cogs.utils.config import SITE_URL  # noqa: E402
from cogs.utils.server_settings import ANALYSIS_BUSY_MESSAGE  # noqa: E402

FAILS = []
GUILD_ID = 999


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def count_components(item) -> int:
    """Every component Discord counts toward its 40: the item, its children, and a section's accessory."""
    total = 1
    for child in getattr(item, "children", []):
        total += count_components(child)
    accessory = getattr(item, "accessory", None)
    if accessory is not None:
        total += count_components(accessory)
    return total


def text_of(item) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


def all_items(item):
    yield item
    for child in getattr(item, "children", []):
        yield from all_items(child)


def find(menu, kind, starts):
    """A control by the words on it, or by the name of the setting whose line it stands beside."""
    for top in menu.children:
        for item in all_items(top):
            label = getattr(item, "label", None) or getattr(item, "placeholder", None) or ""
            if isinstance(item, discord.ui.Section):
                item, label = item.accessory, text_of(item).partition(":**")[0].removeprefix("**")
            if isinstance(item, kind) and label.startswith(starts):
                return item
    raise LookupError(starts)


def interaction(values=None):
    state = {"done": False}

    async def defer(**_):
        state["done"] = True

    inter = SimpleNamespace(
        data={"values": [str(v) for v in values or []]},
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(
            is_done=lambda: state["done"],
            defer=AsyncMock(side_effect=defer),
            send_modal=AsyncMock(),
            send_message=AsyncMock(),
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    return inter


def guild():
    return SimpleNamespace(
        id=GUILD_ID,
        name="Test Guild",
        icon=SimpleNamespace(url="https://cdn.example/icon.png"),
        get_channel=lambda cid: None,
        get_channel_or_thread=lambda cid: None,
        me=None,
        roles=[],
        text_channels=[],
    )


async def render(menu, tab, banner=True):
    menu.active_tab = tab
    menu.status_banner = ("A long banner " + "x" * 300, discord.Colour.orange()) if banner else None
    await menu.load_state()
    menu.build_ui()
    top = menu.children[0]
    return count_components(top), len(text_of(top)), text_of(top)


async def budgets(db):
    menu = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild(), 1)
    await db.add_keywords(GUILD_ID, [f"keyword number {n}" for n in range(40)] + ["bruh"])
    await db.save_settings(
        GUILD_ID,
        {"ignore_prefixes": "! ? . $"},
        ignored_roles=list(range(1, 26)),
        ignored_users=list(range(100, 125)),
        command_channels=list(range(200, 225)),
    )
    check(
        len(SECTIONS) <= 25 and all(hasattr(menu, f"_populate_{key}_tab") for key, _, _ in SECTIONS),
        "every section has a page and fits the section select",
    )
    for key, label, _ in SECTIONS:
        count, chars, text = await render(menu, key)
        check(count <= 40 and chars <= TEXT_BUDGET, f"section {key}: {count} components, {chars} characters")
        if key != "overview":
            check(f"Settings › {label}" in text, f"section {key} shows its breadcrumb")
    messages = {name: False for name in P.PAGE_SETTINGS["counted"]}
    for voice in (True, False):
        await db.save_settings(GUILD_ID, messages | {"track_voice": voice})
        _, _, text = await render(menu, "counted")
        summary = menu.rules_summary().split("\n")[0]
        check(
            "nothing in messages is counted" in text and ("Voice time is still counted" in text) == voice,
            f"with every kind of count off and voice time {'on' if voice else 'off'}, the page says what is counted",
        )
        check(
            summary.endswith("Only voice time" if voice else "Nothing"), f"and so does the overview's line ({summary})"
        )
    await db.save_settings(GUILD_ID, dict.fromkeys(messages, True) | {"track_voice": False})
    menu.keyword_name = "bruh"
    rule = R.KeywordRule(
        "bruh",
        channel_mode="only",
        people_mode="only",
        alert_mode="milestone",
        channels=frozenset(range(300, 325)),
        roles=frozenset(range(1, 26)),
        users=frozenset(range(100, 125)),
    )
    check(await db.save_keyword_rule(GUILD_ID, rule) is None, "a full rule saves")
    for page, label in P.KEYWORD_PAGES.items():
        menu.keyword_page = page
        count, chars, text = await render(menu, "keyword")
        check(count <= 40 and chars <= TEXT_BUDGET, f"keyword page {page}: {count} components, {chars} characters")
        check(f"Settings › Keywords › `bruh` › {label}" in text, f"keyword page {page} shows its breadcrumb")
    count, _, _ = await render(menu, "keywords")
    check(
        find(menu, discord.ui.Select, "Change how a keyword is counted") is not None,
        "the keywords section offers the rule picker",
    )
    menu.status_banner = None


async def handlers(db):
    await db.add_keywords(GUILD_ID, ["bruh", "gg"])
    menu = Shown(SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild(), 1))

    async def rules():
        return await db.get_rules(GUILD_ID)

    await render(menu, "words", banner=False)
    await find(menu, discord.ui.Button, "Skip links").callback(interaction())
    check(
        (await rules()).settings.words_skip_links is True and menu.status_banner[0] == "Skip links is on.",
        "a toggle saves and says so",
    )
    check(
        find(menu, discord.ui.Button, "Skip links").label == "Turn off" and "**Skip links:** On\n" in page_text(menu),
        "the redrawn line says On, with a way to turn it off",
    )

    menu.active_tab = "words"
    await menu.refresh_and_edit(interaction())
    await find(menu, discord.ui.Select, "Shortest word").callback(interaction([3]))
    check((await rules()).settings.min_word_length == 3, "shortest word saves")

    menu.active_tab = "who"
    await menu.refresh_and_edit(interaction())
    await find(menu, discord.ui.RoleSelect, "Roles whose").callback(interaction([111, 222]))
    await find(menu, discord.ui.UserSelect, "Members whose").callback(interaction([333]))
    settings = (await rules()).settings
    check(
        settings.ignored_roles == frozenset({111, 222}) and settings.ignored_users == frozenset({333}),
        "ignored roles and members save",
    )
    opener = interaction()
    await find(menu, discord.ui.Button, "Command prefixes").callback(opener)
    modal = opener.response.send_modal.await_args.args[0]
    await modal.on_value(interaction(), "! ?")
    check((await rules()).settings.ignore_prefixes == "! ?", "the prefixes modal saves")
    await modal.on_value(interaction(), "x" * 41)
    check(
        menu.status_banner[1] != P.SUCCESS_COLOR and (await rules()).settings.ignore_prefixes == "! ?",
        "too-long prefixes are refused with a warning",
    )

    menu.active_tab = "display"
    await menu.refresh_and_edit(interaction())
    await find(menu, discord.ui.Select, "Default time frame").callback(interaction(["7d"]))
    await find(menu, discord.ui.ChannelSelect, "Command channels").callback(interaction([9]))
    settings = (await rules()).settings
    check(
        settings.default_timeframe == "7d" and settings.command_channels == frozenset({9}),
        "time frame and command channels save",
    )
    opener = interaction()
    await find(menu, discord.ui.Button, "Time zone").callback(opener)
    modal = opener.response.send_modal.await_args.args[0]
    check(modal.field.default == "+0", "the time zone modal starts at the current offset")
    check(
        modal.field.max_length >= len("UTC + 05:30"), f"and has room for a whole time zone ({modal.field.max_length})"
    )
    await modal.on_value(interaction(), "UTC+5:30")
    check((await rules()).settings.utc_offset == 330, "the time zone modal saves +5:30")
    await modal.on_value(interaction(), "nowhere")
    check(
        (await rules()).settings.utc_offset == 330 and "hours from UTC" in menu.status_banner[0],
        "a bad time zone is refused",
    )

    menu.active_tab = "presets"
    menu.pending_confirmation = None
    await menu.refresh_and_edit(interaction())
    await find(menu, discord.ui.Button, "Keyword tracker").callback(interaction())
    check(
        menu.pending_confirmation == "preset:keywords_only" and find(menu, discord.ui.Button, "Use it") is not None,
        "a preset asks first",
    )
    await find(menu, discord.ui.Button, "Use it").callback(interaction())
    current = await rules()
    check(
        not current.settings.track_messages and current.keyword("bruh").channel_mode == "everywhere",
        "the keyword tracker preset applies",
    )

    menu.active_tab = "keywords"
    await menu.refresh_and_edit(interaction())
    await find(menu, discord.ui.Select, "Change how a keyword is counted").callback(interaction(["gg"]))
    check(
        menu.active_tab == "keyword" and menu.description() == "Settings › Keywords › `gg` › Matching",
        "picking a keyword opens its page with a breadcrumb",
    )
    await find(menu, discord.ui.Button, "Exact case").callback(interaction())
    check((await rules()).keyword("gg").case_sensitive, "exact case saves")
    await find(menu, discord.ui.Select, "How it matches").callback(interaction(["contains"]))
    check((await rules()).keyword("gg").match_mode == "contains", "the match mode saves")
    # A change saved on the website while this page is open stays when the menu saves something else, and a save from an older copy never dates the rule back.
    shown = (await rules()).keyword("gg")
    check(
        await db.save_keyword_rule(GUILD_ID, R.replace(shown, alert_mode="every")) is None,
        "the website saves an alert change while the menu is open",
    )
    await find(menu, discord.ui.Button, "Once per message").callback(interaction())
    gg = (await rules()).keyword("gg")
    check(
        gg.once_per_message and gg.alert_mode == "every",
        f"a /settings save keeps the change made meanwhile on the website ({gg.alert_mode})",
    )
    stale = gg
    await asyncio.sleep(0.01)
    await db.save_keyword_rule(GUILD_ID, R.replace(stale, match_mode="word"))
    await asyncio.sleep(0.01)
    await db.save_keyword_rule(GUILD_ID, R.replace(stale, match_mode="contains"))
    dated = (await rules()).keyword("gg").rules_at
    await db.save_keyword_rule(GUILD_ID, R.replace(stale, alert_step=500))
    check(
        (await rules()).keyword("gg").rules_at == dated > stale.rules_at,
        "a save from an older copy keeps the rule's newer rules_at",
    )

    await find(menu, discord.ui.Button, "Channels").callback(interaction())
    before = (await rules()).keyword("gg").channel_mode
    await find(menu, discord.ui.Select, "Where it is counted").callback(interaction(["only"]))
    check(
        before == "everywhere"
        and menu.waiting_mode == {"channel_mode": "only"}
        and (await rules()).keyword("gg").channel_mode == before,
        "only with no channels waits for the channels",
    )
    await find(menu, discord.ui.ChannelSelect, "Channels and categories").callback(interaction([9, 10]))
    gg = (await rules()).keyword("gg")
    check(
        gg.channel_mode == "only" and gg.channels == frozenset({9, 10}) and menu.waiting_mode is None,
        "picking the channels saves them with the mode",
    )
    await find(menu, discord.ui.Select, "Where it is counted").callback(interaction(["everywhere"]))
    check((await rules()).keyword("gg").channel_mode == "everywhere", "every channel saves at once")

    await find(menu, discord.ui.Button, "People").callback(interaction())
    await find(menu, discord.ui.Select, "Whose messages count").callback(interaction(["ignore"]))
    await find(menu, discord.ui.UserSelect, "Members").callback(interaction([444]))
    gg = (await rules()).keyword("gg")
    check(gg.people_mode == "ignore" and gg.users == frozenset({444}), "people mode and members save")
    # Switching from ignore to only clears the previous list and waits for a new pick so an excluded member can't become a tracking target.
    await find(menu, discord.ui.Select, "Whose messages count").callback(interaction(["only"]))
    gg = (await rules()).keyword("gg")
    user_picker = find(menu, discord.ui.UserSelect, "Members")
    check(
        menu.waiting_mode == {"people_mode": "only"} and gg.people_mode == "ignore" and not user_picker.default_values,
        "switching ignore to only waits and clears pre-picked members",
    )
    await find(menu, discord.ui.RoleSelect, "Roles").callback(interaction([77]))
    gg = (await rules()).keyword("gg")
    check(
        gg.people_mode == "only" and gg.roles == frozenset({77}) and not gg.users and menu.waiting_mode is None,
        "picking a role after switching ignore to only drops the old excluded members",
    )
    # Switching back to ignore waits and clears roles, and switching to everyone drops the lists.
    await find(menu, discord.ui.Select, "Whose messages count").callback(interaction(["ignore"]))
    check(
        menu.waiting_mode == {"people_mode": "ignore"}
        and not find(menu, discord.ui.RoleSelect, "Roles").default_values,
        "switching only to ignore waits and clears pre-picked roles",
    )
    await find(menu, discord.ui.UserSelect, "Members").callback(interaction([444]))
    await find(menu, discord.ui.Select, "Whose messages count").callback(interaction(["everyone"]))
    gg = (await rules()).keyword("gg")
    check(
        gg.people_mode == "everyone" and not gg.users and not gg.roles,
        "switching to everyone clears the keyword's member and role lists",
    )

    await find(menu, discord.ui.Button, "Alerts").callback(interaction())
    await find(menu, discord.ui.Select, "What happens").callback(interaction(["milestone"]))
    where = find(menu, discord.ui.ChannelSelect, "Post alerts in")
    check(
        not {discord.ChannelType.forum, discord.ChannelType.media, discord.ChannelType.category}
        & {*where.channel_types},
        "alerts are offered no channel a message can't be sent to",
    )
    await where.callback(interaction([9]))
    opener = interaction()
    await find(menu, discord.ui.Button, "Milestone, cooldown").callback(opener)
    modal = opener.response.send_modal.await_args.args[0]
    modal.step._value, modal.cooldown._value, modal.reaction._value = "1,000", "30", "🎉"
    await modal.on_submit(interaction())
    gg = (await rules()).keyword("gg")
    check(
        (gg.alert_mode, gg.alert_channel_id, gg.alert_step, gg.alert_cooldown, gg.alert_reaction)
        == ("milestone", 9, 1000, 30, "🎉"),
        "alert mode, channel, step, cooldown and reaction save",
    )
    for typed, kept in (("❤", "❤️"), ("not an emoji", "❤️"), ("😀😀", "❤️"), (" 🎉 ", "🎉")):
        modal.reaction._value = typed
        await modal.on_submit(interaction())
        found = (await rules()).keyword("gg").alert_reaction
        check(found == kept, f"the reaction {typed!r} typed in the form leaves {found!r}")
    modal.step._value = "lots"
    await modal.on_submit(interaction())
    check(
        "whole numbers" in menu.status_banner[0] and (await rules()).keyword("gg").alert_step == 1000,
        "a bad milestone is refused",
    )

    await db.remove_keywords(GUILD_ID, ["gg"])
    await menu.refresh_and_edit(interaction())
    _, _, text = await render(menu, "keyword", banner=False)
    check("isn't tracked any more" in text, "a keyword removed elsewhere shows a way back")
    await find(menu, discord.ui.Button, "Back to keywords").callback(interaction())
    check(menu.active_tab == "keywords", "Back returns to the keywords")

    # Two keywords over 100 characters sharing the same 100-character prefix keep unique select values and each opens its own full keyword.
    long_a, long_b = "x" * 100 + "alpha", "x" * 100 + "beta"
    await db.add_keywords(GUILD_ID, [long_a, long_b])
    await menu.refresh_and_edit(interaction())
    picker = find(menu, discord.ui.Select, "Change how a keyword is counted")
    values = [opt.value for opt in picker.options]
    check(
        len(values) == len(set(values))
        and all(len(v) <= 100 and len(opt.label) <= 100 for opt, v in zip(picker.options, values)),
        "long duplicate-prefix keywords have unique select values within 100 chars",
    )
    long_opts = [opt for opt in picker.options if opt.label == "x" * 100]
    check(
        len(long_opts) == 2 and long_opts[0].value != long_opts[1].value,
        "both long keywords appear with distinct option values",
    )
    await picker.callback(interaction([long_opts[1].value]))
    check(
        menu.active_tab == "keyword"
        and menu.keyword_name == long_b
        and "isn't tracked" not in text_of(menu.children[0]),
        "picking the second long keyword opens its exact rule",
    )
    await db.remove_keywords(GUILD_ID, [long_a, long_b])

    opener = interaction()
    await render(menu, "overview", banner=False)
    await find(menu, discord.ui.Button, "Swear jar").callback(opener)
    check(opener.response.send_message.await_count == 1, "the swear jar button answers when the jar isn't loaded")


def time_zones():
    cases = {
        "+1": 60,
        "-5": -300,
        "UTC+5:30": 330,
        "+5.5": 330,
        "+5.75": 345,
        "GMT-3": -180,
        "0": 0,
        "utc": 0,
        "": 0,
        "+14": 840,
        "-12": -720,
        "UTC + 05:30": 330,
        "utc+5.50": 330,
        "-3.25": -195,
        "UTC\u22125": -300,
        "GMT\u20135:30": -330,
        "UTC+0530": 330,
        "-0930": -570,
        "z": 0,
        "UTC\u00a0+1": 60,
    }

    def read(text):
        try:
            return R.parse_utc_offset(text)
        except ValueError as error:
            return str(error)

    wrong = {text: read(text) for text, minutes in cases.items() if read(text) != minutes}
    check(not wrong, f"time zones parse ({wrong})")
    refused = ("+15", "-13", "+5:75", "abc", "5 hours", "+5:3", "UTC + 05:3", "+5:", "+530", "+5.33", "+5.30", "+05300")
    refused += ("UTC+\u0665:\u0663\u0660", "UTC+\u0665", "+1500", "+0575", "+-5", "Z+1")
    wrong = {text: read(text) for text in refused if not isinstance(read(text), str)}
    check(not wrong, f"out-of-range and unreadable time zones are refused, not guessed at ({wrong})")
    check(
        all(R.parse_utc_offset(R.format_utc_offset(m)) == m for m in range(-720, 841, 15)),
        "every quarter-hour offset formats and reads back",
    )


async def lists_changed_elsewhere(db):
    """The three lists of /settings while somebody else changes them, and one saved with more than a menu shows."""
    for tab, name, kind, starts in (
        ("who", "ignored_roles", discord.ui.RoleSelect, "Roles whose"),
        ("who", "ignored_users", discord.ui.UserSelect, "Members whose"),
        ("display", "command_channels", discord.ui.ChannelSelect, "Command channels"),
    ):

        async def saved(name=name):
            return getattr((await db.get_rules(GUILD_ID)).settings, name)

        await db.save_settings(GUILD_ID, {}, **{name: []})
        menu = Shown(SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild(), 1))
        await render(menu, tab, banner=False)
        await db.save_settings(GUILD_ID, {}, **{name: [1, 2, 3]})
        await find(menu, kind, starts).callback(interaction([4]))
        now = await saved()
        check(now == {1, 2, 3, 4}, f"{name}: what was saved elsewhere meanwhile stays ({sorted(now)})")
        check(" 4 " in menu.status_banner[0], f"{name}: the answer counts what is saved ({menu.status_banner[0]})")

        # From before a list was limited to what a menu shows.
        table, column = {
            "ignored_roles": ("count_ignored_roles", "role_id"),
            "ignored_users": ("count_ignored_users", "user_id"),
            "command_channels": ("command_channels", "channel_id"),
        }[name]
        await db._write(
            [(f"INSERT INTO {table} (guild_id, {column}) VALUES (?, ?)", [(GUILD_ID, n) for n in range(5, 31)])],
            kept_guild=GUILD_ID,
        )
        await menu.refresh_and_edit(interaction())
        shown = [value.id for value in find(menu, kind, starts).default_values]
        await find(menu, kind, starts).callback(interaction(shown[1:]))
        now = await saved()
        check(
            len(shown) == 25 and now == set(range(1, 31)) - {shown[0]},
            f"{name}: taking one off a list of 30 leaves 29 ({len(shown)} shown, {len(now)} saved)",
        )
        await find(menu, kind, starts).callback(interaction([]))
        now = await saved()
        check(len(now) == 4, f"{name}: and emptying the menu keeps the ones it doesn't show ({sorted(now)})")
        await find(menu, kind, starts).callback(interaction([]))
        check(not await saved(), f"{name}: which the next menu shows, so it can be emptied too")


async def keyword_list_changed_elsewhere(db):
    """The Edit list form while somebody else adds and removes keywords, and one holding a keyword with a comma in it, which the form can't show as one."""
    await db.add_keywords(GUILD_ID, ["alpha", "beta", "one, two"])
    menu = Shown(SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild(), 1))
    await render(menu, "keywords", banner=False)
    opened = interaction()
    await menu._open_bulk_keyword_modal(opened)
    form = opened.response.send_modal.await_args.args[0]
    before = set(await db.get_keywords(GUILD_ID))
    await db.add_keywords(GUILD_ID, ["theirs"])
    await db.remove_keywords(GUILD_ID, ["beta"])
    form.keywords_input._value = form.keywords_input.default.replace("alpha, ", "") + ", mine"
    sent = interaction()
    sent.guild_id = GUILD_ID
    await form.handle_submit(sent)
    now = set(await db.get_keywords(GUILD_ID))
    check(
        now == before - {"alpha", "beta"} | {"mine", "theirs"},
        f"only what this person changed is changed ({sorted(now ^ before)})",
    )
    said = menu.status_banner[0]
    check(f"Tracking {len(now)} keyword" in said and "somebody else" in said, f"and the answer says so ({said})")


async def on_page(db, tab, *, server=None, cogs=None, **keeps):
    """A menu that shows section `tab`, with no banner and with what `keeps` names set on it. `cogs` are the loaded ones by name."""
    menu = Shown(SettingsMenuView(SimpleNamespace(db=db, get_cog=(cogs or {}).get), server or guild(), 1))
    for name, value in keeps.items():
        setattr(menu, name, value)
    await render(menu, tab, banner=False)
    return menu


async def pressed_before_the_redraw():
    """Two controls of one page of a keyword pressed before the first one's redraw is on the screen, and the alert form sent after its keyword was changed: neither takes back what the other saved."""

    async def fresh(page, **rule):
        db, _ = make_db()
        await db.add_keywords(GUILD_ID, ["bruh"])
        now = (await db.get_rules(GUILD_ID)).keyword("bruh")
        await db.save_keyword_rule(GUILD_ID, R.replace(now, **rule))
        return db, await on_page(db, "keyword", keyword_name="bruh", keyword_page=page)

    async def saved(db):
        return (await db.get_rules(GUILD_ID)).keyword("bruh")

    for at_once in (False, True):
        how = "at the same time" if at_once else "one after the other"

        async def press(*presses, at_once=at_once):
            if at_once:
                await asyncio.gather(*(item.callback(interaction(values)) for item, values in presses))
            else:
                for item, values in presses:
                    await item.callback(interaction(values))

        db, menu = await fresh("match")
        await press(
            (find(menu, discord.ui.Button, "Exact case"), None),
            (find(menu, discord.ui.Button, "Once per message"), None),
        )
        rule = await saved(db)
        check(rule.case_sensitive and rule.once_per_message, f"two switches pressed {how} are both saved")

        db, menu = await fresh("match")
        switches = [(find(menu, discord.ui.Button, label), None) for label in ("Exact case", "Once per message")]
        await db.save_keyword_rule(GUILD_ID, R.replace(await saved(db), alert_mode="every"))
        await press(*switches)
        rule = await saved(db)
        check(
            (rule.case_sensitive, rule.once_per_message, rule.alert_mode) == (True, True, "every"),
            f"and pressed {how} on a page from before somebody else's change they leave that change alone ({rule})",
        )

        db, menu = await fresh("people", people_mode="ignore", roles=frozenset({10}))
        await press(
            (find(menu, discord.ui.RoleSelect, "Roles"), [10, 11]), (find(menu, discord.ui.UserSelect, "Members"), [20])
        )
        rule = await saved(db)
        check(rule.roles == {10, 11} and rule.users == {20}, f"roles and members picked {how} are both saved ({rule})")

        db, menu = await fresh("alerts")
        await press(
            (find(menu, discord.ui.Select, "What happens"), ["every"]),
            (find(menu, discord.ui.ChannelSelect, "Post alerts in"), [555]),
        )
        rule = await saved(db)
        check(
            (rule.alert_mode, rule.alert_channel_id) == ("every", 555),
            f"what an alert does and where it goes, picked {how}, are both saved",
        )

    db, menu = await fresh("alerts")
    opened = interaction()
    await find(menu, discord.ui.Button, "Milestone, cooldown").callback(opened)
    form = opened.response.send_modal.await_args.args[0]
    await find(menu, discord.ui.Select, "What happens").callback(interaction(["milestone"]))
    await find(menu, discord.ui.ChannelSelect, "Post alerts in").callback(interaction([555]))
    form.step._value, form.cooldown._value, form.reaction._value = "250", "60", ""
    await form.handle_submit(interaction())
    rule = await saved(db)
    check(
        (rule.alert_mode, rule.alert_channel_id, rule.alert_step) == ("milestone", 555, 250),
        f"the alert form keeps what was picked on its page while it was open ({rule})",
    )


async def everyone_role():
    """@everyone, which Discord offers among the roles, has the server's own ID and is on every member, so ignoring it would count nobody."""
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    menu = await on_page(db, "who")
    await find(menu, discord.ui.RoleSelect, "Roles whose").callback(interaction([111, GUILD_ID]))
    settings = (await db.get_rules(GUILD_ID)).settings
    said, color = menu.status_banner
    check(
        not settings.ignored_roles and "@everyone" in said and color == P.WARNING_COLOR,
        f"@everyone can't be ignored ({sorted(settings.ignored_roles)}, {said})",
    )
    for mode in ("ignore", "only"):
        menu = await on_page(
            db, "keyword", keyword_name="bruh", keyword_page="people", waiting_mode={"people_mode": mode}
        )
        await find(menu, discord.ui.RoleSelect, "Roles").callback(interaction([GUILD_ID]))
        rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
        check(
            rule.people_mode == "everyone" and not rule.roles and "@everyone" in menu.status_banner[0],
            f"nor picked for a keyword under {mode} ({rule.people_mode}, {sorted(rule.roles)}, {menu.status_banner[0]})",
        )

    # Saved by a version that took it.
    await db._write(
        [
            ("INSERT INTO count_ignored_roles (guild_id, role_id) VALUES (?, ?)", [(GUILD_ID, GUILD_ID)]),
            ("INSERT INTO keyword_roles (guild_id, keyword, role_id) VALUES (?, 'bruh', ?)", [(GUILD_ID, GUILD_ID)]),
            ("UPDATE keyword SET people_mode = 'ignore' WHERE guild_id = ?", [(GUILD_ID,)]),
        ],
        kept_guild=GUILD_ID,
    )
    menu = await on_page(db, "keyword", keyword_name="bruh", keyword_page="people")
    check("@everyone" in text_of(menu.children[0]), "a keyword's page says that @everyone is on its list")
    menu = await on_page(db, "who")
    text = text_of(menu.children[0])
    check("@everyone" in text and "nobody" in text.lower(), "and Who & where that nobody is counted because of it")
    await find(menu, discord.ui.RoleSelect, "Roles whose").callback(interaction([GUILD_ID, 111]))
    check(
        (await db.get_rules(GUILD_ID)).settings.ignored_roles == {GUILD_ID, 111},
        "with it saved the list can still be changed",
    )
    await find(menu, discord.ui.RoleSelect, "Roles whose").callback(interaction([111]))
    check((await db.get_rules(GUILD_ID)).settings.ignored_roles == {111}, "and @everyone taken off it")
    await db.save_settings(GUILD_ID, {}, ignored_roles=range(111, 131))
    menu = await on_page(db, "who")
    text = text_of(menu.children[0])
    check("<@&111>" in text and "10 more" in text, "Who & where names the ignored roles, and counts the ones past ten")


async def press(menu, starts, values=None, kind=discord.ui.Button, late=False):
    """Presses a control, and fails a check when the page doesn't have it. Returns the interaction. Discord takes no answer to a `late` one."""
    pressed = interaction(values)
    if late:
        gone = http_error(404, 10062, "Unknown interaction")
        for answer in ("defer", "send_modal", "send_message"):
            getattr(pressed.response, answer).side_effect = gone
    try:
        control = find(menu, kind, starts)
    except LookupError:
        check(False, f"the {menu.active_tab} page has “{starts}”")
    else:
        await control.callback(pressed)
    return pressed


async def tracking_lists():
    """The ignore list belongs to whole server mode and the tracked list to the other one, whatever was changed elsewhere while a page was open."""
    db, _ = make_db()

    async def config():
        return await db.get_guild_tracking_config(GUILD_ID)

    await db.enable_whole_server(GUILD_ID)
    await db.add_ignored_channels(GUILD_ID, [50, 51])
    await db.switch_to_specific_mode(GUILD_ID)
    menu = await on_page(db, "channels")
    await press(menu, "Add channels", [50], discord.ui.ChannelSelect)
    await db.add_ignored_channels(GUILD_ID, [50])
    lists = await config()
    check(
        family_tracked({50}, *lists), f"a channel shown as tracked is counted, though it was ignored before ({lists})"
    )
    check(family_tracked({52, 50}, {50}, {52}), "a left-over ignored entry changes nothing while channels are picked")
    check(not family_tracked({52}, {1}, {52}), "and is left out again when the whole server is tracked")
    check(not family_tracked({52}, set(), set()), "with tracking off nothing is counted")
    await press(menu, "Switch to whole server")
    check("51" not in str((await config())[0]) and (await config())[1] == {51}, "what was ignored before is kept")
    check(menu.pending_confirmation == "whole_server", "switching to the whole server asks first")
    question = "\n".join(text_of(item) for item in menu.children)
    check("ignore list" in question, "and the question says that the old ignore list is used again")
    await press(menu, "Switch")
    check("1 on the ignore list" in menu.status_banner[0], f"as the answer does ({menu.status_banner[0]})")

    for first, then in (("specific", "whole"), ("whole", "specific")):

        async def go(mode):
            await (db.enable_whole_server if mode == "whole" else db.switch_to_specific_mode)(GUILD_ID)

        async def opened(first=first, go=go):
            await db.disable_server_tracking(GUILD_ID)
            await go("whole")
            await db.add_ignored_channels(GUILD_ID, [60, 61])
            if first == "specific":
                await go("specific")
                await db.add_watched_channels(GUILD_ID, [70, 71])
            return await on_page(db, "channels")

        on_it = 60 if first == "whole" else 70
        for what, control, values, kind in (
            ("adding a channel", "Add channels", [80], discord.ui.ChannelSelect),
            ("taking one off", "Remove from", [on_it], discord.ui.Select),
        ):
            menu = await opened()
            await go(then)
            before = await config()
            await press(menu, control, values, kind)
            check(
                await config() == before and menu.status_banner[1] == P.WARNING_COLOR,
                f"{what} on a page of {first} mode, after a change to {then} mode, changes nothing and says so ({before}, {await config()})",
            )
            check("mode was changed" in menu.status_banner[0], f"with the reason ({menu.status_banner[0]})")

        menu = await opened()
        before = await config()
        await press(menu, "Clear list")
        check(
            await config() == before and menu.pending_confirmation == "clear_channels",
            f"clearing the list of {first} mode asks first",
        )
        await press(menu, "Cancel")
        check(await config() == before and menu.pending_confirmation is None, "and Cancel keeps it")
        await press(menu, "Clear list")
        await go(then)
        changed = await config()
        await press(menu, "Clear")
        check(await config() == changed, f"an answer that comes after a change to {then} mode clears nothing")
        menu = await opened()
        await press(menu, "Clear list")
        await press(menu, "Clear")
        check(
            not (await config())[1 if first == "whole" else 0], f"and the list of {first} mode is cleared after a yes"
        )
        said = "nothing is counted" if first == "specific" else "Every channel is counted"
        check(said in menu.status_banner[0], f"with what that means ({menu.status_banner[0]})")

    await db.enable_whole_server(GUILD_ID)
    await db._write([("INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)", [(GUILD_ID, 90)])])
    await db.switch_to_specific_mode(GUILD_ID)
    check(not (await config())[0], "a channel nobody could see beside the whole server doesn't come back")
    await db.add_watched_channels(GUILD_ID, [91])
    await db.switch_to_specific_mode(GUILD_ID)
    check((await config())[0] == {91}, "and switching to picked channels twice keeps the ones picked")

    await db.add_keywords(GUILD_ID, ["alpha", "beta"])
    menu = await on_page(db, "keywords")
    await press(menu, "Remove all")
    kept = await db.get_keywords(GUILD_ID)
    check(
        len(kept) == 2 and menu.pending_confirmation == "clear_keywords", f"removing every keyword asks first ({kept})"
    )
    await press(menu, "Cancel")
    check(len(await db.get_keywords(GUILD_ID)) == 2, "and Cancel keeps them")
    await press(menu, "Remove all")
    await press(menu, "Remove them")
    check(await db.get_keywords(GUILD_ID) == [], "and a yes removes them")


async def switching_modes():
    """A keyword's mode that needs a list waits for one, never takes over the list of the opposite mode, and is forgotten when the person leaves the page or takes it back."""
    for was, to in (("exclude", "only"), ("only", "exclude")):
        db, _ = make_db()
        await db.add_keywords(GUILD_ID, ["bruh"])
        now = (await db.get_rules(GUILD_ID)).keyword("bruh")
        await db.save_keyword_rule(GUILD_ID, R.replace(now, channel_mode=was, channels=frozenset({7000})))

        async def saved(db=db):
            rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
            return rule.channel_mode, set(rule.channels)

        saves = []
        save_keyword_rule = db.save_keyword_rule

        async def counted(*args, saves=saves, save=save_keyword_rule, **kwargs):
            saves.append(args)
            return await save(*args, **kwargs)

        db.save_keyword_rule = counted
        menu = await on_page(db, "keyword", keyword_name="bruh", keyword_page="channels")
        await press(menu, "Where it is counted", [to], discord.ui.Select)
        check(await saved() == (was, {7000}), f"{was} to {to} isn't saved with the {was} list ({await saved()})")
        picker = find(menu, discord.ui.ChannelSelect, "Channels and categories")
        check(
            menu.waiting_mode == {"channel_mode": to} and not picker.default_values,
            f"it waits for new channels, with nothing picked yet ({menu.waiting_mode}, {picker.default_values})",
        )
        page = "\n".join(text_of(item) for item in menu.children)
        check("7000" not in page and "not saved yet" in page, "and the page doesn't show the old ones as picked for it")
        await press(menu, "Where it is counted", [was], discord.ui.Select)
        check(
            menu.waiting_mode is None and not saves and menu.status_banner is None,
            f"picking {was} again takes it back without saving ({menu.waiting_mode}, {len(saves)} saves)",
        )
        for leave, values, kind in (
            ("Back to keywords", None, discord.ui.Button),
            ("Go to a section", ["who"], discord.ui.Select),
        ):
            menu = await on_page(db, "keyword", keyword_name="bruh", keyword_page="channels")
            await press(menu, "Where it is counted", [to], discord.ui.Select)
            await press(menu, leave, values, kind)
            check(menu.waiting_mode is None, f"“{leave}” forgets a mode that was waiting ({menu.waiting_mode})")
        menu = await on_page(db, "keyword", keyword_name="bruh", keyword_page="channels")
        await press(menu, "Where it is counted", [to], discord.ui.Select)
        await press(menu, "Channels and categories", [7001], discord.ui.ChannelSelect)
        check(await saved() == (to, {7001}), f"{to} is saved with the channels picked for it alone ({await saved()})")
        await press(menu, "Channels and categories", [], discord.ui.ChannelSelect)
        check(
            await saved() == (to, {7001}) and menu.status_banner[1] == P.WARNING_COLOR,
            f"and taking its last channel off is refused ({await saved()})",
        )
        saves.clear()
        menu = await on_page(db, "keyword", keyword_name="bruh", keyword_page="match")
        await press(menu, "How it matches", ["word"], discord.ui.Select)
        check(not saves, "picking what is already saved saves nothing")


async def resets_and_turning_off():
    db, _ = make_db()
    await db.enable_whole_server(GUILD_ID)
    await db.add_ignored_channels(GUILD_ID, [50])
    lists = await db.get_guild_tracking_config(GUILD_ID)
    running = {GUILD_ID}
    menu = await on_page(db, "overview", cogs={"AnalyzeChat": SimpleNamespace(running_guilds=running)})
    await press(menu, "Turn off tracking")
    question = "\n".join(text_of(item) for item in menu.children)
    check("ignored channels are cleared" in question, "turning tracking off says that the channel lists go with it")
    await press(menu, "Turn off")
    now = await db.get_guild_tracking_config(GUILD_ID)
    check(
        now == lists and menu.status_banner == (ANALYSIS_BUSY_MESSAGE, P.WARNING_COLOR),
        f"tracking can't be turned off while an analysis runs, as on the website ({now}, {menu.status_banner[0]})",
    )
    running.clear()
    await press(menu, "Turn off tracking")
    await press(menu, "Turn off")
    check(await db.get_guild_tracking_config(GUILD_ID) == (set(), set()), "and can once it is over")

    menu = await on_page(db, "reset")
    for placeholder, kind, name in (
        ("Pick a member", discord.ui.UserSelect, "selected_reset_user_id"),
        ("Pick a channel", discord.ui.ChannelSelect, "selected_reset_channel_id"),
    ):
        await press(menu, placeholder, [42], kind)
        shown = [picked.id for picked in find(menu, kind, placeholder).default_values]
        check(shown == [42], f"“{placeholder}” shows what is picked, so it can be taken off again ({shown})")
        await press(menu, placeholder, [], kind)
        left = find(menu, kind, placeholder).default_values
        check(getattr(menu, name) is None and not left, f"and is empty once it was ({left})")

    await db.add_keywords(GUILD_ID, ["bruh"])
    menu = await on_page(
        db,
        "reset",
        keyword_name="bruh",
        keyword_offset=25,
        keyword_page="alerts",
        waiting_mode={"channel_mode": "only"},
    )
    await press(menu, "Reset everything")
    await press(menu, "Reset stats and settings")
    left = menu.keyword_name, menu.keyword_offset, menu.waiting_mode
    check(left == (None, 0, None), f"after the settings were deleted, the menu forgets the keyword it was on ({left})")


async def long_keyword_lists():
    """Every keyword can be removed one by one, however long it is or however many there are, and long lists never push the rest of a page or a banner out."""
    db, _ = make_db()
    long_ones = [f"{'z' * 200}{number:02d}" for number in range(10)]
    await db.add_keywords(GUILD_ID, long_ones)
    menu = await on_page(db, "keywords")
    options = find(menu, discord.ui.Select, "Remove keywords").options if shown_select(menu, "Remove keywords") else []
    check(
        len({option.value for option in options}) == 10 and all(len(option.value) <= 100 for option in options),
        f"keywords over 100 characters can be picked to remove ({len(options)})",
    )
    if options:
        await press(menu, "Remove keywords", [options[3].value, options[7].value], discord.ui.Select)
        left = await db.get_keywords(GUILD_ID)
        check(set(long_ones) - set(left) == {long_ones[3], long_ones[7]}, f"and exactly those go ({len(left)} left)")

    db, _ = make_db()
    named = sorted(f"{number:02d} {'word ' * 18}".strip() for number in range(40))
    await db.add_keywords(GUILD_ID, named)
    menu = await on_page(db, "keywords")
    first = "\n".join(text_of(item) for item in menu.children)
    await press(menu, "Next keywords")
    second = "\n".join(text_of(item) for item in menu.children)
    for page, shown in ((first, named[:25]), (second, named[25:])):
        listed = [name for name in named if f"`{name}`" in page]
        check(listed == shown, f"the text lists the same keywords as the menus ({len(listed)} of {len(shown)})")
    menu = await on_page(db, "keywords")
    values = [option.value for option in find(menu, discord.ui.Select, "Remove keywords").options]
    await press(menu, "Remove keywords", values, discord.ui.Select)
    said = menu.status_banner[0]
    check(len(said) <= 400 and "Removed 25" in said and "more" in said, f"a long answer is cut short ({len(said)})")

    form = AddKeywordModal(menu)
    form.keywords_input._value = ", ".join(f"new {'word ' * 10}{number}" for number in range(30))
    sent = interaction()
    sent.guild_id = GUILD_ID
    await form.handle_submit(sent)
    said = menu.status_banner[0]
    check("Added 30" in said and "more" in said and len(said) <= 700, f"adding many says how many more ({len(said)})")

    db, _ = make_db()
    await db.enable_whole_server(GUILD_ID)
    await db.add_keywords(GUILD_ID, [f"{number:02d}{'y' * 200}" for number in range(25)])
    menu = await on_page(db, "overview")
    page = "\n".join(text_of(item) for item in menu.children)
    check(
        all(part in page for part in ("**Mode:**", "**Keywords (25):**", "**What's counted:**", "**Replies:**")),
        "long keywords leave the rest of the overview readable",
    )

    # Discord takes up to 4,000 characters in a form's field.
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, [f"keyword {number:03d}" for number in range(250)])
    menu = await on_page(db, "keywords")
    check(not find(menu, discord.ui.Button, "Edit list").disabled, "a list of 3,000 characters can be edited here")
    await db.add_keywords(GUILD_ID, ["added since"])
    opened = await press(menu, "Edit list")
    if check_opened := opened.response.send_modal.await_args:
        field = check_opened.args[0].keywords_input
        check(field.max_length == 4000 and "added since" in field.default, "the form opens with the list as it is now")
    else:
        check(False, "the form opens")
    await db.add_keywords(GUILD_ID, [f"another keyword {number:03d}" for number in range(100)])
    late = await press(menu, "Edit list")
    check(
        not late.response.send_modal.await_count and "over 4,000 characters" in menu.status_banner[0],
        "one that has grown past the form's room since isn't opened, and the page says why",
    )
    page = "\n".join(text_of(item) for item in menu.children)
    check(
        find(menu, discord.ui.Button, "Edit list").disabled and f"/dashboard/{GUILD_ID}/" in page,
        "Edit list is off then, with a link to the website's",
    )


def custom_id(menu, starts):
    button = shown_button(menu, starts)
    return button and button.custom_id


async def paged_channel_lists():
    """Every channel on a list can be taken off one by one, however many there are: 25 at a time, the same ones in the text as in the menu."""
    db, _ = make_db()
    tracked = list(range(1001, 1061))
    await db.add_watched_channels(GUILD_ID, tracked)

    def shown(menu, starts):
        select = shown_select(menu, starts)
        return [int(option.value) for option in select.options] if select else []

    menu = await on_page(db, "channels")
    ids = []
    for page in (tracked[:25], tracked[25:50], tracked[50:]):
        text = "\n".join(text_of(item) for item in menu.children)
        named = [cid for cid in tracked if str(cid) in text]
        check(shown(menu, "Remove from") == page, f"the menu holds channels {page[0]} to {page[-1]}")
        check(named == page, f"and the text lists the same ones ({len(named)} of {len(page)})")
        check("(60, showing " in text, "with how many there are")
        ids.append([custom_id(menu, starts) for starts in ("Previous channels", "Channels ", "Next channels")])
        if page[-1] != tracked[-1]:
            await press(menu, "Next channels")
    check(None not in ids[0] and ids[0] == ids[1] == ids[2], "the page buttons keep their IDs from page to page")
    await press(menu, "Remove from", tracked[50:], discord.ui.Select)
    check(shown(menu, "Remove from") == tracked[25:50], "taking off the whole last page shows the one before it")
    await press(menu, "Previous channels")
    check(shown(menu, "Remove from") == tracked[:25], "and Previous goes back")
    await press(menu, "Next channels")
    await press(menu, "Remove from", tracked[25:50], discord.ui.Select)
    check(shown_button(menu, "Next channels") is None, "a list that fits one menu has no page buttons")

    await db.add_keywords(GUILD_ID, [f"word {number:02d}" for number in range(60)])
    menu = await on_page(db, "keywords")
    before = custom_id(menu, "Keywords 1–25")
    await press(menu, "Next keywords")
    check(custom_id(menu, "Keywords 26–50") == before, "the keywords' page buttons keep theirs too")

    await db.jar_set_channel_rule(GUILD_ID, tracked[:40], "exclude")
    bot = SimpleNamespace(db=db, get_cog=lambda name: None)
    jar = Shown(JarSettingsView(SimpleNamespace(bot=bot, invalidate=lambda guild_id: None), guild(), 1))
    await render(jar, "channels", banner=False)
    await press(jar, "Next exceptions")
    check(shown(jar, "Remove exceptions") == tracked[25:40], "the swear jar's exceptions have pages as well")
    await press(jar, "Remove exceptions", [tracked[39]], discord.ui.Select)
    left = (await db.jar_bundle(GUILD_ID))["rules"]
    check(tracked[39] not in left and tracked[38] in left, "so its 40th exception can be taken off")


def page_text(menu):
    return "\n".join(text_of(item) for item in menu.children)


async def nothing_counted():
    """A change that leaves nothing counted, or that changes nothing while tracking is off, says so, and a quick setup lists what it changes before it is used."""
    db, _ = make_db()
    await db.add_watched_channels(GUILD_ID, [31, 32])
    menu = await on_page(db, "channels")
    await press(menu, "Remove from", [31], discord.ui.Select)
    check("tracking is off" not in menu.status_banner[0], "taking off one of two channels says nothing about tracking")
    await press(menu, "Remove from", [32], discord.ui.Select)
    said, color = menu.status_banner
    check(
        "No longer tracking" in said and "tracking is off" in said and color == WARNING_COLOR,
        f"taking off the last one says that tracking is off now ({said})",
    )
    await db.enable_whole_server(GUILD_ID)
    await db.add_ignored_channels(GUILD_ID, [31])
    menu = await on_page(db, "channels")
    await press(menu, "Remove from", [31], discord.ui.Select)
    check("tracking is off" not in menu.status_banner[0], "an empty ignore list turns nothing off")
    await press(menu, "Switch to specific channels")
    said, color = menu.status_banner
    check(
        "Nothing is counted until" in said and color == WARNING_COLOR,
        f"switching to picked channels says that nothing is counted until some are ({said})",
    )

    await db.add_keywords(GUILD_ID, ["gg", "bruh"])
    menu = await on_page(db, "presets")
    await press(menu, "Keyword tracker")
    text = page_text(menu)
    off = "**Turns off:** Words, Messages, Uploaded files, Stickers, Links, Standard emojis, Custom emojis"
    check(off in text and "Turns on" not in text, "the question lists the settings that the quick setup changes")
    check("2 keyword(s) will be counted in every channel" in text, "and how many keywords move")
    await press(menu, "Use it")
    said, color = menu.status_banner
    check("Tracking is off" in said and color == WARNING_COLOR, f"with tracking off, the answer says so ({said})")
    await press(menu, "Keyword tracker")
    check("already set this way" in page_text(menu), "a quick setup that is in use already says so")
    await press(menu, "Cancel")
    await press(menu, "Silent tracking")
    check("**Turns on:** Private replies" in page_text(menu), "one that only changes the answers says that")
    await press(menu, "Use it")
    check("racking is off" not in menu.status_banner[0], "and nothing about tracking, which it leaves alone")
    await db.add_watched_channels(GUILD_ID, [31])
    await press(menu, "Full analytics")
    await press(menu, "Use it")
    said, color = menu.status_banner
    check(
        "racking is off" not in said and color == SUCCESS_COLOR, f"with tracking on it is set, and that's all ({said})"
    )


async def rule_of_a_new_keyword():
    """After one keyword is added, a button opens its rule. It goes with the next change, and adding several, or one that is there already, shows none."""
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, [f"word {number:02d}" for number in range(30)])
    menu = await on_page(db, "keywords")

    async def add(text):
        form = AddKeywordModal(menu)
        form.keywords_input._value = text
        sent = interaction()
        sent.guild_id = GUILD_ID
        await form.handle_submit(sent)

    await add("zz last")
    check(shown_button(menu, "Set up “zz last”") is not None, "adding one keyword offers its rule")
    await press(menu, "Next keywords")
    check(shown_button(menu, "Set up") is None, "the next change takes the button away")
    for several in ("one more, and another", "zz last"):
        await add(several)
        check(shown_button(menu, "Set up") is None, f"adding “{several}” shows no such button")
    await add("n" * 200)
    count = count_components(menu.children[0])
    check(shown_button(menu, "Set up “nnn") is not None and count <= 40, f"a long keyword gets one too ({count})")
    await press(menu, "Set up")
    check(
        (menu.active_tab, menu.keyword_name) == ("keyword", "n" * 200) and "matching" in page_text(menu),
        "a press opens the rule of that keyword",
    )
    menu = await on_page(db, "keywords")
    await add("short lived")
    await db.remove_keywords(GUILD_ID, ["short lived"])
    await press(menu, "Set up")
    check("isn't tracked any more" in page_text(menu), "a keyword removed meanwhile is said to be gone")


def buttons_of(menu):
    return [item for top in menu.children for item in all_items(top) if isinstance(item, discord.ui.Button)]


async def short_overview():
    """The overview has one row of buttons for what no section does, and they keep their IDs when the update note is hidden."""
    db, conn = make_db()
    await db.add_watched_channels(GUILD_ID, [31])
    conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, '1')", (GUILD_ID, R.UPDATE_NOTICE))
    db.forget_kept(GUILD_ID)
    menu = await on_page(db, "overview")
    shown = {button.label: button for button in buttons_of(menu)}
    actions = ["Track whole server", "Turn off tracking", "Swear jar", "Open dashboard"]
    check(list(shown) == ["Got it, hide this", *actions, "Close"], f"the overview's buttons are {list(shown)}")
    rows = [item for top in menu.children for item in all_items(top) if isinstance(item, discord.ui.ActionRow)]
    check(any([child.label for child in row.children] == actions for row in rows if len(row.children) > 1), "in a row")
    link = shown.get("Open dashboard")
    check(
        link is not None and link.url == f"{SITE_URL}/dashboard/{GUILD_ID}/settings",
        "with a link to this server's settings on the website",
    )
    ids = {label: button.custom_id for label, button in shown.items()}
    await press(menu, "Got it, hide this")
    left = {button.label: button.custom_id for button in buttons_of(menu)}
    check("Got it, hide this" not in left, "the update note can be hidden")
    check(all(ids[label] == left[label] for label in left), "and every other button keeps its ID")
    count = count_components(menu.children[0])
    check(count <= 24, f"the overview is short ({count} components)")


async def no_longer_a_manager():
    """Who opened /settings and then lost Manage Server, or was timed out, changes nothing with it: not with a button, and not with a form that was open already."""
    manager = discord.Permissions(manage_guild=True)
    for what, permissions, timed_out in (
        ("without Manage Server", discord.Permissions.none(), False),
        ("while timed out", manager, True),
    ):
        db, _ = make_db()
        await db.add_watched_channels(GUILD_ID, [31])
        menu = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild(), 1)
        menu.active_tab = "keywords"
        await menu.load_state()
        menu.build_ui()

        def person(permissions, timed_out, server=menu.guild):
            found = MagicMock(spec=discord.Member, id=1, guild=server, guild_permissions=permissions)
            found.is_timed_out.return_value = timed_out
            return found

        state = discord.Client(intents=discord.Intents.none())._connection
        message = Message(state, menu, user=person(manager, False))
        opened = message.press("Add")
        await opened.done()
        opened.response.modal.keywords_input._value = "sneaky"
        opened.user = person(permissions, timed_out)
        sent = message.submit(opened)
        await sent.done()
        check(not await db.get_keywords(GUILD_ID) and sent.told, f"a form sent {what} saves nothing ({sent.told})")
        pressed = message.press(values=("overview",), custom_id=message.drawn[0][2], user=person(manager, False))
        await pressed.done()
        pressed = message.press("Turn off tracking", user=person(permissions, timed_out))
        await pressed.done()
        check(
            pressed.told and "Turn off tracking?" not in page_text(message.on_screen),
            f"and a button pressed {what} does nothing ({pressed.told})",
        )


async def swear_jar_on_the_same_message():
    """“Swear jar” puts the jar's settings on the same message, with a way back to /settings, instead of leaving two menus open."""
    db, _ = make_db()
    await db.add_watched_channels(GUILD_ID, [31])
    cogs = {}
    bot = SimpleNamespace(db=db, get_cog=cogs.get)
    menu = SettingsMenuView(bot, guild(), 1)
    await menu.load_state()
    menu.build_ui()
    owner = SimpleNamespace(id=1, guild=guild(), guild_permissions=discord.Permissions.all())
    message = Message(discord.Client(intents=discord.Intents.none())._connection, menu, user=owner)
    opening = message.press("Swear jar")
    await opening.done()
    check(
        "isn't loaded" in "".join(opening.told) and message.on_screen is menu,
        f"without the swear jar the button says so, and the menu stays ({opening.told})",
    )
    cogs["SwearJar"] = SimpleNamespace(bot=bot, invalidate=lambda guild_id: None)
    opening = message.press("Swear jar")
    await opening.done()
    shown = message.on_screen
    check(
        type(shown) is JarSettingsView and not opening.told and shown.viewer is owner,
        f"the swear jar's settings come up on the same message ({type(shown).__name__}, {opening.told})",
    )
    if type(shown) is not JarSettingsView:
        return
    await message.press("Turn on").done()
    check((await db.jar_settings(GUILD_ID))["enabled"], "and save as they do in /swearjar settings")
    await message.press("Back to /settings").done()
    check(
        type(message.on_screen) is SettingsMenuView and "Specific channels" in page_text(message.on_screen),
        "Back to /settings shows the overview again",
    )
    alone = JarSettingsView(cogs["SwearJar"], guild(), 1)
    await alone.load_state()
    alone.build_ui()
    check(
        "Back to /settings" not in [button.label for button in buttons_of(alone)],
        "/swearjar settings, opened by itself, has no such button",
    )


async def setting_lines():
    """Each setting is on a line of its own beside its button, and the two pages with too many for that have one menu, ticked for what is on. A change there saves only what was ticked or unticked."""
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    for page, names in (("words", P.PAGE_SETTINGS["words"]), ("voice", P.PAGE_SETTINGS["voice"])):
        menu = await on_page(db, page)
        settings = (await db.get_rules(GUILD_ID)).settings
        for name in names:
            setting, on = R.SETTING_BY_NAME[name], getattr(settings, name)
            control = find(menu, discord.ui.Button, setting.label)
            check(
                (control.label, control.style)
                == (("Turn off", discord.ButtonStyle.secondary) if on else ("Turn on", discord.ButtonStyle.success)),
                f"{setting.label} has its button beside it ({control.label})",
            )
    menu = await on_page(db, "display")
    check(find(menu, discord.ui.Button, "Time zone").label == "Change…", "the time zone has its button beside it")

    async def settings():
        return (await db.get_rules(GUILD_ID)).settings

    for page, starts in (("counted", "What to count"), ("who", "Which messages count")):
        names = set(P.PAGE_SETTINGS[page])
        menu = await on_page(db, page)
        select = shown_select(menu, starts)
        if select is None:
            check(False, f"the {page} page has one menu for its settings")
            continue
        now = await settings()
        ticked = {option.value for option in select.options if option.default}
        check(
            {option.value for option in select.options} == names
            and ticked == {name for name in names if getattr(now, name)},
            f"the {page} page has one menu for its {len(names)} settings, ticked for those that are on",
        )
        check(all(option.description for option in select.options), "and each says what it does")
        first, second = sorted(ticked)[:2]
        await db.save_settings(GUILD_ID, {first: False})
        await press(menu, starts, ticked - {second}, discord.ui.Select)
        now = await settings()
        check(not getattr(now, second), f"unticking {second} turns it off")
        check(not getattr(now, first), f"and {first}, turned off elsewhere meanwhile, stays off")
        label = R.SETTING_BY_NAME[second].label
        check(menu.status_banner[0] == f"{label} is off.", f"the answer names what changed ({menu.status_banner[0]})")
        await press(menu, starts, [first, second], discord.ui.Select)
        now, said = await settings(), menu.status_banner[0]
        check({name for name in names if getattr(now, name)} == {first, second}, "several change in one press")
        check("Turned on: " in said and "Turned off: " in said, f"and the answer lists both ways ({said})")
        await press(menu, starts, [first, second], discord.ui.Select)
        check(menu.status_banner is None, "the same picks again change nothing")
        await press(menu, starts, [], discord.ui.Select)
        now = await settings()
        check(not any(getattr(now, name) for name in names), "everything can be turned off at once")


async def one_round_trip():
    """Opening the menu, and every redraw after a change, reads all of the server's settings in one round trip."""
    trips = []

    class Counted(wc_sqlite_db.SqliteSession):
        async def execute(self, sql, args=()):
            trips.append(sql)
            return await super().execute(sql, args)

        async def run_many(self, statements):
            before = len(trips)
            answers = await super().run_many(statements)
            trips[before:] = ["together"]
            return answers

    db, _ = make_db()
    await db.enable_whole_server(GUILD_ID)
    await db.add_keywords(GUILD_ID, ["bruh", "gg"])
    menu = await on_page(db, "overview")
    with patch.object(wc_sqlite_db, "SqliteSession", Counted):
        db.forget_kept(GUILD_ID)
        await menu.load_state()
        check(trips == ["together"], f"the menu's settings are read in one round trip ({trips})")
        await menu.load_state()
        check(trips == ["together"], "and going to another page right after asks nothing again")
    check(menu.keywords == ["bruh", "gg"], f"the keywords are the ones of the rules ({menu.keywords})")


async def presses_too_late():
    """A press that reaches the bot after Discord's 3 seconds still saves and still redraws the menu, and one that can't open its form any more says to press again."""
    select, button = discord.ui.Select, discord.ui.Button
    kept = {"keyword_name": "bruh"}
    for tab, keeps, steps in (
        ("overview", {}, [("Got it",)]),
        ("overview", {}, [("Track whole server",)]),
        ("overview", {"watched": True}, [("Track whole server",), ("Switch",)]),
        ("overview", {"watched": True}, [("Turn off tracking",), ("Turn off",)]),
        ("channels", {"whole": True}, [("Switch to specific",)]),
        ("channels", {}, [("Add channels", [50], discord.ui.ChannelSelect)]),
        ("channels", {"watched": True}, [("Remove from", [70], select)]),
        ("channels", {"watched": True}, [("Clear list",), ("Clear the list",)]),
        ("keywords", {}, [("Remove keywords", ["bruh"], select)]),
        ("keywords", {}, [("Remove all",), ("Remove them",)]),
        ("counted", {}, [("What to count", ["track_messages"], select)]),
        ("words", {}, [("Skip links",)]),
        ("presets", {}, [("Keyword tracker",), ("Use it",)]),
        ("keyword", kept, [("Exact case",)]),
        ("reset", {"selected_reset_user_id": 42}, [("Reset all counts",), ("Reset all counts",)]),
        ("reset", {}, [("Allow re-analysis",), ("Clear and allow",)]),
        ("reset", {}, [("Reset everything",), ("Reset both",)]),
    ):
        db, conn = make_db()
        await db.add_keywords(GUILD_ID, ["bruh"])
        conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, 'update_notice', '1')", (GUILD_ID,))
        conn.execute(
            "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words) VALUES (?, 42, 70, 2026, 1, 5)",
            (GUILD_ID,),
        )
        keeps = dict(keeps)
        if keeps.pop("watched", None):
            await db.add_watched_channels(GUILD_ID, [70])
        if keeps.pop("whole", None):
            await db.enable_whole_server(GUILD_ID)
        menu = await on_page(db, tab, **keeps)
        before = list(conn.iterdump())
        what = f"{tab}: {steps[-1][0]}"
        try:
            for step in steps:
                await press(menu, step[0], *step[1:2], kind=step[2] if len(step) > 2 else button, late=True)
        except discord.HTTPException as error:
            check(False, f"{what}, pressed too late, is still done ({error})")
            continue
        check(
            list(conn.iterdump()) != before and menu.status_banner is not None,
            f"{what}, pressed too late, is still done and shown ({menu.status_banner})",
        )

    for tab, keeps, label in (
        ("keywords", {}, "Add"),
        ("keywords", {}, "Edit list"),
        ("who", {}, "Command prefixes"),
        ("display", {}, "Time zone"),
        ("keyword", kept | {"keyword_page": "alerts"}, "Milestone"),
    ):
        db, _ = make_db()
        await db.add_keywords(GUILD_ID, ["bruh"])
        menu = await on_page(db, tab, **keeps)
        try:
            await press(menu, label, late=True)
        except discord.HTTPException as error:
            check(False, f"{tab}: a form asked for too late is taken well ({error})")
            continue
        said = (menu.status_banner or [""])[0]
        check("too late" in said, f"{tab}: “{label}” pressed too late to open its form says to press again ({said!r})")


async def alerts_and_summaries():
    """The alert form takes every number its page shows, the page says when alerts can't be posted, and the lists of channels and what an answer's place is read right."""

    def channel(kind, cid, name, **can):
        perms = discord.Permissions(view_channel=True, **can)
        found = MagicMock(spec=kind, id=cid, mention=f"<#{cid}>", guild=place)
        found.name, found.permissions_for.return_value = name, perms
        return found

    place = guild()
    here = {
        700: channel(discord.TextChannel, 700, "quiet", send_messages=False),
        701: channel(discord.TextChannel, 701, "open", send_messages=True),
        777: channel(discord.CategoryChannel, 777, "Games"),
    }
    place.get_channel = place.get_channel_or_thread = here.get
    place.me = SimpleNamespace(id=5)
    place.default_role = SimpleNamespace(id=GUILD_ID, guild=place)

    db, conn = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])

    async def alerts(**changes):
        for name, value in changes.items():
            conn.execute(f"UPDATE keyword SET {name} = ? WHERE guild_id = ?", (value, GUILD_ID))
        db.forget_kept()
        menu = await on_page(db, "keyword", server=place, keyword_name="bruh", keyword_page="alerts")
        return menu, "\n".join(text_of(item) for item in menu.children)

    async def send_form(menu, step, cooldown):
        form = (await press(menu, "Milestone")).response.send_modal.await_args.args[0]
        fits = len(step) <= form.step.max_length and len(cooldown) <= form.cooldown.max_length
        form.step._value, form.cooldown._value, form.reaction._value = step, cooldown, ""
        await form.handle_submit(interaction())
        rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
        return fits, rule.alert_step, rule.alert_cooldown

    menu, page = await alerts(alert_step=1000000, alert_cooldown=86400)
    check("1,000,000" in page and "86,400" in page, "the page writes both numbers the same way")
    now = await send_form(menu, "1,000,000", "86,400")
    check(now == (True, 1000000, 86400), f"and the form takes them as the page writes them ({now})")
    menu, _ = await alerts(alert_step=10_000_000, alert_cooldown=10_000_000)
    form = (await press(menu, "Milestone")).response.send_modal.await_args.args[0]
    check(
        len(form.step.default) <= form.step.max_length and len(form.cooldown.default) <= form.cooldown.max_length,
        f"a number out of range in the database still opens a form Discord takes ({form.step.default}, {form.cooldown.default})",
    )
    _, page = await alerts(alert_step=5, alert_cooldown=5, alert_reaction="[free](https://bad.example)")
    check("**Reaction:** none" in page, "a stored reaction that is no emoji shows as none, never as a link")
    _, page = await alerts(alert_reaction="🎉")
    check("**Reaction:** 🎉" in page, "and an emoji as itself")
    for cid, mode, warns in ((700, "every", True), (701, "every", False), (702, "every", True), (700, "off", False)):
        _, page = await alerts(alert_channel_id=cid, alert_mode=mode)
        check(("can't post" in page) == warns, f"alerts {mode} in {cid}: the page warns only when they can't be sent")

    rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
    await db.save_keyword_rule(
        GUILD_ID, R.replace(rule, alert_reaction="", channel_mode="only", channels=frozenset({777, 701}))
    )
    menu = await on_page(db, "keyword", server=place, keyword_name="bruh", keyword_page="channels")
    page = "\n".join(text_of(item) for item in menu.children)
    check("**Games** (category)" in page and "<#701>" in page, "a keyword's page names a picked category")

    for private, ids, said in (
        (False, [], "Public, anywhere"),
        (False, range(200, 208), "Public in <#200>, <#201>, <#202>, and 5 more, private elsewhere"),
        (True, [200], "Private everywhere"),
    ):
        await db.save_settings(GUILD_ID, {"private_replies": private}, command_channels=list(ids))
        menu = await on_page(db, "overview")
        line = menu.rules_summary().split("\n")[-1]
        check(line == f"**Replies:** {said}", f"the overview says where answers show ({line})")


def shown_select(menu, starts):
    try:
        return find(menu, discord.ui.Select, starts)
    except LookupError:
        return None


def shown_button(menu, starts):
    try:
        return find(menu, discord.ui.Button, starts)
    except LookupError:
        return None


async def main():
    time_zones()
    db, _ = make_db()
    await budgets(db)
    db, _ = make_db()
    await handlers(db)
    await lists_changed_elsewhere(db)
    await keyword_list_changed_elsewhere(db)
    await pressed_before_the_redraw()
    await everyone_role()
    await tracking_lists()
    await switching_modes()
    await resets_and_turning_off()
    await long_keyword_lists()
    await paged_channel_lists()
    await nothing_counted()
    await rule_of_a_new_keyword()
    await short_overview()
    await no_longer_a_manager()
    await swear_jar_on_the_same_message()
    await setting_lines()
    await one_round_trip()
    await presses_too_late()
    await alerts_and_summaries()
    print(f"wc_settings_hub_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
