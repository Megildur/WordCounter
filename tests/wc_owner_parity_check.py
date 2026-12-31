r"""Checks /owner and /ad against Botzilla's: sync, sync_clear, ext and cogs answer privately; a Guild sync adds up every allowed server's commands, one that fails leaves the others to be synced, and a failed sync shows no raw error; only one of the four runs at a time; cogs leaves a running website alone and reloads OwnerCommands last; the cogs are listed from OwnerCommands.py's own folder in a worker thread, cached for autocomplete; export_data is private unless `public`; the blacklist pages stay under Discord's text limit; and /ad is the same for everyone, the bot owner included: in a server WordCounter is in, a post WordCounter makes in the channel itself, only for a member who could post the card there (not timed out, with Send Messages or Send Messages in Threads and Attach Files) and only where WordCounter can, with a private confirmation and private errors; in a DM or a user-install-only server the user's own reply; once a minute per channel, where a refused or failed try doesn't count.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_owner_parity_check.py
"""

import asyncio
import contextlib
import datetime
import inspect
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402

import OwnerCommands as OC  # noqa: E402
from cogs import help as H  # noqa: E402
from cogs.utils import blacklist, config  # noqa: E402

FAILS = []
GUILD = 555555555555555555
START = discord.utils.utcnow()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def texts(view):
    return " ".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


class Interaction:
    """A press that records how it was answered: defers, follow-ups and edits, each with whether it was private."""

    def __init__(
        self,
        user_id=1,
        guild=True,
        channel=None,
        attach=True,
        send=True,
        thread_send=True,
        view_channel=True,
        member=None,
        timed_out=False,
        at=0.0,
    ):
        self.user = mock.MagicMock(spec=discord.Member, id=user_id, is_timed_out=lambda: timed_out)
        self.guild = types.SimpleNamespace(id=GUILD, name="Lab") if guild else None
        self.guild_id = GUILD if guild else None
        self.channel = channel
        self.channel_id = getattr(channel, "id", 7)
        self.permissions = member if member is not None else types.SimpleNamespace(administrator=True)
        self.app_permissions = types.SimpleNamespace(
            attach_files=attach, send_messages=send, send_messages_in_threads=thread_send, view_channel=view_channel
        )
        self.deferred, self.sent, self.edits, self.messages, self.deleted = [], [], [], [], 0
        self.response = types.SimpleNamespace(
            defer=self._defer, send_message=self._send_message, is_done=lambda: bool(self.deferred or self.messages)
        )
        self.followup = types.SimpleNamespace(send=self._followup)
        # When Discord made the interaction, `at` seconds after START: what the /ad cooldown is timed by.
        self.created_at = START + datetime.timedelta(seconds=at)
        self.cooldown = None

    async def _defer(self, ephemeral=False, **kw):
        self.deferred.append(ephemeral)

    async def _send_message(self, **kw):
        self.messages.append(kw)

    async def _followup(self, **kw):
        self.sent.append(kw)

    async def edit_original_response(self, **kw):
        self.edits.append(kw)

    async def delete_original_response(self):
        self.deleted += 1


@contextlib.contextmanager
def guilds(*ids):
    with (
        mock.patch.object(config, "ALLOWED_GUILD_IDS", list(ids)),
        mock.patch.multiple(OC, ALLOWED_GUILD_IDS=list(ids), ALLOWED_GUILDS=[discord.Object(id=i) for i in ids]),
    ):
        yield


class Tree:
    def __init__(self, fail=None):
        self.fail = fail

    async def sync(self, guild=None):
        if self.fail:
            raise self.fail
        names = ["owner", "settings"] if guild is not None else ["help", "ad", "stats"]
        return [types.SimpleNamespace(name=n) for n in names]

    def get_commands(self, guild=None):
        return []

    def clear_commands(self, guild=None):
        pass


def bot(tree=None, **extra):
    return types.SimpleNamespace(tree=tree or Tree(), extensions={"cogs.help": None}, db=None, **extra)


