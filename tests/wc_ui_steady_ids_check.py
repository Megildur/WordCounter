"""Regression checks for WordCounter SectionMenu & ButtonPaginator steady custom_ids, click serialization, and safe deferred/10062 edits."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "helpers"))

from wc_sqlite_db import make_db
from cogs.counter_cmds import SettingsMenuView
from cogs.utils import rules
from cogs.utils.components import BRAND_COLOR, SteadyIds, create_v2_container, make_button
from cogs.utils.menus import SectionMenu
from cogs.utils.settings_pages import KEYWORD_PAGES
from paginator import ButtonPaginator


class _FakeResponse:
    def __init__(self, *, fail_defer_10062: bool = False, already_done: bool = False) -> None:
        self._done = already_done
        self._fail_defer_10062 = fail_defer_10062
        self.deferred = 0
        self.edited = 0

    def is_done(self) -> bool:
        return self._done

    async def defer(self) -> None:
        if self._fail_defer_10062:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"}
            )
        self._done = True
        self.deferred += 1

    async def edit_message(self, **kwargs) -> None:
        if self._done:
            raise discord.InteractionResponded(SimpleNamespace())
        self._done = True
        self.edited += 1


class _FakeMessage:
    def __init__(self) -> None:
        self.edits = 0

    async def edit(self, **kwargs) -> None:
        self.edits += 1


class _FakeInteraction:
    def __init__(self, user_id: int = 1, *, fail_10062: bool = False, already_done: bool = False) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.response = _FakeResponse(fail_defer_10062=fail_10062, already_done=already_done)
        self.message = _FakeMessage()
        self.extras = {}
        self.edits = 0
        self._fail_edit_10062 = fail_10062

    async def edit_original_response(self, **kwargs) -> None:
        if self._fail_edit_10062:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"}
            )
        self.edits += 1


class _DemoMenu(SectionMenu):
    sections = (("one", "One", "First"), ("two", "Two", "Second"))
    title = "Demo settings"
    closed_hint = "Run /demo"

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        guild = SimpleNamespace(id=1, icon=None)
        super().__init__(SimpleNamespace(), guild, 1, denied_message="No")
        self.gate = gate
        # Shared by every panel the menu puts up.
        self.loads = {"now": 0, "most": 0, "all": 0}

    async def load_state(self) -> None:
        self.loads["now"] += 1
        self.loads["all"] += 1
        self.loads["most"] = max(self.loads["most"], self.loads["now"])
        try:
            if self.gate is not None:
                await self.gate.wait()
            else:
                await asyncio.sleep(0)
        finally:
            self.loads["now"] -= 1

    def _populate_one_tab(self, container: discord.ui.Container) -> None:
        container.add_item(discord.ui.ActionRow(make_button("Toggle", callback=self._noop)))

    def _populate_two_tab(self, container: discord.ui.Container) -> None:
        container.add_item(discord.ui.ActionRow(make_button("Toggle", callback=self._noop)))

    async def _noop(self, interaction: discord.Interaction) -> None:
        await self.refresh_and_edit(interaction)


def _custom_ids(view: discord.ui.LayoutView) -> list[str]:
    view.to_components()
    return [
        item.custom_id for item in view.walk_children() if item.is_dispatchable() and getattr(item, "custom_id", None)
    ]


def _named(view: discord.ui.LayoutView) -> dict[str, str]:
    """The ID of each control by the words on it. A control beside a setting's line goes by the setting's name as well, because several say "Turn on"."""
    view.to_components()
    found = {}
    for item in view.walk_children():
        if getattr(item, "custom_id", None) is None or not item.is_dispatchable():
            continue
        words = getattr(item, "label", None) or getattr(item, "placeholder", None)
        if isinstance(item.parent, discord.ui.Section):
            words = f"{item.parent.children[0].content.partition(':**')[0]}: {words}"
        found[words] = item.custom_id
    return found


async def settings_menu() -> list[str]:
    """What is wrong with the IDs of /settings: a control that does the same thing keeps its ID through a redraw, a changed setting, the update note going away and another page of a keyword, and a switch that now does the opposite gets another one."""
    problems = []
    db, conn = make_db()
    await db.add_keywords(1, ["bruh"])
    await db.add_watched_channels(1, [31])
    conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (1, ?, '1')", (rules.UPDATE_NOTICE,))
    guild = SimpleNamespace(
        id=1, name="Server", icon=None, get_channel=lambda _: None, get_channel_or_thread=lambda _: None, roles=[]
    )
    first = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild, 1)

    async def show(**changes):
        await first.refresh_and_edit(_FakeInteraction(), status_banner=None, **changes)
        return _named(first.current)

    def same(what, before, after, *, but=()):
        for words in sorted((before.keys() & after.keys()) - set(but)):
            if before[words] != after[words]:
                problems.append(f"{what}: {words!r} went from {before[words]} to {after[words]}")

    for tab, _, _ in SettingsMenuView.sections:
        before = await show(active_tab=tab)
        if len(set(before.values())) != len(before):
            problems.append(f"{tab}: an ID stands twice in {before}")
        after = await show()
        if before != after:
            problems.append(f"{tab}: a redraw changes the IDs")

    with_note = await show(active_tab="overview")
    await db.dismiss_update_notice(1)
    without = await show()
    if len(with_note) != len(without) + 1:
        problems.append(f"the update note has one button ({with_note.keys() - without.keys()})")
    same("hiding the update note", with_note, without)

    switches = 0
    for tab in ("words", "voice", "display"):
        before = await show(active_tab=tab)
        for words in [words for words in before if words.endswith((": Turn on", ": Turn off"))]:
            switches += 1
            control = next(i for i in first.current.walk_children() if getattr(i, "custom_id", "") == before[words])
            await control.callback(_FakeInteraction())
            after = await show()
            setting = words.partition(":")[0]
            turned = [name for name in after if name.startswith(f"{setting}: ")]
            if turned == [words] or not turned or after[turned[0]] in before.values():
                problems.append(f"{words!r} became {turned} with the ID of an older button")
            same(f"pressing {words!r}", before, after)
            before = after
    if switches < 10:
        problems.append(f"only {switches} switches were pressed")

    before = await show(active_tab="keyword", keyword_name="bruh", keyword_page="match")
    for page in KEYWORD_PAGES:
        after = await show(keyword_page=page)
        same(f"the keyword's {page} page", before, after)
    return problems


class _Panel(SteadyIds, discord.ui.LayoutView):
    """A view of these controls, each in a row of its own."""

    def __init__(self, *controls: discord.ui.Item) -> None:
        super().__init__()
        for control in controls:
            self.add_item(discord.ui.ActionRow(control))


class _Kept(discord.ui.DynamicItem[discord.ui.Button], template=r"kept:(?P<number>\d+)"):
    """A button that works after a restart, because its state is in its ID."""


def given_or_made() -> list[str]:
    """What is wrong with the IDs of controls that were given one, of every kind, which keep it, and of those that weren't, which get one that stays the same."""
    problems = []
    menus = (
        discord.ui.Select,
        discord.ui.UserSelect,
        discord.ui.RoleSelect,
        discord.ui.ChannelSelect,
        discord.ui.MentionableSelect,
    )

    def built() -> tuple[_Panel, list[discord.ui.Item], list[discord.ui.Item]]:
        given = [discord.ui.Button(label="Go", custom_id="given:Button")]
        made = [discord.ui.Button(label="Go")]
        for kind in menus:
            options = {"options": [discord.SelectOption(label="One")]} if kind is discord.ui.Select else {}
            given.append(kind(custom_id=f"given:{kind.__name__}", **options))
            made.append(kind(placeholder=kind.__name__, **options))
        return _Panel(*given, *made), given, made

    first, given, made = built()
    random = [control.custom_id for control in made]
    first.to_components()
    names = ["given:Button", *(f"given:{kind.__name__}" for kind in menus)]
    if [control.custom_id for control in given] != names:
        problems.append(f"a given ID was replaced: {[control.custom_id for control in given]}")
    ids = [control.custom_id for control in made]
    if set(ids) & set(random) or len(set(ids)) != len(ids):
        problems.append(f"a control without an ID of its own keeps a random one or shares one: {ids}")
    second, given, made = built()
    second.steady_ids_from(first)
    second.to_components()
    if [control.custom_id for control in made] != ids:
        problems.append("a made ID changes on a redraw")
    if [control.custom_id for control in given] != names:
        problems.append("a given ID is replaced on a redraw")
    return problems


