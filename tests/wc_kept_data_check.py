"""The kept-data exception: deleting a user's data keeps the servers' choices not to count them (their place on a server's "don't count this member" list and on the list of members a keyword leaves out) and deletes everything else, a keyword's "only these members" list included; deleting a server's ID deletes all of its lists. The member stays uncounted after the deletion, with the cached rules dropped and read again. /owner delete_data, its result and /owner kept_data say what stayed, the export marks it, and /kept_data shows a member, privately, what names them: this server's lists by keyword, other servers only counted. The texts that describe it (Privacy Policy, Terms, /help, the settings hints) say the same.

Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_kept_data_check.py
"""

import ast
import asyncio
import json
import os
import re
import sys
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")
# /owner registers only in the servers listed here, and refuses to load without one.
os.environ["ALLOWED_GUILDS"] = os.environ.get("ALLOWED_GUILDS") or "111111111111111111"

import discord  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
import OwnerCommands as O  # noqa: E402
from cogs import counter as CT  # noqa: E402
from cogs import kept_data as K  # noqa: E402
from cogs.utils import config as CFG  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils import stored_data as S  # noqa: E402

FAILS = []
# Discord-sized IDs, so a server's ID can't turn up inside another number in a reply's text.
G, G2, G3 = 210000000000000001, 220000000000000002, 230000000000000003
GONE, OTHER, FRESH = 710000000000000007, 810000000000000008, 910000000000000009


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def text_of(item):
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


def rows(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


def interaction(guild_id=None, user_id=1):
    state = {"done": False}

    async def defer(**_):
        state["done"] = True

    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, name="G") if guild_id else None,
        guild_id=guild_id,
        channel=None,
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(
            is_done=lambda: state["done"], defer=AsyncMock(side_effect=defer), send_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
    )


async def rule(db, guild_id, keyword, mode, users):
    current = (await db.get_rules(guild_id)).keyword(keyword)
    problem = await db.save_keyword_rule(guild_id, replace(current, people_mode=mode, users=frozenset(users)))
    assert problem is None, problem


async def setup():
    """GONE is ignored in G and G2, left out of keyword `skip` in G and G3, and picked by `only` (G and G3) and by `free` (count everyone, a stale list); OTHER is on the same lists. Both have counts in every server."""
    db, conn = make_db()
    for guild_id in (G, G2, G3):
        await db.enable_whole_server(guild_id)
        await db.add_keywords(guild_id, ["skip", "only", "free"])
    await db.save_settings(G, {}, ignored_users=[GONE, OTHER])
    await db.save_settings(G2, {}, ignored_users=[GONE])
    for guild_id in (G, G3):
        await rule(db, guild_id, "skip", "ignore", [GONE, OTHER])
        await rule(db, guild_id, "only", "only", [GONE, OTHER])
    conn.execute("INSERT INTO keyword_users (guild_id, keyword, user_id) VALUES (?, 'free', ?)", (G, GONE))
    for guild_id in (G, G2, G3):
        for user_id in (GONE, OTHER):
            conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 5)", (guild_id, user_id))
            conn.execute(
                "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (?, ?, 5, 20261208, 'words', 5)",
                (guild_id, user_id),
            )
            conn.execute(
                "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, 'skip', 2)",
                (guild_id, user_id),
            )
            conn.execute(
                "INSERT INTO analyzed_users (user_id, guild_id, analyzed_at) VALUES (?, ?, 1)", (user_id, guild_id)
            )
    # G still shows the update note, and both members have seen it.
    conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, 'update_notice', '1')", (G,))
    conn.executemany(
        "INSERT INTO update_notice_seen (guild_id, user_id, seen_at) VALUES (?, ?, 0)", [(G, GONE), (G, OTHER)]
    )
    conn.commit()
    db.forget_kept()
    db._remember_notice_seen((G, GONE))
    db._remember_notice_seen((G, OTHER))
    return db, conn


