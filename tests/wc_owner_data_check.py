"""The owner's data commands on the real tables: what a user's or a server's ID finds, exports and deletes, and what the commands say about it.

Each case calls the command as Discord does and presses the button it was answered with. Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_owner_data_check.py
"""

import asyncio
import contextlib
import importlib
import inspect
import io
import json
import os
import pkgutil
import random
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")
# /owner registers only in the servers listed here, and refuses to load without one.
os.environ["ALLOWED_GUILDS"] = "111111111111111111"

import discord  # noqa: E402
import wc_sqlite_db  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402
import OwnerCommands as O  # noqa: E402
from cogs.analyze_chat import AnalyzeChat  # noqa: E402
from cogs.server_banner import ServerBanner  # noqa: E402
from cogs.stats_panel import StatsPanel  # noqa: E402
from cogs.swear_jar import SwearJar  # noqa: E402
import cogs.utils  # noqa: E402
from cogs.utils import components, database as D, stored_data as S  # noqa: E402
from cogs.voice import VoiceTime  # noqa: E402

FAILS = []
HOME = 111111111111111111
ADMIN = 100000000000000001
BOT = 100000000000000002
G, G2 = 210000000000000001, 220000000000000002
CHANNEL, ROLE = 310000000000000001, 320000000000000002
ALICE, BOB, CAROL = 710000000000000007, 810000000000000008, 910000000000000009


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def text_of(item):
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


class Press:
    """An interaction by an administrator of the owner's server, which keeps every card it is answered with, the newest last."""

    def __init__(self):
        self.shown = []
        self.files = []
        self.done = False
        self.user = MagicMock(
            spec=discord.Member,
            id=ADMIN,
            guild_permissions=discord.Permissions(administrator=True),
            is_timed_out=lambda: False,
        )
        self.guild = SimpleNamespace(id=HOME, name="Home")
        self.guild_id = HOME
        self.permissions = discord.Permissions(administrator=True)
        self.app_permissions = discord.Permissions.all()
        self.extras = {}
        self.client = SimpleNamespace(is_owner=AsyncMock(return_value=False))
        self.response = SimpleNamespace(defer=self._defer, send_message=self._send, is_done=lambda: self.done)
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self, **_):
        self.done = True

    async def _send(self, *, view, file=None, **_):
        self.done = True
        self.shown.append(view)
        if file is not None:
            self.files.append(file)

    async def edit_original_response(self, *, view, **_):
        self.shown.append(view)

    async def delete_original_response(self):
        pass

    @property
    def text(self):
        return text_of(self.shown[-1]) if self.shown else ""


def make_bot(db, *, users=(), guilds=(), channels=(), roles=(), cogs=None):
    """A bot that knows these users, servers, channels and roles, and no others: Discord answers 404 for a user it isn't given."""

    async def fetch_user(user_id):
        if user_id in users:
            return SimpleNamespace(id=user_id, name=f"user{user_id}")
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown User")

    servers = {
        guild_id: SimpleNamespace(
            id=guild_id, name=f"server{guild_id}", get_role=lambda role_id: object() if role_id in roles else None
        )
        for guild_id in guilds
    }
    cogs = cogs or {}
    return SimpleNamespace(
        db=db,
        user=SimpleNamespace(id=BOT),
        guilds=list(servers.values()),
        blacklisted=set(),
        cogs=cogs,
        get_cog=cogs.get,
        get_user=lambda user_id: None,
        fetch_user=fetch_user,
        get_guild=servers.get,
        get_channel=lambda channel_id: SimpleNamespace(id=channel_id) if channel_id in channels else None,
        is_owner=AsyncMock(return_value=False),
        extensions={},
    )


def snapshot(conn):
    """Every row of every table, to compare before and after."""
    tables = [name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: sorted(map(repr, conn.execute(f"SELECT * FROM `{name}`").fetchall())) for name in tables}


def fill(conn):
    """ALICE and BOB have counts in both servers, all in CHANNEL, and G posts to CHANNEL and pays ROLE."""
    for guild_id in (G, G2):
        conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)", (guild_id, CHANNEL))
        for user_id in (ALICE, BOB):
            conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 5)", (guild_id, user_id))
            conn.execute(
                "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (?, ?, ?, 20261208, 'words', 5)",
                (guild_id, user_id, CHANNEL),
            )
    conn.commit()


async def delete(bot, kind, target_id, *, press_it=True):
    """/owner delete_data, and its button when it offers one. Returns what the command answered and the press on its button, or None when there was no button to press."""
    asked = Press()
    await O.OwnerCog.delete_data.callback(O.OwnerCog(bot), asked, kind, str(target_id))
    panel = asked.shown[-1]
    if not isinstance(panel, O.DataConfirmView) or not press_it:
        return asked, None
    pressed = Press()
    await panel.confirmed(pressed)
    return asked, pressed


async def only_the_right_kind():
    """An ID is looked for only where its kind is stored: a channel's, a role's or the other kind's ID deletes nothing."""
    for kind, wrong, name in (
        ("Server", CHANNEL, "a channel's ID given as a server's"),
        ("User", CHANNEL, "a channel's ID given as a user's"),
        ("Server", ALICE, "a user's ID given as a server's"),
        ("User", G, "a server's ID given as a user's"),
    ):
        db, conn = make_db()
        fill(conn)
        before = snapshot(conn)
        # Discord knows the ID as whatever was asked, so nothing but the search itself stands between it and the rows.
        bot = make_bot(db, users={wrong} if kind == "User" else ())
        asked, pressed = await delete(bot, kind, wrong)
        check(
            pressed is None and "Nothing to delete" in asked.text and snapshot(conn) == before,
            f"{name} finds nothing and deletes nothing ({asked.text.splitlines()[:1]})",
        )
    db, conn = make_db()
    fill(conn)
    _, pressed = await delete(make_bot(db, users={ALICE}), "User", ALICE)
    left = conn.execute("SELECT DISTINCT user_id FROM daily_counts UNION SELECT user_id FROM server").fetchall()
    check(pressed is not None and left == [(BOB,)], f"a user's own ID still deletes only their rows ({left})")
    _, pressed = await delete(make_bot(db), "Server", G)
    left = conn.execute(
        "SELECT DISTINCT guild_id FROM daily_counts UNION SELECT guild_id FROM server UNION SELECT guild_id FROM channels"
    ).fetchall()
    check(pressed is not None and left == [(G2,)], f"and a server's own ID only that server's ({left})")


