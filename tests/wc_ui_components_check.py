"""The shared Components v2 helpers (cogs/utils/components.py): text cut to fit, names shown as they are written, private answers that are never public, and custom IDs that stay put while a menu redraws and that a late click can't carry over to a button that does something else.

discord.py's own view store routes the presses (tests/helpers/live_message.py), and the menus save to a real database (SQLite).

Run from the WordCounter repo root:
    python tests/wc_ui_components_check.py
"""

import ast
import asyncio
import gc
import io
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402
from live_message import Message, Press, controls, http_error, words  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

import OwnerCommands  # noqa: E402
from Errors import ErrorDisplayView  # noqa: E402
from cogs import count, server_banner  # noqa: E402
from cogs.analyze_chat import AnalyzeConfirmView, LiveCoverage  # noqa: E402
from cogs.counter_cmds import (  # noqa: E402
    AddKeywordModal,
    BulkEditKeywordsModal,
    SettingsMenuView,
    UpdateNoteView,
)
from cogs.swear_jar import FormModal, JarSettingsView  # noqa: E402
from cogs.utils import background, blacklist, components, lookup, settings_pages, stored_data  # noqa: E402
from cogs.utils.banner_store import BannerRow  # noqa: E402
from cogs.utils.rules import KeywordRule  # noqa: E402
from cogs.utils.server_banner import BannerSettings  # noqa: E402
from cogs.utils.components import (  # noqa: E402
    TEXT_BUDGET,
    AuthorOnlyView,
    clip_text,
    code_span,
    create_v2_container,
    fit_container_text,
    format_channel_or_category,
    make_button,
    safe_name,
)
from cogs.utils.settings_pages import KEYWORD_PAGES  # noqa: E402
from paginator import ButtonPaginator  # noqa: E402

FAILS = []
ROOT = Path(__file__).resolve().parent.parent
GUILD_ID = 999
OWNER_ID = 42


def check(ok, label):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)


async def nothing(interaction):
    pass


def make_guild():
    me = SimpleNamespace(id=5, guild_permissions=discord.Permissions.all(), top_role=99)
    return SimpleNamespace(
        id=GUILD_ID,
        name="Test Guild",
        icon=None,
        me=me,
        roles=[],
        text_channels=[],
        get_channel=lambda channel_id: None,
        get_role=lambda role_id: None,
    )


def text_channel():
    """A text channel where everybody may do everything."""
    channel = MagicMock(spec=discord.TextChannel)
    channel.permissions_for.return_value = discord.Permissions.all()
    return channel


def make_bot(db):
    guild = make_guild()
    return guild, SimpleNamespace(db=db, get_cog=lambda name: None, get_guild=lambda guild_id: guild)


async def jar_menu(db):
    guild, bot = make_bot(db)
    menu = JarSettingsView(SimpleNamespace(bot=bot, invalidate=lambda guild_id: None), guild, OWNER_ID)
    await menu.load_state()
    return menu


async def settings_menu(db):
    guild, bot = make_bot(db)
    menu = SettingsMenuView(bot, guild, OWNER_ID)
    await menu.load_state()
    return menu


def put_up(state, menu, message_id):
    menu.build_ui()
    owner = SimpleNamespace(id=OWNER_ID, guild=menu.guild, guild_permissions=discord.Permissions.all())
    message = Message(state, menu, user=owner, message_id=message_id)
    menu.message = SimpleNamespace(id=message_id, edit=lambda *, view, **kwargs: message.edit(view, kwargs))
    return message


def ids(view):
    view.to_components()
    return [item.custom_id for item in view.walk_children() if item.is_dispatchable()]


class AMenuWhoseClassNameIsLongEnoughToFillACustomIdNearlyAllByItself(AuthorOnlyView):
    id_scope = "a scope that is long as well, so it is cut"


async def long_names(state):
    view = AMenuWhoseClassNameIsLongEnoughToFillACustomIdNearlyAllByItself(author_id=1)
    label = "A label with quite a few words so that it is long too"
    view.add_item(discord.ui.ActionRow(*(make_button(f"{label}, {name}", callback=nothing) for name in "abc")))
    view.add_item(discord.ui.ActionRow(*(make_button(label, callback=nothing) for _ in range(3))))
    given = ids(view)
    check(len(set(given)) == 6, f"long names stay different from each other ({len(set(given))} of 6)")
    check(max(map(len, given)) <= 100, "and inside Discord's 100 characters")


async def handed_over(state):
    old, new = (AuthorOnlyView(author_id=1) for _ in range(2))
    for view in (old, new):
        view.add_item(discord.ui.ActionRow(make_button("Save", callback=nothing)))
        view.add_item(discord.ui.ActionRow(discord.ui.Button(label="Fixed", custom_id="fixed")))
    first = ids(old)
    ids(new)
    new.steady_ids_from(old)
    check(ids(new) == first, "a view that was measured before it took over still takes over the other's IDs")
    check(first[1] == "fixed", "and a control's own ID is left alone")


QUESTIONS = {
    JarSettingsView: {
        "overview": ("turn_off",),
        "words": ("restore_words",),
        "channels": ("clear_exceptions",),
        "goal": ("end_goal", "replace_goal"),
        "reset": ("reset_member", "reset_all"),
    },
    SettingsMenuView: {
        "overview": ("whole_server", "disable_server"),
        "channels": ("whole_server", "clear_channels"),
        "keywords": ("clear_keywords",),
        "presets": ("preset:silent",),
        "reset": ("wipe_server", "scoped_reset", "reanalysis"),
    },
}


async def pages(menu):
    """Draws every page of a menu, with every question it can ask, and gives each one's name."""
    for tab, _, _ in menu.sections:
        for question in (None, *QUESTIONS[type(menu)].get(tab, ())):
            menu.active_tab, menu.pending_confirmation = tab, question
            if question == "replace_goal":
                menu.new_goal = ("Cake", 20)
            menu.build_ui()
            yield f"{tab} {question or ''}".strip()


def numbered(view):
    """The IDs told apart only by the order the controls stand in, which shifts when one goes."""
    return [custom_id for custom_id in ids(view) if re.search(r":\d+$", custom_id)]


async def every_page(state):
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, [f"keyword number {n}" for n in range(40)])
    await db.add_watched_channels(GUILD_ID, [21])
    await db.jar_set_goal(GUILD_ID, "Pizza", 10, None, False)
    await db.jar_set_language(GUILD_ID, "polish", True)
    for menu in (await jar_menu(db), await settings_menu(db)):
        shaky, twice = [], []
        async for name in pages(menu):
            shaky += [f"{name}: {custom_id}" for custom_id in numbered(menu)]
            twice += [name] if len(set(ids(menu))) != len(ids(menu)) else []
        menu.pending_confirmation, menu.keyword_name = None, "keyword number 1"
        if isinstance(menu, SettingsMenuView):
            for page in KEYWORD_PAGES:
                menu.active_tab, menu.keyword_page = "keyword", page
                menu.build_ui()
                shaky += [f"keyword {page}: {custom_id}" for custom_id in numbered(menu)]
        check(not shaky, f"{type(menu).__name__}: every control has a name of its own on every page {shaky[:3]}")
        check(not twice, f"{type(menu).__name__}: no page uses an ID twice {twice}")


