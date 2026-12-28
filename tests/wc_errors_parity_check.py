r"""Checks Errors.py against Botzilla's: the exception text and traceback go to an active administrator of an owner server or to the bot's owner (a slow or failing owner lookup is a no), the "Show traceback" button asks the same and is greyed out when its time is up, an error that belongs to an outage is counted instead of logged, what the person did gets a plain card and one INFO line, no card, traceback or log line holds a secret, and the tree's error handler leaves a command with its own error handler alone.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_errors_parity_check.py
"""

import asyncio
import contextlib
import logging
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402
from asyncmy import errors as mysql_errors  # noqa: E402
from discord.ext import commands  # noqa: E402

import Errors  # noqa: E402
from cogs.utils import resilience  # noqa: E402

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
        used.original_response = mock.AsyncMock(return_value=answer(loading=False, private=True))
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


def reported(*, answered=False, owner=True, original=None, delete=None, send=None):
    """A slash command that failed, as `handle_interaction_error` gets it, with what it was sent in `shown`. `original` is the answer Discord gives back for it, or the error asking raises; `delete` and `send` are errors those raise."""
    shown = []
    used = press(owner=owner)

    async def show(*, view, ephemeral, wait=False):
        if send is not None:
            raise send
        shown.append(view)
        return types.SimpleNamespace(edit=mock.AsyncMock()) if wait else None

    async def original_response():
        if isinstance(original, Exception):
            raise original
        return original or answer(loading=False, private=True)

    used.guild = used.channel = used.command = None
    used.channel_id, used.data, used.type = 5, {"name": "x"}, discord.InteractionType.application_command
    used.response = types.SimpleNamespace(is_done=lambda: answered, send_message=show)
    used.followup = types.SimpleNamespace(send=show)
    used.original_response = original_response
    used.delete_original_response = mock.AsyncMock(side_effect=delete)
    used.shown = shown
    return used


def answer(*, loading, private):
    return types.SimpleNamespace(flags=types.SimpleNamespace(loading=loading, ephemeral=private))