async def waiting_counts_go_by_kind():
    """The counts still in memory are dropped by the same rule as the rows."""
    db, _ = make_db()
    key = (G, ALICE, CHANNEL, 20261208, "words")
    for wrong, kind in ((CHANNEL, "server"), (ALICE, "server"), (G, "user"), (CHANNEL, "user")):
        db._activity.add(("daily_counts", key), 5)
        kept = db._activity.count
        dropped = db.forget_activity(wrong, kind)
        check(not dropped and db._activity.count == kept, f"waiting counts stay for {wrong} as a {kind}")
    db._activity.add(("daily_counts", (G2, BOB, CHANNEL, 20261208, "words")), 5)
    db.forget_activity(ALICE, "user")
    check({values[1] for _, values in db._activity.ops} == {BOB}, "a user's own go")
    db.forget_activity(G2, "server")
    check(not db._activity.ops, "and a server's own")


async def wrong_ids_are_named():
    """An ID the bot can see belongs to something else is refused with what it is, before Discord is asked about it."""
    db, _ = make_db()
    bot = make_bot(db, users={ALICE}, guilds={G}, channels={CHANNEL}, roles={ROLE})
    asked = []
    fetch = bot.fetch_user

    async def counted(user_id):
        asked.append(user_id)
        return await fetch(user_id)

    bot.fetch_user = counted
    cog = O.OwnerCog(bot)
    for kind, wrong, word in (
        ("Server", CHANNEL, "channel's"),
        ("Server", ROLE, "role's"),
        ("User", CHANNEL, "channel's"),
        ("User", ROLE, "role's"),
        ("User", G, "server's"),
    ):
        target, problem = await cog._target(kind, str(wrong))
        check(target is None and word in problem, f"a {word} ID as a {kind} is refused ({problem})")
    check(not asked, f"without asking Discord ({len(asked)} asked)")
    target, problem = await cog._target("Server", str(ALICE))
    check(target is None and "user's" in problem, "a user's ID as a server is still refused")
    # The first channel of a server from Discord's early days has the server's own ID.
    bot.get_channel = lambda channel_id: SimpleNamespace(id=channel_id)
    target, _ = await cog._target("Server", str(G))
    check(target is not None and target.id == G, "a server the bot is in is taken even if a channel has the same ID")
    for raw in (f"<#{ALICE}>", f"<@&{ALICE}>"):
        check(O.snowflake(raw) is None, f"a channel or role mention isn't an ID of a user or server ({raw})")
    check(O.snowflake(f"<@{ALICE}>") == ALICE and O.snowflake(f"<@!{ALICE}>") == ALICE, "a user mention still is")
    check(O.snowflake(str(2**63)) is None and O.snowflake("1" * 20) is None, "an ID no column can hold is refused")


async def deleted_accounts():
    """Someone who deleted their Discord account can still have their data exported and deleted, and be told what stays; a mistyped ID, which nothing is stored under, is still refused."""
    db, conn = make_db()
    fill(conn)
    conn.execute("INSERT INTO count_ignored_users (guild_id, user_id) VALUES (?, ?)", (G, ALICE))
    conn.commit()
    bot = make_bot(db)
    asked = Press()
    await O.OwnerCog.export_data.callback(O.OwnerCog(bot), asked, "User", str(ALICE))
    check(len(asked.files) == 1, f"a deleted account's data can be exported ({asked.text.splitlines()[:2]})")
    asked, pressed = await delete(bot, "User", ALICE)
    left = conn.execute("SELECT COUNT(*) FROM server WHERE user_id = ?", (ALICE,)).fetchone()[0]
    check(pressed is not None and left == 0, f"and deleted ({asked.text.splitlines()[:2]})")
    asked = Press()
    await O.OwnerCog.kept_data.callback(O.OwnerCog(bot), asked, "User", str(ALICE))
    check("Records WordCounter keeps" in asked.text, f"and what stays can be posted ({asked.text.splitlines()[:2]})")
    conn.execute("INSERT INTO blacklist VALUES (?, 'user', NULL, ?, 0)", (CAROL, ADMIN))
    conn.commit()
    asked = Press()
    await O.OwnerCog.kept_data.callback(O.OwnerCog(bot), asked, "User", str(CAROL))
    check("A ban from using" in asked.text, f"also when only a ban does ({asked.text.splitlines()[:2]})")
    asked, pressed = await delete(bot, "User", CAROL + 1)
    check(
        pressed is None and "No Discord user has that ID" in asked.text and "nothing is stored" in asked.text,
        f"an ID that nobody has and nothing is stored under is refused ({asked.text.splitlines()[:2]})",
    )


async def discord_out_of_reach():
    """When Discord can't be asked for the user's name, the command goes on without it."""
    for failure in (TimeoutError(), ConnectionResetError(), discord.HTTPException(MagicMock(status=503), "down")):
        db, conn = make_db()
        fill(conn)
        bot = make_bot(db)
        bot.fetch_user = AsyncMock(side_effect=failure)
        asked, pressed = await delete(bot, "User", ALICE)
        check(
            pressed is not None and str(ALICE) in asked.text,
            f"{type(failure).__name__} while asking for the name doesn't stop a deletion",
        )