async def owner_commands_are_private():
    with guilds(GUILD, GUILD + 1):
        cog = OC.OwnerCog(bot())
        sync = Interaction()
        await OC.OwnerCog.sync.callback(cog, sync, "Guild")
        result = texts(sync.edits[-1]["view"])
        check(
            sync.deferred == [True] and all(kw.get("ephemeral") for kw in sync.sent),
            f"/owner sync answers privately ({sync.deferred})",
        )
        check(
            "Synced **4** command(s) to 2 allowed server(s)" in result and "`owner`" in result,
            f"a Guild sync adds up every allowed server's commands ({result[:80]})",
        )

        error = discord.HTTPException(
            types.SimpleNamespace(status=400, reason="Bad"),
            {"message": "secret token abc in a raw error", "code": 50035},
        )
        failed = Interaction()
        await OC.OwnerCog.sync.callback(OC.OwnerCog(bot(Tree(fail=error))), failed, "Global")
        shown = texts(failed.edits[-1]["view"])
        check(
            "Sync failed" in shown and "HTTP 400" in shown and "secret token" not in shown,
            f"a failed sync names the status, not Discord's raw error text ({shown[:90]})",
        )

        clear = Interaction()
        await OC.OwnerCog.sync_clear.callback(cog, clear, "Global")
        check(
            clear.deferred == [True] and all(kw.get("ephemeral") for kw in clear.sent),
            "/owner sync_clear answers privately",
        )

        loaded = []

        async def reload_extension(name):
            loaded.append(name)

        cog.bot.reload_extension = cog.bot.load_extension = cog.bot.unload_extension = reload_extension
        ext = Interaction()
        await OC.OwnerCog.ext.callback(cog, ext, "reload", "cogs.help")
        check(
            ext.deferred == [True] and ext.sent[-1].get("ephemeral") and loaded == ["cogs.help"],
            "/owner ext answers privately",
        )
        for variant in ("OwnerCommands", "ownercommands", " OwnerCommands "):
            refused = Interaction()
            await OC.OwnerCog.ext.callback(cog, refused, "unload", variant)
            check(
                refused.sent[-1].get("ephemeral") and "Use `reload` instead" in texts(refused.sent[-1]["view"]),
                f"unloading {variant!r} is refused, privately",
            )
        everything = Interaction()
        await OC.OwnerCog.cogs.callback(cog, everything)
        check(everything.deferred == [True] and everything.sent[-1].get("ephemeral"), "/owner cogs answers privately")


def http_error(status):
    return discord.HTTPException(types.SimpleNamespace(status=status, reason="Bad"), "secret raw text")


class ServerTree(Tree):
    """A tree where syncing some servers fails: `failing` maps a server id to its error."""

    def __init__(self, failing):
        super().__init__()
        self.failing, self.asked = failing, []

    async def sync(self, guild=None):
        self.asked.append(guild.id if guild is not None else None)
        if error := self.failing.get(self.asked[-1]):
            raise error
        return await super().sync(guild)


async def one_server_failing_leaves_the_others():
    named = {"get_guild": lambda guild_id: types.SimpleNamespace(id=guild_id, name=f"Server {guild_id - GUILD}")}
    with guilds(GUILD, GUILD + 1, GUILD + 2):
        for error in (http_error(500), TimeoutError(), ConnectionResetError()):
            tree = ServerTree({GUILD + 1: error})
            press = Interaction()
            raised = None
            try:
                await OC.OwnerCog.sync.callback(OC.OwnerCog(bot(tree, **named)), press, "Guild")
            except Exception as caught:
                raised = caught
            shown = texts(press.edits[-1]["view"]) if press.edits else ""
            check(
                raised is None and tree.asked == [GUILD, GUILD + 1, GUILD + 2],
                f"a server that fails with {type(error).__name__} doesn't stop the servers after it ({tree.asked}, {raised!r})",
            )
            check(
                "Some servers failed" in shown
                and "**4** command(s) to 2 of 3 allowed servers" in shown
                and "Server 1" in shown
                and "Server 2" not in shown
                and "secret" not in shown,
                f"the card says how many servers were synced and which one failed ({shown[:160]})",
            )

        for kind in ("Global", "Guild"):
            tree = ServerTree(dict.fromkeys((None, GUILD, GUILD + 1, GUILD + 2), TimeoutError()))
            press = Interaction()
            with contextlib.suppress(TimeoutError):
                await OC.OwnerCog.sync.callback(OC.OwnerCog(bot(tree, **named)), press, kind)
            shown = texts(press.edits[-1]["view"]) if press.edits else ""
            check(
                "Sync failed" in shown and "couldn't be reached" in shown,
                f"a {kind} sync that never reaches Discord is answered, not left at 'Syncing' ({shown[:90]})",
            )

        press = Interaction()
        press.edit_original_response = mock.AsyncMock(side_effect=http_error(404))
        raised = None
        try:
            await OC.OwnerCog.sync.callback(OC.OwnerCog(bot(**named)), press, "Global")
        except Exception as caught:
            raised = caught
        check(raised is None, f"a sync whose card can't be updated any more is not reported as an error ({raised!r})")