def statics():
    check(
        S.deleted_rows("count_ignored_users", "server") == "`guild_id` = ?"
        and S.deleted_rows("count_ignored_users", "user") is None,
        "a server's \"don't count this member\" rows go only with the server's own ID",
    )
    where = S.deleted_rows("keyword_users", "user")
    check(
        S.deleted_rows("keyword_users", "server") == "`guild_id` = ?"
        and where.startswith("`user_id` = ? AND NOT EXISTS")
        and "people_mode = 'ignore'" in where,
        f"a keyword's member rows go with the server's ID, or with the member's unless the keyword leaves its members out ({where[:60]}…)",
    )
    check(
        S.deleted_rows("server", "user") == "`user_id` = ?" and S.deleted_rows("server", "server") == "`guild_id` = ?",
        "every other table deletes every row with the ID in the column for its kind",
    )
    check(
        all("?" not in kept.keeps for kept in S.KEPT_ROWS.values()),
        "a kept condition takes no `?`, so each statement keeps its one ID",
    )


async def deletion():
    db, conn = await setup()
    found = await db.find_by_id(GONE, "user")
    check(
        found.kept() == {"count_ignored_users": 2, "keyword_users": 2},
        f"find_by_id counts what a deletion keeps: two ignore lists and `skip` in two servers ({found.kept()})",
    )
    check(found.left_to_delete, "and that there is more to delete")
    by_name = {table.name: table for table in found.tables}
    check(
        by_name["keyword_users"].count == 5 and by_name["keyword_users"].kept == 2,
        "keyword_users: 5 rows name the member (skip and only in two servers, free in one), 2 are kept",
    )

    view = O.DataConfirmView(SimpleNamespace(db=db), 1, O.Target(GONE, "user", None), found)
    shown = text_of(view)
    check(
        '**Stays:** 2 "don\'t count this member" entries and 2 keywords that leave this member out' in shown
        and "KEPT_POLICY" in shown,
        "the confirm panel says what stays and under which policy",
    )
    check(
        "`count_ignored_users`: 2 (all kept:" in shown and "`keyword_users`: 5 (2 kept:" in shown,
        "and marks the kept rows in its table list",
    )
    view.stop()

    await db.get_rules(G)
    check(G in db._rules_kept, "the server's rules are cached before the deletion")
    deleted = await db.delete_by_id(GONE, "user")
    check(
        deleted.kept == {"count_ignored_users": 2, "keyword_users": 2},
        f"the deletion reports what it kept ({deleted.kept})",
    )
    check(
        deleted.removed.get("keyword_users") == 3
        and deleted.removed.get("server") == 3
        and deleted.removed.get("analyzed_users") == 3,
        f"and deletes the rest: `only` and `free` lists, counts, analyzed markers ({deleted.removed})",
    )
    check(G not in db._rules_kept, "the cached rules are dropped, so the next message reads them again")
    check(
        deleted.removed.get("update_notice_seen") == 1
        and not rows(conn, "SELECT 1 FROM update_notice_seen WHERE user_id = ?", GONE),
        "that the member saw the update note is deleted: it isn't a kept exclusion",
    )
    check(
        (G, GONE) not in db._notice_seen
        and (G, OTHER) in db._notice_seen
        and rows(conn, "SELECT 1 FROM update_notice_seen WHERE user_id = ?", OTHER),
        "in memory too, and another member's stays",
    )
    check(
        rows(conn, "SELECT guild_id FROM count_ignored_users WHERE user_id = ? ORDER BY guild_id", GONE)
        == [(G,), (G2,)],
        "the member stays on both servers' \"don't count this member\" lists",
    )
    check(
        rows(conn, "SELECT guild_id, keyword FROM keyword_users WHERE user_id = ? ORDER BY guild_id, keyword", GONE)
        == [(G, "skip"), (G3, "skip")],
        "and on `skip`'s list of members it leaves out, and on no `only` or `free` list",
    )
    for table in ("server", "daily_counts", "keyword_user", "analyzed_users"):
        check(
            not rows(conn, f"SELECT 1 FROM {table} WHERE user_id = ?", GONE), f"every {table} row of the member is gone"
        )
    check(
        len(rows(conn, "SELECT 1 FROM server WHERE user_id = ?", OTHER)) == 3
        and len(rows(conn, "SELECT 1 FROM keyword_users WHERE user_id = ?", OTHER)) == 4,
        "another member's counts and lists are untouched",
    )
    check(
        rows(conn, "SELECT people_mode FROM keyword WHERE guild_id = ? AND keyword = 'skip'", G) == [("ignore",)],
        "the keyword rows themselves stay",
    )
    said = O.deleted_text(deleted)
    check(
        "Deleted " in said
        and 'Kept under the Privacy Policy\'s "What we keep after a deletion request" (`KEPT_POLICY`): 2 "don\'t count this member" entries and 2 keywords that leave this member out, kept so they aren\'t counted again.'
        in said,
        "the result says what was kept, under KEPT_POLICY, and why",
    )

    rules = await db.get_rules(G)
    check(
        GONE in rules.settings.ignored_users and GONE in rules.keyword("skip").users,
        "the rules read again still leave the member out",
    )

    again = await db.find_by_id(GONE, "user")
    check(
        not again.left_to_delete and again.kept() == deleted.kept,
        "afterwards nothing is left to delete but the kept rows",
    )
    report = "\n".join(S.report_lines(await db.find_by_id(GONE, "user", rows=True), "Everything"))
    check("2 rows of these stay after a deletion request" in report, "the export marks the rows a deletion keeps")
    second = await db.delete_by_id(GONE, "user")
    check(not second.removed and second.kept == deleted.kept, "a second deletion removes nothing and keeps the same")
    said = O.deleted_text(second)
    check(
        said.startswith("There were no rows left to delete.") and "Kept under" in said,
        "and its result still says what stayed",
    )
    return db, conn