def refusal(status, code=0):
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(MagicMock(status=status), {"code": code, "message": "refused"})


async def a_press_discord_never_took():
    """When Discord doesn't take the answer to a press on Delete or Blacklist, the administrator sees that the press failed. So nothing is written, and the button still works."""
    for failure in (refusal(404, 10062), refusal(503), TimeoutError(), ConnectionResetError()):
        name = getattr(failure, "code", None) or type(failure).__name__
        for command, action in (("delete_data", ()), ("blacklist", ("Add",))):
            db, conn = make_db()
            fill(conn)
            bot = make_bot(db, users=(ALICE,))
            before = snapshot(conn)
            asked = Press()
            await getattr(O.OwnerCog, command).callback(O.OwnerCog(bot), asked, *action, "User", str(ALICE))
            panel = asked.shown[-1]
            lost = Press()
            lost.response.defer = AsyncMock(side_effect=failure)
            escaped = None
            try:
                await panel._confirm(lost)
            except Exception as error:
                escaped = error
            check(
                escaped is None and snapshot(conn) == before and not bot.blacklisted,
                f"/owner {command}: a press that ended in {name} changes nothing ({escaped!r})",
            )
            check(not panel.is_finished(), f"and the question stays open ({name})")
            again = Press()
            await panel._confirm(again)
            left = conn.execute("SELECT COUNT(*) FROM server WHERE user_id = ?", (ALICE,)).fetchone()[0]
            check(left == 0 and panel.is_finished(), f"so pressing it again does it ({left} rows left)")


async def a_result_that_cant_be_shown():
    """A deletion or a ban that is done stays done, and isn't called an error, when its result can't be shown any more."""
    for failure in (refusal(404, 10015), refusal(503), TimeoutError()):
        for command, action in (("delete_data", ()), ("blacklist", ("Add",))):
            db, conn = make_db()
            fill(conn)
            bot = make_bot(db, users=(ALICE,))
            asked = Press()
            await getattr(O.OwnerCog, command).callback(O.OwnerCog(bot), asked, *action, "User", str(ALICE))
            pressed = Press()
            pressed.edit_original_response = AsyncMock(side_effect=failure)
            escaped = None
            try:
                await asked.shown[-1]._confirm(pressed)
            except Exception as error:
                escaped = error
            left = conn.execute("SELECT COUNT(*) FROM server WHERE user_id = ?", (ALICE,)).fetchone()[0]
            check(
                escaped is None and left == 0,
                f"/owner {command}: {type(failure).__name__} on the result isn't an error ({escaped!r}, {left} left)",
            )


async def an_upload_discord_refuses():
    """An export Discord won't let WordCounter attach, or finds too large, is explained, privately also when it was to be public."""
    for public, failure, says in (
        (False, refusal(403, 50013), "Attach Files"),
        (True, refusal(403, 50013), "Attach Files"),
        (False, refusal(413, 40005), "Too big to upload"),
        (True, refusal(413, 40005), "Too big to upload"),
    ):
        db, conn = make_db()
        fill(conn)
        asked = Press()
        send, private = asked.followup.send, []

        async def refuse_files(*, file=None, ephemeral=False, send=send, private=private, failure=failure, **kwargs):
            if file is not None:
                raise failure
            private.append(ephemeral)
            await send(**kwargs)

        asked.followup.send = refuse_files
        escaped = None
        try:
            bot = make_bot(db, users=(ALICE,))
            await O.OwnerCog.export_data.callback(O.OwnerCog(bot), asked, "User", str(ALICE), public)
        except Exception as error:
            escaped = error
        check(
            escaped is None and says in asked.text and private == [True],
            f"an export with public={public} that Discord refuses with {failure.status} says why ({escaped!r}, {private})",
        )


async def views_and_odd_names():
    """Only real tables with plain names are searched, whatever type the driver gives their names in."""
    db, conn = make_db()
    fill(conn)
    conn.execute("CREATE VIEW everyone AS SELECT * FROM server")
    conn.execute('CREATE TABLE "odd`name" (guild_id BIGINT, user_id BIGINT)')
    conn.execute('INSERT INTO "odd`name" VALUES (?, ?)', (G, ALICE))
    conn.commit()
    found = await db.find_by_id(ALICE, "user")
    names = [table.name for table in found.tables]
    check("server" in names and "everyone" not in names, f"a view's rows aren't counted a second time ({names})")
    deleted = await db.delete_by_id(ALICE, "user")
    check(deleted.removed.get("server") == 2, f"and a deletion doesn't try to delete from it ({deleted.removed})")

    db, conn = make_db()
    fill(conn)
    conn.execute("INSERT INTO blacklist VALUES (?, 'user', NULL, ?, 0)", (ALICE, ADMIN))
    conn.commit()
    plain = wc_sqlite_db.schema_columns

    def as_bytes(*args, **kwargs):
        return [tuple(value.encode() for value in row) for row in plain(*args, **kwargs)]

    with patch.object(wc_sqlite_db, "schema_columns", as_bytes):
        deleted = await db.delete_by_id(ALICE, "user")
    banned = conn.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0]
    check(deleted.removed.get("server") == 2 and banned == 1, "names that arrive as bytes are read the same way")


async def rows_that_come_and_go():
    """An export's counts are those of the rows in it, when rows are deleted or added between its two reads."""
    db, conn = make_db()
    fill(conn)
    real, batches = SqliteSession.run_many, []

    async def moving(self, statements):
        batches.append(statements)
        if len(batches) == 2:
            conn.execute("DELETE FROM server WHERE user_id = ?", (ALICE,))
            conn.execute("DELETE FROM daily_counts WHERE user_id = ? AND guild_id = ?", (ALICE, G))
        return await real(self, statements)

    with patch.object(SqliteSession, "run_many", moving):
        found = await db.find_by_id(ALICE, "user", rows=True)
    counts = {table.name: (table.count, len(table.rows)) for table in found.tables}
    check(
        counts == {"daily_counts": (1, 1)}, f"each table's count is its rows', and an empty one is left out ({counts})"
    )