def dynamic_items() -> list[str]:
    """What is wrong with a DynamicItem beside an ordinary button. discord.py takes only an ID that fits its template, so a made one would raise."""
    problems = []
    kept, button = _Kept(discord.ui.Button(label="Keep", custom_id="kept:7")), discord.ui.Button(label="Go")
    panel = _Panel(kept, button)
    try:
        sent = [control["custom_id"] for row in panel.to_components() for control in row["components"]]
    except ValueError as error:
        return [f"a view with a DynamicItem can't be drawn: {error!r}"]
    if kept.custom_id != "kept:7" or sent != ["kept:7", button.custom_id] or button.custom_id == "kept:7":
        problems.append(f"a DynamicItem isn't sent with its own ID: {sent}")
    again, other = _Kept(discord.ui.Button(label="Keep", custom_id="kept:7")), discord.ui.Button(label="Go")
    after = _Panel(again, other)
    after.steady_ids_from(panel)
    after.to_components()
    if [again.custom_id, other.custom_id] != sent:
        problems.append("the IDs beside a DynamicItem change on a redraw")
    return problems


async def main() -> None:
    failures: list[str] = []

    # 1. SectionMenu must keep identical custom_ids across redraws
    menu = _DemoMenu()
    menu.build_ui()
    ids_first = _custom_ids(menu)
    menu.build_ui()
    ids_second = _custom_ids(menu)
    if ids_first != ids_second:
        failures.append(f"SectionMenu custom_ids changed on redraw: {ids_first} != {ids_second}")
    else:
        print("PASS SectionMenu keeps steady custom_ids across redraws")

    # 2. ButtonPaginator must keep identical custom_ids across page turns
    pages = [
        create_v2_container("Page 1", "One", color=BRAND_COLOR),
        create_v2_container("Page 2", "Two", color=BRAND_COLOR),
    ]
    pag = ButtonPaginator(pages, author_id=1)
    await pag.get_page_kwargs(pag.get_page(0))
    p_ids_1 = _custom_ids(pag)
    pag.current_page = 1
    await pag.get_page_kwargs(pag.get_page(1))
    p_ids_2 = _custom_ids(pag)
    if p_ids_1 != p_ids_2:
        failures.append(f"ButtonPaginator custom_ids changed across pages: {p_ids_1} != {p_ids_2}")
    else:
        print("PASS ButtonPaginator keeps steady custom_ids across pages")

    # 3. SectionMenu.refresh_and_edit must serialize concurrent clicks (no overlapping load_state)
    gate = asyncio.Event()
    locked_menu = _DemoMenu(gate=gate)
    i1, i2 = _FakeInteraction(), _FakeInteraction()
    t1 = asyncio.create_task(locked_menu.refresh_and_edit(i1))
    await asyncio.sleep(0.01)
    t2 = asyncio.create_task(locked_menu.refresh_and_edit(i2))
    await asyncio.sleep(0.01)
    # Second click must already be deferred while waiting on the first click's lock
    if not i2.response.is_done():
        failures.append("SectionMenu second concurrent click was not deferred before waiting on lock")
    else:
        print("PASS SectionMenu defers second concurrent click immediately")
    gate.set()
    await asyncio.gather(t1, t2)
    if (locked_menu.loads["most"], locked_menu.loads["all"]) != (1, 2):
        failures.append(f"SectionMenu should load twice, one at a time, but it was {locked_menu.loads}")
    else:
        print("PASS SectionMenu serializes concurrent refresh_and_edit calls")

    # 4. SectionMenu.refresh_and_edit falls back to self.message.edit on 10062 expired interaction
    late_menu = _DemoMenu()
    late_msg = _FakeMessage()
    late_menu.message = late_msg
    late_inter = _FakeInteraction(fail_10062=True)
    try:
        await late_menu.refresh_and_edit(late_inter)
    except Exception as exc:
        failures.append(f"SectionMenu.refresh_and_edit raised on 10062 instead of message.edit fallback: {exc!r}")
    else:
        if late_msg.edits != 1:
            failures.append(f"SectionMenu 10062 fallback expected 1 message.edit, got {late_msg.edits}")
        else:
            print("PASS SectionMenu falls back to message.edit on 10062")

    # 5. ButtonPaginator turns a page for an interaction that is deferred already, without InteractionResponded
    pag2 = ButtonPaginator(pages, author_id=1)
    deferred_inter = _FakeInteraction(already_done=True)
    try:
        await pag2.go_to(deferred_inter, 1)
    except Exception as exc:
        failures.append(f"ButtonPaginator.go_to raised on already-deferred interaction: {exc!r}")
    else:
        if deferred_inter.edits != 1:
            failures.append(f"ButtonPaginator.go_to expected 1 edit_original_response, got {deferred_inter.edits}")
        else:
            print("PASS ButtonPaginator.go_to handles already-deferred interaction")

    # 6. ButtonPaginator turns a page for an interaction that expired (10062) by editing the message itself
    pag3 = ButtonPaginator(pages, author_id=1)
    pag3.message = _FakeMessage()
    late_pag_inter = _FakeInteraction(fail_10062=True, already_done=True)
    try:
        await pag3.go_to(late_pag_inter, 1)
    except Exception as exc:
        failures.append(f"ButtonPaginator.go_to raised on 10062: {exc!r}")
    else:
        if pag3.message.edits != 1:
            failures.append(f"ButtonPaginator 10062 fallback expected 1 message.edit, got {pag3.message.edits}")
        else:
            print("PASS ButtonPaginator.go_to falls back to message.edit on 10062")

    # 7. The real /settings menu, page by page
    for problem in await settings_menu():
        failures.append(problem)
    if len(failures) == 0:
        print("PASS /settings keeps the ID of every control that still does the same thing")

    # 8. Controls that were given an ID, and DynamicItems, keep theirs
    for passed, problems in (
        ("a given ID stays and a made one is steady, for buttons and every kind of menu", given_or_made()),
        ("a DynamicItem keeps its own ID", dynamic_items()),
    ):
        failures.extend(problems)
        if not problems:
            print(f"PASS {passed}")

    if failures:
        for f in failures:
            print("FAIL:", f)
        sys.exit(1)
    print("\nALL PASSED")


if __name__ == "__main__":
    asyncio.run(main())