def texts(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def buttons(view):
    return [item.label for item in view.walk_children() if isinstance(item, discord.ui.Button)]


@contextlib.contextmanager
def logged():
    """The lines the bot's log gets from Errors.py, traceback included, with the outage filter on as in main.py and no outage known yet."""
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append((record.levelno, handler.format(record)))
    handler.addFilter(resilience.OutageLogFilter())
    level, Errors.log.propagate = Errors.log.level, False
    Errors.log.setLevel(logging.INFO)
    Errors.log.addHandler(handler)
    try:
        with mock.patch.dict(resilience._trackers, clear=True):
            yield lines
    finally:
        Errors.log.removeHandler(handler)
        Errors.log.setLevel(level)
        Errors.log.propagate = True


def raised(error):
    """The error with a traceback, as one that was raised has."""
    try:
        raise error
    except Exception as caught:
        return caught


def wrapped(error):
    """The error as discord.py hands on what a command raised."""
    command = types.SimpleNamespace(name="x")
    return discord.app_commands.CommandInvokeError(command, raised(error))


async def outages():
    """A database that can't be reached is counted as an outage, not logged as a bug for each command, and the person is told to try again."""
    lost = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")
    with logged() as lines:
        used = reported(owner=False)
        await Errors.handle_interaction_error(used, wrapped(lost))
        down = resilience.tracker("database").offline
        await Errors.ErrorHandler(None).on_command_error(
            types.SimpleNamespace(command="wcquicksync"), commands.CommandInvokeError(raised(lost))
        )
        check(
            not lines and down and resilience.tracker("database").failures == 2,
            f"a lost database in a command and in a prefix command is counted, not logged ({lines}, {down})",
        )
        said = texts(used.shown[0])
        check(
            "### Temporarily unavailable" in said
            and "Try again in a moment" in said
            and "developer can look" not in said,
            f"and the person hears that it is temporary ({said!r})",
        )
    with logged() as lines:
        await Errors.handle_interaction_error(reported(), wrapped(KeyError("a bug")))
        await Errors.ErrorHandler(None).on_command_error(
            types.SimpleNamespace(command="wcquicksync"), commands.CommandInvokeError(raised(KeyError("a bug")))
        )
        check(
            [level for level, _ in lines] == [logging.ERROR] * 2
            and all(line.count("Traceback (most recent call last)") == 1 and "KeyError" in line for _, line in lines),
            f"a bug is still logged, with its traceback once ({[line[:60] for _, line in lines]})",
        )


async def in_public():
    """After a public defer the first follow-up is seen by everyone while the "thinking" message is there, so the exception text only goes out once that is known to be gone."""
    secret = RuntimeError("db host=10.0.0.5")
    thinking = answer(loading=True, private=False)
    down = discord.HTTPException(types.SimpleNamespace(status=503, reason="down"), "down")
    gone = discord.NotFound(types.SimpleNamespace(status=404, reason="gone"), {"code": 10008, "message": "gone"})
    for what, used, open_card in (
        ("whose answer can't be checked", reported(answered=True, original=TimeoutError("slow")), False),
        ("still thinking, which can't be taken away", reported(answered=True, original=thinking, delete=down), False),
        ("still thinking, which is taken away", reported(answered=True, original=thinking), True),
        ("still thinking, which went meanwhile", reported(answered=True, original=thinking, delete=gone), True),
        ("whose answer was deleted", reported(answered=True, original=gone), True),
        ("deferred privately", reported(answered=True, original=answer(loading=True, private=True)), True),
        ("that answered in public", reported(answered=True, original=answer(loading=False, private=False)), True),
        ("not answered yet", reported(), True),
    ):
        used.edit_original_response = mock.AsyncMock(side_effect=down)
        with logged() as lines:
            await Errors.handle_interaction_error(used, wrapped(secret))
        [card] = used.shown
        told = "10.0.0.5" in texts(card)
        check(
            told is open_card
            and buttons(card) == (["Show traceback"] if open_card else [])
            and "10.0.0.5" in lines[0][1],
            f"a command {what} {'shows' if open_card else 'keeps back'} the exception text ({told}, {buttons(card)})",
        )


async def long_errors():
    """A message holds 4,000 characters of text, and a database error can quote a statement of megabytes."""

    def length(view):
        return sum(len(item.content) for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))

    with logged():
        used = reported()
        await Errors.handle_interaction_error(used, wrapped(RuntimeError("x" * 4500)))
    [card] = used.shown
    check(
        length(card) <= 2500 and "Reference:" in texts(card) and buttons(card) == ["Show traceback"],
        f"a long exception text is cut, and the reference and the button stay ({length(card)})",
    )
    refused = discord.HTTPException(types.SimpleNamespace(status=400, reason="bad"), "a `b`\n# c " + "x" * 4500)
    _, said, _ = Errors.format_error_details(wrapped(refused), detailed=True)
    check(
        len(said) < 1600 and said.count("`") == 2 and said.count("\n") == 1,
        f"so is Discord's own, on one line in one code span ({len(said)}, {said[:60]!r})",
    )
    check(
        length(Errors.ErrorDisplayView("Title", "word " * 1000, reference="abc123")) <= 4000,
        "and whatever a card is given fits",
    )