async def lists_that_change_meanwhile():
    """Taking an ID out of a saved analysis tries again when the row changes under it, and says so when it can't."""
    db, conn = make_db()

    def save(words):
        totals = json.dumps({"credited": [ALICE, BOB], "swear_members": [], "words": words})
        conn.execute(
            "INSERT OR REPLACE INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'server', 1, 0, ?)",
            (G, totals),
        )
        conn.commit()

    real, tries = SqliteSession.execute, []
    changes = 1

    async def raced(self, sql, args=()):
        if sql.startswith("UPDATE `analysis_runs`"):
            tries.append(1)
            if len(tries) <= changes:
                save(len(tries))
        return await real(self, sql, args)

    save(0)
    with patch.object(SqliteSession, "execute", raced):
        deleted = await db.delete_by_id(ALICE, "user")
    saved = json.loads(conn.execute("SELECT totals FROM analysis_runs").fetchone()[0])
    check(
        saved == {"credited": [BOB], "swear_members": [], "words": 1} and deleted.cleared == {"analysis_runs": 1},
        f"a list that changed once is read again, keeps the change and loses the ID ({saved}, {deleted.cleared})",
    )
    tries.clear()
    changes = 100
    save(0)
    with patch.object(SqliteSession, "execute", raced):
        deleted = await asyncio.wait_for(db.delete_by_id(ALICE, "user"), 5)
    said = O.deleted_text(deleted)
    check(
        not deleted.cleared and "Not finished" in said and "/owner delete_data" in said,
        f"one that never stops changing is left and named after {len(tries)} tries ({said})",
    )
    # A past swears run that is written again while it notes the ID keeps both changes, and one that ended meanwhile is no longer there to note it.
    for ended in (False, True):
        tries.clear()
        conn.execute("DELETE FROM analysis_runs")
        conn.execute(
            "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'swears', 1, 0, '{}')",
            (G,),
        )
        conn.commit()

        async def meanwhile(self, sql, args=(), ended=ended):
            if sql.startswith("UPDATE `analysis_runs`"):
                tries.append(1)
                if len(tries) == 1:
                    conn.execute(
                        "DELETE FROM analysis_runs"
                        if ended
                        else """UPDATE analysis_runs SET totals = '{"swears": 3}'"""
                    )
                    conn.commit()
            return await real(self, sql, args)

        with patch.object(SqliteSession, "execute", meanwhile):
            deleted = await db.delete_by_id(ALICE, "user")
        saved = [json.loads(totals) for (totals,) in conn.execute("SELECT totals FROM analysis_runs")]
        check(
            saved == ([] if ended else [{"swears": 3, "left_out": [ALICE]}])
            and deleted.kept == ({} if ended else {"analysis_runs": 1})
            and not deleted.unfinished,
            f"a past swears run that {'ended' if ended else 'changed'} meanwhile ({saved}, {deleted})",
        )


async def every_cog_forgets():
    """Every cog that keeps something about people or servers in memory is told to drop the ID before the rows go and again after, whatever happens to the others or to the deletion."""
    db, conn = make_db()
    fill(conn)
    order = []

    class Remembers:
        def __init__(self, name, error=None):
            self.name, self.error = name, error

        async def forget_target(self, target_id, kind):
            order.append((self.name, target_id))
            if self.error is not None:
                raise self.error

    cogs = {"First": Remembers("First", RuntimeError("no")), "Plain": object(), "Second": Remembers("Second")}
    real = db.delete_by_id

    async def deleting(*args, **kwargs):
        order.append("delete")
        return await real(*args, **kwargs)

    both = [("First", ALICE), ("Second", ALICE)]
    components._fetched_names[ALICE] = (0.0, "Alice")
    with patch.object(db, "delete_by_id", deleting):
        _, pressed = await delete(make_bot(db, users={ALICE}, cogs=cogs), "User", ALICE)
    check(
        order == [*both, "delete", *both], f"each is told before and after the delete, one that fails or not ({order})"
    )
    check(ALICE not in components._fetched_names, "a name looked up for the leaderboards goes too")
    check(
        "Not finished" in pressed.text and pressed.text.count("`First`") == 1 and "Second" not in pressed.text,
        f"and the one that couldn't is named once ({pressed.text})",
    )

    order.clear()

    async def breaking(*args, **kwargs):
        order.append("delete")
        raise OSError("gone")

    with patch.object(db, "delete_by_id", breaking), contextlib.suppress(OSError):
        await delete(make_bot(db, users={BOB}, cogs=cogs), "User", BOB)
    both = [("First", BOB), ("Second", BOB)]
    check(order == [*both, "delete", *both], f"also when the delete breaks off ({order})")

    for cog in (SwearJar, VoiceTime, AnalyzeChat, ServerBanner, StatsPanel):
        method = getattr(cog, "forget_target", None)
        check(inspect.iscoroutinefunction(method), f"{cog.__name__} is one of them")
    panel = StatsPanel(SimpleNamespace())
    panel.updates.cancel()
    panel._backoff.fail(G)
    await panel.forget_target(G, "server")
    check(
        G in panel._mutated and panel._backoff.due(G),
        "the stats panel's pass under way reads the server again before it posts there",
    )


async def export(bot, kind, target_id, **options):
    """/owner export_data. Returns the command's press and the text of the file it sent, or "" when it sent none."""
    asked = Press()
    await O.OwnerCog.export_data.callback(O.OwnerCog(bot), asked, kind, str(target_id), **options)
    return asked, asked.files[0].fp.read().decode() if asked.files else ""


