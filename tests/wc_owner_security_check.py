"""Checks WordCounter OwnerCommands double-click guard on DataConfirmView and fail-closed setup when ALLOWED_GUILD_IDS is empty."""

import asyncio
import os
import sys
import time
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
import OwnerCommands as OC
from cogs.utils import blacklist, components, stored_data

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def main():
    deletes = []

    async def slow_delete(target_id):
        deletes.append(target_id)
        await asyncio.sleep(0.02)
        return stored_data.Deleted(removed={"server": 1}, cleared={})

    async def slow_defer():
        await asyncio.sleep(0.01)

    fake_db = types.SimpleNamespace(
        delete_by_id=slow_delete,
        forget_activity=lambda tid: None,
        add_to_blacklist=mock.AsyncMock(),
    )
    fake_bot = types.SimpleNamespace(db=fake_db, blacklisted=set(), get_cog=lambda name: None)
    target = OC.Target(222222222222222222, blacklist.USER, "Alice")
    found = stored_data.Found(target.id, [])

    view = OC.DataConfirmView(fake_bot, 111111111111111111, target, found)
    user = types.SimpleNamespace(id=111111111111111111)

    def _make_inter():
        state = {"done": False, "deferred": 0}

        async def _defer():
            await asyncio.sleep(0.01)
            state["done"] = True
            state["deferred"] += 1

        return types.SimpleNamespace(
            user=user,
            extras={},
            response=types.SimpleNamespace(defer=_defer, is_done=lambda: state["done"], edit_message=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            _state_box=state,
        )

    i1 = _make_inter()
    i2 = _make_inter()

    # Someone who left every server shared with the bot has their name kept for an hour once a leaderboard looked it up.
    components._fetched_names[target.id] = (time.monotonic(), "Alice")
    # Simulate two clicks arriving before defer() finishes.
    t1 = asyncio.create_task(view._confirm(i1))
    t2 = asyncio.create_task(view._confirm(i2))
    await asyncio.gather(t1, t2)
    check(
        len(deletes) == 1 and view.is_finished(),
        f"DataConfirmView._confirm executes delete once on double-click ({len(deletes)})",
    )
    check(
        target.id not in components._fetched_names, "deleting someone's data drops the name kept for the leaderboards"
    )
    check(
        i2.response.is_done(),
        "DataConfirmView._confirm acknowledges duplicate click instead of leaving interaction failed",
    )

    # Cancel after confirm does nothing destructive, and still acknowledges the interaction cleanly.
    i3 = _make_inter()
    await view._cancel(i3)
    check(i3.response.edit_message.call_count == 0, "DataConfirmView._cancel ignored after _confirm claimed")
    check(
        i3.response.is_done(),
        "DataConfirmView._cancel acknowledges duplicate click instead of leaving interaction failed",
    )

    # setup() refuses to register OwnerCog globally when ALLOWED_GUILD_IDS is empty.
    added = []
    bot_empty = types.SimpleNamespace(add_cog=mock.AsyncMock(side_effect=lambda *a, **kw: added.append((a, kw))))
    with mock.patch.object(OC, "ALLOWED_GUILD_IDS", []):
        await OC.setup(bot_empty)
    check(len(added) == 0, "setup() skips registering OwnerCog when ALLOWED_GUILD_IDS is empty")

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
