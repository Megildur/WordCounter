r"""Checks Errors.py against Botzilla's: the exception text and traceback go to an active administrator of an owner server or to the bot's owner (a slow or failing owner lookup is a no), the "Show traceback" button asks the same and is greyed out when its time is up, and the tree's error handler leaves a command with its own error handler alone.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_errors_parity_check.py
"""

import asyncio
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import Errors  # noqa: E402

FAILS = []
OWNER_GUILD = 555555555555555555


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def press(*, guild_id=1, admin=False, owner=False, lookup=None):
    async def is_owner(user):
        if lookup is not None:
            return await lookup(user)
        return owner

    sent = []

    async def send_message(**kw):
        sent.append(kw)

    return types.SimpleNamespace(
        guild_id=guild_id,
        user=types.SimpleNamespace(id=7, timed_out_until=None, is_timed_out=lambda: False),
        permissions=types.SimpleNamespace(administrator=admin),
        client=types.SimpleNamespace(is_owner=is_owner),
        response=types.SimpleNamespace(send_message=send_message),
        sent=sent,
    )


async def details():
    with mock.patch.object(Errors, "ALLOWED_GUILD_IDS", [OWNER_GUILD]):
        check(
            await Errors.can_see_details(press(guild_id=OWNER_GUILD, admin=True)),
            "an administrator of an owner server sees the details",
        )
        check(await Errors.can_see_details(press(owner=True)), "the bot's owner sees the details in any server")
        check(not await Errors.can_see_details(press(admin=True)), "an administrator of another server doesn't")

        async def slow(user):
            await asyncio.sleep(5)
            return True

        async def broken(user):
            raise RuntimeError("no application info")

        with mock.patch.object(Errors, "OWNER_LOOKUP_SECONDS", 0.05):
            started = asyncio.get_running_loop().time()
            slow_answer = await Errors.can_see_details(press(lookup=slow))
            took = asyncio.get_running_loop().time() - started
        check(not slow_answer and took < 1, f"a slow owner lookup is a no, without holding up the reply ({took:.2f} s)")
        check(not await Errors.can_see_details(press(lookup=broken)), "a failing owner lookup is a no")

        view = Errors.ErrorDisplayView("Title", "Desc", traceback_str="Traceback ...", author_id=7, reference="abc123")
        stranger = press()
        await view._on_show_traceback(stranger)
        check(
            stranger.sent and "can view tracebacks" in str(stranger.sent[0]["view"].children[0].children[0].content),
            "Show traceback refuses someone who may not see it",
        )
        owner = press(owner=True)
        await view._on_show_traceback(owner)
        check(
            owner.sent
            and owner.sent[0].get("ephemeral")
            and "can view tracebacks" not in str(owner.sent[0]["view"].children[0].children[0].content),
            "and shows the owner the traceback, privately",
        )


async def timing_out():
    """The card on a command that has or hasn't answered yet, when nobody uses it until its time is up."""
    for answered in (False, True):
        sent, edited = [], []

        async def show(*, view, ephemeral, wait=False, answered=answered, sent=sent, edited=edited):
            async def edit(*, view):
                edited.append("the card")

            sent.append((view, ephemeral))
            # discord.py returns the message of a follow-up only with `wait`.
            return types.SimpleNamespace(edit=edit) if wait else None

        async def edit_answer(*, view, edited=edited):
            edited.append("the command's answer")

        used = press(owner=True)
        used.guild = used.channel = used.command = None
        used.channel_id, used.data, used.type = 5, {"name": "x"}, Errors.discord.InteractionType.application_command
        used.response = types.SimpleNamespace(is_done=lambda answered=answered: answered, send_message=show)
        used.followup = types.SimpleNamespace(send=show)
        used.edit_original_response = edit_answer
        with mock.patch.object(Errors.log, "error"):
            await Errors.handle_interaction_error(used, RuntimeError("boom"))
        [(card, private)] = sent
        await card.on_timeout()
        [button] = [item for item in card.walk_children() if getattr(item, "label", None) == "Show traceback"]
        when = "after the command answered" if answered else "as the command's answer"
        check(
            private and button.disabled and edited == ["the card" if answered else "the command's answer"],
            f"an error card sent {when} greys out Show traceback, on the card itself ({button.disabled}, {edited})",
        )


async def local_handlers():
    handled = []

    async def handle(interaction, error, context):
        handled.append(context)

    cog = Errors.ErrorHandler.__new__(Errors.ErrorHandler)
    with mock.patch.object(Errors, "handle_interaction_error", handle):
        await cog.tree_on_error(
            types.SimpleNamespace(command=types.SimpleNamespace(_has_any_error_handlers=lambda: True)),
            RuntimeError("x"),
        )
        check(not handled, "a command with its own error handler gets no second reply from the tree's")
        await cog.tree_on_error(
            types.SimpleNamespace(command=types.SimpleNamespace(_has_any_error_handlers=lambda: False)),
            RuntimeError("x"),
        )
        await cog.tree_on_error(types.SimpleNamespace(command=None), RuntimeError("x"))
        check(
            len(handled) == 2,
            f"every other failure, a context menu's or one with no command, is still answered ({handled})",
        )


async def main():
    await details()
    await timing_out()
    await local_handlers()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