async def the_ban_is_theirs_too():
    """An export has the ban on the person or server it is about, without the name of whoever added it, and a deletion never finds it."""
    db, conn = make_db()
    fill(conn)
    conn.execute("INSERT INTO blacklist VALUES (?, 'user', 'spam in every server', ?, 1700000000)", (ALICE, ADMIN))
    conn.execute("INSERT INTO blacklist VALUES (?, 'server', 'a raid', ?, 1700000000)", (G2, ALICE))
    conn.commit()
    bot = make_bot(db, users={ALICE, BOB})
    _, text = await export(bot, "User", ALICE)
    check("spam in every server" in text and "== server: 2 rows ==" in text, "a banned user's export has their ban")
    check(str(ADMIN) not in text and "hidden" in text, "with whoever added it hidden")
    check("a raid" not in text, "and not a ban they added to someone else")
    check("stays until" in text, "it says that a deletion keeps the ban")
    _, text = await export(bot, "User", BOB)
    check("== server: 2 rows ==" in text and "blacklist" not in text, "someone who isn't banned has no such part")
    _, pressed = await delete(bot, "User", ALICE)
    check(pressed is not None and "blacklist" not in pressed.text, "a deletion doesn't count the ban")
    asked, text = await export(bot, "User", ALICE)
    check(
        "spam in every server" in text and "1 row in 1 table" in asked.text,
        f"and with the rest deleted, the ban is still exported ({asked.text})",
    )
    asked, _ = await delete(bot, "User", ALICE)
    check("a deletion removes" in asked.text, f"which isn't called nothing stored ({asked.text})")
    asked, text = await export(bot, "Server", G2)
    check("a raid" in text and str(ALICE) not in text.split("== blacklist")[-1], "a banned server's export has its ban")


async def big_exports_stop_early():
    """An export that can't fit in an upload is given up as soon as that shows, before the rest of it is read or written out."""
    db, conn = make_db()
    fill(conn)
    conn.executemany(
        "INSERT INTO daily_keywords (guild_id, user_id, channel_id, keyword, day, count) VALUES (?, ?, ?, ?, 20261208, 1)",
        [(G, ALICE, CHANNEL, f"{n}" + "x" * 200) for n in range(20)],
    )
    conn.commit()
    bot = make_bot(db, users={ALICE})

    async def asked_with(**limits):
        """Exports with these limits, and returns the reply's text, whether it carried a file and the tables whose rows were read."""
        with contextlib.ExitStack() as stack:
            for name, value in limits.items():
                stack.enter_context(patch.object(S, name, value, create=True))
            ran = stack.enter_context(watched(db))
            asked, text = await export(bot, "User", ALICE)
        return asked.text, bool(text), [sql.split("`")[1] for sql, _ in ran if sql.startswith("SELECT * FROM `")]

    said, sent, read = await asked_with()
    check(sent and len(read) == 3, f"an export within the limits is read and sent ({read})")
    said, sent, read = await asked_with(EXPORT_ROWS=23)
    check(not sent and "Too big to upload" in said, f"one with too many rows is refused ({said})")
    check(read == [], f"before any of them is read ({read})")
    check("has to be exported from the database by hand" in said, "with what is left to do")
    check("23 rows" in said, "and how many rows one export reads, since that many may well have fitted")
    said, sent, read = await asked_with(EXPORT_CHARACTERS=3000, ROWS_A_READ=5)
    check(not sent and "Too big to upload" in said, "one with too much text is refused")
    check("server" not in read and read, f"without reading the tables after the one that passed the limit ({read})")
    said, sent, read = await asked_with(UPLOAD_LIMIT=300)
    check(not sent and "Too big to upload" in said, "so is one that is too big even zipped")

    taken = 0

    def endless():
        nonlocal taken
        while True:
            taken += 1
            yield os.urandom(50).hex()

    with patch.object(S, "UPLOAD_LIMIT", 200_000):
        check(S.pack(endless(), "x") is None and taken < 100_000, f"and it stops at the limit ({taken} lines)")
        name, data = S.pack(("a" * 1000 for _ in range(1000)), "x")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        lines = archive.read("x.txt").decode().splitlines()
    check(name == "x.zip" and lines == ["a" * 1000] * 1000, "a zipped one holds every line")


async def exports_that_fit_are_read():
    """The limits on what an export reads don't refuse one whose zip Discord would take, for the rows there are most of: a member's and a server's daily counts."""
    pick = random.Random(1)
    columns = ["guild_id", "user_id", "channel_id", "day", "metric", "count"]
    many = [pick.randrange(10**17, 10**18) for _ in range(20_000)]
    for whose, servers, members in (("a member's", many[:60], [ALICE]), ("a server's", [G], many)):
        rows = sorted(
            (pick.choice(servers), pick.choice(members), pick.choice(many[:60]), pick.randrange(18_000, 20_000))
            + (pick.choice(("words", "messages", "emojis")), pick.randrange(1, 900))
            for _ in range(60_000)
        )
        table = S.Table("daily_counts", len(rows), ["user_id"], columns=columns, rows=rows)
        _, packed = S.pack(S.report_lines(S.Found(ALICE, [table], has_rows=True), "Everything"), "x")
        fit = len(rows) * S.UPLOAD_LIMIT // len(packed)
        characters = fit * S._characters([table]) // len(rows)
        check(S.EXPORT_ROWS >= fit, f"{whose} {fit:,} rows fit in a zip, and {S.EXPORT_ROWS:,} are read")
        check(
            S.EXPORT_CHARACTERS >= characters, f"with their {characters:,} characters of up to {S.EXPORT_CHARACTERS:,}"
        )


