r"""Checks /owner and /ad against Botzilla's: sync, sync_clear, ext and cogs answer privately; a Guild sync adds up every allowed server's commands and a failed sync shows no raw error; the cogs are listed from OwnerCommands.py's own folder in a worker thread, cached for autocomplete; export_data is private unless `public`; the blacklist pages stay under Discord's text limit; and /ad posts as WordCounter only for the bot owner.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_owner_parity_check.py
"""
import asyncio
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402

import OwnerCommands as OC  # noqa: E402
from cogs import help as H  # noqa: E402
from cogs.utils import blacklist  # noqa: E402

FAILS = []
GUILD = 555555555555555555


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def texts(view):
    return " ".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


class Interaction:
    """A press that records how it was answered: defers, follow-ups and edits, each with whether it was private."""

    def __init__(self, user_id=1, guild=True, channel=None, attach=True, send=True, thread_send=True, view_channel=True):
        self.user = types.SimpleNamespace(id=user_id, timed_out_until=None, is_timed_out=lambda: False)
        self.guild = types.SimpleNamespace(id=GUILD, name="Lab") if guild else None
        self.channel = channel
        self.permissions = types.SimpleNamespace(administrator=True)
        self.app_permissions = types.SimpleNamespace(attach_files=attach, send_messages=send, send_messages_in_threads=thread_send, view_channel=view_channel)
        self.deferred, self.sent, self.edits, self.messages, self.deleted = [], [], [], [], 0
        self.response = types.SimpleNamespace(defer=self._defer, send_message=self._send_message, is_done=lambda: bool(self.deferred or self.messages))
        self.followup = types.SimpleNamespace(send=self._followup)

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


def guilds(*ids):
    return mock.patch.multiple(OC, ALLOWED_GUILD_IDS=list(ids), ALLOWED_GUILDS=[discord.Object(id=i) for i in ids])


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
        check(sync.deferred == [True] and all(kw.get("ephemeral") for kw in sync.sent), f"/owner sync answers privately ({sync.deferred})")
        check("Synced **4** command(s) to 2 allowed server(s)" in result and "`owner`" in result, f"a Guild sync adds up every allowed server's commands ({result[:80]})")

        error = discord.HTTPException(types.SimpleNamespace(status=400, reason="Bad"), {"message": "secret token abc in a raw error", "code": 50035})
        failed = Interaction()
        await OC.OwnerCog.sync.callback(OC.OwnerCog(bot(Tree(fail=error))), failed, "Global")
        shown = texts(failed.edits[-1]["view"])
        check("Sync failed" in shown and "HTTP 400" in shown and "secret token" not in shown, f"a failed sync names the status, not Discord's raw error text ({shown[:90]})")

        clear = Interaction()
        await OC.OwnerCog.sync_clear.callback(cog, clear, "Global")
        check(clear.deferred == [True] and all(kw.get("ephemeral") for kw in clear.sent), "/owner sync_clear answers privately")

        loaded = []

        async def reload_extension(name):
            loaded.append(name)
        cog.bot.reload_extension = cog.bot.load_extension = cog.bot.unload_extension = reload_extension
        ext = Interaction()
        await OC.OwnerCog.ext.callback(cog, ext, "reload", "cogs.help")
        check(ext.deferred == [True] and ext.sent[-1].get("ephemeral") and loaded == ["cogs.help"], "/owner ext answers privately")
        for variant in ("OwnerCommands", "ownercommands", " OwnerCommands "):
            refused = Interaction()
            await OC.OwnerCog.ext.callback(cog, refused, "unload", variant)
            check(refused.sent[-1].get("ephemeral") and "Use `reload` instead" in texts(refused.sent[-1]["view"]), f"unloading {variant!r} is refused, privately")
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
    check(OC.COGS_DIR == OC.Path(OC.__file__).resolve().parent / "cogs" and set(on_disk) <= set(first), "the cogs are found from OwnerCommands.py's own folder, whatever the working directory")
    check(threads == ["_cog_files", "_cog_files"], f"the folder is read in a worker thread, once for the first list and again only when asked fresh ({threads})")
    check([c.value for c in again] == ["cogs.help"] and fresh == first, "autocomplete reuses the cached listing")
    with mock.patch.object(OC, "_extension_cache", (OC.time.monotonic() - OC.EXTENSION_CACHE_SECONDS - 1, ["cogs.stale"])):
        check("cogs.stale" not in await OC.cog_extensions(), "a listing older than EXTENSION_CACHE_SECONDS is read again")