async def owner_commands(db):
    cog = O.OwnerCog.__new__(O.OwnerCog)
    cog.bot = SimpleNamespace(db=db, cogs={})
    cog._target = AsyncMock(return_value=(O.Target(GONE, "user", None), ""))
    inter = interaction(G)
    await O.OwnerCog.delete_data.callback(cog, inter, "User", str(GONE))
    shown = text_of(inter.followup.send.call_args.kwargs["view"])
    check(
        "Nothing left to delete" in shown and "/owner kept_data" in shown,
        "/owner delete_data says only kept rows are left, instead of offering to delete them",
    )
    inter = interaction(G)
    await O.OwnerCog.kept_data.callback(cog, inter, "User", str(GONE))
    kwargs = inter.followup.send.call_args.kwargs
    shown = text_of(kwargs["view"])
    check(
        "Records WordCounter keeps" in shown
        and "2 \"don't count this member\" entries, kept so they aren't counted again" in shown
        and "2 keywords that leave this member out" in shown,
        "/owner kept_data lists the kept exclusions",
    )
    check(all(paragraph in shown for paragraph in S.KEPT_POLICY), "and quotes KEPT_POLICY word for word")
    check(not kwargs.get("ephemeral"), "and posts it in the channel, for the person's ticket")


async def still_uncounted(db, conn):
    """After the deletion, the member's new messages stay uncounted where a server ignores them, and `skip` stays uncounted for them where it leaves them out."""
    counter = CT.Counter.__new__(CT.Counter)
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    counter.alerts = SimpleNamespace(heard=lambda *a: None)
    counter.zones, counter.turns = {}, {}
    sent = [0]

    def message(guild_id, author_id, content):
        sent[0] += 1
        when = datetime.now(UTC) + timedelta(milliseconds=sent[0])
        return SimpleNamespace(
            id=discord.utils.time_snowflake(when),
            created_at=when,
            guild=SimpleNamespace(id=guild_id),
            channel=SimpleNamespace(id=5),
            content=content,
            attachments=[],
            stickers=[],
            webhook_id=None,
            is_system=lambda: False,
            author=SimpleNamespace(id=author_id, bot=False, roles=[]),
        )

    def words(guild_id, user_id):
        return conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM server WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        ).fetchone()[0]

    def said(guild_id, user_id, keyword):
        return conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM keyword_user WHERE guild_id = ? AND user_id = ? AND keyword = ?",
            (guild_id, user_id, keyword),
        ).fetchone()[0]

    await asyncio.sleep(0.01)
    with (
        patch.object(CT, "place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)),
        patch.object(CFG, "ACTIVITY_FLUSH_SECONDS", 0, create=True),
    ):
        for guild_id in (G, G2):
            await counter.on_message(message(guild_id, GONE, "skip only free hello"))
            check(
                words(guild_id, GONE) == 0,
                f"a server that ignores the member still doesn't count them after the deletion ({guild_id == G and 'G' or 'G2'})",
            )
        await counter.on_message(message(G, FRESH, "skip only free hello"))
        check(
            words(G, FRESH) == 4 and said(G, FRESH, "skip") == 1,
            "the same message from a member nobody ignores is counted, so the counter is on",
        )
        await counter.on_message(message(G3, GONE, "skip only free hello"))
        check(words(G3, GONE) == 4, "where only a keyword leaves the member out, their words count")
        check(said(G3, GONE, "skip") == 0, "but `skip` still leaves them out")
        check(said(G3, GONE, "only") == 0, "and `only`, which picked them, no longer counts them")
        check(said(G3, GONE, "free") == 1, "and a keyword that counts everyone counts them")


async def kept_data_command(db):
    entries = await db.kept_entries(GONE)
    check(
        [(e.guild_id, e.table, e.keyword) for e in entries]
        == [
            (G, "count_ignored_users", None),
            (G, "keyword_users", "skip"),
            (G2, "count_ignored_users", None),
            (G3, "keyword_users", "skip"),
        ],
        f"kept_entries lists every exclusion that names the member ({len(entries)})",
    )
    check(await db.kept_entries(FRESH) == [], "and nothing for a member nobody leaves out")

    cog = K.KeptData(SimpleNamespace(db=db))
    inter = interaction(G, GONE)
    await K.KeptData.kept_data.callback(cog, inter)
    check(
        inter.response.defer.call_args.kwargs.get("ephemeral") is True
        and inter.followup.send.call_args.kwargs.get("ephemeral") is True,
        "/kept_data answers privately",
    )
    shown = text_of(inter.followup.send.call_args.kwargs["view"])
    check(
        "**This server** doesn't count your messages" in shown and "keywords that leave you out:** `skip`" in shown,
        "in a server it names that server's lists, by keyword",
    )
    check(
        '**2 other servers:** 1 "don\'t count this member" list and 1 keyword that leaves you out.' in shown,
        "and only counts the other servers'",
    )
    check(str(G2) not in shown and str(G3) not in shown, "without naming them")
    check(
        "take you off a list in `/settings`" in shown and all(paragraph in shown for paragraph in S.KEPT_POLICY),
        "says how it is removed and quotes KEPT_POLICY",
    )
    check(inter.followup.send.call_args.kwargs["view"].is_finished(), "a reply with nothing to press")

    inter = interaction(None, GONE)
    await K.KeptData.kept_data.callback(cog, inter)
    shown = text_of(inter.followup.send.call_args.kwargs["view"])
    check(
        "This server" not in shown
        and '**3 servers:** 2 "don\'t count this member" lists and 2 keywords that leave you out.' in shown,
        'in a DM there is no "this server", and every server is counted',
    )
    shown = text_of(K.kept_data_view([], G))
    check(
        "keeps nothing about you" in shown and "nothing here names you" in shown and K.HOW_TO_CHANGE not in shown,
        "with nothing kept it says so",
    )
    for what, names in (
        ("the longest keywords", [f"{n:03d}" + "x" * 252 for n in range(25)]),
        ("a list as long as its line", [f"{n:03d}" + "x" * 8 for n in range(100)]),
    ):
        many = (
            [S.KeptEntry(G, table) for table in ("count_ignored_users", "analysis_runs")]
            + [S.KeptEntry(G, "keyword_users", name) for name in names]
            + [S.KeptEntry(9_000 + n, "keyword_users", "y") for n in range(300)]
            + [S.KeptEntry(9_000 + n, table) for table in ("count_ignored_users", "analysis_runs") for n in range(300)]
        )
        size = len(text_of(K.kept_data_view(many, G)))
        check(size <= 4000, f"the longest reply fits Discord's 4,000 characters, with {what} ({size})")

    # Sixty keywords don't fit on their line, which is cut between two of them: half a code span would turn the lines under it into code.
    words = [f"longkeyword{n}" for n in range(60)]
    listed = [S.KeptEntry(G, "keyword_users", word) for word in words] + [S.KeptEntry(G2, "keyword_users", "y")]
    shown = text_of(K.kept_data_view(listed, G))
    line = next(line for line in shown.splitlines() if "leave you out:**" in line)
    named = re.findall(r"`([^`]*)`", line)
    check(
        line.count("`") % 2 == 0
        and named == words[: len(named)]
        and 1 < len(named) < 60
        and line.endswith(f" and {60 - len(named)} more"),
        f"a long keyword list names whole keywords and says how many more there are ({line[-60:]!r})",
    )
    check("- **1 other server:** 1 keyword that leaves you out." in shown, "and the other servers still follow it")


def heavy_confirm_cards():
    """The question before a deletion or a ban keeps every line that matters, whatever the table list and the reason come to."""
    tables = [
        S.Table(f"a_table_with_a_long_name_{n:02d}", 12_345, ["credited"], listed=["credited"]) for n in range(38)
    ]
    kept = [S.Table(name, 3, ["user_id"], kept=3) for name in ("count_ignored_users", "keyword_users")]
    found = S.Found(GONE, [*tables, *kept])
    target = O.Target(GONE, "user", "*" * 32)
    for ban, reason in ((True, "*" * 500), (True, None), (False, None)):
        view = O.DataConfirmView(SimpleNamespace(), 1, target, found, ban=ban, reason=reason)
        shown = "".join(text_of(child) for child in view.children)
        what = ("a ban" if ban else "a deletion") + (" with a long reason" if reason else "")
        lines = shown.splitlines()
        more = next((line for line in lines if line.startswith("- and ")), "")
        tables_shown = [line for line in lines if line.startswith("- `")]
        check("**Stays:**" in shown and O.KEPT_SECTION in shown, f"{what}: what stays is said")
        check("This can't be undone." in shown, f"{what}: and that it can't be undone")
        check(
            len(tables_shown) > 5 and more == f"- and {40 - len(tables_shown)} more tables",
            f"{what}: the table list ends on a whole line that says how many more there are ({more!r})",
        )
        check("…" not in shown and len(shown) <= 4000, f"{what}: nothing is cut ({len(shown)})")

    def asked(kind):
        view = O.DataConfirmView(SimpleNamespace(), 1, O.Target(GONE, kind, None), S.Found(GONE, []), ban=True)
        return "".join(text_of(child) for child in view.children)

    check(
        "where the swear jar removes swearing" in asked("user") and "without a fine" in asked("user"),
        "banning a user says that the swear jar still removes their swearing",
    )
    check("swear jar" not in asked("server"), "banning a server doesn't: nothing there is acted on")


async def mode_switches(db, conn):
    """A kept exclusion on a keyword can never be flipped into an 'only these members' target when a manager changes people_mode."""
    skip = (await db.get_rules(G)).keyword("skip")
    assert skip.people_mode == "ignore" and GONE in skip.users
    # Direct switch from ignore to only carrying GONE is refused at the database layer.
    problem = await db.save_keyword_rule(G, replace(skip, people_mode="only"))
    check(
        problem is not None and "leaves out" in problem and "count everyone" in problem,
        f"switching a keyword from ignore to only with the same excluded members is refused, saying why and how to get there ({problem})",
    )
    still = (await db.get_rules(G)).keyword("skip")
    check(still.people_mode == "ignore" and GONE in still.users, "and leaves the keyword's exclusion untouched")

    # Switching from ignore to everyone clears keyword_users immediately so GONE doesn't linger or resurface in a later switch to only.
    check(
        await db.save_keyword_rule(G, replace(still, people_mode="everyone")) is None,
        "switching a keyword from ignore to everyone succeeds",
    )
    check(
        not rows(conn, "SELECT 1 FROM keyword_users WHERE guild_id = ? AND keyword = 'skip'", G),
        "and deletes its keyword_users rows immediately",
    )
    check(
        (G, "keyword_users", "skip") not in [(e.guild_id, e.table, e.keyword) for e in await db.kept_entries(GONE)],
        "so /kept_data no longer lists that keyword",
    )

    # Restore skip in G so server_deletion tests G's kept rows as before, and test G3's direct switch to only with a new member.
    await rule(db, G, "skip", "ignore", [GONE, OTHER])
    g3_skip = (await db.get_rules(G3)).keyword("skip")
    check(
        await db.save_keyword_rule(G3, replace(g3_skip, people_mode="only", users=frozenset({FRESH}))) is None,
        "switching ignore to only with a different member succeeds",
    )
    after = (await db.get_rules(G3)).keyword("skip")
    check(
        after.people_mode == "only" and after.users == frozenset({FRESH}) and GONE not in after.users,
        "and never carries the excluded member into the only-list",
    )
    await rule(db, G3, "skip", "ignore", [GONE, OTHER])


async def server_deletion(db, conn):
    deleted = await db.delete_by_id(G, "server")
    check(
        not deleted.kept
        and not rows(conn, "SELECT 1 FROM count_ignored_users WHERE guild_id = ?", G)
        and not rows(conn, "SELECT 1 FROM keyword_users WHERE guild_id = ?", G),
        "deleting a server's ID deletes all of its lists, kept entries included",
    )
    check(
        not rows(conn, "SELECT 1 FROM update_notice_seen WHERE guild_id = ?", G)
        and not any(key[0] == G for key in db._notice_seen),
        "and who saw its update note, in the database and in memory",
    )
    check([e.guild_id for e in await db.kept_entries(GONE)] == [G2, G3], "and the member's entries there with them")


async def past_swears_notes():
    """A saved past swears run goes on naming a deleted member until it ends, and everything that shows what is kept says so."""
    db, conn = make_db()

    def save(guild_id, kind, **totals):
        conn.execute(
            "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, ?, 1, 0, ?)",
            (guild_id, kind, json.dumps(totals)),
        )

    save(G, "swears", credited=[], swears=7, swear_members=[GONE, OTHER], left_out=[])
    save(G2, "swears")
    save(G3, "server", credited=[GONE, OTHER], words=9)
    conn.commit()

    found = await db.find_by_id(GONE, "user")
    check(found.left_to_delete and not found.kept(), "a run that counted the member has something to delete")
    panel = text_of(O.DataConfirmView(None, 1, O.Target(GONE, "user", None), found))
    check("only their ID is taken out of the members it has counted" in panel, f"the panel says what goes ({panel!r})")
    deleted = await db.delete_by_id(GONE, "user")
    saved = {
        guild_id: json.loads(totals) for guild_id, totals in rows(conn, "SELECT guild_id, totals FROM analysis_runs")
    }
    check(
        saved
        == {
            G: {"credited": [], "swears": 7, "swear_members": [OTHER], "left_out": [GONE]},
            G2: {"left_out": [GONE]},
            G3: {"credited": [OTHER], "words": 9},
        },
        f"every past swears run notes them, and a run of counts only loses them ({saved})",
    )
    check(
        deleted.cleared == {"analysis_runs": 2} and deleted.kept == {"analysis_runs": 2} and not deleted.unfinished,
        f"the deletion says both ({deleted})",
    )
    said = O.deleted_text(deleted)
    check(
        "2 unfinished past swears analyses that leave this member out until they end, kept so they aren't counted again."
        in said,
        f"and so does its result ({said!r})",
    )
    second = await db.delete_by_id(GONE, "user")
    check(
        not second.cleared and second.kept == {"analysis_runs": 2} and saved[G]["left_out"] == [GONE],
        f"a second deletion changes nothing ({second})",
    )

    report = "\n".join(S.report_lines(await db.find_by_id(GONE, "user", rows=True), "Everything"))
    check(
        '"left_out": [%d]' % GONE in report and "is deleted when that analysis ends" in report,
        "the export shows the note and says how long it stays",
    )
    check(str(OTHER) not in report and '"swears"' not in report, "without the other members and the server's numbers")

    cog = object.__new__(O.OwnerCog)
    cog.bot = SimpleNamespace(db=db, cogs={})
    cog._target = AsyncMock(return_value=(O.Target(GONE, "user", None), ""))
    inter = interaction(G)
    await O.OwnerCog.delete_data.callback(cog, inter, "User", str(GONE))
    shown = text_of(inter.followup.send.call_args.kwargs["view"])
    check("Nothing left to delete" in shown and "until they end" in shown, "/owner delete_data has nothing left to do")
    shown = text_of(O.kept_view(O.Target(GONE, "user", None), {"analysis_runs": 1}, None))
    check(
        "1 unfinished past swears analysis that leaves this member out until it ends, kept so" in shown,
        "/owner kept_data names the run",
    )

    entries = await db.kept_entries(GONE)
    check(
        [(e.guild_id, e.table) for e in entries] == [(G, "analysis_runs"), (G2, "analysis_runs")]
        and await db.kept_entries(OTHER) == [],
        f"/kept_data finds the notes, and not a member who was only counted ({entries})",
    )
    shown = text_of(K.kept_data_view(entries, G))
    check(
        "- **This server's count of past swears** leaves you out" in shown
        and "- **1 other server:** 1 unfinished count of past swears that leaves you out." in shown
        and K.HOW_TO_CHANGE not in shown,
        f"and says it to the member, with nothing about lists they aren't on ({shown[:600]!r})",
    )
    everything = [S.KeptEntry(G2, "count_ignored_users"), S.KeptEntry(G3, "keyword_users", "skip"), *entries]
    shown = text_of(K.kept_data_view(everything, None))
    check(
        '**3 servers:** 1 "don\'t count this member" list, 1 keyword that leaves you out and 2 unfinished counts of past swears that leave you out.'
        in shown
        and K.HOW_TO_CHANGE in shown,
        "beside the lists they are on",
    )

    await db.delete_by_id(G, "server")
    check([e.guild_id for e in await db.kept_entries(GONE)] == [G2], "a deleted server takes its note along")


def documents():
    privacy = Path("web/templates/privacy.html").read_text(encoding="utf-8")
    terms = Path("web/templates/terms.html").read_text(encoding="utf-8")
    help_text = Path("cogs/help.py").read_text(encoding="utf-8")
    check(
        "a server's choice not to count you" in privacy and "<code>/kept_data</code>" in privacy,
        "the Privacy Policy names the exception and /kept_data",
    )
    check(
        "a server's choice not to count a member stay after a deletion request" in terms
        and "Last revised December 31, 2026" in terms,
        "the Terms name it, and their date is their latest revision (the Analytics page)",
    )
    check(
        "with two exceptions: a ban from using WordCounter, and a server's choice not to count your messages"
        in S.KEPT_POLICY[0]
        and "A count of past swears under way also notes your ID until it ends." in S.KEPT_POLICY[0]
        and any(paragraph.startswith("A count of past swears that hasn't ended:") for paragraph in S.KEPT_POLICY),
        "KEPT_POLICY names both exceptions, and the note a past swears run keeps until it ends",
    )
    check(
        privacy.count("notes your ID until it ends") == 2 and "only until that count ends" in privacy,
        "the Privacy Policy's summary, its list of what is stored and section 09 say so too",
    )
    # The help pages are read as parsed code, not text, so the formatter's line breaks don't hide an entry.
    help_entries = {
        node.elts[0].value
        for node in ast.walk(ast.parse(help_text))
        if isinstance(node, ast.Tuple) and node.elts and isinstance(node.elts[0], ast.Constant)
    }
    check("/kept_data" in help_entries, "/help lists /kept_data")
    from web import pages

    check(
        pages.MODULES.get("kept_data") == "About WordCounter",
        "the website's command list files /kept_data under About WordCounter",
    )


async def one_look_at_a_time(db):
    """Anyone can use /kept_data anywhere, and each use reads the database, so each person has a short cooldown of their own."""
    command = K.KeptData(SimpleNamespace(db=db)).kept_data

    async def wait(user_id, seconds):
        """How long /kept_data makes this person wait at this time, or 0 when it runs."""
        inter = interaction(G, user_id)
        inter.created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)
        try:
            for allows in command.checks:
                await discord.utils.maybe_coroutine(allows, inter)
        except discord.app_commands.CommandOnCooldown as error:
            return error.retry_after
        return 0

    check(await wait(GONE, 0) == 0, "/kept_data runs the first time")
    check(0 < await wait(GONE, 1) <= 10, "a second use right after it waits a few seconds")
    check(await wait(FRESH, 1) == 0, "someone else doesn't wait for it")
    check(await wait(GONE, 11) == 0, "and it runs again once they are over")


async def main():
    statics()
    db, conn = await deletion()
    await owner_commands(db)
    await still_uncounted(db, conn)
    await kept_data_command(db)
    await one_look_at_a_time(db)
    heavy_confirm_cards()
    await mode_switches(db, conn)
    await server_deletion(db, conn)
    await past_swears_notes()
    documents()
    print(f"wc_kept_data_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