async def question_buttons(state):
    """The button that asks and the button that answers never share an ID, or the second click of a double click would answer."""
    db, _ = make_db()
    await db.jar_set_goal(GUILD_ID, "Pizza", 10, None, False)
    await db.add_keywords(GUILD_ID, ["gg"])
    await db.add_watched_channels(GUILD_ID, [21])
    for menu in (await jar_menu(db), await settings_menu(db)):
        plain, shared = {}, []
        async for name in pages(menu):
            tab, _, question = name.partition(" ")
            ids(menu)
            # A switch beside a line of text (in a Section) stays where it is while a question is open.
            rows = [row for row in menu.walk_children() if isinstance(row, discord.ui.ActionRow)]
            named = {item.custom_id: item for row in rows for item in row.children}
            if not question:
                plain = named
                continue
            always = {"Go to a section", "Back to overview", "Back to keywords", "Close"}
            shared += [
                f"{tab} {question}: {plain[custom_id]}"
                for custom_id, item in named.items()
                if custom_id in plain and (getattr(item, "label", None) or item.placeholder) not in always
            ]
        check(not shared, f"{type(menu).__name__}: no question is answered by the click that asked it {shared}")


async def double_clicks(state):
    db, _ = make_db()
    menu = await jar_menu(db)
    menu.active_tab = "reset"
    message = put_up(state, menu, 601)
    wiped = []

    async def jar_reset_members(*args, **kwargs):
        wiped.append(args)

    db.jar_reset_members = jar_reset_members
    ask = message.id_of("Reset the whole jar")
    await message.press(custom_id=ask).done()
    await message.press(custom_id=ask).done()
    check(not wiped, "a double click on “Reset the whole jar” only asks")
    check("Reset the whole jar?" in words(message.on_screen), "and the question stays up")

    menu = await jar_menu(db)
    menu.active_tab = "words"
    before = await db.jar_settings(GUILD_ID)
    message = put_up(state, menu, 602)
    shown = controls(message.on_screen)
    switches = [item.custom_id for item in shown if getattr(item, "label", None) in ("Turn on", "Turn off")]
    # English is on and Polish is off at first: Polish goes on, then two quick clicks turn English off.
    await message.press(custom_id=switches[1]).done()
    english_off = message.id_of("Turn off")
    await message.press(custom_id=english_off).done()
    late = message.press(custom_id=english_off)
    await late.done()
    after = await db.jar_settings(GUILD_ID)
    changed = {key for key in after if after[key] != before[key]}
    check(len(changed) == 2, f"a double click on one language's switch leaves the other language alone ({changed})")
    check(not late.told, "and the late click gets no notice")
    check("Keep at least one language" not in words(message.on_screen), "nor does it try to turn the other one off")


async def switches_say_what_they_do(state):
    db, _ = make_db()
    menu = await settings_menu(db)
    menu.active_tab = "words"
    message = put_up(state, menu, 603)

    def switch():
        """The button beside the line of "Skip links"."""
        for item in message.on_screen.walk_children():
            if isinstance(item, discord.ui.Section) and "Skip links" in item.children[0].content:
                return item.accessory

    turn_on = switch().custom_id
    check(switch().label == "Turn on", "a setting that is off has a way to turn it on beside it")
    await message.press(custom_id=turn_on).done()
    check(switch().label == "Turn off", "a click on it turns the setting on")
    await message.press(custom_id=turn_on).done()
    check(switch().label == "Turn off", "and the second click of a double click doesn't turn it back off")
    await message.press(custom_id=switch().custom_id).done()
    check(switch().custom_id == turn_on, "back off, the switch has its first ID again")


async def goal_replaced(state):
    """A goal that has collected something is only replaced after a question that says what goes, as on the website."""

    async def change(message, *answers):
        opened = message.press("Change goal")
        await opened.done()
        for field, answer in zip(opened.response.modal.inputs, answers, strict=True):
            field._value = answer
        await message.submit(opened).done()

    async def saved():
        goal = await db.jar_goal(GUILD_ID)
        return goal["label"], goal["target"], goal["progress"], goal["channel_id"], bool(goal["ping"])

    db, conn = make_db()
    await db.jar_set_goal(GUILD_ID, "Pizza", 1000, 111, True)
    menu = await jar_menu(db)
    menu.guild.get_channel = {111: text_channel()}.get
    menu.active_tab = "goal"
    message = put_up(state, menu, 612)
    await change(message, "Cake", "50")
    check(await saved() == ("Cake", 200, 0, 111, True), "a goal with nothing collected is changed at once")
    # Fined after the panel was drawn.
    conn.execute("UPDATE jar_goals SET progress = 40")
    conn.commit()
    await change(message, "Trip", "1,000")
    check(await saved() == ("Cake", 200, 40, 111, True), "one that collected something isn't")
    shown = words(message.on_screen)
    check(all(part in shown for part in ("Cake", "$10.00", "Trip", "$1,000.00")), f"the question names both ({shown})")
    await message.press("Cancel").done()
    check(await saved() == ("Cake", 200, 40, 111, True), "and Cancel keeps it")
    await change(message, "Trip", "1,000")
    await message.press("Replace goal").done()
    check(await saved() == ("Trip", 4000, 0, 111, True), "a yes replaces it, with the same channel and ping")
    check("Goal set: Trip, $1,000.00." in words(message.on_screen), "and the panel says so")
    check("Replace goal" not in words(message.on_screen), "and asks nothing more")


async def forms_during_a_redraw(state):
    """A form opened from a panel that is being replaced saves over what the database holds by then, not over what that panel showed."""

    async def fill_in_during(message, press, opener, *answers):
        """Presses `opener` while `press` waits for its redraw to load, then sends the form with `answers`."""
        await asyncio.sleep(0.05)
        opened = message.press(opener)
        await asyncio.sleep(0.05)
        loading.set()
        await press.done()
        await send(message, opened, *answers)

    async def send(message, opened, *answers):
        for field, answer in zip(opened.response.modal.inputs, answers, strict=False):
            field._value = answer
        await message.submit(opened).done()

    load_state = JarSettingsView.load_state
    loading = asyncio.Event()

    async def slow_load(self):
        await loading.wait()
        await load_state(self)

    db, _ = make_db()
    await db.jar_set_goal(GUILD_ID, "Pizza", 1000, 111, True)
    menu = await jar_menu(db)
    menu.guild.get_channel = {111: text_channel()}.get
    menu.active_tab = "goal"
    message = put_up(state, menu, 610)
    with patch.object(JarSettingsView, "load_state", slow_load):
        await fill_in_during(message, message.press("Stop pinging @everyone"), "Change goal")
    goal = await db.jar_goal(GUILD_ID)
    check(not goal["ping"], "a goal changed while “Stop pinging @everyone” redraws stays without the ping")
    check(goal["label"] == "Pizza" and goal["channel_id"] == 111, "and keeps its name and its channel")

    menu = await jar_menu(db)
    menu.active_tab = "words"
    message = put_up(state, menu, 611)
    adding = message.press("Add words")
    await adding.done()
    for field, answer in zip(adding.response.modal.inputs, ("fooz", "2"), strict=True):
        field._value = answer
    loading.clear()
    with patch.object(JarSettingsView, "load_state", slow_load):
        await fill_in_during(message, message.submit(adding), "Remove words", "fooz")
    left = [word for word, _, removed in (await db.jar_bundle(GUILD_ID))["overrides"] if not removed]
    check(left == [], f"a word added a moment ago can be removed while the page redraws ({left})")
    check("Removed 1 word(s)." in words(message.on_screen), "and the page says it was removed")