class Extensions:
    """A bot's extensions: what was reloaded and loaded, in order. `failing` maps a name to the error its reload raises, and `gate`, when given, holds every reload until it is set."""

    def __init__(self, loaded, failing=None, gate=None):
        self.extensions = dict.fromkeys(loaded)
        self.failing, self.gate = failing or {}, gate
        self.done, self.started = [], asyncio.Event()
        self.tree = Tree()

    async def _change(self, name):
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if error := self.failing.get(name):
            raise error
        self.done.append(name)

    reload_extension = load_extension = unload_extension = _change


@contextlib.contextmanager
def logged():
    """The log records OwnerCommands makes inside the block."""
    records = []
    handler = OC.logging.Handler()
    handler.emit = records.append
    OC.log.addHandler(handler)
    try:
        yield records
    finally:
        OC.log.removeHandler(handler)


async def reloading_everything():
    commands = OC.commands
    with guilds(GUILD):
        every = Extensions([*OC.CORE_EXTENSIONS, "cogs.help"])
        press = Interaction()
        await OC.OwnerCog.cogs.callback(OC.OwnerCog(every), press)
        shown = texts(press.sent[-1]["view"])
        check("web" not in every.done, f"/owner cogs leaves the running website alone ({len(every.done)} reloaded)")
        check("/owner ext" in shown and "`web`" in shown, f"and says how to reload it ({shown[-160:]})")
        check(
            every.done[-1:] == ["OwnerCommands"] and every.done.count("OwnerCommands") == 1,
            f"/owner cogs reloads its own module last ({every.done[-2:]})",
        )

        stopped = Extensions(["cogs.help"])
        await OC.OwnerCog.cogs.callback(OC.OwnerCog(stopped), Interaction())
        check("web" in stopped.done, "/owner cogs loads the website when it isn't loaded")

        cause = RuntimeError("the cause")
        broken = {"cogs.help": commands.ExtensionFailed("cogs.help", cause)}
        for command, args in ((OC.OwnerCog.cogs, ()), (OC.OwnerCog.ext, ("reload", "cogs.help"))):
            press = Interaction()
            with logged() as records:
                await command.callback(OC.OwnerCog(Extensions(["cogs.help"], broken)), press, *args)
            check(
                any(record.exc_info and record.exc_info[1] is cause for record in records),
                f"/owner {command.name} logs a failing extension's own traceback",
            )

        press = Interaction()
        raised = None
        no_setup = Extensions(["cogs.help"], {"cogs.help": commands.NoEntryPointError("cogs.help")})
        try:
            await OC.OwnerCog.ext.callback(OC.OwnerCog(no_setup), press, "reload", "cogs.help")
        except commands.ExtensionError as caught:
            raised = caught
        shown = texts(press.sent[-1]["view"]) if press.sent else ""
        check(raised is None and "`setup`" in shown, f"an extension without a setup function is answered ({raised!r})")

        # The name is typed by hand, so any module of the bot or of Python can be asked for: only an extension may run.
        for name in ("os", "cogs.utils.mysql", "..\\main", "cogs.no_such_cog"):
            press, asked = Interaction(), Extensions(["cogs.help"])
            await OC.OwnerCog.ext.callback(OC.OwnerCog(asked), press, "load", name)
            shown = texts(press.sent[-1]["view"]) if press.sent else ""
            check(
                not asked.done and "No extension is named" in shown,
                f"/owner ext loads nothing for {name!r}, which is no extension ({asked.done}, {shown[:120]!r})",
            )