async def export_is_private_by_default():
    target = OC.Target(222222222222222222, blacklist.USER, "Alice")
    for public in (False, True):
        with guilds(GUILD):
            cog = OC.OwnerCog(bot())
            cog._target = mock.AsyncMock(return_value=(target, ""))
            cog.bot.db = types.SimpleNamespace(find_by_id=mock.AsyncMock(return_value=types.SimpleNamespace(empty=True)))
            press = Interaction(attach=public)
            await OC.OwnerCog.export_data.callback(cog, press, "User", "222222222222222222", public)
        check(press.deferred == [not public] and press.sent[-1].get("ephemeral") == (not public), f"export_data with public={public} is {'public' if public else 'private'} ({press.deferred}, {press.sent[-1].get('ephemeral')})")
    with guilds(GUILD):
        cog = OC.OwnerCog(bot())
        press = Interaction(attach=False)
        await OC.OwnerCog.export_data.callback(cog, press, "User", "222222222222222222", True)
    check(press.messages and press.messages[0].get("ephemeral") and not press.deferred, "a public export without Attach Files is refused privately before anything else")


async def blacklist_pages_fit():
    entries = [types.SimpleNamespace(kind=blacklist.USER, target_id=100000000000000000 + n, added_at=1_700_000_000, reason="r" * 500) for n in range(10)]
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
    check(len(pages) >= 2 and max(sizes) <= 4000, f"ten bans with 500-character reasons are split so every page fits Discord's 4,000 characters ({sizes})")
    check(sum(texts(page).count("since <t:") for page in pages) == 10, "and every ban is still listed")
    lines = ["x" * 5000, "short"]
    check(OC.blacklist_pages(lines) == [["x" * 5000], ["short"]], "one line longer than the budget gets a page of its own")


async def ad_posts_as_wordcounter_for_the_owner():
    posted = []

    class Channel(discord.TextChannel):
        def __init__(self):
            # TextChannel.mention is worked out from the id.
            self.id = 9

        async def send(self, **kw):
            posted.append(kw)

    class Thread(discord.Thread):
        def __init__(self):
            self.id = 10

        async def send(self, **kw):
            posted.append(kw)

    owner = types.SimpleNamespace(owner_ids={1}, owner_id=None, user=types.SimpleNamespace(id=99), get_guild=lambda gid: object())
    cog = H.HelpCog(owner)
    with mock.patch.object(H, "AdvertisementView", lambda bot: discord.ui.LayoutView()):
        mine = Interaction(user_id=1, channel=Channel())
        await H.HelpCog.ad_command.callback(cog, mine)
        theirs = Interaction(user_id=2, channel=Channel())
        await H.HelpCog.ad_command.callback(cog, theirs)
        in_dm = Interaction(user_id=1, guild=False, channel=None)
        await H.HelpCog.ad_command.callback(cog, in_dm)
        no_send = Interaction(user_id=1, channel=Channel(), send=False)
        await H.HelpCog.ad_command.callback(cog, no_send)
        no_thread = Interaction(user_id=1, channel=Thread(), thread_send=False)
        await H.HelpCog.ad_command.callback(cog, no_thread)
        user_install_cog = H.HelpCog(types.SimpleNamespace(owner_ids={1}, owner_id=None, user=types.SimpleNamespace(id=99), get_guild=lambda gid: None))
        outside = Interaction(user_id=1, channel=Channel())
        await H.HelpCog.ad_command.callback(user_install_cog, outside)

        async def broken_owner(_user):
            raise RuntimeError("application_info failed")

        failing_cog = H.HelpCog(types.SimpleNamespace(owner_ids=set(), owner_id=None, is_owner=broken_owner, user=types.SimpleNamespace(id=99), get_guild=lambda gid: object()))
        fallback = Interaction(user_id=1, channel=Channel())
        await H.HelpCog.ad_command.callback(failing_cog, fallback)
    check(len(posted) == 1 and mine.deferred == [True] and mine.sent[-1].get("ephemeral") and "Ad posted" in texts(mine.sent[-1]["view"]), "the owner's /ad is posted in the channel as WordCounter, with a private note")
    check(theirs.messages and not theirs.deferred and "file" in theirs.messages[0], "anyone else's /ad is their own reply, as before")
    check(in_dm.messages and len(posted) == 1, "outside a server the owner's /ad is a plain reply too")
    check(no_send.messages and no_send.messages[0].get("ephemeral") and "Send Messages" in texts(no_send.messages[0]["view"]) and len(posted) == 1, "owner direct-post refuses privately when Send Messages is missing")
    check(no_thread.messages and no_thread.messages[0].get("ephemeral") and "Send Messages in Threads" in texts(no_thread.messages[0]["view"]) and len(posted) == 1, "owner direct-post in a thread refuses privately when Send Messages in Threads is missing")
    check(outside.messages and not outside.deferred and len(posted) == 1, "owner /ad in a user-install guild WordCounter isn't in replies normally without channel.send")
    check(fallback.messages and not fallback.deferred and len(posted) == 1, "a failing owner lookup falls back to a normal reply instead of crashing /ad")
    check(H.HelpCog.ad_command.name == "ad", "the command is named /ad")


async def main():
    await owner_commands_are_private()
    await extensions_listed_off_the_loop()
    await export_is_private_by_default()
    await blacklist_pages_fit()
    await ad_posts_as_wordcounter_for_the_owner()
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