async def memory_goes_without_rows():
    """With no row left to delete, what is only in memory is dropped at once, and a cog that can't is named."""
    db, conn = make_db()
    told = []

    async def forget_target(target_id, kind):
        told.append(target_id)

    cogs = {"Holds": SimpleNamespace(forget_target=forget_target)}
    bot = make_bot(db, users={ALICE}, cogs=cogs)
    asked, pressed = await delete(bot, "User", ALICE)
    check(pressed is None and told == [ALICE], f"nothing stored still clears memory ({told})")
    check("held in memory" in asked.text, f"and says so ({asked.text})")
    conn.execute("INSERT INTO count_ignored_users (guild_id, user_id) VALUES (?, ?)", (G, ALICE))
    conn.commit()
    told.clear()
    asked, pressed = await delete(bot, "User", ALICE)
    check(pressed is None and told == [ALICE], f"so does only having what is kept ({told}, {asked.text})")

    async def broken(target_id, kind):
        raise RuntimeError("no")

    cogs["Holds"] = SimpleNamespace(forget_target=broken)
    asked, _ = await delete(bot, "User", ALICE)
    check("Not finished" in asked.text and "`Holds`" in asked.text, f"one that fails is named ({asked.text})")


async def a_cog_that_never_answers():
    """A cog whose `forget_target` never ends is given up on and named, so the deletion still finishes and says so."""
    db, conn = make_db()
    fill(conn)
    told = []
    let_go = asyncio.Event()

    async def stuck(target_id, kind):
        await let_go.wait()

    async def forget_target(target_id, kind):
        told.append(target_id)

    cogs = {"Stuck": SimpleNamespace(forget_target=stuck), "Holds": SimpleNamespace(forget_target=forget_target)}
    bot = make_bot(db, users={ALICE}, cogs=cogs)
    with patch.object(S, "COG_FORGET_SECONDS", 0.05):
        deleting = asyncio.create_task(delete(bot, "User", ALICE))
        done, _ = await asyncio.wait({deleting}, timeout=5)
        let_go.set()
        _, pressed = await deleting
    left = conn.execute("SELECT COUNT(*) FROM server WHERE user_id = ?", (ALICE,)).fetchone()[0]
    check(bool(done) and left == 0, f"the deletion doesn't wait for it for good ({left} rows left)")
    check(told == [ALICE, ALICE], f"the other cogs are still told, before and after ({told})")
    shown = pressed.text
    check("Not finished" in shown and "`Stuck`" in shown and "`Holds`" not in shown, f"and it is named ({shown})")


async def the_database_s_copies_go_without_rows():
    """What the database layer keeps in memory (a login's look-up, server lists, who has seen the update note, the version of the totals) goes too when the rows it was read from are gone already."""
    db, conn = make_db()
    await db.create_web_session("login", ALICE, 3600)
    conn.execute("INSERT INTO update_notice_seen (guild_id, user_id, seen_at) VALUES (?, ?, 1)", (G, ALICE))
    conn.commit()
    db.remember_web_servers(ALICE, [{"id": G}, {"id": G2}])
    db.remember_web_servers(BOB, [{"id": G}, {"id": G2}])
    check(
        await db.web_session_user("login") == ALICE and await db.update_notice_seen(G, ALICE),
        "the login and the note are looked up and kept",
    )
    conn.execute("DELETE FROM web_sessions")
    conn.execute("DELETE FROM update_notice_seen")
    conn.commit()
    bot = make_bot(db, users={ALICE}, guilds={G})
    version = db.counts_version(G)
    asked, pressed = await delete(bot, "User", ALICE)
    check(pressed is None and "held in memory" in asked.text, f"there is nothing to delete ({asked.text})")
    check(await db.web_session_user("login") is None, "a kept login ends")
    check(db.web_servers(ALICE) is None and db.web_servers(BOB) is not None, "their server list goes, and only theirs")
    check(not await db.update_notice_seen(G, ALICE), "having seen the update note is forgotten")
    check(db.counts_version(G) != version, "kept totals are read again")
    asked, pressed = await delete(bot, "Server", G)
    check(pressed is None, f"nor is there for the server ({asked.text})")
    check(db.web_servers(BOB) == [{"id": G2}], f"a server leaves everyone's list ({db.web_servers(BOB)})")


@contextlib.contextmanager
def watched(db, before=None):
    """Lists every statement a block runs, as (its text, whether the flush lock was held). `before(text)` runs ahead of each one, and a task it starts gets to run up to its first wait, as it would while the real database answers."""
    ran = []
    real = SqliteSession.execute

    async def execute(self, sql, args=()):
        text = " ".join(sql.split())
        if before is not None:
            before(text)
            await asyncio.sleep(0)
        ran.append((text, db._flush_lock.locked()))
        return await real(self, sql, args)

    with patch.object(SqliteSession, "execute", execute):
        yield ran


async def counting_goes_on_while_it_deletes():
    """A deletion counts the rows without keeping the message counts waiting, and lets them through between two batches of a big table."""
    db, conn = make_db()
    fill(conn)
    for day in range(20261201, 20261206):
        conn.execute(
            "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (?, ?, ?, ?, 'messages', 5)",
            (G, ALICE, CHANNEL, day),
        )
        conn.execute("INSERT INTO hourly_counts VALUES (?, ?, ?, 9, 5)", (G, CHANNEL, day))
    conn.commit()
    turns = []

    async def another_write():
        async with db._flush_lock:
            left = conn.execute("SELECT COUNT(*) FROM daily_counts WHERE user_id = ?", (ALICE,)).fetchone()[0]
            hours = conn.execute("SELECT COUNT(*) FROM hourly_counts").fetchone()[0]
            turns.append((left, hours))

    waiting = []

    def before(text):
        if text.startswith("DELETE FROM `daily_counts`"):
            waiting.append(asyncio.create_task(another_write()))

    with patch.object(S, "DELETE_BATCH", 3, create=True), watched(db, before) as ran:
        deleted = await db.delete_by_id(ALICE, "user")
    await asyncio.gather(*waiting)
    counted = [held for text, held in ran if text.startswith("SELECT COUNT(*)")]
    check(counted and not any(counted), f"no count holds the flush lock ({sum(counted)} of {len(counted)} did)")
    check(all(held for text, held in ran if text.startswith("DELETE")), "every delete does")
    check(
        len(turns) > 1 and turns[0] == (4, 0),
        f"a write that waits gets its turn after one batch, with the hours of all the days gone already ({turns})",
    )
    check(
        deleted.removed == {"daily_counts": 7, "hourly_counts": 5, "server": 2},
        f"the batches add up ({deleted.removed})",
    )


