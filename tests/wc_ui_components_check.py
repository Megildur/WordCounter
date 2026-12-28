"""The shared Components v2 helpers (cogs/utils/components.py): custom IDs that stay put while a menu redraws, and that a late click can't carry over to a button that does something else.

discord.py's own view store routes the presses (tests/helpers/live_message.py), and the menus save to a real database (SQLite).

Run from the WordCounter repo root:
    python tests/wc_ui_components_check.py
"""

import asyncio
import os
import re
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402
from live_message import Message, controls, words  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

from cogs.counter_cmds import SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402
from cogs.utils.components import AuthorOnlyView, make_button  # noqa: E402
from cogs.utils.settings_pages import KEYWORD_PAGES  # noqa: E402

FAILS = []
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
        "goal": ("end_goal",),
        "reset": ("reset_member", "reset_all"),
    },
    SettingsMenuView: {
        "overview": ("whole_server", "disable_server"),
        "presets": ("preset:silent",),
        "reset": ("wipe_server", "scoped_reset", "reanalysis"),
    },
}


async def pages(menu):
    """Draws every page of a menu, with every question it can ask, and gives each one's name."""
    for tab, _, _ in menu.sections:
        for question in (None, *QUESTIONS[type(menu)].get(tab, ())):
            menu.active_tab, menu.pending_confirmation = tab, question
            menu.build_ui()
            yield f"{tab} {question or ''}".strip()


def numbered(view):
    """The IDs told apart only by the order the controls stand in, which shifts when one goes."""
    return [custom_id for custom_id in ids(view) if re.search(r":\d+$", custom_id)]


async def every_page(state):
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, [f"keyword number {n}" for n in range(40)])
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
            always = {"Go to a section", "Back to overview", "Close"}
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
    menu.active_tab = "counted"
    message = put_up(state, menu, 603)
    name = next(label for label, _, _ in message.drawn if label and label.endswith(": On"))
    press_id = message.id_of(name)
    await message.press(custom_id=press_id).done()
    off = name.replace(": On", ": Off")
    check(off in [label for label, _, _ in message.drawn], f"a click on “{name}” turns it off")
    await message.press(custom_id=press_id).done()
    check(
        off in [label for label, _, _ in message.drawn],
        "and the second click of a double click doesn't turn it back on",
    )
    await message.press(off).done()
    check(message.id_of(name) == press_id, "back on, the switch has its first ID again")


async def main():
    state = discord.Client(intents=discord.Intents.none())._connection
    for part in (
        long_names,
        handed_over,
        every_page,
        question_buttons,
        double_clicks,
        switches_say_what_they_do,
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
