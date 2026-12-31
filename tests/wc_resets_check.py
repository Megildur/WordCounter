"""The resets of counts and the swear jar (resets.py), run on the real database methods over SQLite: what each deletes, that a clock set back never moves a marker back, that a channel's reset stays a handful of statements however many members it has, which analyses refuse a reset, which resets the dashboard's pages show as open meanwhile, and what the cogs forget around it.

Run: .venv\\Scripts\\python.exe tests\\wc_resets_check.py
"""

import ast
import asyncio
import os
import pathlib
import re
import sys
import types
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import live_site  # noqa: E402
import wc_sqlite_db  # noqa: E402
import web as wc_web  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import mysql as M  # noqa: E402
from cogs.utils import resets  # noqa: E402
from cogs.utils.server_settings import ANALYSIS_BUSY_MESSAGE, ANALYSIS_SAVED_MESSAGE, analysis_state  # noqa: E402
from web import core  # noqa: E402

FAILS = []
GUILD, OTHER_GUILD = 1, 2
GENERAL, STAFF = 50, 51


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def rows(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


async def markers_never_go_back():
    """The clock of the host is set back now and then. A marker that went back with it would leave the messages in between counted as if the reset, or the rule change, had come before them."""
    now = 1_800_000_000.0
    db, conn = make_db()
    conn.execute("INSERT INTO keyword (guild_id, keyword) VALUES (1, 'bruh')")
    with mock.patch.object(M.time, "time", lambda: now):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": True})
        await db.save_keyword_rule(GUILD, D.KeywordRule("bruh", case_sensitive=True))
        await db.reset_counts(GUILD, 7)

    def stamps():
        return {
            "the server's reset": rows(conn, "SELECT reset_at FROM count_resets WHERE user_id = 0")[0][0],
            "a member's reset": rows(conn, "SELECT reset_at FROM count_resets WHERE user_id = 7")[0][0],
            "the settings": int(rows(conn, "SELECT value FROM guild_settings WHERE name = 'rules_at'")[0][0]),
            "a keyword's rule": rows(conn, "SELECT rules_at FROM keyword")[0][0],
        }

    first = stamps()
    check(all(first.values()), f"each marker is set ({first})")
    with mock.patch.object(M.time, "time", lambda: now - 5):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": False})
        await db.save_keyword_rule(GUILD, D.KeywordRule("bruh", case_sensitive=False))
        await db.reset_counts(GUILD, 7)
    for name, stamp in stamps().items():
        check(stamp >= first[name], f"with the clock set back 5 s, the marker of {name} doesn't go back")
    with mock.patch.object(M.time, "time", lambda: now - 5):
        await db.apply_preset(GUILD, "keywords_only")
    check(stamps()["a keyword's rule"] >= first["a keyword's rule"], "nor does a keyword's when a preset changes it")
    with mock.patch.object(M.time, "time", lambda: now + 60):
        await db.reset_counts(GUILD)
        await db.save_settings(GUILD, {"count_bots": True})
    later = stamps()
    check(
        later["the server's reset"] > first["the server's reset"] and later["the settings"] > first["the settings"],
        "and a later reset or change moves it on",
    )


def seed_channels(conn, members):
    """Counts of `members` people in two channels, two keywords each, with the totals per person that belong to them."""
    keywords = ("bruh", "Bruh")
    for channel_table, user_table in D.METRIC_TABLES.values():
        column, total = D.COUNT_TABLES[channel_table][1], D.COUNT_TABLES[user_table][1]
        for guild in (GUILD, OTHER_GUILD):
            for user in range(100, 100 + members):
                conn.executemany(
                    f"INSERT INTO {channel_table} (guild_id, user_id, channel_id, {column}) VALUES (?, ?, ?, ?)",
                    [(guild, user, GENERAL, 10), (guild, user, STAFF, 0 if user % 2 else 4)],
                )
                conn.execute(
                    f"INSERT INTO {user_table} (guild_id, user_id, {total}) VALUES (?, ?, ?)",
                    (guild, user, 10 if user % 2 else 14),
                )
    for guild in (GUILD, OTHER_GUILD):
        for user in range(100, 100 + members):
            for index, keyword in enumerate(keywords, 1):
                conn.executemany(
                    "INSERT INTO keyword_channel (guild_id, user_id, channel_id, keyword, count) VALUES (?, ?, ?, ?, ?)",
                    [(guild, user, GENERAL, keyword, 3 * index), (guild, user, STAFF, keyword, index)],
                )
                conn.execute(
                    "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, ?, ?)",
                    (guild, user, keyword, 4 * index),
                )
    conn.commit()


async def channel_reset():
    """A channel's reset takes what the channel held off each member's totals, in a number of statements that doesn't grow with the channel."""
    sent = []
    real = wc_sqlite_db.SqliteSession.run_many

    async def counted(self, statements):
        sent.append(len(statements))
        return await real(self, statements)

    sizes = {}
    for members in (2, 60):
        db, conn = make_db()
        seed_channels(conn, members)
        sent.clear()
        with mock.patch.object(wc_sqlite_db.SqliteSession, "run_many", counted):
            await db.reset_counts(GUILD, None, GENERAL)
        sizes[members] = sum(sent)
        for metric, (channel_table, user_table) in D.METRIC_TABLES.items():
            total = D.COUNT_TABLES[user_table][1]
            left = rows(conn, f"SELECT user_id, {total} FROM {user_table} WHERE guild_id = 1 ORDER BY user_id")
            check(
                left == [(user, 4) for user in range(100, 100 + members) if not user % 2],
                f"{members} members, {metric}: totals lose the channel's part, and members left with nothing go",
            )
            check(
                not rows(conn, f"SELECT 1 FROM {channel_table} WHERE guild_id = 1 AND channel_id = ?", GENERAL)
                and len(rows(conn, f"SELECT 1 FROM {channel_table} WHERE guild_id = 1")) == members,
                f"{members} members, {metric}: the channel's rows go and the other channel's stay",
            )
            check(
                len(rows(conn, f"SELECT 1 FROM {user_table} WHERE guild_id = 2 AND {total} >= 10")) == members,
                f"{members} members, {metric}: another server with the same channel ID isn't touched",
            )
        check(
            rows(conn, "SELECT keyword, count, COUNT(*) FROM keyword_user WHERE guild_id = 1 GROUP BY 1, 2 ORDER BY 1")
            == [("Bruh", 2, members), ("bruh", 1, members)],
            f"{members} members: each spelling of a keyword loses its own part",
        )
    check(
        sizes[2] == sizes[60] <= 30,
        f"the reset of a channel sends as many statements for 60 members as for 2 ({sizes})",
    )

    db, conn = make_db()
    seed_channels(conn, 4)
    await db.reset_counts(GUILD, 100, GENERAL)
    check(
        rows(conn, "SELECT user_id, count FROM server WHERE guild_id = 1 ORDER BY user_id")
        == [(100, 4), (101, 10), (102, 14), (103, 10)]
        and rows(conn, "SELECT count FROM keyword_user WHERE guild_id = 1 AND keyword = 'bruh' ORDER BY user_id")
        == [(1,), (4,), (4,), (4,)],
        "one member's reset in one channel changes that member's totals only",
    )
    conn.execute("UPDATE server SET count = 3 WHERE guild_id = 1 AND user_id = 102")
    conn.commit()
    await db.reset_counts(GUILD, None, GENERAL)
    check(
        rows(conn, "SELECT user_id, count FROM server WHERE guild_id = 1") == [(100, 4)],
        "a total smaller than the channel's count ends at zero and goes, never below it",
    )


class Cogs:
    """A bot whose cogs write down what a reset asks of them, in order, with whether that was before anything was deleted or after."""

    def __init__(self, db, conn, running=()):
        self.db, self.conn, self.asked = db, conn, []
        self.cogs = {
            "AnalyzeChat": types.SimpleNamespace(running_guilds=set(running)),
            "VoiceTime": types.SimpleNamespace(forget_where=self.note("voice")),
            "SwearJar": types.SimpleNamespace(
                forget=self.note("jar"),
                forget_member=self.note("jar member"),
                invalidate=self.note("jar refresh"),
                take_clean_role=self.take_clean_role,
            ),
            "ServerBanner": types.SimpleNamespace(refresh_soon=self.note("banner")),
        }
        self.roles_taken = []

    async def take_clean_role(self, guild_id, user_id):
        self.roles_taken.append((guild_id, user_id, len(held(self.conn))))

    def get_cog(self, name):
        return self.cogs.get(name)

    def note(self, what):
        return lambda *args: self.asked.append((what, *args, "before" if len(held(self.conn)) == 2 else "after"))


def held(conn):
    """Everything the resets here can delete: member 7's counts and jar in the server."""
    return rows(conn, "SELECT 1 FROM server WHERE guild_id = 1 AND user_id = 7") + rows(
        conn, "SELECT 1 FROM jar_members WHERE guild_id = 1 AND user_id = 7"
    )


# Each reset with the kinds of saved run that refuse it, and what it asks the cogs to forget before the delete and again after it.
RESETS = {
    "reset_counts, one member": (
        lambda bot: resets.reset_counts(bot, GUILD, user_id=7),
        ("server", "member", "swears"),
        [("voice", GUILD, 7, None)],
        [("banner", GUILD)],
    ),
    "reset_counts, one channel": (
        lambda bot: resets.reset_counts(bot, GUILD, channel_id=GENERAL),
        ("server", "member", "swears"),
        [("voice", GUILD, None, GENERAL)],
        [("banner", GUILD)],
    ),
    "allow_reanalysis": (
        lambda bot: resets.allow_reanalysis(bot, GUILD),
        ("server", "member", "swears"),
        [],
        [("banner", GUILD)],
    ),
    "reset_jar_member": (
        lambda bot: resets.reset_jar_member(bot, GUILD, 7),
        ("swears",),
        [("jar member", GUILD, 7)],
        [("jar refresh", GUILD)],
    ),
    "reset_jar_all": (lambda bot: resets.reset_jar_all(bot, GUILD), ("swears",), [("jar", GUILD)], []),
    "wipe_server, stats": (
        lambda bot: resets.wipe_server(bot, GUILD, counts=True, jar=False),
        (),
        [("voice", GUILD, None, None)],
        [("banner", GUILD), ("jar refresh", GUILD)],
    ),
    "wipe_server, jar": (
        lambda bot: resets.wipe_server(bot, GUILD, counts=False, jar=True),
        (),
        [("jar", GUILD)],
        [],
    ),
    "wipe_server, both": (
        lambda bot: resets.wipe_server(bot, GUILD, counts=True, jar=True),
        (),
        [("voice", GUILD, None, None), ("jar", GUILD)],
        [("banner", GUILD), ("jar refresh", GUILD)],
    ),
}
KINDS = ("server", "member", "swears")


def one_member():
    db, conn = make_db()
    conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (1, 7, 10)")
    table = next(channels for channels, users in D.METRIC_TABLES.values() if users == "server")
    column = D.COUNT_TABLES[table][1]
    conn.execute(f"INSERT INTO {table} (guild_id, user_id, channel_id, {column}) VALUES (1, 7, ?, 10)", (GENERAL,))
    conn.execute("INSERT INTO jar_members (guild_id, user_id, balance, fines) VALUES (1, 7, -5, 5)")
    conn.commit()
    return db, conn


def reset_buttons(page: str) -> dict[str, bool]:
    """Which reset forms of a page are open (True) or have their button switched off, by the form's action."""
    found = {}
    for form in re.findall(r"<form method=\"post\".*?</form>", page, re.S):
        action = re.search(r'name="action" value="(\w+)"', form)
        if action is None:
            continue
        action = action[1]
        for button in re.findall(r"<button[^>]*btn--danger-solid[^>]*>", form):
            what = re.search(r'name="what" value="(\w+)"', button)
            found[f"{action} {what[1]}" if what else action] = "disabled" not in button
    return found


async def website():
    """The dashboard's pages switch off the resets an analysis would refuse and no others, say whether it is running or saved, and a form sent anyway gets the same answer."""
    counts_resets = {"reset_member", "reanalyze_member", "reset_channel", "reanalyze_all"}
    jar_resets = {"reset_jar", "jar_reset"}
    others = {"tracking_off", "reset_server stats", "reset_server jar", "reset_server both"}
    for running, kind in ((False, None), *((False, kind) for kind in KINDS), (True, "server")):
        bot = live_site.live_bot(
            live_site.guild_payload(
                GUILD,
                [live_site.member_payload(42, 10), live_site.member_payload(8)],
                [live_site.role_payload(10, live_site.MANAGE_SERVER)],
            )
        )
        cog = types.SimpleNamespace(running_guilds={GUILD} if running else set())
        bot.get_cog = lambda name, cog=cog: cog if name == "AnalyzeChat" else None
        bot.conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (1, 101)")
        bot.conn.execute("INSERT INTO jar_settings (guild_id, enabled) VALUES (1, 1)")
        bot.conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (1, 8, 10)")
        bot.conn.commit()
        if kind:
            await bot.db.start_analysis_run(GUILD, kind, 0, None, None, [])
        closed = set()
        if running or kind:
            closed |= counts_resets
        if running or kind == "swears":
            closed |= jar_resets
        if running:
            closed |= others
        label = "while an analysis runs" if running else f"with {kind or 'no'} run saved"
        async with TestClient(TestServer(wc_web.create_app(bot))) as client:
            headers, csrf = live_site.sign_in(bot, 42)
            seen = {}
            for path in ("settings", "members/8", "swearjar"):
                page = await (await client.get(f"/dashboard/{GUILD}/{path}", headers=headers)).text()
                buttons = {k: v for k, v in reset_buttons(page).items() if k in counts_resets | jar_resets | others}
                seen |= buttons
                here = page.split("</header>", 1)[-1]
                says = ("An analysis is running" in here, "An interrupted analysis is saved" in here)
                notice = any(action in closed for action in buttons)
                check(
                    says == (notice and running, notice and not running),
                    f"/{path} {label}: the notice says running, saved = {says}",
                )
            check(
                {action for action, is_open in seen.items() if not is_open} == closed
                and set(seen) == counts_resets | jar_resets | others,
                f"the dashboard {label}: closed are {sorted(a for a, is_open in seen.items() if not is_open)}",
            )
            for path, action, channel in (("members/8", "reset_member", ""), ("members/8", "reset_jar", "")):
                answer = await client.post(
                    f"/dashboard/{GUILD}/{path}",
                    headers=headers,
                    data={"csrf": csrf, "action": action, "channel": channel, "confirm": "yes"},
                    allow_redirects=False,
                )
                code = re.search(r"msg=(\w+)", answer.headers.get("Location", "")) or [None, None]
                done = "jar_reset" if action == "reset_jar" else "counts_reset"
                expected = done if action not in closed else "busy" if running else "analysis_saved"
                check(code[1] == expected, f"{action} {label} answers {code[1]} (expected {expected})")
    check(
        core.MESSAGES["analysis_saved"] == ("error", ANALYSIS_SAVED_MESSAGE)
        and core.MESSAGES["busy"] == ("error", ANALYSIS_BUSY_MESSAGE),
        "each answer has its own sentence on the website, the same as in Discord",
    )


async def refusals():
    """No reset runs while an analysis would write back what it deletes, and one that is refused leaves the cogs' own counts alone."""
    for name, (reset, refused_by, _, _) in RESETS.items():
        db, conn = one_member()
        bot = Cogs(db, conn, running=[GUILD])
        said = await reset(bot)
        check(
            said == ANALYSIS_BUSY_MESSAGE and len(held(conn)) == 2 and not bot.asked,
            f"{name}: refused while an analysis runs, with nothing deleted or forgotten ({said!r}, {bot.asked})",
        )
        db, conn = one_member()
        check(await reset(Cogs(db, conn, running=[OTHER_GUILD])) is None, f"{name}: not by another server's analysis")
        for kind in KINDS:
            db, conn = one_member()
            await db.start_analysis_run(GUILD, kind, 0, None, None, [])
            bot = Cogs(db, conn)
            said = await reset(bot)
            if kind in refused_by:
                check(
                    said == ANALYSIS_SAVED_MESSAGE and len(held(conn)) == 2 and not bot.asked,
                    f"{name}: refused while a {kind} run is saved, which isn't called a running one ({said!r}, {bot.asked})",
                )
            else:
                check(said is None and len(held(conn)) < 2, f"{name}: a saved {kind} run doesn't refuse it ({said!r})")

        # An analysis that starts, and saves its run, while the reset waits for the server's lock.
        db, conn = one_member()
        bot = Cogs(db, conn)
        async with db._guild_lock(GUILD):
            waiting = asyncio.create_task(reset(bot))
            await asyncio.sleep(0.01)
            bot.cogs["AnalyzeChat"].running_guilds.add(GUILD)
        said = await waiting
        check(
            said == ANALYSIS_BUSY_MESSAGE and len(held(conn)) == 2 and not bot.asked,
            f"{name}: refused when an analysis starts while it waits its turn ({said!r}, {bot.asked})",
        )
    # A page shows which resets are open from analysis_state, so it has to agree with what refuses them.
    for kind in (None, *KINDS):
        db, conn = one_member()
        if kind:
            await db.start_analysis_run(GUILD, kind, 0, None, None, [])
        state = await analysis_state(Cogs(db, conn), GUILD)
        counts = kind in RESETS["reset_counts, one member"][1]
        jar = kind in RESETS["reset_jar_all"][1]
        check(
            (state.running, state.saved, state.refuses_counts, state.refuses_jar) == (False, kind, counts, jar),
            f"the state of a server with {kind or 'no'} run saved: {state}, {state.refuses_counts}, {state.refuses_jar}",
        )
        state = await analysis_state(Cogs(db, conn, running=[GUILD]), GUILD)
        check(
            state.running and state.refuses_counts and state.refuses_jar,
            f"with {kind or 'no'} run saved and one running, every reset is closed",
        )

    db, conn = one_member()
    await db.start_analysis_run(GUILD, "server", 0, None, None, [])
    await resets.wipe_server(Cogs(db, conn), GUILD, counts=True, jar=False)
    check(not rows(conn, "SELECT 1 FROM analysis_runs"), "a reset of the stats and settings deletes the saved run")


async def forgets():
    """What the cogs hold is dropped before the delete and again after it, also when the answer to the commit was lost."""
    for name, (reset, _, dropped, refreshed) in RESETS.items():
        for lost in (False, True):
            db, conn = one_member()
            bot = Cogs(db, conn)
            raised = None
            if lost:
                kind = wc_sqlite_db.SqliteSession
                real = kind.commit

                async def commit(self, real=real):
                    await real(self)
                    raise M.LostCommit(2013, "Lost connection")

                with mock.patch.object(kind, "commit", commit):
                    try:
                        await reset(bot)
                    except M.LostCommit as error:
                        raised = error
            else:
                await reset(bot)
            firsts = [entry[:-1] for entry in bot.asked[: len(dropped)]]
            seconds = [entry[:-1] for entry in bot.asked[len(dropped) :]]
            moments = [entry[-1] for entry in bot.asked]
            check(
                firsts == dropped
                and seconds == dropped + refreshed
                and moments == ["before"] * len(firsts) + ["after"] * len(seconds)
                and lost is (raised is not None),
                f"{name}{', the answer to its commit lost' if lost else ''}: forgets before and after, then refreshes ({bot.asked})",
            )
            role_goes = [(GUILD, 7, 1)] if name == "reset_jar_member" and not lost else []
            check(
                bot.roles_taken == role_goes,
                f"{name}: the clean streak role goes only with one member's jar, once it is deleted ({bot.roles_taken})",
            )
    db, conn = one_member()
    bot = Cogs(db, conn)
    try:
        await resets.reset_jar_member(bot, GUILD, None)
        refused = None
    except ValueError as error:
        refused = error
    check(refused is not None and len(held(conn)) == 2, "a member's jar reset without a member never means everyone")
    bare = types.SimpleNamespace(db=db, get_cog=lambda name: None)
    said = [await reset(bare) for reset, *_ in RESETS.values()]
    check(not any(said), f"every reset also works with none of those cogs loaded ({said})")


def one_way_in():
    """Only resets.py calls the database's resets, so no button or page can leave out what goes around them."""
    methods = {"reset_counts", "allow_reanalysis", "jar_reset_members", "reset_entire_server"}
    root = pathlib.Path(__file__).resolve().parent.parent
    called, through = [], set()
    for path in sorted([*root.glob("*.py"), *root.glob("cogs/**/*.py"), *root.glob("web/**/*.py")]):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            owner = node.func.value
            if isinstance(owner, ast.Name) and owner.id == "resets":
                through.add(node.func.attr)
            elif node.func.attr in methods:
                called.append((path.name, node.func.attr))
    check(
        set(called) == {("resets.py", method) for method in methods},
        f"the database's resets are called from resets.py and nowhere else ({called})",
    )
    offered = {"reset_counts", "allow_reanalysis", "reset_jar_member", "reset_jar_all", "wipe_server"}
    check(through >= offered, f"and each function of resets.py is in use ({sorted(through)})")


async def main():
    await markers_never_go_back()
    await channel_reset()
    await website()
    await refusals()
    await forgets()
    one_way_in()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


asyncio.run(main())