async def tracebacks():
    """What Show traceback sends: nothing secret in it, a code block its text can't end, a file when it is long, and no second error report when Discord doesn't take it."""
    hook = "https://discord.com/api/webhooks/123456789012345678/made-up-token-for-this-check"
    with logged():
        used = reported()
        await Errors.handle_interaction_error(used, wrapped(RuntimeError(f"no answer from {hook}")))
    [card] = used.shown
    check(
        "made-up-token" not in texts(card) + card.traceback_str and "[hidden]" in texts(card),
        "the card and the traceback behind it hide a webhook's token",
    )
    refused = discord.HTTPException(types.SimpleNamespace(status=400, reason="bad"), f"bad address {hook}")
    check(
        "made-up-token" not in "".join(Errors.format_error_details(wrapped(refused), detailed=True)),
        "and so does an answer of Discord's",
    )

    short, long = "before ``` after", "start " + "x" * 5000 + " ``` the end"
    for text in (short, long):
        view = Errors.ErrorDisplayView("Title", "Desc", traceback_str=text, author_id=7)
        owner = press(owner=True)
        await view._on_show_traceback(owner)
        [sent] = owner.sent
        said, file = texts(sent["view"]), sent.get("file")
        check(
            said.count("```") == 2 and said.endswith("\n```"),
            f"backticks in a traceback of {len(text)} characters don't end its code block ({said.count('```')})",
        )
        check(
            (file is None) if text is short else (file.fp.read().decode() == text and "the end" in said),
            "a short one comes without a file, a long one whole in a file with its end shown",
        )
        check(len(said) <= 4000, f"and fits the message ({len(said)})")
    view = Errors.ErrorDisplayView("Title", "Desc", traceback_str="`" * 3400, author_id=7)
    owner = press(owner=True)
    await view._on_show_traceback(owner)
    check(len(texts(owner.sent[0]["view"])) <= 4000, "one of nothing but backticks fits too")

    for who, error in ((press(owner=True), TimeoutError("slow")), (press(), raised(OSError("gone")))):
        who.response.send_message = mock.AsyncMock(side_effect=error)
        with logged():
            try:
                await view._on_show_traceback(who)
                escaped = None
            except Exception as caught:
                escaped = caught
        check(escaped is None, f"a send Discord doesn't take isn't an error of its own ({escaped!r})")


def bad_option(cause=None):
    """An option discord.py couldn't turn into what the command takes: a value that doesn't fit, or `cause` raised while turning it."""
    error = discord.app_commands.TransformerError("Dee", discord.AppCommandOptionType.user, mock.MagicMock())
    error.__cause__ = cause and raised(cause)
    return error