async def one_change_at_a_time():
    every_command = {
        "sync": (OC.OwnerCog.sync, ("Guild",)),
        "sync_clear": (OC.OwnerCog.sync_clear, ("Guild",)),
        "ext": (OC.OwnerCog.ext, ("reload", "cogs.help")),
        "cogs": (OC.OwnerCog.cogs, ()),
    }
    with guilds(GUILD):
        gate = asyncio.Event()
        extensions = Extensions(["cogs.help"], gate=gate)
        extensions.tree = ServerTree({})
        extensions.tree.clear_commands = mock.Mock()
        cog = OC.OwnerCog(extensions)
        first = Interaction()
        running = asyncio.create_task(OC.OwnerCog.ext.callback(cog, first, "reload", "cogs.help"))
        await asyncio.wait_for(extensions.started.wait(), 10)
        presses, waiting = {}, []
        for name, (command, args) in every_command.items():
            presses[name] = Interaction()
            waiting.append(asyncio.create_task(command.callback(cog, presses[name], *args)))
        # Those that are turned away end by themselves. One that runs beside the first is held at the gate and is still pending here.
        _, held = await asyncio.wait(waiting, timeout=2)
        for name, press in presses.items():
            shown = texts(press.sent[-1]["view"]) if press.sent else ""
            check(
                "still running" in shown and press.sent[-1].get("ephemeral") is True,
                f"/owner {name} during a reload is told that one is still running ({shown[:80]})",
            )
        check(
            not held and not extensions.tree.asked and not extensions.tree.clear_commands.called,
            f"and changes nothing ({len(held)} ran beside it, synced {extensions.tree.asked})",
        )
        gate.set()
        await asyncio.wait_for(asyncio.gather(running, *waiting), 10)
        again = Interaction()
        await OC.OwnerCog.sync.callback(cog, again, "Guild")
        check(
            "Commands synced" in texts(again.edits[-1]["view"]) if again.edits else False,
            "once it has ended the next one runs",
        )

        failing = OC.OwnerCog(Extensions(["cogs.help"], {"cogs.help": ValueError("unexpected")}))
        with contextlib.suppress(ValueError):
            await OC.OwnerCog.ext.callback(failing, Interaction(), "reload", "cogs.help")
        after = Interaction()
        await OC.OwnerCog.sync.callback(failing, after, "Guild")
        check(bool(after.edits), "a change that ended in an error doesn't block the next one")


async def clearing_says_what_brings_them_back():
    with guilds(GUILD):
        here, everywhere = Interaction(), Interaction()
        await OC.OwnerCog.sync_clear.callback(OC.OwnerCog(bot()), here, "Guild")
        await OC.OwnerCog.sync_clear.callback(OC.OwnerCog(bot()), everywhere, "Global")
    shown = texts(here.sent[-1]["view"])
    check(
        "`/owner` no longer works here" in shown and "restart the bot" in shown and "another allowed server" in shown,
        f"clearing this server says that /owner itself is gone here and how to get it back ({shown[-260:]})",
    )
    shown = texts(everywhere.sent[-1]["view"])
    check(
        "including `/owner`" not in shown and "/owner cogs" in shown,
        f"clearing the global commands doesn't claim that /owner went with them ({shown[-260:]})",
    )


async def extensions_listed_off_the_loop():
    OC._extension_cache = (0.0, [])
    threads = []
    real = asyncio.to_thread

    async def counted(fn, *a, **kw):
        threads.append(fn.__name__)
        return await real(fn, *a, **kw)

    with guilds(GUILD), mock.patch.object(OC.asyncio, "to_thread", counted):
        cog = OC.OwnerCog(bot())
        first = await cog.all_extensions()
        again = await OC.OwnerCog.ext_autocomplete(cog, Interaction(), "help")
        fresh = await cog.all_extensions(fresh=True)
    on_disk = sorted(f"cogs.{name[:-3]}" for name in os.listdir(OC.COGS_DIR) if name.endswith(".py"))
    check(
        OC.COGS_DIR == OC.Path(OC.__file__).resolve().parent / "cogs" and set(on_disk) <= set(first),
        "the cogs are found from OwnerCommands.py's own folder, whatever the working directory",
    )
    check(
        threads == ["_cog_files", "_cog_files"],
        f"the folder is read in a worker thread, once for the first list and again only when asked fresh ({threads})",
    )
    check([c.value for c in again] == ["cogs.help"] and fresh == first, "autocomplete reuses the cached listing")
    with mock.patch.object(
        OC, "_extension_cache", (OC.time.monotonic() - OC.EXTENSION_CACHE_SECONDS - 1, ["cogs.stale"])
    ):
        check(
            "cogs.stale" not in await OC.cog_extensions(), "a listing older than EXTENSION_CACHE_SECONDS is read again"
        )


async def export_is_private_by_default():
    target = OC.Target(222222222222222222, blacklist.USER, "Alice")
    for public in (False, True):
        with guilds(GUILD):
            cog = OC.OwnerCog(bot())
            cog._target = mock.AsyncMock(return_value=(target, ""))
            cog.bot.db = types.SimpleNamespace(
                find_by_id=mock.AsyncMock(return_value=types.SimpleNamespace(empty=True))
            )
            press = Interaction(attach=public)
            await OC.OwnerCog.export_data.callback(cog, press, "User", "222222222222222222", public)
        check(
            press.deferred == [not public] and press.sent[-1].get("ephemeral") == (not public),
            f"export_data with public={public} is {'public' if public else 'private'} ({press.deferred}, {press.sent[-1].get('ephemeral')})",
        )
    with guilds(GUILD):
        cog = OC.OwnerCog(bot())
        press = Interaction(attach=False)
        await OC.OwnerCog.export_data.callback(cog, press, "User", "222222222222222222", True)
    check(
        press.messages and press.messages[0].get("ephemeral") and not press.deferred,
        "a public export without Attach Files is refused privately before anything else",
    )


