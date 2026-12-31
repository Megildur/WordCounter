"""The settings menus (cogs/utils/menus.py) on a live message: every press is answered by the panel on the screen, also while an edit is on its way and after Discord refused one.

discord.py's own view store routes the presses (tests/helpers/live_message.py), so a control it has let go of doesn't answer here either.

Run from the WordCounter repo root:
    python tests/wc_live_menu_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402
from live_message import Message, controls, http_error, words  # noqa: E402

from cogs.utils.components import SUCCESS_COLOR, make_button  # noqa: E402
from cogs.utils.menus import SectionMenu  # noqa: E402

FAILS = []


def check(ok, label):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)


class Shop(SectionMenu):
    """A menu with a switch, a question and a value a form sets, all kept in `self.bot.saved`."""

    sections = (("home", "Home", "h"), ("prices", "Prices", "p"))
    title = "Shop"
    closed_hint = "Run /shop again."

    def __init__(self, saved):
        super().__init__(SimpleNamespace(saved=saved), SimpleNamespace(id=1, icon=None), 42, denied_message="No")

    async def load_state(self):
        self.bot.saved["loads"] = self.bot.saved.get("loads", 0) + 1
        if self.bot.saved.pop("broken", None):
            raise RuntimeError("the database is away")
        self.open = self.bot.saved["open"]

    def _populate_home_tab(self, container):
        if self.pending_confirmation == "empty":
            self._confirmation(container, "Empty the shop?", "Empty it", discord.ButtonStyle.danger, self._empty)
            return
        toggle = self._shut if self.open else self._reopen
        container.add_item(
            discord.ui.ActionRow(
                make_button("Shut" if self.open else "Open", callback=toggle),
                make_button("Empty", callback=self._prompt("empty")),
                make_button("Till", callback=self._till),
            )
        )

    def _populate_prices_tab(self, container):
        container.add_item(discord.ui.TextDisplay("The prices"))

    async def _switch(self, interaction, value):
        await interaction.response.defer()
        if gate := self.bot.saved.get("gate"):
            await gate.wait()
        self.bot.saved["writes"].append(value)
        self.bot.saved["open"] = value
        await self.refresh_and_edit(interaction, status_banner=(f"Open: {value}", SUCCESS_COLOR))

    async def _shut(self, interaction):
        await self._switch(interaction, False)

    async def _reopen(self, interaction):
        await self._switch(interaction, True)

    async def _empty(self, interaction):
        await interaction.response.defer()
        if gate := self.bot.saved.get("gate"):
            await gate.wait()
        self.bot.saved["writes"].append("emptied")
        await self.refresh_and_edit(interaction, pending_confirmation=None, status_banner=("Emptied", SUCCESS_COLOR))

    async def _till(self, interaction):
        await self.open_menu(interaction, Till(self.bot, self.guild), back="Back to the shop")


class Till(SectionMenu):
    """A menu of its own that the shop opens on its message, with other sections and values."""

    sections = (("drawer", "Drawer", "d"), ("coins", "Coins", "c"))
    title = "Till"

    def __init__(self, bot, guild):
        super().__init__(bot, guild, 42, denied_message="No")
        self.coins = 0

    async def load_state(self):
        if self.bot.saved.pop("broken", None):
            raise RuntimeError("the database is away")

    def _populate_drawer_tab(self, container):
        container.add_item(discord.ui.ActionRow(make_button(f"Coins: {self.coins}", callback=self._add, key="add")))

    def _populate_coins_tab(self, container):
        container.add_item(discord.ui.TextDisplay("The coins"))

    async def _add(self, interaction):
        await self.refresh_and_edit(interaction, coins=self.coins + 1)


async def shop(state, message_id):
    saved = {"open": True, "writes": []}
    menu = Shop(saved)
    await menu.load_state()
    menu.build_ui()
    owner = SimpleNamespace(id=42, guild=menu.guild, guild_permissions=discord.Permissions.all())
    message = Message(state, menu, user=owner, message_id=message_id)
    menu.message = SimpleNamespace(id=message_id, edit=lambda *, view, **kwargs: message.edit(view, kwargs))
    return saved, menu, message


def labels(message):
    return [name for name, _, _ in message.drawn if name]


def deaf(message):
    """The controls on the screen that no view would hear a press on."""
    return [
        control.custom_id
        for control in controls(message.on_screen)
        if not message.heard(control.custom_id, control.type.value)
    ]


async def turn(message):
    """Lets a press get as far as it can while an edit is held back."""
    for _ in range(20):
        await asyncio.sleep(0)


async def during_an_edit(state):
    saved, _, message = await shop(state, 501)
    message.gate = asyncio.Event()
    first = message.press("Shut")
    await turn(message)
    check(not deaf(message), f"while an edit is on its way every control on the screen still answers ({deaf(message)})")
    other = message.press("Empty")
    await turn(message)
    check(other.response.is_done(), "a press that waits its turn is answered at once")
    message.gate.set()
    await first.done()
    check(
        "Empty the shop?" in words(message.on_screen) and saved["open"] is False,
        f"and then does what it says ({labels(message)})",
    )
    check(not deaf(message), "the menu it leaves answers everywhere")


async def before_the_answer(state):
    """Discord shows an edit a moment before discord.py hears that it went through, so someone can press a button of the new page first."""
    _, _, message = await shop(state, 502)
    heard = {}

    async def edit(view, kwargs, real=message.edit):
        view.to_components()
        heard.update({c.custom_id: message.heard(c.custom_id, c.type.value) for c in controls(view)})
        await real(view, kwargs)

    message.edit = edit
    await message.press("Shut").done()
    check(heard and all(heard.values()), f"a new page answers as soon as Discord shows it ({heard})")


async def after_a_refusal(state):
    saved, _, message = await shop(state, 503)
    for error in (http_error(500, 0), TimeoutError("slow")):
        before = labels(message)
        message.fail = error
        press = message.press("Empty")
        await press.done()
        check(
            labels(message) == before and not deaf(message),
            f"after a refused edit ({type(error).__name__}) the page still up answers ({deaf(message)})",
        )
        check(
            len(press.told) == 1 and "Couldn't change the page" in press.told[0],
            f"and the person is told once ({press.told})",
        )
    await message.press("Shut").done()
    check(
        "Empty the shop?" not in words(message.on_screen) and saved["open"] is False,
        "the question that never came up isn't asked by the next redraw",
    )
    message.fail = http_error(500, 0)
    press = message.press("Open")
    await press.done()
    check(
        saved["open"] is True and "Open: True" in "".join(press.told),
        f"a change that was saved is told although the page couldn't show it ({press.told})",
    )


async def after_a_failed_read(state):
    saved, _, message = await shop(state, 504)
    saved["broken"] = True
    before = labels(message)
    await message.press(values=("prices",), custom_id=section_select(message)).done()
    check(
        labels(message) == before and not deaf(message), "a read that fails leaves the page as it was, still answering"
    )
    await message.press("Empty").done()
    check("Empty the shop?" in words(message.on_screen), "and on the section it shows")


def section_select(message):
    return next(custom_id for _, kind, custom_id in message.drawn if kind == 3)


async def double_clicks(state):
    saved, _, message = await shop(state, 505)
    saved["gate"] = asyncio.Event()
    first, second = message.press("Shut"), message.press("Shut")
    await turn(message)
    saved["gate"].set()
    await first.done()
    await second.done()
    check(
        saved["open"] is False and True not in saved["writes"],
        f"a double click on a switch counts once ({saved['writes']})",
    )
    saved["writes"].clear()
    await message.press("Empty").done()
    saved["gate"] = asyncio.Event()
    confirm, cancel = message.press("Empty it"), message.press("Cancel")
    await turn(message)
    saved["gate"].set()
    await confirm.done()
    check(
        saved["writes"] == ["emptied"] and "Emptied" in words(message.on_screen) and cancel.response.is_done(),
        f"Cancel after Confirm doesn't say it was cancelled ({words(message.on_screen)!r})",
    )
    saved["writes"].clear()
    saved["gate"] = None
    await message.press("Empty").done()
    message.gate = asyncio.Event()
    cancel, confirm = message.press("Cancel"), message.press("Empty it")
    await turn(message)
    message.gate.set()
    await cancel.done()
    await confirm.done()
    check(
        not saved["writes"] and "Cancelled" in words(message.on_screen),
        f"Confirm after Cancel does nothing ({saved['writes']})",
    )

    message.gate = None
    await message.press("Empty").done()
    message.fail = http_error(500, 0)
    await message.press("Cancel").done()
    await message.press("Empty it").done()
    check(saved["writes"] == ["emptied"], "a question whose Cancel Discord refused can still be answered")


async def closing(state):
    saved, _, message = await shop(state, 506)
    message.fail = http_error(500, 0)
    press = message.press("Close")
    await press.done()
    check(
        not deaf(message) and len(press.told) == 1,
        f"a Close that Discord refuses leaves the menu working ({press.told})",
    )
    message.gate = asyncio.Event()
    going, close = message.press("Shut"), message.press("Close")
    await turn(message)
    message.gate.set()
    await going.done()
    await close.done()
    check(
        "Shop closed" in words(message.on_screen),
        f"Close waits for the redraw before it and stays ({words(message.on_screen)!r})",
    )

    saved, _, message = await shop(state, 507)
    saved["gate"] = asyncio.Event()
    going = message.press("Shut")
    await turn(message)
    await message_close(message)
    saved["gate"].set()
    await going.done()
    check(
        "Shop closed" in words(message.on_screen) and going.told and "Open: False" in going.told[0],
        f"a change that is saved after Close doesn't bring the menu back, and is told ({going.told})",
    )

    _, _, message = await shop(state, 508)
    late = message.press("Close", too_late=True)
    await late.done()
    check(
        "Shop closed" in words(message.on_screen),
        "a Close pressed too late to answer closes the menu through its message",
    )


async def message_close(message):
    press = message.press("Close")
    for _ in range(50):
        await asyncio.sleep(0)
        if "closed" in words(message.on_screen):
            return
    raise AssertionError(press.told)


async def running_out(state):
    _, menu, message = await shop(state, 509)
    await message.press(values=("prices",), custom_id=section_select(message)).done()
    page = message.on_screen
    message.expire(page)
    await turn(message)
    await message.press("Close").done() if message.heard(message.id_of("Close")) else None
    check(
        all(c.disabled for c in controls(message.on_screen)) and "The prices" in words(message.on_screen),
        "a menu that times out is greyed out as it stands",
    )
    message_edits = len(message.edits)
    await menu.on_timeout()
    check(len(message.edits) == message_edits, "a page that is no longer up doesn't grey out the one that is")

    _, _, message = await shop(state, 510)
    message.gate = asyncio.Event()
    old = message.on_screen
    press = message.press(values=("prices",), custom_id=section_select(message))
    await turn(message)
    message.expire(old)
    await turn(message)
    message.gate.set()
    await press.done()
    await turn(message)
    check(
        not any(c.disabled for c in controls(message.on_screen) if getattr(c, "label", "") == "Close")
        and not deaf(message),
        "a page whose time runs out while the next one is on its way doesn't take the menu down",
    )


async def too_late(state):
    saved, _, message = await shop(state, 511)
    press = message.press(values=("prices",), custom_id=section_select(message), too_late=True)
    await press.done()
    check(
        "The prices" in words(message.on_screen) and not deaf(message),
        "a press too late to answer is shown through the message",
    )
    message.fail = http_error(404, 10008, "Unknown Message")
    press = message.press("Close")
    await press.done()
    check(not press.told, f"closing a menu someone already deleted says nothing ({press.told})")

    saved, menu, message = await shop(state, 513)
    message.fail = http_error(404, 10008, "Unknown Message")
    press = message.press("Shut")
    await press.done()
    check(saved["writes"] == [False] and "Open: False" in "".join(press.told), "a change to a deleted menu is told")
    check(menu.current.is_finished() and len(deaf(message)) == len(controls(message.on_screen)), "and ends the menu")


async def through_the_last_press(state):
    """A private menu can only be edited through a press, so it is greyed out through the last one that changed it."""
    _, menu, message = await shop(state, 514)

    async def refuse(*, view, **kwargs):
        raise http_error(404, 10008, "Unknown Message")

    menu.message.edit = refuse
    new_guild = SimpleNamespace(id=1, icon=None)
    someone = SimpleNamespace(id=42, guild=new_guild, guild_permissions=discord.Permissions.all())
    await message.press(values=("prices",), custom_id=section_select(message), user=someone).done()
    check(message.on_screen.guild is new_guild, "a redraw goes on with the server as the press knew it")
    edits = len(message.edits)
    message.expire(message.on_screen)
    await turn(message)
    # Counted, because greying out changes the very view that is on the screen, whether or not the edit gets there.
    check(
        len(message.edits) == edits + 1 and all(c.disabled for c in controls(message.on_screen)),
        "a private menu is greyed out through its last press",
    )


async def fresh_panels(state):
    _, menu, message = await shop(state, 512)
    menu.note = {"kept": 1}
    await message.press(values=("prices",), custom_id=section_select(message)).done()
    new = message.on_screen
    check(new is not menu and new is menu.current and type(new) is Shop, "a redraw puts up a new panel")
    check(
        menu.active_tab == "home" and new.active_tab == "prices" and new.note is menu.note and new.guild is menu.guild,
        "which has what the last one had, and the change; the last one keeps what it drew",
    )
    check(menu.is_finished() and not new.is_finished() and new.timeout == menu.timeout, "and only the new one runs")
    try:
        await menu.refresh_and_edit(message.press("Close"), actve_tab="home")
    except AttributeError as error:
        check("actve_tab" in str(error), "a change to something the menu doesn't have is refused")
    else:
        check(False, "a change to something the menu doesn't have is refused")
    # What discord.py keeps about a view must never be carried over to the next one.
    bare = discord.ui.LayoutView(timeout=5)
    state.store_view(discord.ui.LayoutView(timeout=5).add_item(discord.ui.TextDisplay("x")), 1)
    used = vars(await stored(state)).keys()
    check(
        used <= vars(bare).keys(),
        f"discord.py sets everything it keeps on a view when it is made ({used - vars(bare).keys()})",
    )


async def another_menu(state):
    """A menu can open another one on its own message, with a button back, and a press on the one that isn't there any more never lands on the other."""
    saved, menu, message = await shop(state, 515)
    await message.press("Shut").done()
    first, second = message.press("Till"), message.press("Till")
    await first.done()
    await second.done()
    till = message.on_screen
    check(
        type(till) is Till and till is menu.current and not first.told and not second.told and len(message.edits) == 2,
        f"the other menu is put up once, on the same message ({len(message.edits)} edits, {first.told})",
    )
    check(not deaf(message) and till.message is menu.message, "and answers everywhere")
    check("Back to the shop" in labels(message) and "Close" in labels(message), f"with a way back ({labels(message)})")
    await message.press("Coins: 0").done()
    await message.press(values=("coins",), custom_id=section_select(message)).done()
    check(
        "Back to the shop" not in labels(message) and "Back to overview" in labels(message),
        f"which stands on its first section, like the button that opened it ({labels(message)})",
    )
    await message.press("Back to overview").done()
    check({"Coins: 1", "Back to the shop"} <= set(labels(message)), "and is still there after redraws")

    saved["open"] = True
    first, second = message.press("Back to the shop"), message.press("Back to the shop")
    await first.done()
    await second.done()
    check(
        type(message.on_screen) is Shop and "Shut" in labels(message) and "Open:" not in words(message.on_screen),
        f"the way back shows the first menu as things are now ({labels(message)})",
    )
    check(not deaf(message) and "Back to the shop" not in labels(message), "and it answers everywhere again")

    for tab, change in (("a section", None), ("a switch", "Open: False")):
        _, _, message = await shop(state, 516)
        message.gate = asyncio.Event()
        opening = message.press("Till")
        await turn(message)
        late = message.press("Shut") if change else message.press(values=("prices",), custom_id=section_select(message))
        await turn(message)
        message.gate.set()
        await opening.done()
        await late.done()
        said = words(message.on_screen)
        check(
            type(message.on_screen) is Till and "Coins: 0" in labels(message) and not deaf(message),
            f"{tab} pressed on the first menu too late leaves the other one up ({labels(message)})",
        )
        check(
            (change or "Open") in said if change else "Open" not in said, f"with what was saved, if anything ({said!r})"
        )

    saved, _, message = await shop(state, 517)
    before = labels(message)
    message.fail = http_error(500, 0)
    press = message.press("Till")
    await press.done()
    check(
        labels(message) == before and len(press.told) == 1, f"if Discord refuses it, the first one stays ({press.told})"
    )
    saved["broken"] = True
    await message.press("Till").done()
    check(labels(message) == before and not deaf(message), "if it can't be read, too")
    shop_page = message.on_screen
    await message.press("Till").done()
    check(type(message.on_screen) is Till, "and it opens at the next press")
    message.expire(shop_page)
    await turn(message)
    check(not any(c.disabled for c in controls(message.on_screen)), "the first one's time doesn't end the other")
    message.expire(message.on_screen)
    await turn(message)
    check(all(c.disabled for c in controls(message.on_screen)), "which is greyed out at the end of its own")

    _, menu, message = await shop(state, 518)
    await message.press("Till").done()
    await message.press("Close").done()
    check("Till closed" in words(message.on_screen) and menu.current.is_finished(), "Close ends the message's menu")


async def stored(state):
    view = discord.ui.LayoutView(timeout=5)
    view.add_item(discord.ui.ActionRow(discord.ui.Button(label="x", custom_id="x")))
    state.store_view(view, 2)
    view.to_components()
    view.stop()
    return view


async def main():
    state = discord.Client(intents=discord.Intents.none())._connection
    for part in (
        during_an_edit,
        before_the_answer,
        after_a_refusal,
        after_a_failed_read,
        double_clicks,
        closing,
        running_out,
        too_late,
        through_the_last_press,
        fresh_panels,
        another_menu,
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