async def ignored_before(db, channels):
    """Leaves an ignore list from an earlier time in whole server mode, with nothing tracked now."""
    await db.enable_whole_server(GUILD_ID)
    await db.add_ignored_channels(GUILD_ID, channels)
    await db.switch_to_specific_mode(GUILD_ID)


async def the_list_on_the_screen(state):
    """“Clear list” asks about the list the person sees once the page for the other mode, which was on its way, is up. Only a yes to that clears it, and never the other list."""
    for whole_server in (False, True):
        db, _ = make_db()
        await ignored_before(db, [11, 12])
        if whole_server:
            await db.enable_whole_server(GUILD_ID)
        else:
            await db.add_watched_channels(GUILD_ID, [21, 22])
        menu = await settings_menu(db)
        menu.active_tab = "channels"
        message = put_up(state, menu, 620 + whole_server)
        switch = "Switch to specific channels" if whole_server else "Switch to whole server"
        message.gate = asyncio.Event()
        message.press(switch)
        await asyncio.sleep(0.05)
        clear = message.press("Clear list")
        await asyncio.sleep(0.05)
        message.gate.set()
        await clear.done()
        watched, ignored = await db.get_guild_tracking_config(GUILD_ID)
        still = set() if whole_server else {21, 22}
        check(
            (watched, ignored) == (still, {11, 12}),
            f"“Clear list” right after “{switch}” clears nothing yet ({ignored})",
        )
        check(not clear.told, "and gets no notice")
        asked = words(message.on_screen)
        check(WHOLE_SERVER_QUESTION not in asked and "Clear the ignore list?" not in asked, "it is the last one asked")
        check(
            ("Clear the tracked list?" in asked) is not whole_server, "about the list that is shown, unless it is empty"
        )
        if not whole_server:
            await message.press("Clear the list").done()
            lists = await db.get_guild_tracking_config(GUILD_ID)
            check(lists == (set(), {11, 12}), f"and a yes clears that one and keeps the ignore list ({lists})")


WHOLE_SERVER_QUESTION = "Switch to whole server?"


async def asking_before_whole_server(state):
    """Whole server mode replaces the picked channels, so both buttons that turn it on ask first, whatever the panel they are on still shows."""
    picked = {21, 22}
    for number, (tab, ask) in enumerate((("overview", "Track whole server"), ("channels", "Switch to whole server"))):
        switched = []

        async def opened(message_id, channels=(), added_since=()):
            db, _ = make_db()
            await ignored_before(db, [11])
            if channels:
                await db.add_watched_channels(GUILD_ID, sorted(channels))
            menu = await settings_menu(db)
            menu.active_tab = tab
            message = put_up(state, menu, message_id + 10 * number)
            if added_since:
                await db.add_watched_channels(GUILD_ID, sorted(added_since))
            enable = db.enable_whole_server
            switched.clear()

            async def enable_whole_server(guild_id):
                switched.append(guild_id)
                await enable(guild_id)

            db.enable_whole_server = enable_whole_server
            return db, message

        async def watched(db):
            return (await db.get_guild_tracking_config(GUILD_ID))[0]

        def asks(message):
            buttons = [name for name, _, _ in message.drawn]
            return WHOLE_SERVER_QUESTION in words(message.on_screen) and "Cancel" in buttons

        db, message = await opened(630, picked)
        await message.press(ask).done()
        check(await watched(db) == picked, f"{tab}: “{ask}” keeps the picked channels ({await watched(db)})")
        check(asks(message), f"{tab}: and asks first")
        if asks(message):
            await message.press("Cancel").done()
            check(await watched(db) == picked and not switched, f"{tab}: Cancel keeps them too")
            check(not asks(message) and message.heard(message.id_of(ask)), f"{tab}: and the page is back as it was")

        db, message = await opened(631, picked)
        first = message.id_of(ask)
        for _ in range(2):
            late = message.press(custom_id=first)
            await late.done()
        check(await watched(db) == picked and asks(message), f"{tab}: a double click on “{ask}” only asks")
        check(not late.told, f"{tab}: and the late click gets no notice")
        if asks(message):
            answers = [message.press("Switch"), message.press("Switch")]
            await answers[-1].done()
            check(await watched(db) == {1}, f"{tab}: Switch turns whole server mode on")
            check(len(switched) == 1, f"{tab}: once, also after a double click ({len(switched)})")
            check(not any(press.told for press in answers), f"{tab}: without a notice")
            check("Whole server mode is on." in words(message.on_screen), f"{tab}: and the page says so")
            check((await db.get_guild_tracking_config(GUILD_ID))[1] == {11}, f"{tab}: the ignore list stays")

        db, message = await opened(632, picked)
        await message.press(ask).done()
        if asks(message):
            message.gate = asyncio.Event()
            message.press("Cancel")
            await asyncio.sleep(0.05)
            second = message.press("Switch")
            await asyncio.sleep(0.05)
            message.gate.set()
            await second.done()
            check(await watched(db) == picked and not switched, f"{tab}: Switch right after Cancel changes nothing")

        db, message = await opened(633, added_since=picked)
        await message.press(ask).done()
        check(
            await watched(db) == picked and asks(message),
            f"{tab}: channels picked elsewhere since the page was drawn are asked about, not dropped ({await watched(db)})",
        )

        db, message = await opened(634)
        await message.press(ask).done()
        check(await watched(db) == {1} and not asks(message), f"{tab}: with nothing picked it switches at once")


KEYWORDS = [code_span(f"keyword {number}, or so") for number in range(300)]


async def clipped_text(state):
    long = "one two, three · four\n" * 40
    over = [limit for limit in range(-3, 200) if len(clip_text(long, limit)) > max(0, limit)]
    check(not over, f"clipped text is never longer than the limit, however small (over at {over[:5]})")
    check(clip_text("short", 5) == "short", "text that fits is left as it is")

    for separator in (" · ", ", ", "\n"):
        clipped = clip_text("**Keywords**\n" + separator.join(KEYWORDS), 1000)
        kept = clipped.removeprefix("**Keywords**\n").removesuffix("…").strip(" ·,\n")
        check(len(clipped) > 900, f"a heading over a long list split by {separator!r} keeps the list ({len(clipped)})")
        whole = all(item in KEYWORDS for item in re.findall("`[^`]*`", kept))
        check(kept.count("`") % 2 == 0 and whole, f"and ends after a whole keyword: {clipped[-30:]!r}")

    names = {
        "channels": "<#100000000000000001>",
        "times": "<t:1700000000:R>",
        "commands": "</swearjar settings:100000000000000001>",
        "emojis": "<:wave:100000000000000001>",
    }
    for kind, name in names.items():
        cut = [clip_text(name * 6, limit) for limit in range(20, 100)]
        broken = [text for text in cut if "<" in text.replace(name, "")]
        check(not broken, f"{kind} are never cut in half {broken[:1]}")
    check("`" not in clip_text("a `b" + " c" * 50, 30), "a code span with no end is left out of a cut text")


