r"""Checks /owner and /ad against Botzilla's: sync, sync_clear, ext and cogs answer privately; a Guild sync adds up every allowed server's commands and a failed sync shows no raw error; the cogs are listed from OwnerCommands.py's own folder in a worker thread, cached for autocomplete; export_data is private unless `public`; the blacklist pages stay under Discord's text limit; and /ad is the same for everyone, the bot owner included: in a server WordCounter is in, a post WordCounter makes in the channel itself, only for a member who could post the card there (not timed out, with Send Messages or Send Messages in Threads and Attach Files) and only where WordCounter can, with a private confirmation and private errors; in a DM or a user-install-only server the user's own reply; once a minute per channel, where a refused or failed try doesn't count.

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
            return types.SimpleNamespace(channel_id=38, created_at=START + datetime.timedelta(seconds=at))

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

    cog = H.HelpCog(types.SimpleNamespace(user=types.SimpleNamespace(id=99), application_id=99))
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
    await extensions_listed_off_the_loop()
    await export_is_private_by_default()
    await blacklist_pages_fit()
    await ad_posts_standalone()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
