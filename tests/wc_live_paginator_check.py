"""The paged messages (paginator.py, /leaderboard, /swearjar top) on a live message: every press is answered while a page is drawn, sent or refused, and what the message shows and what the next press starts from always agree.

discord.py's own view store routes the presses (tests/helpers/live_message.py), so a control it has let go of doesn't answer here either.

Run from the WordCounter repo root:
    python tests/wc_live_paginator_check.py
"""

import asyncio
import io
import os
import sys
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402
from live_message import Message, controls, http_error, words  # noqa: E402

from cogs import counter_cmds, swear_jar  # noqa: E402
from cogs.utils import cards, lookup  # noqa: E402
from paginator import ButtonPaginator, TabbedPaginator  # noqa: E402

FAILS = []


def check(ok, label):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)


def client_state():
    return discord.Client(intents=discord.Intents.none())._connection


async def put_up(pager, **message):
    """Sends `pager` the way `start` does, and returns the message it is on."""
    sent = {}

    class Channel(discord.abc.Messageable):
        async def send(self, *, view, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace(id=555, edit=lambda *, view, **more: on.edit(view, more))

    message.setdefault("state", client_state())
    state = message.pop("state")
    pager_message = await pager.start(Channel())
    on = Message(state, pager, **message)
    on.first_sent_with = sent
    assert pager_message is pager.message
    return on


class SlowPicture(discord.Attachment):
    """An attachment whose download waits for `gate`."""

    def __init__(self, gate):
        self.gate = gate

    async def to_file(self, **kwargs):
        await self.gate.wait()
        return discord.File(io.BytesIO(b"x"), "picture.png")


class LostPicture(discord.Attachment):
    """An attachment whose download fails with `error`."""

    def __init__(self, error):
        self.error = error

    async def to_file(self, **kwargs):
        raise self.error


class Tabs(TabbedPaginator):
    """Two tabs of pages, read from `self.shelf`."""

    tabs: ClassVar = {"a": "Tab A", "b": "Tab B"}

    def __init__(self, shelf):
        super().__init__(author_id=42)
        self.shelf = shelf
        self.pages = shelf["a"]

    async def read(self, tab):
        found = self.shelf[tab]
        if isinstance(found, Exception):
            raise found
        return {"pages": found}

    def format_page(self, page):
        return f"tab {self.active_tab}: {page}"


async def pressed_while_drawn():
    gate = asyncio.Event()
    on = await put_up(ButtonPaginator(["one", ["two", SlowPicture(gate)], "three"], author_id=42))
    first = on.press("Next")
    await asyncio.sleep(0.01)
    check(on.heard(on.id_of("Next")), "Next still answers while the page it asked for is being fetched")
    second = on.press("Next")
    await asyncio.sleep(0.01)
    check(
        first.response.is_done() and second.response.is_done(),
        "both presses are answered before the slow page is there, so neither shows as failed",
    )
    gate.set()
    await second.done()
    check(
        words(on.on_screen).startswith("three") and on.on_screen.current_page == 2,
        "two presses turn two pages, one after the other",
    )

    on.gate = asyncio.Event()
    back = on.press("Previous")
    await asyncio.sleep(0.01)
    check(on.heard(on.id_of("Previous")), "Previous still answers while the edit is on its way")
    again = on.press("Previous")
    on.gate.set()
    await again.done()
    check(back.response.is_done() and on.on_screen.current_page == 0, "a press during an edit counts too")


async def refused():
    for name, error in (
        ("Discord refused", http_error(400, 50035)),
        ("Discord was down for", http_error(503, 0)),
        ("the network failed for", TimeoutError()),
    ):
        pager = ButtonPaginator(["one", "two", "three"], author_id=42)
        on = await put_up(pager)
        on.fail = error
        press = on.press("Next")
        await press.done()
        check(
            pager.current_page == 0 and words(pager).startswith("one"),
            f"a page {name} isn't turned to",
        )
        check(any("Couldn't change the page" in told for told in press.told), f"the person is told about a page {name}")
        press = on.press("Next")
        await press.done()
        check(
            words(on.on_screen).startswith("two") and pager.current_page == 1,
            f"Next answers after a page {name}, and shows page 2, not 3",
        )

    for name, error in (("is gone", http_error(404, 0)), ("doesn't arrive", TimeoutError())):
        pager = ButtonPaginator(["one", ("two", LostPicture(error))], author_id=42)
        on = await put_up(pager)
        press = on.press("Next")
        await press.done()
        check(
            pager.current_page == 0 and words(on.on_screen).startswith("one") and not on.edits,
            f"a page whose picture {name} isn't turned to",
        )
        check(
            any("Couldn't change the page" in told for told in press.told),
            f"the person is told about a page whose picture {name}",
        )

    pager = Tabs({"a": ["a1", "a2"], "b": ["b1"]})
    on = await put_up(pager)
    await on.press("Next").done()
    on.fail = http_error(400, 50035)
    await on.press("Tab B").done()
    check(
        (pager.active_tab, pager.current_page, pager.pages) == ("a", 1, ["a1", "a2"]) and "tab a: a2" in words(pager),
        "a refused tab leaves the tab, the page and the pages as they were",
    )
    check(on.heard(on.id_of("Previous")) and on.heard(on.id_of("Tab B")), "every control answers after a refused tab")
    await on.press("Previous").done()
    check("tab a: a1" in words(on.on_screen), "Previous goes back in the tab the message shows")

    pager = Tabs({"a": ["a1", "a2"], "b": ["b1", "b2"]})
    on = await put_up(pager)
    await on.press("Next").done()
    await on.press("Tab B").done()
    check("tab b: b1" in words(on.on_screen), "a tab opens on its first page")


async def not_read():
    pager = Tabs({"a": ["a1", "a2"], "b": RuntimeError("the database is away")})
    on = await put_up(pager)
    with mock.patch.object(Tabs, "on_error", mock.AsyncMock()) as reported:
        await on.press("Tab B").done()
    check(reported.await_count == 1, "a tab that couldn't be read is reported")
    check(pager.active_tab == "a" and not on.edits, "and the message keeps the tab it shows")
    await on.press("Next").done()
    check("tab a: a2" in words(on.on_screen), "and its buttons go on working in that tab")

    pager = Tabs({"a": ["a1", "a2"], "b": [SlowPicture(None)]})
    on = await put_up(pager)
    pager.format_page = lambda page: page if isinstance(page, str) else [object()]
    with mock.patch.object(Tabs, "on_error", mock.AsyncMock()) as reported:
        await on.press("Tab B").done()
    check(reported.await_count == 1 and pager.active_tab == "a", "a tab that couldn't be drawn leaves the old one")
    check(on.heard(on.id_of("Next")) and on.heard(on.id_of("Tab B")), "with all its controls")

    pager = Tabs({"a": ["a1", "a2"], "b": ["b1"]})
    on = await put_up(pager)

    async def nothing():
        return None

    press = on.press("Next")
    await press.done()
    shown = await pager.show_other(press, nothing)
    check(not shown and pager.current_page == 1 and len(on.edits) == 1, "a read that finds nothing changes nothing")

    async def unknown():
        return {"tabb": "b"}

    try:
        await pager.show_other(press, unknown)
        check(False, "a value the paginator doesn't keep is refused")
    except AttributeError:
        check(pager.active_tab == "a", "a value the paginator doesn't keep is refused")


async def ended():
    pager = ButtonPaginator(["one", "two"], author_id=42)
    on = await put_up(pager)
    on.gate = asyncio.Event()
    turning = on.press("Next")
    await asyncio.sleep(0.01)
    late = on.press("Next")
    await asyncio.sleep(0.01)
    on.expire(pager)
    await asyncio.sleep(0.01)
    on.gate.set()
    await turning.done()
    check(
        words(on.on_screen).startswith("two") and all(c.disabled for c in controls(on.on_screen)),
        "a message whose time runs out during an edit ends greyed out on the page it shows",
    )
    check(len(on.edits) == 2, f"with one edit for the page and one to grey it out ({len(on.edits)})")
    check(any("expired" in told.lower() for told in late.told), "a press that waited until after the end is told so")

    pager = ButtonPaginator(["one", "two"], author_id=42)
    on = await put_up(pager)
    on.fail = http_error(404, 10008)
    press = on.press("Next")
    await press.done()
    check(pager.is_finished() and not press.told, "a deleted message ends the paginator without a notice")

    pager = ButtonPaginator(["one", "two"], author_id=42)
    on = await put_up(pager)
    press = on.press("Next", too_late=True)
    await press.done()
    check(
        words(on.on_screen).startswith("two") and pager.current_page == 1,
        "a press that was too late to answer still turns the page",
    )

    pager = ButtonPaginator(["one", "two"], author_id=42)
    on = await put_up(pager)
    await on.press("Next").done()
    pager.message = SimpleNamespace(id=555, edit=mock.AsyncMock(side_effect=http_error(401, 50027)))
    on.expire(pager)
    await asyncio.sleep(0.01)
    check(
        all(c.disabled for c in controls(on.on_screen)) and len(on.edits) == 2,
        "the greying out goes through the last press, which can still edit a private message after the command can't",
    )


class Pictured(ButtonPaginator):
    """A paginator that sends a picture with its first page only."""

    async def get_page_kwargs(self, page):
        kwargs = await super().get_page_kwargs(page)
        if self.current_page == 0:
            kwargs["files"] = [discord.File(io.BytesIO(b"x"), "podium.png")]
        return kwargs


async def pictures():
    on = await put_up(Pictured(["one", "two", "three"], author_id=42))
    check([f.filename for f in on.first_sent_with.get("files", [])] == ["podium.png"], "the first page has its picture")
    await on.press("Next").done()
    check(on.sent_with[-1].get("attachments") == [], "a page without a picture takes the last page's off the message")
    await on.press("Next").done()
    check("attachments" not in on.sent_with[-1], "and the next one has nothing left to take off")
    await on.press("Previous").done()
    on.fail = http_error(400, 50035)
    await on.press("Previous").done()
    await on.press("Previous").done()
    check([f.filename for f in on.sent_with[-1]["attachments"]] == ["podium.png"], "going back brings the picture back")
    on.fail = http_error(400, 50035)
    await on.press("Next").done()
    await on.press("Next").done()
    check(on.sent_with[-1].get("attachments") == [], "a refused page doesn't make it forget the picture that is there")

    on = await put_up(ButtonPaginator(["one", "two"], author_id=42))
    await on.press("Next").done()
    check(
        "attachments" not in on.sent_with[-1],
        "a picture sent once with the command (/help, /stats user) is never taken off",
    )


class Member(SimpleNamespace):
    __hash__ = object.__hash__


class Board:
    """The database reads /leaderboard and /swearjar top make, with 12 members in every ranking."""

    broken = False

    async def run(self, db, query):
        """In place of lookup.run."""
        if self.broken:
            raise RuntimeError("the database is away")
        return lookup.Result(query, lookup.Window("all"), rows=[(uid, 100 - uid) for uid in range(1, 13)])

    async def keyword_leaders(self, *_):
        """In place of lookup.keyword_leaders."""
        return lookup.KeywordBoard([lookup.KeywordRanking("cat", [(1, 5)], 1)], "")

    async def get_keywords(self, guild_id):
        return ["cat"]

    async def jar_leaderboard(self, guild_id, kind):
        if self.broken:
            raise RuntimeError("the database is away")
        return [(uid, 100 - uid) for uid in range(1, 13)], 12


async def real_ones():
    guild = SimpleNamespace(
        id=7,
        name="Lab",
        get_member=lambda uid: Member(id=uid, display_name=f"Member {uid}", bot=False),
        get_channel=lambda cid: None,
        me=None,
    )
    db = Board()
    bot = SimpleNamespace(db=db, get_user=lambda uid: None, guilds=[guild])

    drawn = []

    def podium(entries):
        drawn.append([value for _, _, value in entries])
        return b"png"

    with (
        mock.patch.object(cards, "avatar", mock.AsyncMock(return_value=None)),
        mock.patch.object(cards, "podium", podium),
        mock.patch.multiple(lookup, run=db.run, keyword_leaders=db.keyword_leaders),
    ):
        board = counter_cmds.LeaderboardPaginator(bot, guild, 42)
        await board.load("words")
        on = await put_up(board)
        check("Words leaderboard" in words(on.on_screen) and len(drawn) == 1, "/leaderboard opens on its podium")
        await on.press("Next").done()
        check(on.sent_with[-1].get("attachments") == [], "/leaderboard's second page takes the podium off")

        kept = {name: getattr(board, name) for name in board.SHOWN}
        on.fail = http_error(400, 50035)
        await on.press("Keywords").done()
        check(
            {name: getattr(board, name) for name in board.SHOWN} == kept and board.current_page == 1,
            "a refused tab of /leaderboard keeps the ranking, the page, the podium and the notes of the one shown",
        )
        db.broken = True
        with mock.patch.object(type(board), "on_error", mock.AsyncMock()):
            await on.press("Messages").done()
        check(
            {name: getattr(board, name) for name in board.SHOWN} == kept,
            "a tab of /leaderboard that couldn't be read keeps them too",
        )
        db.broken = False
        await on.press("Previous").done()
        check(
            "Words leaderboard" in words(on.on_screen) and on.sent_with[-1].get("attachments"),
            "and Previous still pages through the ranking shown",
        )
        await on.press("Messages").done()
        check(
            "Messages leaderboard" in words(on.on_screen) and "messages" in drawn[-1][0],
            f"a podium is drawn with the new tab's own unit ({drawn[-1][0]})",
        )

    with mock.patch.object(swear_jar, "member_names", mock.AsyncMock(return_value={n: f"M{n}" for n in range(1, 13)})):
        top = swear_jar.JarTopPaginator(bot, guild, 42, {"currency": "$", "decimals": 2})
        await top.load("swears")
        on = await put_up(top)
        await on.press("Next").done()
        kept = {name: getattr(top, name) for name in top.SHOWN}
        db.broken = True
        other = next(label for key, label in swear_jar.TOP_TABS.items() if key == "streak")
        with mock.patch.object(type(top), "on_error", mock.AsyncMock()):
            await on.press(other).done()
        check(
            {name: getattr(top, name) for name in top.SHOWN} == kept and top.current_page == 1,
            "a tab of /swearjar top that couldn't be read keeps the one shown",
        )
        db.broken = False
        await on.press(other).done()
        check(top.active_tab == "streak" and "day(s)" in words(on.on_screen), "and the tab opens once it can be")


async def main():
    for part in (pressed_while_drawn, refused, not_read, ended, pictures, real_ones):
        try:
            await asyncio.wait_for(part(), 20)
        except Exception as error:
            check(False, f"{part.__name__} stopped: {type(error).__name__}: {error}")


asyncio.run(main())
print(f"\n{len(FAILS)} failure(s)")
sys.exit(1 if FAILS else 0)