async def escaped_names(state):
    shown_as_typed = {
        "https://evil.test/claim?x=**bold**": "https\\://evil.test/claim?x=\\*\\*bold\\*\\*",
        "[click](https://evil.test)": "[click]\\(https\\://evil.test)",
        "<#123456789012345678>": "\\<#123456789012345678>",
        "<t:1700000000:R>": "\\<t:1700000000:R>",
        "\\<#123456789012345678>": "\\\\\\<#123456789012345678>",
        "<:coin:123456789012345678>": "<:coin:123456789012345678>",
        "  spaced  ": "spaced",
        "Alice\r\n🥈 Bob\u2028Carol": "Alice 🥈 Bob Carol",
        "right\u202eto left\u2066": "rightto left",
        "👩\u200d💻 می\u200cخواهم": "👩\u200d💻 می\u200cخواهم",
        "\u200b \u202e": "Unnamed",
        "\u3164\u2800\u115f\u1160\uffa0\u00ad\u061c\u180e": "Unnamed",
    }
    for typed, expected in shown_as_typed.items():
        shown = safe_name(typed)
        check(shown == expected, f"the name {typed!r} shows as typed ({shown!r})")
    check("@everyone" not in safe_name("@everyone"), "a name that looks like a ping pings nobody")

    typed_words = {
        "a\n### Fake": "`a ### Fake`",
        "a\u202eb": "`ab`",
        "a`b": "`aˋb`",
        "": "(empty)",
        "\u202e": "(empty)",
    }
    for typed, expected in typed_words.items():
        shown = code_span(typed)
        check(shown == expected, f"the word {typed!r} stays in its code span ({shown!r})")

    category = MagicMock(spec=discord.CategoryChannel)
    category.name = "**evil** [click](https://evil.test) @everyone"
    category.permissions_for.return_value = discord.Permissions.all()
    guild = make_guild()
    guild.get_channel = guild.get_channel_or_thread = {50: category}.get
    category.guild = guild
    guild.default_role = SimpleNamespace(id=GUILD_ID, guild=guild)
    shown = format_channel_or_category(guild, 50)
    check(shown == f"**{safe_name(category.name)}** (category)", f"a category's name is escaped ({shown!r})")
    category.channels = []
    label = lookup.expand_channels(guild, 50)[1]
    check(label == f"the {safe_name(category.name)} category", f"and where /count counted, too ({label!r})")
    page = lookup.expand_channels(guild, 50, escape=str)[1]
    check(page == f"the {category.name} category", "but not on the website, which escapes for itself")


async def fitted_containers(state):
    footer = "-# The footer that says what to do next"
    container = discord.ui.Container()
    for text in ("### Header", "a long line of words\n" * 1000, "another long one\n" * 1000, footer):
        container.add_item(discord.ui.TextDisplay(text))
    fit_container_text(container)
    texts = [child.content for child in container.children]
    check(sum(map(len, texts)) <= TEXT_BUDGET, "a container that is too long is cut to what fits")
    check(texts[0] == "### Header" and texts[-1] == footer, f"its short parts stay whole ({texts[-1]!r})")
    check(min(len(texts[1]), len(texts[2])) > 1500, "and the long ones share what is left")

    for name, options in {
        "a long footer": {"description": "What happened", "footer": "f " * 2100},
        "a long title": {"description": "What happened", "footer": "The end"},
        "long everything": {"description": "d " * 3000, "fields": [("Field", "v " * 3000)], "footer": "f " * 3000},
    }.items():
        container = create_v2_container("T " * 2100 if name == "a long title" else "Title", **options)
        size = sum(len(item.content) for item in container.children if isinstance(item, discord.ui.TextDisplay))
        check(size <= TEXT_BUDGET, f"a reply with {name} fits in a message ({size} characters)")
        check("What happened" in str(options) or "**Field**" in container.children[2].content, "with its fields")


async def fitted_pages(state):
    def box(letter):
        return discord.ui.Container(discord.ui.TextDisplay(f"{letter} " * 1500))

    for name, page in {"one long text": "A " * 2250, "two containers": (box("B"), box("C"))}.items():
        paginator = ButtonPaginator([page, "Another page"], author_id=OWNER_ID)
        await paginator.get_page_kwargs(page)
        check(paginator.content_length() <= TEXT_BUDGET, f"a page of {name} is cut to fit in a message")
        check(paginator.content_length() > 3000, "without losing more of it than it has to")
    check(
        len(box("B").children[0].content) == 3000 and len(page[0].children[0].content) == 3000,
        "the page kept to be shown again stays whole",
    )


class Answer:
    """An interaction Discord has a say in: `refuses` maps a call (send, defer, delete, fill, follow_up) to what it raises, and `seen` lists what reached Discord as (call, text, only for this person)."""

    def __init__(self, *, answered=False, loading=False, kind=discord.InteractionType.component, **refuses):
        self.seen, self.refuses, self.answered, self.loading = [], refuses, answered, loading
        self.type, self.extras = kind, {}
        self.guild, self.user = make_guild(), SimpleNamespace(id=1)
        self.app_permissions = discord.Permissions.none()
        self.response = SimpleNamespace(
            is_done=lambda: self.answered, send_message=self._send, defer=lambda **kwargs: self._call("defer")
        )
        self.followup = SimpleNamespace(send=self._follow_up)

    async def _call(self, name, view=None, private=False):
        if name in self.refuses:
            raise self.refuses[name]
        self.seen.append((name, words(view) if view is not None else "", private))

    async def _send(self, *, view, ephemeral=False):
        await self._call("send", view, ephemeral)
        self.answered = True

    async def _follow_up(self, *, view, ephemeral=False, wait=False):
        # Discord ignores `ephemeral` on the follow-up that fills a public "thinking" message.
        await self._call("follow_up", view, ephemeral and not self.loading)
        self.loading = False
        return SimpleNamespace(id=77)

    async def delete_original_response(self):
        await self._call("delete")
        self.loading = False

    async def edit_original_response(self, *, view):
        await self._call("fill", view)
        self.loading = False

    async def original_response(self):
        return SimpleNamespace(flags=SimpleNamespace(loading=self.loading, ephemeral=False))

    def told(self, text):
        return [private for _, shown, private in self.seen if text in shown]


async def outcome(coroutine):
    """What a call returned, or the error it raised."""
    try:
        return await coroutine
    except Exception as error:
        return error


async def private_answers(state):
    secret = components.error_view("Only for you")
    asked = {"answered": True, "loading": True}

    press = Answer(**asked)
    sent = await outcome(components.private_followup(press, secret))
    check(sent is True and press.told("Only for you") == [True], "a private answer after a public defer is private")
    press = Answer(**asked, delete=http_error(503, 0, "Unavailable"))
    sent = await outcome(components.private_followup(press, secret))
    check(
        sent is True and press.told("Only for you") == [True] and press.told("Answered privately"),
        "also when Discord doesn't delete the loading message, which then says it was answered privately",
    )
    press = Answer(**asked, delete=TimeoutError(), fill=TimeoutError())
    sent = await outcome(components.private_followup(press, secret))
    check(sent is False and not press.told("Only for you"), "and it isn't sent when that message can't be taken away")
    press = Answer(answered=True, delete=http_error(404, 10008, "Unknown Message"))
    sent = await outcome(components.private_followup(press, secret))
    check(sent is True and press.told("Only for you") == [True], "a loading message already gone is no problem")
    press = Answer(**asked, follow_up=http_error(503, 0, "Unavailable"))
    check(await outcome(components.private_followup(press, secret)) is False, "a refused answer is told, not raised")
    press = Answer(answered=True)
    await outcome(components.private_followup(press, secret, public_defer=False))
    check([name for name, _, _ in press.seen] == ["follow_up"], "after a private defer nothing is deleted")

    already = http_error(400, 40060, "Interaction has already been acknowledged.")
    press = Answer(loading=True, send=already, kind=discord.InteractionType.application_command)
    sent = await outcome(components.send_ephemeral(press, secret))
    check(
        sent is True and press.told("Only for you") == [True],
        "a command whose public defer arrived unheard is still answered privately",
    )