async def what_was_written_meanwhile_goes():
    """The swear jar's daily pay, let in between two tables, writes a balance from days that are deleted a moment later: that goes too."""
    for passes, left_behind in ((S.DELETE_PASSES, 0), (1, 1)):
        db, conn = make_db()
        fill(conn)
        conn.execute("INSERT INTO jar_days (guild_id, user_id, day, messages) VALUES (?, ?, 100, 50)", (G, ALICE))
        conn.execute("REPLACE INTO jar_settings (guild_id, enabled, processed_day) VALUES (?, 1, 99)", (G,))
        conn.commit()
        paying = []

        def before(text):
            if text.startswith("DELETE") and not paying:
                paying.append(asyncio.create_task(db.jar_credit_day(G, 100, 1, lambda streak: 5)))

        with patch.object(S, "DELETE_PASSES", passes), watched(db, before):
            await db.delete_by_id(ALICE, "user")
        paid = await paying[0]
        left = conn.execute("SELECT COUNT(*) FROM jar_members WHERE user_id = ?", (ALICE,)).fetchone()[0]
        check(
            paid == [(ALICE, 1)] and left == left_behind,
            f"with {passes} looks for rows, {left} of the balances written meanwhile stay",
        )


async def breaking_off_partway():
    """A deletion that fails partway has deleted some tables for good, and what it noted is exactly that."""
    db, conn = make_db()
    fill(conn)
    conn.execute("INSERT INTO jar_members (guild_id, user_id, balance) VALUES (?, ?, 5)", (G, ALICE))
    conn.commit()

    def before(text):
        if text.startswith("DELETE FROM `server`"):
            raise OSError("gone")

    deleted = S.Deleted()
    with watched(db, before), contextlib.suppress(OSError):
        await S.delete(make_bot(db), ALICE, "user", deleted)
    left = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (ALICE,)).fetchone()[0]
        for table in ("daily_counts", "jar_members", "server")
    }
    check(left == {"daily_counts": 0, "jar_members": 0, "server": 2}, f"what went before the failure is gone ({left})")
    check(deleted.removed == {"daily_counts": 2, "jar_members": 1}, f"and only that is noted ({deleted.removed})")
    check(deleted.broke_off and deleted.unfinished, "with the deletion marked unfinished")
    await S.delete(make_bot(db), ALICE, "user", deleted)
    check(not deleted.broke_off and deleted.removed.get("server") == 2, "running it again finishes it")


# The tables that are about nobody in particular, or that the owner's commands read by name (the bans).
ABOUT_NOBODY = {"analytics_daily_global", "blacklist", "db_meta"}
# The columns that hold an ID the search leaves alone: a channel's, a role's or a message's, and the bans' own two.
OTHER_IDS = {
    "channel_id",
    "alert_channel_id",
    "status_channel_id",
    "role_id",
    "clean_role_id",
    "potty_role_id",
    "message_id",
    "status_message_id",
    "before_id",
    "target_id",
    "added_by",
}


async def a_new_table_is_searched_too():
    """The search goes by `user_id` and `guild_id` alone, so a table that names a person or a server under another name, or as text, would be left out of every export and deletion."""
    _, conn = make_db()
    columns = wc_sqlite_db.schema_columns(conn)
    tables = {table for table, _, _ in columns}
    searched = {table for table, column, kind in columns if column in ("user_id", "guild_id") and kind == "bigint"}
    check(
        tables - searched == ABOUT_NOBODY,
        f"every table has a BIGINT `user_id` or `guild_id` ({len(tables)} tables, without: {sorted(tables - searched)})",
    )
    odd = {
        f"{table}.{column}"
        for table, column, kind in columns
        if column.endswith(("_id", "_by"))
        and column not in OTHER_IDS
        and (column not in ("user_id", "guild_id") or kind != "bigint")
    }
    check(not odd, f"and no column holds an ID under a name the search doesn't know ({sorted(odd)})")
    defined = {
        D.CREATED_TABLE.match(statement.strip()).group(1)
        for module in pkgutil.iter_modules(cogs.utils.__path__)
        for name, value in vars(importlib.import_module(f"cogs.utils.{module.name}")).items()
        if name.endswith("SCHEMA") and isinstance(value, tuple)
        for statement in value
    }
    check(
        defined == tables,
        f"every table a schema defines is made at the start, and so searched here ({len(defined)}, differing: {sorted(defined ^ tables)})",
    )