async def told_apart():
    """What the person did, what Discord still shows from an older version, and a bug each get their own log level and card, and the owner is only looked up for a bug."""
    app = discord.app_commands
    for error, says in (
        (app.MissingPermissions(["manage_guild"]), "Manage Guild"),
        (app.BotMissingPermissions(["embed_links"]), "Embed Links"),
        (app.CommandOnCooldown(app.Cooldown(1, 60.0), 42.31), "42.3s"),
        (app.CheckFailure("nope"), "isn't available here"),
        (bad_option(), "option"),
    ):
        used = reported()
        used.client.is_owner = mock.AsyncMock(return_value=True)
        with logged() as lines:
            await Errors.handle_interaction_error(used, error)
        [card] = used.shown
        name = type(error).__name__
        check(
            [level for level, _ in lines] == [logging.INFO] and "\n" not in lines[0][1],
            f"{name} is one INFO line ({lines})",
        )
        check(
            says in texts(card) and "Something went wrong" not in texts(card),
            f"{name} says what is the matter ({texts(card)!r})",
        )
        check(
            "Reference" not in texts(card)
            and "support server" not in texts(card)
            and not buttons(card)
            and card.is_finished()
            and not used.client.is_owner.called,
            f"{name} gets a plain card, without looking up the owner ({buttons(card)})",
        )

    command = types.SimpleNamespace(name="x", qualified_name="x")
    for error in (app.CommandNotFound("x", []), app.CommandSignatureMismatch(command)):
        used = reported()
        used.client.is_owner = mock.AsyncMock(return_value=True)
        with logged() as lines:
            await Errors.handle_interaction_error(used, error)
        [card] = used.shown
        name = type(error).__name__
        check(
            [level for level, _ in lines] == [logging.WARNING] and "\n" not in lines[0][1] and name in lines[0][1],
            f"{name} is one WARNING line ({lines})",
        )
        check(
            "older version" in texts(card)
            and "Reference:" in texts(card)
            and not buttons(card)
            and not used.client.is_owner.called,
            f"{name} says that Discord shows an older version ({texts(card)!r})",
        )

    used = reported()
    with logged() as lines:
        await Errors.handle_interaction_error(used, bad_option(KeyError("a bug")))
    check(
        [level for level, _ in lines] == [logging.ERROR]
        and "KeyError: 'a bug'" in lines[0][1]
        and "KeyError" in texts(used.shown[0]),
        f"an option whose own code broke is a bug, logged as the error it raised ({lines[0][1][-60:]!r})",
    )
    with logged() as lines:
        used = reported(owner=False)
        await Errors.handle_interaction_error(used, bad_option(mysql_errors.OperationalError(2013, "Lost connection")))
        check(
            not lines and resilience.tracker("database").offline and "Temporarily unavailable" in texts(used.shown[0]),
            f"and one that couldn't reach the database is an outage ({lines})",
        )

    late = discord.NotFound(types.SimpleNamespace(status=404, reason="gone"), {"code": 10062, "message": "Unknown"})
    for error in (late, wrapped(late)):
        used = reported()
        used.client.is_owner = mock.AsyncMock(return_value=True)
        with logged() as lines:
            await Errors.handle_interaction_error(used, error)
        check(
            [level for level, _ in lines] == [logging.WARNING]
            and "\n" not in lines[0][1]
            and not used.shown
            and not used.client.is_owner.called,
            f"a press answered too late is one WARNING line and no reply ({lines})",
        )

    used = reported()
    used.response.send_message = mock.AsyncMock(side_effect=discord.InteractionResponded(mock.MagicMock()))
    with logged():
        await Errors.handle_interaction_error(used, wrapped(KeyError("a bug")))
    check(
        len(used.shown) == 1 and buttons(used.shown[0]) == ["Show traceback"],
        f"an answer that went out first is followed by the card ({len(used.shown)})",
    )


async def installed():
    """The cog from load to unload, and what each hook tells the reporter."""
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    before = bot.tree.on_error, discord.ui.View.on_error, discord.ui.Modal.on_error
    told = []

    async def handle(interaction, error, context):
        told.append(context)

    cog = Errors.ErrorHandler(bot)
    await cog.cog_unload()
    with mock.patch.object(Errors, "handle_interaction_error", handle):
        await cog.cog_load()
        try:
            await bot.tree.on_error(types.SimpleNamespace(command=None), RuntimeError("x"))
            await discord.ui.View().on_error("press", RuntimeError("x"), discord.ui.Button(label="Save"))
            await discord.ui.LayoutView().on_error("press", RuntimeError("x"), discord.ui.Button(custom_id="jar"))
            await discord.ui.Modal(title="Bulk edit").on_error("press", RuntimeError("x"))
        finally:
            await cog.cog_unload()
    check(
        told
        == [
            "slash or context command",
            "component 'Save' in View",
            "component 'jar' in LayoutView",
            "modal 'Bulk edit'",
        ],
        f"a loaded cog hears of commands, buttons and forms by name ({told})",
    )
    check(
        (bot.tree.on_error, discord.ui.View.on_error, discord.ui.Modal.on_error) == before,
        "and an unloaded one leaves nothing behind",
    )
    ctx = types.SimpleNamespace(command="wcquicksync")
    with logged() as lines:
        for error in (commands.CommandNotFound("x"), commands.NotOwner("x")):
            await cog.on_command_error(ctx, error)
        check(not lines, f"a text command that isn't one of WordCounter's says nothing ({lines})")
        await cog.on_command_error(ctx, commands.CheckFailure("no"))
        check(
            [level for level, _ in lines] == [logging.INFO] and "\n" not in lines[0][1],
            f"and one a check turned away is one INFO line ({lines})",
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
    await outages()
    await in_public()
    await long_errors()
    await tracebacks()
    await told_apart()
    await installed()
    await local_handlers()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