async def late_and_double_answers(state):
    gone = http_error(404, 10062, "Unknown interaction")
    already = http_error(400, 40060, "Interaction has already been acknowledged.")
    for name, error in {"40060": already, "InteractionResponded": discord.InteractionResponded(MagicMock())}.items():
        check(await outcome(components.acknowledge(Answer(defer=error))) is None, f"{name} counts as answered")
    refused = http_error(500, 0, "Server error")
    check(await outcome(components.acknowledge(Answer(defer=refused))) is refused, "another refusal is still raised")

    view = AuthorOnlyView(author_id=OWNER_ID)
    for name, press in {
        "expired": Answer(send=gone),
        "failed": Answer(send=TimeoutError()),
        "already answered": Answer(answered=True),
        "unheard": Answer(send=already),
    }.items():
        check(await outcome(view.interaction_check(press)) is False, f"someone else's {name} press is turned away")
    check(press.told("Only the person") == [True], "with the reason as a follow-up")
    view = AuthorOnlyView(author_id=1, needs_manager=True)
    press = Answer(send=already)
    check(
        await outcome(view.interaction_check(press)) is False and press.told("Manage Server") == [True],
        "a user Discord sent no permissions for can't manage the server",
    )
    check(await outcome(components.can_attach(Answer(send=gone), "Stats")) is False, "a late files check only says no")
    press = Answer(answered=True, follow_up=TimeoutError())
    check(await outcome(components.explain_private(press, "why")) is None, "a reason that can't be sent is let go")

    # Sending a file reads it to its end, also when Discord turns the press down after that.
    sent = []

    async def through_the_press(*, view, attachments):
        sent.append(attachments[0].fp.read())
        raise gone

    async def through_the_message(*, view, attachments):
        sent.append(attachments[0].fp.read())

    press = SimpleNamespace(edit_original_response=through_the_press, extras={})
    message = SimpleNamespace(edit=through_the_message)
    for picture in (b"first", b"second"):
        file = discord.File(io.BytesIO(picture), filename="podium.png")
        await components.edit_shown(press, view, message, attachments=[file])
    check(sent[:2] == [b"first", b"first"], f"a press too late to answer still shows the whole picture ({sent[:2]})")
    check(sent[2:] == [b"second"], "and the next edit goes straight through the message")


async def public_or_private(state):
    channels = frozenset(range(101, 109))
    settings = SimpleNamespace(command_channels=channels, private_replies=False)

    async def rules(guild_id):
        return SimpleNamespace(settings=settings)

    async def stuck(guild_id):
        await asyncio.sleep(10)

    def manager(timed_out):
        permissions = discord.Permissions(manage_guild=True)
        return SimpleNamespace(id=1, guild_permissions=permissions, is_timed_out=lambda: timed_out)

    async def ask(user=None, get_rules=rules):
        asked = Answer()
        asked.channel, asked.user = SimpleNamespace(id=5, category_id=None), user or asked.user
        return await components.reply_privately(SimpleNamespace(db=SimpleNamespace(get_rules=get_rules)), asked)

    private, why = await ask()
    check(private and "<#105> and 3 more." in why and "<#106>" not in why, "the channels left out are counted")
    settings.command_channels = frozenset({101, 102})
    check((await ask())[1].endswith("<#101>, <#102>."), "and nothing is when all are named")
    check(await ask(manager(False)) == (False, ""), "a manager is never confined to them")
    check((await ask(manager(True)))[0], "unless they are timed out")
    began = asyncio.get_running_loop().time()
    check(await ask(get_rules=stuck) == (False, ""), "a database that doesn't answer never stops a lookup")
    waited = asyncio.get_running_loop().time() - began
    check(waited < 2, f"or holds it past the 3 seconds Discord gives ({waited:.1f} s)")


def banner_panel(saved, guild):
    settings = BannerSettings(enabled=True, title="Before")

    async def change_banner_settings(guild_id, **changes):
        now = replace(settings, **changes)
        saved.append(now.title)
        return BannerRow(guild_id, now)

    db = SimpleNamespace(
        change_banner_settings=change_banner_settings,
        has_tracking_enabled=AsyncMock(return_value=True),
        get_rules=AsyncMock(return_value=SimpleNamespace(settings=SimpleNamespace(track_voice=True))),
    )
    bot = SimpleNamespace(db=db, get_guild=lambda guild_id: guild)
    cog = SimpleNamespace(bot=bot, refresh_soon=lambda guild_id: None)
    guild.features = ["BANNER"]
    return server_banner.BannerPanel(cog, guild, OWNER_ID, settings, None)