async def blacklist_pages_fit():
    entries = [
        types.SimpleNamespace(
            kind=blacklist.USER, target_id=100000000000000000 + n, added_at=1_700_000_000, reason="r" * 500
        )
        for n in range(10)
    ]
    pages = []

    class Paginator:
        def __init__(self, built, author_id):
            pages.extend(built)

        async def start(self, interaction, ephemeral=False):
            pass

    with guilds(GUILD), mock.patch.object(OC, "ButtonPaginator", Paginator):
        cog = OC.OwnerCog(bot(get_guild=lambda _: None, get_user=lambda _: None))
        cog.bot.db = types.SimpleNamespace(blacklist_entries=mock.AsyncMock(return_value=entries))
        await cog._blacklist_list(Interaction())
    sizes = [len(texts(page)) for page in pages]
    check(
        len(pages) >= 2 and max(sizes) <= 4000,
        f"ten bans with 500-character reasons are split so every page fits Discord's 4,000 characters ({sizes})",
    )
    check(sum(texts(page).count("since <t:") for page in pages) == 10, "and every ban is still listed")
    lines = ["x" * 5000, "short"]
    check(
        OC.blacklist_pages(lines) == [["x" * 5000], ["short"]], "one line longer than the budget gets a page of its own"
    )


async def ad_posts_standalone():
    def texts_of(kw):
        return texts(kw["view"]) if kw.get("view") is not None else ""

    class Channel(discord.TextChannel):
        def __init__(self, cid=9, fail=None):
            self.id, self.fail, self.posted = cid, fail, []

        async def send(self, **kw):
            if self.fail:
                raise self.fail
            self.posted.append(kw)

    class Thread(discord.Thread):
        def __init__(self, cid=10):
            self.id, self.posted = cid, []

        async def send(self, **kw):
            self.posted.append(kw)

    looked_up = []

    async def is_owner(user):
        looked_up.append(user.id)
        raise RuntimeError("application_info failed")

    def bot(in_guild=True):
        return types.SimpleNamespace(
            owner_ids={1},
            owner_id=1,
            is_owner=is_owner,
            user=types.SimpleNamespace(id=99),
            get_guild=lambda gid: object() if in_guild and gid else None,
        )

    can_post = discord.Permissions(view_channel=True, send_messages=True, attach_files=True)

    async def run(press, owner_bot=None, keep_turns=False):
        # The command's checks, then its callback, as discord.py runs them; every channel's turn is free first unless `keep_turns`.
        if not keep_turns:
            H.AD_COOLDOWNS._cache.clear()
            H.AD_POSTS.clear()
        try:
            for predicate in H.HelpCog.ad_command.checks:
                await predicate(press)
            await H.HelpCog.ad_command.callback(H.HelpCog(owner_bot or bot()), press)
        except discord.app_commands.CommandOnCooldown as error:
            press.cooldown = error
        return press

    def posted_standalone(press, channel):
        post = channel.posted[0] if channel.posted else {}
        ack = press.sent[0] if press.sent else {}
        return (
            len(channel.posted) == 1
            and post.get("file") is not None
            and post.get("allowed_mentions") is H.NO_PINGS
            and not press.messages
            and press.deferred == [True]
            and len(press.sent) == 1
            and ack.get("ephemeral") is True
            and "Ad posted" in texts_of(ack)
            and f"<#{channel.id}>" in texts_of(ack)
        )

    def refused(press, channel, words):
        reply = (press.messages or press.sent or [{}])[0]
        return (
            not channel.posted and reply.get("ephemeral") is True and "file" not in reply and words in texts_of(reply)
        )

    with mock.patch.object(H, "AdvertisementView", lambda bot: discord.ui.LayoutView()):
        channel = Channel(11)
        press = await run(Interaction(user_id=2, channel=channel, member=can_post))
        check(
            posted_standalone(press, channel),
            "a regular member's /ad is posted in the channel by WordCounter itself (no 'used /ad' reply), pinging nobody, and confirmed only to them",
        )
        channel = Channel(12)
        press = await run(Interaction(user_id=1, channel=channel, member=can_post))
        check(posted_standalone(press, channel), "the owner's /ad is posted exactly the same way: no owner branch")
        channel = Channel(13)
        press = await run(Interaction(user_id=3, channel=channel, member=discord.Permissions(administrator=True)))
        check(posted_standalone(press, channel), "an administrator can post it without the separate permission bits")

        channel = Channel(14)
        press = await run(
            Interaction(user_id=2, channel=channel, member=discord.Permissions(view_channel=True, attach_files=True))
        )
        check(
            refused(press, channel, "You need **Send Messages**"),
            "a member without Send Messages (a read-only channel) is refused privately and nothing is posted",
        )
        channel = Channel(15)
        press = await run(
            Interaction(user_id=2, channel=channel, member=discord.Permissions(view_channel=True, send_messages=True))
        )
        check(
            refused(press, channel, "You need **Attach Files**"),
            "a member who can't attach files there can't have WordCounter post the poster for them",
        )
        channel = Channel(16)
        press = await run(Interaction(user_id=2, channel=channel, member=can_post, timed_out=True))
        check(refused(press, channel, "timed out"), "a timed-out member is refused privately")
        thread = Thread(17)
        press = await run(
            Interaction(
                user_id=2,
                channel=thread,
                member=discord.Permissions(view_channel=True, send_messages=True, attach_files=True),
            )
        )
        check(
            refused(press, thread, "You need **Send Messages in Threads**"),
            "in a thread the member needs Send Messages in Threads, not Send Messages",
        )
        thread = Thread(18)
        press = await run(
            Interaction(
                user_id=2,
                channel=thread,
                member=discord.Permissions(view_channel=True, send_messages_in_threads=True, attach_files=True),
            )
        )
        check(
            posted_standalone(press, thread), "in a thread a member with Send Messages in Threads gets it posted there"
        )

        channel = Channel(19)
        press = await run(Interaction(user_id=2, channel=channel, member=can_post, view_channel=False))
        check(
            refused(press, channel, "WordCounter needs **View Channel**"),
            "without View Channel for WordCounter it is refused privately",
        )
        channel = Channel(20)
        press = await run(Interaction(user_id=2, channel=channel, member=can_post, send=False))
        check(
            refused(press, channel, "WordCounter needs **Send Messages**"),
            "without Send Messages for WordCounter it is refused privately",
        )
        thread = Thread(21)
        press = await run(
            Interaction(
                user_id=2,
                channel=thread,
                member=discord.Permissions(send_messages_in_threads=True, attach_files=True),
                thread_send=False,
            )
        )
        check(
            refused(press, thread, "WordCounter needs **Send Messages in Threads**"),
            "in a thread without Send Messages in Threads for WordCounter it is refused privately",
        )
        channel = Channel(22)
        press = await run(Interaction(user_id=2, channel=channel, member=can_post, attach=False))
        check(
            refused(press, channel, "Attach Files") and not press.deferred,
            "without Attach Files for WordCounter it is refused privately before anything is deferred",
        )
        channel = Channel(
            23, fail=discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        )
        press = await run(Interaction(user_id=2, channel=channel, member=can_post))
        check(
            refused(press, channel, "doesn't have permission") and press.deferred == [True],
            "a Forbidden from Discord ends in a private error, not a public one",
        )
        channel = Channel(
            24, fail=discord.HTTPException(types.SimpleNamespace(status=500, reason="Server Error"), "boom")
        )
        press = await run(Interaction(user_id=2, channel=channel, member=can_post))
        check(refused(press, channel, "didn't take the post"), "any other Discord error ends in a private error")

        for label, owner_bot, press in (
            ("a DM", bot(), Interaction(user_id=2, guild=False, channel=None)),
            (
                "a server that only has the user-installed WordCounter",
                bot(in_guild=False),
                Interaction(user_id=2, channel=Channel(25), member=discord.Permissions.none()),
            ),
        ):
            await run(press, owner_bot)
            reply = press.messages[0] if press.messages else {}
            check(
                len(press.messages) == 1
                and not press.deferred
                and not press.sent
                and not reply.get("ephemeral")
                and reply.get("file") is not None
                and reply.get("allowed_mentions") is H.NO_PINGS,
                f"in {label}, where WordCounter can't post on its own, the card is the user's own public reply",
            )
        press = await run(Interaction(user_id=2, guild=False, channel=None, attach=False))
        check(
            press.messages and press.messages[0].get("ephemeral") and "file" not in press.messages[0],
            "in a DM without Attach Files it is refused privately",
        )

    # One post a minute per channel, whoever asks, taken only once every check has passed and given back when the card doesn't go out; the tree's error handler answers it.
    check(
        not H.HelpCog.ad_command.checks,
        "/ad has no cooldown decorator, which would take the channel's minute before the permission checks run",
    )
    with mock.patch.object(H, "AdvertisementView", lambda bot: discord.ui.LayoutView()):

        def ok(press, channel):
            return posted_standalone(press, channel) and press.cooldown is None

        for label, kw in (
            ("a timed-out member", {"member": can_post, "timed_out": True}),
            ("a member without Send Messages", {"member": discord.Permissions(view_channel=True, attach_files=True)}),
            ("a member without Attach Files", {"member": discord.Permissions(view_channel=True, send_messages=True)}),
            ("a channel where WordCounter can't see", {"member": can_post, "view_channel": False}),
            ("a channel where WordCounter can't attach", {"member": can_post, "attach": False}),
        ):
            refused_try = await run(Interaction(user_id=2, channel=Channel(30), **kw))
            channel = Channel(30)
            after = await run(Interaction(user_id=3, channel=channel, member=can_post, at=1), keep_turns=True)
            check(
                refused_try.cooldown is None and ok(after, channel),
                f"a refused /ad from {label} doesn't use the channel's minute: a member who may post gets it posted right after",
            )
        for label, error in (
            ("Forbidden", discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")),
            ("server error", discord.HTTPException(types.SimpleNamespace(status=500, reason="Server Error"), "boom")),
        ):
            failed = await run(Interaction(user_id=2, channel=Channel(31, fail=error), member=can_post))
            channel = Channel(31)
            after = await run(Interaction(user_id=2, channel=channel, member=can_post, at=1), keep_turns=True)
            check(
                failed.cooldown is None and ok(after, channel),
                f"a post Discord refused ({label}) gives the channel's turn back, so a retry isn't locked out for a minute",
            )

        channel = Channel(32)
        first = await run(Interaction(user_id=2, channel=channel, member=can_post))
        again_channel = Channel(32)
        again = await run(Interaction(user_id=1, channel=again_channel, member=can_post, at=5), keep_turns=True)
        check(
            ok(first, channel)
            and isinstance(again.cooldown, discord.app_commands.CommandOnCooldown)
            and not again_channel.posted
            and not again.response.is_done(),
            "two posts in the same channel within a minute: the second is on cooldown, whoever runs it, and the command posts and answers nothing itself",
        )
        check(
            H.AD_COOLDOWN == 60
            and isinstance(again.cooldown, discord.app_commands.CommandOnCooldown)
            and 50 < again.cooldown.retry_after <= 60,
            f"the cooldown is {H.AD_COOLDOWN} seconds, counted from the post ({getattr(again.cooldown, 'retry_after', None)})",
        )
        other_channel, later_channel = Channel(33), Channel(32)
        other = await run(Interaction(user_id=2, channel=other_channel, member=can_post, at=6), keep_turns=True)
        later = await run(
            Interaction(user_id=2, channel=later_channel, member=can_post, at=H.AD_COOLDOWN + 1), keep_turns=True
        )
        check(
            ok(other, other_channel) and ok(later, later_channel),
            "another channel is not held up, and the channel is free again after a minute",
        )
        last_channel = Channel(37)
        last = await run(
            Interaction(user_id=2, channel=last_channel, member=can_post, at=10 * H.AD_COOLDOWN), keep_turns=True
        )
        check(
            ok(last, last_channel) and list(H.AD_COOLDOWNS._cache) == [37],
            f"channels whose minute is over are dropped, so the map only holds the last minute's ({list(H.AD_COOLDOWNS._cache)})",
        )

        shared = Channel(34)
        H.AD_COOLDOWNS._cache.clear()
        presses = await asyncio.gather(
            *(run(Interaction(user_id=2, channel=shared, member=can_post), keep_turns=True) for _ in range(2))
        )
        check(
            len(shared.posted) == 1 and sum(p.cooldown is not None for p in presses) == 1,
            "two /ad at the same moment in one channel post once: only one of them gets the channel's turn",
        )

        # A try still in flight after its minute is over (Discord making it wait) fails after a later post has taken the turn: giving its own turn back must not free that post's minute.
        H.AD_COOLDOWNS._cache.clear()

        def press(at):
            # A person each, so only the channel's turn is counted here.
            return types.SimpleNamespace(
                channel_id=38,
                user=types.SimpleNamespace(id=1000 + at),
                created_at=START + datetime.timedelta(seconds=at),
            )

        def taken(at):
            try:
                return H.take_ad_turn(press(at))
            except discord.app_commands.CommandOnCooldown:
                return None

        slow = taken(0)
        mid, later = taken(30), taken(61)
        slow.give_back()
        check(
            slow is not None and mid is None and later is not None and taken(62) is None,
            "a try that fails after its minute is over doesn't give back the turn a later post took, so that post's minute stands",
        )
        later.give_back()
        check(taken(63) is not None, "while a turn that failed within its own minute is given back")

        dm_first = await run(Interaction(user_id=2, guild=False, channel=None))
        dm_again = await run(Interaction(user_id=2, guild=False, channel=None, at=5), keep_turns=True)
        check(
            dm_first.cooldown is None
            and len(dm_first.messages) == 1
            and isinstance(dm_again.cooldown, discord.app_commands.CommandOnCooldown)
            and not dm_again.messages,
            "in a DM the minute counts too",
        )

        class Refused(Interaction):
            async def _send_message(self, **kw):
                raise discord.HTTPException(types.SimpleNamespace(status=500, reason="Server Error"), "boom")

        try:
            await run(Refused(user_id=2, guild=False, channel=None))
            raised = False
        except discord.HTTPException:
            raised = True
        dm_after = await run(Interaction(user_id=2, guild=False, channel=None, at=1), keep_turns=True)
        check(
            raised and dm_after.cooldown is None and len(dm_after.messages) == 1,
            "a DM reply Discord refused gives the turn back too, and the error still reaches the error handler",
        )

    import Errors

    title, description, _ = Errors.format_error_details(again.cooldown)
    check(
        title == "Slow down" and "Try again in" in description,
        "the error handler answers the cooldown with a plain Slow down notice",
    )

    check(not looked_up, f"/ad never asks who the bot owner is ({looked_up})")
    source = inspect.getsource(H.HelpCog.ad_command.callback)
    check("is_owner" not in source and "owner_id" not in source, "the /ad handler has no owner branch")
    check(
        H.HelpCog.ad_command.name == "ad" and H.HelpCog.ad_command.extras["details"] == H.AD_DETAILS,
        "the command is named /ad and its details are the AD_DETAILS text",
    )


async def help_without_attach_files():
    """/help without Attach Files: a private one is tried and sent with its banner, one Discord refuses (403) gets the Attach Files explanation privately, and a public one is turned away before anything is sent."""

    class Press(Interaction):
        def __init__(self, refuse=False, **kw):
            super().__init__(**kw)
            self.refuse = refuse

        async def _send_message(self, **kw):
            if self.refuse and kw.get("file") is not None:
                raise discord.Forbidden(
                    types.SimpleNamespace(status=403, reason="Forbidden"),
                    {"code": 50013, "message": "Missing Permissions"},
                )
            self.messages.append(kw)

        async def original_response(self):
            return None

    cog = H.HelpCog(
        types.SimpleNamespace(user=types.SimpleNamespace(id=99), application_id=99, get_guild=lambda guild_id: None)
    )
    # The paginator sends to anything that is a discord.Interaction, so the stand-in press counts as one here.
    stand_in = mock.patch.object(discord, "Interaction", (discord.Interaction, Press))
    stand_in.start()
    sent = Press(attach=False)
    await H.HelpCog.help_command.callback(cog, sent, ephemeral=True)
    first = sent.messages[0] if sent.messages else {}
    check(
        len(sent.messages) == 1 and first.get("ephemeral") is True and first.get("file") is not None,
        f"a private /help without Attach Files is sent with its banner ({[sorted(m) for m in sent.messages]})",
    )

    refused = Press(refuse=True, attach=False)
    await H.HelpCog.help_command.callback(cog, refused, ephemeral=True)
    reply = refused.messages[0] if refused.messages else {}
    check(
        len(refused.messages) == 1
        and reply.get("ephemeral") is True
        and reply.get("file") is None
        and "Attach Files" in texts(reply["view"]),
        "a private /help that Discord refuses gets the Attach Files explanation privately",
    )

    public = Press(attach=False)
    await H.HelpCog.help_command.callback(cog, public, ephemeral=False)
    answer = public.messages[0] if public.messages else {}
    stand_in.stop()
    check(
        len(public.messages) == 1 and answer.get("file") is None and "Attach Files" in texts(answer["view"]),
        "a public /help without Attach Files is turned away before anything is sent",
    )


async def main():
    await help_without_attach_files()
    await owner_commands_are_private()
    await one_server_failing_leaves_the_others()
    await reloading_everything()
    await one_change_at_a_time()
    await clearing_says_what_brings_them_back()
    await extensions_listed_off_the_loop()
    await export_is_private_by_default()
    await blacklist_pages_fit()
    await ad_posts_standalone()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