def fill_every_table(conn, user_id, guild_id):
    """One row in every table that is about someone or a server, for this user in this server. Returns the tables it wrote to."""
    filled = set()
    for table in {table for table, _, _ in wc_sqlite_db.schema_columns(conn)} - ABOUT_NOBODY:
        row = {}
        for _, column, kind, needed, default, key in conn.execute(f"PRAGMA table_info(`{table}`)").fetchall():
            if column in ("user_id", "guild_id"):
                row[column] = user_id if column == "user_id" else guild_id
            elif (needed or key) and default is None:
                # Different for each server, for the tables whose key is a message or a token.
                row[column] = guild_id % 1000 if "INT" in kind.upper() else f"x{guild_id}"
        names = ", ".join(f"`{name}`" for name in row)
        conn.execute(f"INSERT INTO `{table}` ({names}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        filled.add(table)
    conn.commit()
    return filled


def about(conn, column, target_id):
    """The tables with a row whose `column` is this ID."""
    return {
        table
        for table, name, _ in wc_sqlite_db.schema_columns(conn)
        if name == column
        and conn.execute(f"SELECT 1 FROM `{table}` WHERE `{column}` = ?", (target_id,)).fetchone() is not None
    }


async def every_table_is_emptied():
    """With a row in every table the bot has, a deletion leaves nothing of the user or the server but the kept lists, and everyone else's rows."""
    kept = {kept.table for kept in S.KEPT_ROWS.values()}
    reached = set()
    for kind, column, target_id, may_stay in (("User", "user_id", ALICE, kept), ("Server", "guild_id", G, set())):
        db, conn = make_db()
        filled = fill_every_table(conn, ALICE, G) | fill_every_table(conn, BOB, G2)
        theirs = about(conn, column, target_id)
        reached |= theirs
        others = about(conn, "user_id", BOB), about(conn, "guild_id", G2)
        found = await db.find_by_id(target_id, kind.lower())
        check(
            {table.name for table in found.tables} == theirs,
            f"a {kind.lower()} is found in all {len(theirs)} tables that name one",
        )
        await delete(make_bot(db, users={ALICE, BOB}, guilds={G, G2}), kind, target_id)
        left = about(conn, column, target_id)
        check(theirs and left <= may_stay, f"and deleted from all of them that aren't kept (left in {sorted(left)})")
        check((about(conn, "user_id", BOB), about(conn, "guild_id", G2)) == others, "and nobody else lost a row")
    check(filled == reached, f"between them they reach every table there is a row in ({len(filled)})")


async def the_stats_panel_command():
    """/owner stats_panel from the first post to the removal: what it answers each time, what the table then says and which messages are still in Discord."""
    db, conn = make_db()
    bot = make_bot(db)
    there, posted = set(), []

    class Place:
        """A text channel that knows which of its messages are still there."""

        def __init__(self, channel_id, **lacking):
            self.id, self.mention = channel_id, f"<#{channel_id}>"
            self.guild = SimpleNamespace(id=HOME, me=object())
            self.permissions = discord.Permissions.all()
            self.permissions.update(**lacking)

        def permissions_for(self, member):
            return self.permissions

    first, second, closed = Place(CHANNEL), Place(CHANNEL + 1), Place(CHANNEL + 2, attach_files=False)
    bot.get_channel = {place.id: place for place in (first, second, closed)}.get

    async def send(channel, now, picture):
        posted.append(900000000000000000 + len(posted))
        there.add((channel.id, posted[-1]))
        return SimpleNamespace(id=posted[-1])

    async def take_down(channel, message_id):
        there.discard((channel.id, message_id))

    async def ask(channel=None, remove=False):
        asked = Press()
        await O.OwnerCog.stats_panel.callback(O.OwnerCog(bot), asked, channel, remove)
        return asked

    asked = await ask(first)
    check(len(asked.shown) == 1 and "isn't loaded" in asked.text, "without its module the command says so")
    cog = StatsPanel(bot)
    bot.get_cog = {"StatsPanel": cog}.get
    cog._draw, cog._send, cog._delete_message = AsyncMock(return_value=(None, None)), send, take_down
    for what, options, says, place in (
        ("nothing posted yet", {}, "No stats panel here", None),
        ("nothing to remove", {"remove": True}, "Nothing to remove", None),
        ("a channel it can't post in", {"channel": closed}, "Can't post there", None),
        ("the first post", {"channel": first}, "Posted in", first),
        ("where it is", {}, f"It's in <#{first.id}>", first),
        ("a channel and remove at once", {"channel": second, "remove": True}, "not both", first),
        ("a move", {"channel": second}, "Moved to", second),
        ("the removal", {"remove": True}, "Stats panel removed", None),
    ):
        asked = await ask(**options)
        saved = conn.execute("SELECT guild_id, channel_id, message_id FROM stats_panels").fetchall()
        want = [(HOME, place.id, posted[-1])] if place else []
        check(
            says in asked.text and saved == want and there == {row[1:] for row in want},
            f"{what}: {asked.text.splitlines()[-1][:70]!r}, saved {saved}, in Discord {sorted(there)}",
        )
    with patch.object(db, "stats_panel", AsyncMock(side_effect=OSError("gone"))):
        asked = await ask()
    check("The database didn't answer" in asked.text, f"with the database out of reach it says so ({asked.text!r})")


async def main() -> int:
    for case in (
        the_stats_panel_command,
        a_new_table_is_searched_too,
        every_table_is_emptied,
        only_the_right_kind,
        waiting_counts_go_by_kind,
        wrong_ids_are_named,
        deleted_accounts,
        discord_out_of_reach,
        a_press_discord_never_took,
        a_result_that_cant_be_shown,
        an_upload_discord_refuses,
        views_and_odd_names,
        rows_that_come_and_go,
        lists_that_change_meanwhile,
        every_cog_forgets,
        the_ban_is_theirs_too,
        big_exports_stop_early,
        exports_that_fit_are_read,
        memory_goes_without_rows,
        the_database_s_copies_go_without_rows,
        a_cog_that_never_answers,
        counting_goes_on_while_it_deletes,
        what_was_written_meanwhile_goes,
        breaking_off_partway,
    ):
        try:
            await case()
        except Exception as error:
            check(False, f"{case.__name__} raised {type(error).__name__}: {error}")
    print(f"\nFAILED: {len(FAILS)} checks" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