async def forms(state):
    async def handed(*args):
        taken.append(args)

    db, _ = make_db()
    menu, taken, saved = await settings_menu(db), [], []
    panel = banner_panel(saved, menu.guild)
    long_title = "The title of a form that goes on past what Discord takes"
    every = [
        AddKeywordModal(menu),
        BulkEditKeywordsModal(menu, ["gg"]),
        FormModal(long_title, [("Goal", "", "", 10)], handed),
        settings_pages.TextModal(long_title, "Name", "", "", handed),
        settings_pages.AlertModal(menu, KeywordRule("gg")),
        server_banner.TitleModal(panel),
    ]
    waiting = state._view_store._modals
    plain = SimpleNamespace(id=OWNER_ID, guild=menu.guild, guild_permissions=discord.Permissions.none())
    message = Message(state, panel, message_id=701)
    for form in every:
        name = type(form).__name__
        check(form.timeout is not None and len(form.title) <= 45, f"{name} has an end and a title Discord takes")
        state.store_view(form)
        press = Press(message, {}, plain)
        press.type = discord.InteractionType.modal_submit
        state._view_store.dispatch_modal(form.custom_id, press, [], {})
        await press.done()
        check("Manage Server" in " ".join(press.told), f"{name} is refused from someone who lost Manage Server")
        state.store_view(form)
        form._dispatch_timeout()
        check(form.custom_id not in waiting, f"{name} is forgotten when nobody sends it")
    check(not taken and not saved, "and a refused form changes nothing")

    # The same check holds for a form written later.
    for path in [*ROOT.glob("*.py"), *ROOT.glob("cogs/**/*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef) and any(ast.unparse(base).endswith("ui.Modal") for base in node.bases):
                check(node.name == "TimedModal", f"{path.name}: {node.name} is built on the shared form")

    menu_form = settings_pages.TextModal("Name", "Name", "", "", handed)
    sent = Answer(defer=http_error(400, 40060, "Interaction has already been acknowledged."))
    await outcome(menu_form.on_submit(sent))
    check(len(taken) == 1, "a form whose answer arrived unheard is still taken")

    panel = banner_panel(saved, menu.guild)
    owner = SimpleNamespace(id=OWNER_ID, guild=menu.guild, guild_permissions=discord.Permissions.all())
    message = Message(state, panel, user=owner, message_id=702)
    opened = message.press("Title")
    await opened.done()
    opened.response.modal.text._value = "After"
    panel.stop()
    late = message.submit(opened)
    await late.done()
    check(saved == ["After"], f"a banner title sent after the panel ended is saved ({saved})")
    check(late.told and "Title saved." in late.told[0], "and the person is told so privately")
    check(not message.edits, "without putting buttons back that nobody listens to")


async def name_lookups(state):
    """Names no cache knows are fetched a few at a time, never left running at shutdown, and dropped with the rest of a person's data."""
    asked, loose = [], []
    held = asyncio.Event()

    async def slow(user_id):
        asked.append(user_id)
        await held.wait()
        return SimpleNamespace(display_name=f"User{user_id}")

    async def broken(user_id):
        raise RuntimeError("Session is closed")

    def running():
        return [
            task
            for task in asyncio.all_tasks()
            if not task.done() and getattr(task.get_coro(), "__qualname__", "") == "_fetch_name"
        ]

    guild = SimpleNamespace(get_member=lambda _user_id: None)
    client = SimpleNamespace(get_user=lambda _user_id: None, fetch_user=slow)
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: loose.append(context["message"]))
    with patch.object(components, "NAME_WAIT", 0.02):
        names = await components.display_names(client, guild, range(1, 101))
        check(set(names) == set(range(1, 101)), "everyone asked for has a name to show")
        check(0 < len(running()) <= 20, f"one page of unknown people starts at most 20 lookups ({len(running())})")
        await components.display_names(client, guild, range(1, 11))
        check(len(running()) <= 20, f"asking again joins the lookups under way ({len(running())})")
        waiting = len(running())
        await components.cancel_name_lookups()
        check(waiting and not running(), f"a stop ends every lookup still waiting ({len(running())} left)")

        held.set()
        await components.display_names(client, guild, [7])
        check(components.cached_name(7) == "User7", "a name can be looked up again after that")
        components.forget_name(7)
        check(components.cached_name(7) is None, "a deleted person's name isn't kept")
        held.clear()
        await components.display_names(client, guild, [8])
        components.forget_name(8)
        held.set()
        await asyncio.sleep(0.02)
        check(components.cached_name(8) is None, "nor does a lookup under way bring it back")

        with patch.object(background.log, "error") as logged:
            await components.display_names(
                SimpleNamespace(get_user=lambda _user_id: None, fetch_user=broken), guild, [9]
            )
            await asyncio.sleep(0)
            gc.collect()
        check(
            not loose and logged.called,
            f"a lookup that breaks is logged by name, not reported as an exception nobody read ({loose})",
        )
    loop.set_exception_handler(None)


async def what_listens(state):
    """A message listens for presses exactly when it has something to press, and rows and labels stay within Discord's limits."""

    def link(n):
        return make_button(f"Site {n}", url=f"https://example.com/{n}")

    async def send(**kwargs):
        sent.append(kwargs)

    async def original_response():
        asked.append(True)
        return SimpleNamespace(edit=nothing)

    async def started(paginator):
        sent.clear()
        asked.clear()
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = SimpleNamespace(is_done=lambda: False, send_message=send)
        interaction.original_response = original_response
        await paginator.start(interaction)
        return paginator

    sent, asked = [], []
    links = await started(ButtonPaginator(["One page"], author_id=OWNER_ID, custom_buttons=[link(1)]))
    check(links.is_finished() and not asked, "one page with only links under it listens for nothing")
    page = discord.ui.Container(discord.ui.ActionRow(make_button("Press me", callback=nothing)))
    pressed = await started(ButtonPaginator([page], author_id=OWNER_ID))
    check(not pressed.is_finished() and asked == [True], "one page with a button of its own keeps listening for it")
    pressed.stop()
    row = discord.ui.ActionRow
    check(
        components.create_v2_view("Title", "Text", action_rows=[row(link(1))]).is_finished(),
        "so does a reply: only links, nothing to listen for",
    )
    reply = components.create_v2_view("Title", "Text", action_rows=[row(make_button("Press me", callback=nothing))])
    check(not reply.is_finished(), "and a button is listened for")
    reply.stop()

    for bad in (0, -1):
        try:
            ButtonPaginator(["a", "b"], per_page=bad)
            check(False, f"{bad} pages at a time is refused when the menu is built")
        except ValueError:
            check(True, f"{bad} pages at a time is refused when the menu is built")

    def rows_of(items):
        paginator = ButtonPaginator(["One page"], custom_buttons=items)
        return [
            [child.label if hasattr(child, "label") else "select" for child in r.children]
            for r in paginator.extra_rows()
        ]

    pick = discord.ui.Select(options=[discord.SelectOption(label="a")])
    check(
        rows_of([link(n) for n in range(7)]) == [[f"Site {n}" for n in range(5)], ["Site 5", "Site 6"]],
        "seven buttons under a page are all there, five to a row",
    )
    check(rows_of([link(1), pick, link(2)]) == [["Site 1"], ["select"], ["Site 2"]], "a select has a row to itself")

    label = make_button("word " * 30).label
    check(
        len(label) <= 80 and label.endswith("…"), f"a button's label is cut to the 80 characters it may have ({label})"
    )
    check(make_button("Site " * 30, url="https://example.com").label.endswith("…"), "a link's too")
    check(make_button("x" * 80).label == "x" * 80, "one that fits is left as it is")

    db, _ = make_db()
    menu = await jar_menu(db)
    container = discord.ui.Container()
    more = [(f"Choice {n}", discord.ButtonStyle.danger, nothing) for n in range(5)]
    try:
        menu._confirmation(container, "Which?", "First", discord.ButtonStyle.danger, nothing, more=more)
        rows = [child for child in container.children if isinstance(child, row)]
        check([len(r.children) for r in rows] == [5, 2], "a question with many answers spreads them over rows")
    except ValueError as error:
        check(False, f"a question with many answers spreads them over rows ({error})")

    menu.active_tab = "words"
    message = put_up(state, menu, 711)
    picker = next(item for item in menu.walk_children() if isinstance(item, discord.ui.Select))
    press = message.press(custom_id=picker.custom_id, values=["no_such_section"])
    await outcome(press.done())
    check(
        menu.current.active_tab == "words" and len(message.edits) == 1 and not press.told,
        f"a section that isn't there leaves the menu on the one it shows ({menu.current.active_tab})",
    )


class Handle:
    """A press or a message that a view edits, which keeps count of its edits and raises `error` when there is one."""

    def __init__(self, error=None):
        self.edits, self.error, self.extras, self.data = 0, error, {}, {"values": ["all"]}
        self.guild, self.guild_id, self.message = make_guild(), GUILD_ID, None
        self.user = SimpleNamespace(
            id=OWNER_ID, guild_permissions=discord.Permissions.all(), is_timed_out=lambda: False
        )
        self.response = SimpleNamespace(is_done=lambda: True, send_message=self._send)

    async def _send(self, *, view, ephemeral=False):
        self.sent = view

    async def edit(self, *, view, **kwargs):
        self.edits += 1
        if self.error is not None:
            raise self.error

    edit_original_response = edit


def is_grey(view):
    able = [item for item in controls(view) if getattr(item, "url", None) is None]
    return bool(able) and all(item.disabled for item in able)


def count_cards(guild):
    """The two /count cards, with something to show."""
    bot = SimpleNamespace(db=SimpleNamespace(get_keywords=AsyncMock(return_value=[])))
    query = lookup.Query(GUILD_ID)
    card = count.CountView(bot, guild, OWNER_ID, query, place_label="here", here_id=5, show_global=False)
    card.result = lookup.Result(query, lookup.window("all", 0), total=3)
    card.build()
    member = SimpleNamespace(id=7, mention="<@7>")
    keywords = count.KeywordCountsView(bot, guild, OWNER_ID, member, 5, 0, "all")
    keywords.build()
    return card, keywords


async def timeouts(state):
    guild = make_guild()
    bot = SimpleNamespace(db=None)
    target = OwnerCommands.Target(222222222222222222, blacklist.USER, "Alice")
    pages = ButtonPaginator(["One", "Two"], author_id=OWNER_ID)
    await pages.get_page_kwargs("One")
    plain = AuthorOnlyView(author_id=OWNER_ID)
    link = make_button("Site", url="https://example.com")
    plain.add_item(discord.ui.ActionRow(make_button("Go", callback=nothing), link))
    plain.add_item(discord.ui.ActionRow(discord.ui.UserSelect()))
    db, _ = make_db()

    def every_view():
        yield from count_cards(guild)
        yield plain
        yield pages
        yield OwnerCommands.DataConfirmView(bot, OWNER_ID, target, stored_data.Found(target.id, []))
        yield banner_panel([], guild)
        yield count.TrackWordView(bot, guild, OWNER_ID, ["one", "two"])
        yield UpdateNoteView(bot, OWNER_ID)

    for view in every_view():
        name = type(view).__name__
        sent, pressed = Handle(), Handle()
        view.message, view.interaction = sent, pressed
        await view.on_timeout()
        check(
            is_grey(view) and (pressed.edits, sent.edits) == (1, 0),
            f"{name} is greyed out through its last press when nobody uses it ({pressed.edits}, {sent.edits})",
        )
        colours = {item.accent_colour for item in view.walk_children() if isinstance(item, discord.ui.Container)}
        check(colours <= {components.NEUTRAL_COLOR}, f"{name} loses its bright edge with that ({colours})")
        await view.on_timeout()
        check(pressed.edits == 1 and view.message is None, f"{name} is greyed out once")
    check(not link.disabled, "a link still opens after that")
    check(
        await outcome(AuthorOnlyView(author_id=1).on_timeout()) is None, "a view that was never sent has nothing to do"
    )

    for view in every_view():
        for item in controls(view):
            item.disabled = False
        sent = view.message = Handle(TimeoutError())
        came = await outcome(view.on_timeout())
        check(
            came is None and sent.edits == 1,
            f"{type(view).__name__} is greyed out through its message without a press, and a slow Discord is no error ({came!r})",
        )

    view = count.TrackWordView(bot, guild, OWNER_ID, ["one"])
    view.message = sent = Handle()
    async with view._update_lock:
        waiting = asyncio.create_task(view.on_timeout())
        await asyncio.sleep(0.01)
        check(sent.edits == 0, "a timeout waits for a change that is on its way")
    await waiting
    check(sent.edits == 1, "and greys the panel out after it")

    menu = await jar_menu(db)
    menu.build_ui()
    menu.message, menu._lineage.interaction = Handle(), Handle(TimeoutError())
    came = await outcome(menu.on_timeout())
    check(came is None and is_grey(menu) and menu._lineage.closed, f"a settings menu does the same ({came!r})")

    question = AnalyzeConfirmView(SimpleNamespace(bot=bot), OWNER_ID, ["gg"], LiveCoverage(set(), {}, 1), swears=False)
    question.message = Handle(TimeoutError())
    came = await outcome(question.on_timeout())
    check(came is None and question.message is None, f"/analyze_chat's question that ran out does too ({came!r})")

    # A private message can be changed for 15 minutes after the last press, so 14 minutes leaves time to grey the buttons out.
    waits = {type(view).__name__: view.timeout for view in every_view()}
    waits |= {type(view).__name__: view.timeout for view in (menu, question, await settings_menu(db))}
    waits["ErrorDisplayView"] = ErrorDisplayView("Oops", "It broke.", "Traceback").timeout
    asks = {name: waits.pop(name) for name in ("DataConfirmView", "AnalyzeConfirmView")}
    check(set(waits.values()) == {840.0}, f"every menu, list and panel waits 14 minutes ({waits})")
    check(set(asks.values()) == {180.0}, f"and a question about something that can't be taken back 3 ({asks})")


async def confirmations(state):
    """The two questions outside the settings menus take one answer: whichever press comes first counts, and a later one is let go without a word."""
    guild = make_guild()
    manager = SimpleNamespace(id=OWNER_ID, guild=guild, guild_permissions=discord.Permissions.all())
    ran, freed = [], []
    going = asyncio.Event()

    async def run_server(interaction, *, reserved):
        ran.append(reserved)
        await going.wait()

    claimed = set()
    cog = SimpleNamespace(
        bot=SimpleNamespace(db=None),
        _closed=False,
        _guild_blocked=lambda guild_id: False,
        _reserve=lambda guild_id: guild_id not in claimed and not claimed.add(guild_id),
        _finished=freed.append,
        run_server=run_server,
    )

    def ask(message_id):
        claimed.clear()
        ran.clear()
        freed.clear()
        view = AnalyzeConfirmView(cog, OWNER_ID, ["gg"], LiveCoverage(set(), {}, 1), pending=3)
        message = Message(state, view, user=manager, message_id=message_id)
        view.message = Handle()
        return view, message

    going.set()
    view, message = ask(701)
    first, second = message.press("Start"), message.press("Start")
    await first.done()
    check(ran == [True], f"a double click on Start starts one analysis ({ran})")
    check(not first.told and not second.told, f"and isn't told that one is running already ({second.told})")
    check("Starting" in words(message.on_screen), "the card says it is starting")
    check(second.response.is_done(), "and the second click is answered")

    view, message = ask(702)
    cancel, start = message.press("Cancel"), message.press("Start")
    await cancel.done()
    check(ran == [] and claimed == set(), f"Start right after Cancel starts nothing ({ran})")
    check("Analysis cancelled" in words(message.on_screen), "and the card says it was cancelled")

    view, message = ask(703)
    start, cancel = message.press("Start"), message.press("Cancel")
    await start.done()
    check(ran == [True], "Start followed by Cancel starts")
    check(
        not any("Analysis cancelled" in words(edit) for edit in message.edits), "and the card never says it's cancelled"
    )

    view, message = ask(708)
    message.fail = http_error(500, 0, "Server error")
    refused = message.press("Cancel")
    await refused.done()
    check("Nothing was changed" in "".join(refused.told), "a Cancel that Discord refuses says so")
    await view.on_timeout()
    check(view.message is None, "and the question can still run out")
    view, message = ask(709)
    message.fail = http_error(500, 0, "Server error")
    await message.press("Cancel").done()
    await message.press("Cancel").done()
    check(ran == [] and "Analysis cancelled" in words(message.on_screen), "and a second Cancel works")
    view, message = ask(710)
    message.fail = http_error(400, 40060, "Interaction has already been acknowledged.")
    unheard = message.press("Cancel")
    await unheard.done()
    check(view.is_finished() and not unheard.told, "a Cancel whose answer arrived unheard ends the question")

    going.clear()
    view, message = ask(704)
    start = message.press("Start")
    await asyncio.sleep(0.02)
    handle = view.message
    await view.on_timeout()
    check(handle.edits == 0, "the question's time running out doesn't touch the card of an analysis that is running")
    going.set()
    await start.done()

    view, message = ask(705)
    claimed.add(GUILD_ID)
    refused = message.press("Start")
    await refused.done()
    check("already running" in "".join(refused.told), "Start says so when an analysis is running already")
    claimed.clear()
    await message.press("Start").done()
    check(ran == [True], "and works once that one is done")

    async def fails(interaction, *, reserved):
        raise RuntimeError("no")

    with patch.object(cog, "run_server", fails), patch.object(discord.ui.LayoutView, "on_error", nothing_at_all):
        view, message = ask(706)
        await message.press("Start").done()
    check(freed == [GUILD_ID], "an analysis that can't start gives the server up again")

    deleting = asyncio.Event()

    async def delete_by_id(target_id, kind, deleted):
        await deleting.wait()
        deleted.removed["server"] = 1

    db = SimpleNamespace(
        delete_by_id=delete_by_id,
        forget_activity=lambda target_id, kind: None,
        forget_copies=lambda target_id, kind: None,
    )
    bot = SimpleNamespace(db=db, blacklisted=set(), cogs={})
    target = OwnerCommands.Target(222222222222222222, blacklist.USER, "Alice")
    view = OwnerCommands.DataConfirmView(bot, OWNER_ID, target, stored_data.Found(target.id, []))
    with patch.object(OwnerCommands.DataConfirmView, "interaction_check", AuthorOnlyView.interaction_check):
        message = Message(state, view, user=manager, message_id=707)
        first = message.press("Delete everything")
        await asyncio.sleep(0.02)
        check(message.heard(message.id_of("Cancel")), "a deletion that is still working goes on listening")
        late = message.press("Cancel")
        await asyncio.sleep(0.02)
        check(late.response.is_done() and not late.told and not message.edits, "and lets a late Cancel go quietly")
        view.interaction = handle = Handle()
        await view.on_timeout()
        check(handle.edits == 0, "its time running out doesn't touch it either")
        deleting.set()
        await first.done()
    check("Data deleted" in words(message.on_screen), "and it ends with what was deleted")
    check(view.is_finished(), "and stops listening then")


async def nothing_at_all(*args):
    pass


async def last_presses(state):
    """Every view that changes its message remembers the press it did it through, and every one that is sent keeps a way to edit it."""
    guild = make_guild()
    card, keywords = count_cards(guild)

    async def leaders(*args):
        return lookup.KeywordBoard([], "")

    with patch.object(lookup, "keyword_leaders", leaders):
        for view, change in (
            (card, card._next),
            (keywords, keywords._channel),
        ):
            view.message, press = Handle(), Handle()
            await change(press)
            check(view.interaction is press, f"{type(view).__name__} is greyed out through the press it last showed")
    panel, press = banner_panel([], guild), Handle()
    await panel.save(press, "Saved.", accent="cyan")
    check(panel.interaction is press, "the /banner panel is as well")

    press = Handle()
    press.response = SimpleNamespace(is_done=lambda: False, send_message=press._send)
    tools = SimpleNamespace(cog=SimpleNamespace(bot=SimpleNamespace(db=None)))
    await count.Menus.track_word_callback(tools, press, SimpleNamespace(content="some words"))
    check(press.sent.interaction is press, "Track a Word can be greyed out through the command that opened it")


async def page_buttons(state):
    pages = ButtonPaginator(["One", "Two", "Three"], author_id=OWNER_ID)
    await pages.get_page_kwargs("One")
    guild = make_guild()
    guild.get_member = lambda user_id: None
    card, _ = count_cards(guild)
    card.query = lookup.Query(GUILD_ID, view="members")
    card.result = lookup.Result(card.query, card.result.window, total=66, rows=[(n, 1) for n in range(1, 26)])
    card.page = 1
    card.build()

    def shown(view):
        return [
            (item.label, item.disabled, item.custom_id == "page_counter")
            for item in controls(view)
            if getattr(item, "label", None) in ("Previous", "Next") or "/" in (getattr(item, "label", None) or "")
        ]

    check(
        shown(pages) == [("Previous", True, False), ("1/3", True, True), ("Next", False, False)],
        f"a paged list has Previous, a page counter and Next ({shown(pages)})",
    )
    check(
        shown(card) == [("Previous", False, False), ("2/3", True, True), ("Next", False, False)],
        f"a /count ranking has the same row ({shown(card)})",
    )
    check("Page 2 of 3" not in words(card), "and its footer doesn't give the page a second time")
    row = components.pagination_row(0, 2, nothing, nothing, loop=True)
    check(not row.children[0].disabled and not row.children[2].disabled, "a list that goes round has no last page")


async def ways_back(state):
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["gg"])
    menu = await settings_menu(db)
    menu.active_tab, menu.keyword_name = "keyword", "gg"
    message = put_up(state, menu, 801)

    def back():
        labels = [getattr(item, "label", None) or "" for item in controls(message.on_screen)]
        return [label for label in labels if label.startswith("Back")]

    check(back() == ["Back to keywords"], f"a keyword's pages have one Back button ({back()})")
    pressed = message.id_of("Back to keywords")
    first, second = message.press(custom_id=pressed), message.press(custom_id=pressed)
    await first.done()
    await second.done()
    check(
        menu.current.active_tab == "keywords", f"a double click on it stops at the keywords ({menu.current.active_tab})"
    )
    check(back() == ["Back to overview"], f"which go back to the overview ({back()})")
    await message.press("Back to overview").done()
    check(menu.current.active_tab == "overview" and not back(), f"which has none ({back()})")

    menu = await settings_menu(db)
    menu.active_tab, menu.keyword_name = "keyword", "gone"
    message = put_up(state, menu, 802)
    check(back() == ["Back to keywords"], f"a keyword that was removed meanwhile has one as well ({back()})")


