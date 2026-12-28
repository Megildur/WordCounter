"""Presses on menus and forms nobody listens for (cogs/utils/expired.py): they get a private "expired" answer, and a press that is only quicker than discord.py, or names no control, doesn't.

Run from the WordCounter repo root:
    python tests/wc_expired_check.py
"""

import asyncio
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402

from cogs.utils import discord_shims, expired  # noqa: E402

FAILS = []


def check(ok, label):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)


def press(custom_id, kind=3, message_id=321):
    data = {
        "id": "4242",
        "application_id": "1",
        "type": kind,
        "token": "t",
        "version": 1,
        "attachment_size_limit": 10485760,
        "user": {"id": "77", "username": "u", "discriminator": "0", "global_name": None, "avatar": None},
        "message": {
            "id": str(message_id),
            "channel_id": "99",
            "author": {"id": "1", "username": "bot", "discriminator": "0", "avatar": None},
            "content": "",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
        },
        "data": {"components": []},
    }
    if kind == 3:
        data["data"] = {"component_type": 2}
    if custom_id is not None:
        data["data"]["custom_id"] = custom_id
    return data


async def settle():
    async with asyncio.timeout(5):
        while len(expired._background):
            await asyncio.sleep(0)


async def main():
    client = discord.Client(intents=discord.Intents.none())
    state = client._connection
    # Whether something listened for each press by the time discord.py got it.
    heard = []
    state.parsers["INTERACTION_CREATE"] = lambda data: heard.append(discord_shims.listening_for(state, data))
    expired.install(client)
    parse = state.parsers["INTERACTION_CREATE"]
    send = mock.AsyncMock()
    with mock.patch.object(discord.InteractionResponse, "send_message", send):
        began = time.monotonic()
        parse(press("old"))
        parse(press("old-form", kind=5))
        await settle()
        took = time.monotonic() - began
        shown = [call.kwargs for call in send.await_args_list]
        texts = [
            item.content
            for each in shown
            for item in each["view"].walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        check(
            len(shown) == 2
            and all(each.get("ephemeral") is True for each in shown)
            and sum("expired" in text for text in texts) == 2
            and took < 2,
            f"a press on an old menu and a form nobody waits for get one private answer each, soon ({len(shown)}, {took:.2f} s)",
        )
        check(heard == [False, False], f"and still go on to discord.py, for on_interaction listeners ({heard})")

        heard.clear()
        send.reset_mock()
        menu = discord.ui.View(timeout=None).add_item(discord.ui.Button(custom_id="open"))
        state.store_view(menu, 321)
        parse(press("open"))
        check(
            heard == [True] and not len(expired._background),
            f"a press on an open menu goes straight on ({heard})",
        )

        # discord.py starts listening only once Discord has answered the request that sent the buttons or the form.
        heard.clear()
        quick = discord.ui.View(timeout=None).add_item(discord.ui.Button(custom_id="quick"))
        form = discord.ui.Modal(title="Form", custom_id="quick-form")
        parse(press("quick", message_id=322))
        parse(press("quick-form", kind=5))
        early = len(heard)
        state.store_view(quick, 322)
        state.store_view(form)
        await settle()
        check(
            early == 0 and heard == [True, True] and not send.called,
            f"a press that beats discord.py to its own menu or form waits for it and is handled, not called expired ({early}, {heard}, {send.await_count})",
        )

        heard.clear()
        send.reset_mock()
        parse(press(None))
        parse(press(None, kind=5))
        now = list(heard)
        await settle()
        check(
            now == [None, None] and not send.called,
            f"a press that doesn't say which control it is goes straight to discord.py and isn't called expired ({now}, {send.await_count})",
        )

        # A double click on "Turn on": the first click's redraw has swapped the button for "Turn off" by the time the second one arrives.
        send.reset_mock()
        let_go = mock.AsyncMock()
        redrawn = discord.ui.View(timeout=None).add_item(discord.ui.Button(custom_id="a1b2:Menu:turn_off"))
        state.store_view(redrawn, 323)
        with mock.patch.object(discord.InteractionResponse, "defer", let_go):
            parse(press("a1b2:Menu:turn_on", message_id=323))
            await settle()
            quiet = (let_go.await_count, send.await_count)
            parse(press("ffff:Menu:turn_on", message_id=323))
            await settle()
        check(
            quiet == (1, 0) and (let_go.await_count, send.await_count) == (1, 1),
            f"a late click on a button its menu has just swapped is answered without a word, and one on the menu that was there before is still called expired ({quiet}, {let_go.await_count}, {send.await_count})",
        )
    for view in (menu, quick, form, redrawn):
        view.stop()
    await client.close()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)