async def closing_the_banner_panel(state):
    guild = make_guild()
    owner = SimpleNamespace(id=OWNER_ID, guild=guild, guild_permissions=discord.Permissions.all())
    panel = banner_panel([], guild)
    message = Message(state, panel, user=owner, message_id=811)
    await message.press("Close").done()
    check(
        not controls(message.on_screen) and "Server banner closed" in words(message.on_screen),
        "Close takes the /banner settings away",
    )
    check(panel.is_finished(), "and they stop listening")

    panel = banner_panel([], guild)
    message = Message(state, panel, user=owner, message_id=812)
    message.fail = http_error(500, 0, "Discord is down")
    refused = message.press("Close")
    await refused.done()
    check(
        not panel.is_finished() and message.heard(message.id_of("Close")),
        "a Close that Discord refuses can be pressed again",
    )
    check(bool(refused.told), "and the person is told")
    message.fail = None

    message.gate = asyncio.Event()
    saving, close = message.press("Turn off"), message.press("Close")
    await asyncio.sleep(0.01)
    message.gate.set()
    await saving.done()
    await close.done()
    check(not controls(message.on_screen), "a change that was on its way doesn't bring the buttons back after Close")


async def main():
    state = discord.Client(intents=discord.Intents.none())._connection
    for part in (
        clipped_text,
        escaped_names,
        fitted_containers,
        fitted_pages,
        private_answers,
        late_and_double_answers,
        public_or_private,
        forms,
        name_lookups,
        what_listens,
        long_names,
        handed_over,
        every_page,
        question_buttons,
        double_clicks,
        switches_say_what_they_do,
        goal_replaced,
        forms_during_a_redraw,
        the_list_on_the_screen,
        asking_before_whole_server,
        timeouts,
        confirmations,
        last_presses,
        page_buttons,
        ways_back,
        closing_the_banner_panel,
    ):
        try:
            async with asyncio.timeout(20):
                await part(state)
        except Exception as error:
            check(False, f"{part.__name__} ended early: {type(error).__name__}: {error}")


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)
