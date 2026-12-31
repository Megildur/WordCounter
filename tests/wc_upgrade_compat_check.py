"""Upgrading a server from before the counting rules: a database laid out as the last version left it (the keyword table with only its two columns, no settings rows) is brought up by the same ADDED_COLUMNS start-up adds, and then counts, reads and answers exactly as before. Also the one-time update note (set once per database for servers that used WordCounter before, kept through saves, hidden by a manager in /settings) and /analyze_chat filling the daily tables for recent messages.

Runs the real database methods on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_upgrade_compat_check.py
"""

import ast
import asyncio
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import plain_counts  # noqa: E402
from fake_mysql import translate  # noqa: E402
from wc_sqlite_db import Block, sqlite_table  # noqa: E402
from cogs import analyze_chat as A  # noqa: E402
from cogs.counter_cmds import SettingsMenuView  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import lookup as L  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils.components import TEXT_BUDGET  # noqa: E402
from cogs.utils.counting import MessageStats  # noqa: E402
from cogs.utils.list_history import LIST_HISTORY_SCHEMA  # noqa: E402
from cogs.utils.stored_data import META_SCHEMA  # noqa: E402

FAILS = []
OLD_KEYWORD = (
    "CREATE TABLE keyword (guild_id BIGINT NOT NULL, keyword VARCHAR(255) NOT NULL, PRIMARY KEY (guild_id, keyword))"
)
# What every setting did before it was a setting. A new default that differs from this would change how an upgraded server counts or answers.
BEFORE = {
    "track_words": True,
    "track_messages": True,
    "track_files": True,
    "track_stickers": True,
    "track_links": True,
    "track_unicode_emojis": True,
    "track_custom_emojis": True,
    "track_keywords": True,
    "words_skip_links": False,
    "words_skip_mentions": False,
    "words_skip_custom_emojis": False,
    "words_skip_code": False,
    "min_word_length": 1,
    "count_threads": True,
    "count_forums": True,
    "count_voice_chats": True,
    "count_bots": False,
    "count_webhooks": False,
    "ignore_prefixes": "",
    "follow_edits": True,
    "follow_deletes": True,
    "private_replies": False,
    "default_timeframe": "all",
    "utc_offset": 0,
    "include_left": True,
    "show_global": False,
    "contribute_global": True,
    # Voice time is new and off until a server turns it on, so how it counts muted, deafened and alone members changes nothing for an upgraded server.
    "track_voice": False,
    "voice_count_muted": True,
    "voice_count_deafened": False,
    "voice_count_alone": False,
}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def old_database():
    """A database as the last version left it: every table it had, the keyword table without its rule columns, and none of the new tables."""
    conn = sqlite3.connect(":memory:")
    conn.create_function("GREATEST", -1, max)
    new_tables = {
        "guild_settings",
        "count_ignored_roles",
        "count_ignored_users",
        "command_channels",
        "keyword_scope",
        "keyword_roles",
        "keyword_users",
        "daily_counts",
        "daily_keywords",
        "update_notice_seen",
    }
    for statement in D.SCHEMA:
        name = D.CREATED_TABLE.match(statement).group(1)
        if name == "keyword":
            conn.execute(OLD_KEYWORD)
        elif name not in new_tables:
            conn.execute(sqlite_table(statement))
    # Old data: two servers that counted, one with keywords, one that only tracked channels.
    conn.executemany(
        "INSERT INTO keyword (guild_id, keyword) VALUES (?, ?)",
        [(1, "bruh"), (1, "hello world"), (1, "c++"), (2, "gg")],
    )
    conn.executemany("INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)", [(1, 1), (3, 77)])
    conn.executemany(
        "INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, ?)", [(1, 10, 500), (1, 11, 250), (4, 12, 9)]
    )
    conn.executemany(
        "INSERT INTO counters (guild_id, user_id, channel_id, count) VALUES (?, ?, ?, ?)",
        [(1, 10, 5, 500), (1, 11, 5, 250)],
    )
    conn.executemany(
        "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, ?, ?, ?)",
        [(1, 10, "bruh", 40), (1, 11, "bruh", 2)],
    )
    conn.executemany(
        "INSERT INTO keyword_channel (guild_id, channel_id, keyword, user_id, count) VALUES (?, ?, ?, ?, ?)",
        [(1, 5, "bruh", 10, 40), (1, 5, "bruh", 11, 2)],
    )
    now = datetime.now(UTC)
    conn.execute(
        "INSERT INTO monthly_user_stats (guild_id, user_id, channel_id, year, month, words, messages, attachments, emojis) VALUES (1, 10, 5, ?, ?, 80, 20, 1, 3)",
        (now.year, now.month),
    )
    # What start-up does to it: the new tables, then the columns ADDED_COLUMNS lists for tables that were already there.
    for statement in D.SCHEMA:
        if D.CREATED_TABLE.match(statement).group(1) in new_tables:
            conn.execute(sqlite_table(statement))
    for statement in (*META_SCHEMA, *D.BANNER_SCHEMA, *D.JAR_SCHEMA, *LIST_HISTORY_SCHEMA):
        conn.execute(sqlite_table(statement))
    conn.executescript("CREATE TEMP TABLE DUAL (x); INSERT INTO DUAL VALUES (1);")
    added = 0
    for table, column, definition in D.ADDED_COLUMNS:
        present = {row[1] for row in conn.execute(f"PRAGMA table_info(`{table}`)")}
        if column not in present and table in {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}:
            conn.execute(translate(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {definition}"))
            added += 1
    db = D.WordCounterDatabase(None)
    db.pool = object()
    db.db_session = Block(db, conn)
    return db, conn, added


async def old_data(db, conn, added):
    keyword_columns = [c for t, c, _ in D.ADDED_COLUMNS if t == "keyword"]
    check(
        added == len(keyword_columns) and set(keyword_columns) == set(R.rule_fields()),
        f"start-up adds every keyword rule column to the old table ({added})",
    )
    # Each ADDED_COLUMNS default is the KeywordRule default, so an old keyword reads as a new keyword with no rule changed.
    defaults = R.KeywordRule("x")
    for table, column, definition in D.ADDED_COLUMNS:
        if table == "keyword":
            stored = re.search(r"DEFAULT ('?)([^' ]*)\1", definition).group(2)
            check(
                R.stored_text(getattr(defaults, column)) == stored,
                f"keyword.{column}'s column default ({stored}) is the rule's default",
            )
    rules = await db.get_rules(1)
    check(rules.settings == R.GuildRules(), "an old server with no settings rows has every default")
    check(
        {s.name: s.default for s in R.SETTINGS} == BEFORE,
        "every setting's default is what WordCounter did before it was a setting",
    )
    check(
        [k.keyword for k in rules.keywords] == ["bruh", "c++", "hello world"]
        and all(k == R.KeywordRule(k.keyword) for k in rules.keywords),
        "old keywords read with the default rule (whole word, any case, server channels, everyone, no alert)",
    )
    check(
        rules.settings.rules_at == 0 and all(k.rules_at == 0 for k in rules.keywords),
        "rules_at is 0, so edits and deletes of messages from before the update still change their counts",
    )
    # The same counts as before, on the rules read from the upgraded tables.
    rng = random.Random(9)
    pieces = [
        "hi",
        "Hello",
        "world",
        "c++",
        "https://x.y/z",
        "<@123>",
        "<:wave:42>",
        "😀",
        "bruh",
        "BRUH",
        "Bruh!",
        "bruhh",
        "`x`",
        "hello world",
    ]
    place = R.Place(5, frozenset({5}), "text", True, True)
    old_words = [k.keyword for k in rules.keywords]
    differ = 0
    for _ in range(2000):
        text = " ".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        old = plain_counts.measure(text, 1, old_words)
        new = rules.measure(text, 1, 0, place, R.Author(10))
        if (old.words, old.messages, old.attachments, old.emojis, old.keywords) != (
            new.words,
            new.messages,
            new.attachments,
            new.emojis,
            new.keywords,
        ):
            differ += 1
    check(differ == 0, f"an upgraded server counts 2000 random messages exactly as before ({differ} differ)")
    check(
        rules.measure("bruh", 0, 0, R.Place(9, frozenset({9}), "text", False, True), R.Author(10)) is None,
        "a channel the server doesn't track still counts nothing",
    )
    check(rules.measure("hi", 0, 0, place, R.Author(10, bot=True)) is None, "a bot's message still counts nothing")
    # Lookups read the old tables: all time and this month as before; the day-by-day time frames start empty instead of failing.
    check((await L.run(db, L.Query(1))).total == 750, "all-time words from the old tables")
    check((await L.run(db, L.Query(1, "kw:bruh"))).total == 42, "all-time keyword count from the old tables")
    check((await L.run(db, L.Query(1, timeframe="month"))).total == 80, "this month from the old monthly table")
    today = await L.run(db, L.Query(1, timeframe="today"))
    check(today.total == 0 and not today.refused, "Today on old data is 0 until counted or re-analyzed, not an error")
    check(await db.get_user_full_stats(1, 10) is not None, "the old stats card still reads")
    # Global numbers: a server that never saved a setting still shares, as before.
    shares = conn.execute(f"SELECT COUNT(*) FROM server WHERE guild_id = 1 AND {D.SHARING_SERVERS}").fetchone()[0]
    check(shares == 2, "an old server's counts still go into the global numbers")


async def update_note(db, conn):
    await db._mark_update_notice()
    flagged = {
        row[0]
        for row in conn.execute(
            "SELECT guild_id FROM guild_settings WHERE name = ? AND value = '1'", (R.UPDATE_NOTICE,)
        )
    }
    check(
        flagged == {1, 2, 3, 4},
        f"the note is on for every server with channels, keywords or counts from before ({sorted(flagged)})",
    )
    check(
        conn.execute("SELECT COUNT(*) FROM db_meta WHERE name = ?", (D.UPDATE_NOTICE_MARK,)).fetchone()[0] == 1,
        "and the database is marked as done",
    )
    check(
        (await db.get_rules(1)).settings.update_notice and not (await db.get_rules(99)).settings.update_notice,
        "rules carry it",
    )
    check(
        (await db.get_rules(1)).settings.values() == R.GuildRules().values(),
        "the note isn't a setting and changes none",
    )
    # Saves keep it, whether a setting moves away from its default or back to it.
    await db.save_settings(1, {"show_global": True})
    await db.save_settings(1, {"show_global": False})
    check((await db.get_rules(1)).settings.update_notice, "saving settings keeps the note")
    await db.apply_preset(1, "silent")
    check((await db.get_rules(1)).settings.update_notice, "a quick setup keeps the note")
    await db.dismiss_update_notice(2)
    check(not (await db.get_rules(2)).settings.update_notice, "hiding it turns it off")
    # Once per database: a later start doesn't bring it back or give it to servers that start later.
    conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (5, 1)")
    await db._mark_update_notice()
    check(
        not (await db.get_rules(2)).settings.update_notice and not (await db.get_rules(5)).settings.update_notice,
        "a later start doesn't bring it back, and a new server never gets it",
    )
    # Mutation: without the marker the step runs again, so the marker is what makes it once.
    conn.execute("DELETE FROM db_meta")
    await db._mark_update_notice()
    check((await db.get_rules(5)).settings.update_notice, "mutation: with the marker gone the step runs again")
    await db.dismiss_update_notice(5)
    # Resetting stats and settings keeps it, noting the reset, so the whole-server /analyze_chat the note asks for can still hide it.
    await db.reset_entire_server(4, counts=True, jar=False)
    after = (await db.get_rules(4)).settings
    check(
        after.update_notice and after.update_notice_reset > 0,
        "resetting stats and settings keeps the note and notes the reset",
    )
    check(
        not conn.execute(
            "SELECT 1 FROM guild_settings WHERE guild_id = 4 AND name <> ?", (R.UPDATE_NOTICE,)
        ).fetchall(),
        "and every other setting goes",
    )


def count_components(item):
    total = 1 + sum(count_components(child) for child in getattr(item, "children", []))
    accessory = getattr(item, "accessory", None)
    return total + (count_components(accessory) if accessory is not None else 0)


def text_of(item):
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


def buttons(menu):
    found = {}

    def walk(item):
        if isinstance(item, discord.ui.Button):
            found[item.label] = item
        for child in getattr(item, "children", []):
            walk(child)

    for top in menu.children:
        walk(top)
    return found


def interaction():
    state = {"done": False}

    async def defer(**_):
        state["done"] = True

    return SimpleNamespace(
        data={},
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(
            is_done=lambda: state["done"], defer=AsyncMock(side_effect=defer), send_message=AsyncMock()
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def settings_panel(db):
    guild = SimpleNamespace(
        id=1, name="Old Server", icon=None, get_channel=lambda cid: None, roles=[], text_channels=[]
    )
    menu = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild, 1)
    await menu.load_state()
    menu.active_tab = "overview"
    menu.status_banner = ("A long banner " + "x" * 300, discord.Colour.orange())
    menu.build_ui()
    top = menu.children[0]
    text = text_of(top)
    check(
        "WordCounter has changed a lot" in text
        and "Allow re-analysis for everyone" in text
        and "/analyze_chat whole_server" in text,
        "/settings shows the note, with the optional re-analysis",
    )
    check("You don't have to do anything" in text, "and says it works without it")
    check(
        count_components(top) <= 40 and len(text) <= TEXT_BUDGET,
        f"the overview with the note fits ({count_components(top)} components, {len(text)} characters)",
    )
    check(
        "Got it, hide this" in buttons(menu) and "open **Data & Reset Tools**" in text,
        "the note has a way to hide it, and names the section to open",
    )
    check(any(label == "Data & Reset Tools" for _, label, _ in menu.sections), "as the menu above it does")
    menu.active_tab = "counted"
    menu.build_ui()
    check("WordCounter has changed a lot" not in text_of(menu.children[0]), "the note is only on the overview")
    menu.active_tab = "overview"
    menu.status_banner = None
    menu.build_ui()
    await buttons(menu)["Got it, hide this"].callback(interaction())
    text = text_of(menu.current.children[0])
    check(
        not (await db.get_rules(1)).settings.update_notice
        and "WordCounter has changed a lot" not in text
        and "won't show again" in text,
        "Got it hides it for good and says so",
    )


async def after_any_command(db, conn):
    """The note also reaches each member who can manage the server (and so run /analyze_chat) once, privately, after their next command of any kind."""
    from cogs.counter_cmds import Counter_Cmds, UpdateNoteView

    conn.execute("INSERT OR IGNORE INTO guild_settings (guild_id, name, value) VALUES (3, 'update_notice', '1')")
    db.forget_kept()
    cog = Counter_Cmds(SimpleNamespace(db=db))

    def used(guild_id, user_id, manager=True, name="count", fails=False):
        inter = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id),
            guild_id=guild_id,
            user=SimpleNamespace(
                id=user_id, is_timed_out=lambda: False, guild_permissions=SimpleNamespace(manage_guild=manager)
            ),
            followup=SimpleNamespace(
                send=AsyncMock(
                    side_effect=discord.HTTPException(SimpleNamespace(status=400, reason="Bad"), "no")
                    if fails
                    else None
                )
            ),
        )
        return inter, SimpleNamespace(qualified_name=name)

    async def note_after(*args, **kwargs):
        inter, command = used(*args, **kwargs)
        await cog.on_app_command_completion(inter, command)
        call = inter.followup.send.call_args
        return (
            call is not None
            and call.kwargs.get("ephemeral") is True
            and isinstance(call.kwargs.get("view"), UpdateNoteView)
        )

    check(await note_after(3, 30), "a manager's next command of any kind is followed by the note, privately")
    check(not await note_after(3, 30, name="leaderboard"), "only once per member")
    check(await note_after(3, 31, name="Message Stats"), "each manager sees it once, after a context menu too")
    check(
        not await note_after(3, 32, manager=False),
        "a member who can't manage the server (or run /analyze_chat) never sees it",
    )
    check(not await note_after(99, 30), "a server without the note shows nothing")
    check(
        not await note_after(3, 33, name="settings") and not await note_after(3, 33),
        "/settings shows it itself, so it counts as seen",
    )

    def saved(guild_id, user_id):
        return (
            conn.execute(
                "SELECT COUNT(*) FROM update_notice_seen WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            ).fetchone()[0]
            == 1
        )

    check(
        saved(3, 30) and saved(3, 31) and saved(3, 33) and not saved(3, 32),
        "who has seen it is saved in the database, /settings included",
    )
    await note_after(3, 34, fails=True)
    check(not saved(3, 34), "a follow-up that couldn't be sent saves nothing")
    check(await note_after(3, 34) and saved(3, 34), "so the next command brings it, and then it is saved")
    # Non-HTTP failures (such as a timeout or dropped connection) and unanswered interactions also exit cleanly, save nothing, and release the in-flight key.
    net_inter = SimpleNamespace(
        guild=SimpleNamespace(id=3),
        guild_id=3,
        user=SimpleNamespace(id=340, is_timed_out=lambda: False, guild_permissions=SimpleNamespace(manage_guild=True)),
        response=SimpleNamespace(is_done=lambda: True),
        followup=SimpleNamespace(send=AsyncMock(side_effect=TimeoutError("timed out"))),
    )
    await cog.on_app_command_completion(net_inter, SimpleNamespace(qualified_name="count"))
    check(
        not saved(3, 340) and (3, 340) not in cog.update_note_sending,
        "a network/timeout error on follow-up saves nothing and releases the in-flight key",
    )
    unanswered = SimpleNamespace(
        guild=SimpleNamespace(id=3),
        guild_id=3,
        user=SimpleNamespace(id=341, is_timed_out=lambda: False, guild_permissions=SimpleNamespace(manage_guild=True)),
        response=SimpleNamespace(is_done=lambda: False),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await cog.on_app_command_completion(unanswered, SimpleNamespace(qualified_name="count"))
    check(
        not unanswered.followup.send.called and not saved(3, 341) and (3, 341) not in cog.update_note_sending,
        "an unanswered interaction skips follow-up cleanly without marking seen",
    )
    # A restart: a new cog and a database layer that remembers nothing, reading the same tables.
    db._notice_seen.clear()
    cog = Counter_Cmds(SimpleNamespace(db=db))
    check(
        not await note_after(3, 30) and not await note_after(3, 33), "after a restart, nobody who saw it sees it again"
    )
    check(await note_after(3, 37), "while a manager who hasn't still does")
    # Two commands finishing together send it once.
    first, command = used(3, 38)
    second, _ = used(3, 38)
    await asyncio.gather(cog.on_app_command_completion(first, command), cog.on_app_command_completion(second, command))
    check(
        first.followup.send.call_count + second.followup.send.call_count == 1,
        "two commands finishing at once send it once",
    )
    sent = first.followup.send if first.followup.send.called else second.followup.send
    check(
        sent.call_args.kwargs.get("wait") is True
        and sent.call_args.kwargs["view"].message is sent.return_value
        and sent.call_args.kwargs["view"].author_id == 38,
        "the note keeps the message it is on, to grey its button out when nobody presses it",
    )
    view = UpdateNoteView(SimpleNamespace(db=db), 35)

    async def hide(inter):
        """What discord.py does with a press on the button."""
        if await view.interaction_check(inter):
            await buttons(view)["Got it, hide this"].callback(inter)

    shown = text_of(view.children[0])
    check(
        "WordCounter has changed a lot" in shown and "in `/settings`" in shown and "Only you can see this" in shown,
        "the note says where to allow a re-analysis",
    )
    inter, _ = used(3, 35, manager=False)
    inter.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False)
    await hide(inter)
    check(
        (await db.get_rules(3)).settings.update_notice and inter.response.send_message.called,
        "hiding it needs Manage Server",
    )
    inter, _ = used(3, 35)
    inter.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False)
    inter.edit_original_response, inter.message = AsyncMock(), None
    await hide(inter)
    check(
        not (await db.get_rules(3)).settings.update_notice and "Hidden" in text_of(view.children[0]),
        "a manager hides it for the whole server",
    )
    check(
        not conn.execute("SELECT 1 FROM update_notice_seen WHERE guild_id = 3").fetchall()
        and not any(key[0] == 3 for key in db._notice_seen),
        "and who had seen it is deleted, in the database and in memory",
    )
    check(not await note_after(3, 36), "after which nobody sees it after a command")
    await db.mark_update_notice_seen(3, 39)
    check(not saved(3, 39), "a member marked as seen once it is hidden leaves no row")


async def reanalysis_hides_note(db, conn):
    """A server-wide reset (Allow re-analysis for everyone, a reset of the whole server's counts, or of its stats and settings) followed by a whole-server /analyze_chat that starts after it and finishes hides the note for the server, everywhere, and deletes who had seen it. A reset alone, a run that began before it, a member run and a reset of one member don't."""
    from cogs.counter_cmds import Counter_Cmds, SettingsMenuView, UpdateNoteView

    def note_on(guild_id):
        conn.execute(
            "INSERT OR REPLACE INTO guild_settings (guild_id, name, value) VALUES (?, 'update_notice', '1')",
            (guild_id,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO update_notice_seen (guild_id, user_id, seen_at) VALUES (?, 60, 0)", (guild_id,)
        )
        db.forget_kept()

    async def run(guild_id, kind="server"):
        await db.start_analysis_run(guild_id, kind, 0, None, None, [])
        return (await db.get_analysis_run(guild_id))["started_at"]

    async def finish(guild_id, since):
        return await db.finish_analysis_run(guild_id, {}, [], reanalysis_since=since)

    def seen_rows(guild_id):
        return conn.execute("SELECT COUNT(*) FROM update_notice_seen WHERE guild_id = ?", (guild_id,)).fetchone()[0]

    note_on(5)
    check(
        await finish(5, await run(5)) and (await db.get_rules(5)).settings.update_notice and seen_rows(5) == 1,
        "a whole-server run with no reset before it doesn't hide the note",
    )
    note_on(6)
    await db.reset_counts(6, user_id=1)
    check((await db.get_rules(6)).settings.update_notice_reset == 0, "resetting one member isn't a server-wide reset")
    early = time.time()
    await asyncio.sleep(0.01)
    await db.allow_reanalysis(6)
    rules = (await db.get_rules(6)).settings
    check(
        rules.update_notice and rules.update_notice_reset > 0 and seen_rows(6) == 1,
        "Allow re-analysis for everyone notes the reset and keeps the note and who saw it",
    )
    await db.save_settings(6, {"show_global": True})
    check(
        (await db.get_rules(6)).settings.update_notice_reset == rules.update_notice_reset,
        "a settings save keeps the noted reset",
    )
    await run(6)
    check(
        await finish(6, early) and (await db.get_rules(6)).settings.update_notice,
        "a whole-server run that began before the reset doesn't hide it",
    )
    await asyncio.sleep(0.01)
    await run(6, "member")
    check(await finish(6, None) and (await db.get_rules(6)).settings.update_notice, "nor does a member run")
    db._remember_notice_seen((6, 60))
    started = await run(6)
    check(await finish(6, started), "a whole-server run after the reset finishes")
    check(
        not (await db.get_rules(6)).settings.update_notice and seen_rows(6) == 0 and (6, 60) not in db._notice_seen,
        "and hides the note for the server, deleting who had seen it",
    )
    guild = SimpleNamespace(id=6, name="Six", icon=None, get_channel=lambda cid: None, roles=[], text_channels=[])
    menu = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild, 1)
    await menu.load_state()
    menu.active_tab = "overview"
    menu.build_ui()
    check("WordCounter has changed a lot" not in text_of(menu.children[0]), "/settings no longer shows it")
    menu.stop()
    cog = Counter_Cmds(SimpleNamespace(db=db))
    inter = SimpleNamespace(
        guild=SimpleNamespace(id=6),
        guild_id=6,
        user=SimpleNamespace(id=61, is_timed_out=lambda: False, guild_permissions=SimpleNamespace(manage_guild=True)),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await cog.on_app_command_completion(inter, SimpleNamespace(qualified_name="count"))
    check(not inter.followup.send.called, "and no command brings it")
    # The other server-wide resets note it too.
    for guild_id, reset in (
        (7, lambda: db.reset_counts(7)),
        (8, lambda: db.reset_entire_server(8, counts=True, jar=False)),
    ):
        note_on(guild_id)
        await asyncio.sleep(0.01)
        await reset()
        noted = (await db.get_rules(guild_id)).settings
        check(
            noted.update_notice and noted.update_notice_reset > 0,
            f"{'resetting the whole server' + chr(39) + 's counts' if guild_id == 7 else 'resetting stats and settings'} notes the reset",
        )
        check(
            seen_rows(guild_id) == (1 if guild_id == 7 else 0),
            "a stats and settings reset deletes who had seen it, a counts reset keeps them"
            if guild_id == 8
            else "a counts reset keeps who had seen it",
        )
        started = await run(guild_id)
        check(
            await finish(guild_id, started) and not (await db.get_rules(guild_id)).settings.update_notice,
            "and the whole-server run after it hides the note",
        )
    # A reset of a server whose note is already hidden writes nothing.
    await db.allow_reanalysis(9)
    check(
        not conn.execute("SELECT 1 FROM guild_settings WHERE guild_id = 9").fetchall(),
        "a reset where the note is hidden writes no note row",
    )
    source = open("cogs/analyze_chat.py", encoding="utf-8").read()
    check(
        'reanalysis_since=record["started_at"] if record["kind"] == "server" else None' in source,
        "/analyze_chat passes the start of whole-server runs only",
    )
    shown = text_of(UpdateNoteView(SimpleNamespace(db=db), 35).children[0])
    check("this note hides itself" in shown, "the note says a finished re-analysis hides it")


async def analysis_days(db):
    scope = A.ChannelScope(SimpleNamespace(threads=[]), {1}, set())
    scope.rules = R.ServerRules(R.GuildRules(utc_offset=-300))
    now = datetime.now(UTC)
    recent, old = now - timedelta(days=3), now - timedelta(days=D.DAILY_KEEP_DAYS + 5)
    check(
        scope.day_of(recent) == R.day_number(recent, -300) and scope.day_of(old) is None,
        "analysis puts a message in the daily tables only within the days they keep, in the server's time zone",
    )
    tally = A.Tally()
    stats = MessageStats(words=4, attachments=1, emojis=0, keywords={"bruh": 2})
    tally.add(5, recent, stats, scope.day_of(recent))
    tally.add(5, old, stats, scope.day_of(old))
    tally.add(6, recent, stats, scope.day_of(recent))
    other = A.Tally()
    other.add(5, recent, stats, scope.day_of(recent))
    tally.merge(other)
    check(
        tally.daily[(5, scope.day_of(recent))] == [8, 2, 2, 0] and len(tally.daily) == 2,
        f"daily counts add up and merge ({dict(tally.daily)})",
    )
    async with db._flush_lock:
        async with db.db_session:
            await db._write_results(db.db, 7, {20: tally.activity})
            # An activity from before daily counts (two parts) is still saved.
            await db._write_results(db.db, 7, {21: (other.monthly, other.monthly_keywords)})
            await db.db.commit()
    today = await L.run(db, L.Query(7, timeframe="7d"))
    check(today.total == 12, f"a re-analysis fills the last 7 days ({today.total})")
    kw = await L.run(db, L.Query(7, "kw:bruh", timeframe="30d"))
    check(kw.total == 6, f"and keywords by day ({kw.total})")
    check((await L.run(db, L.Query(7))).total == 20, "while all time counts every analyzed message")
    # Both ways /analyze_chat reads (channel history and member search) pass the day. The calls are found in the parsed code, not the text, so a call the formatter splits over several lines still counts.
    source = open(A.__file__, encoding="utf-8").read()
    tree = ast.parse(source)
    adds = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add"
        and re.fullmatch(r"(\w+\.)*tally(\(author_id\))?", ast.unparse(node.func.value))
    ]
    check(
        len(adds) == 2 and all("scope.day_of(" in call for call in adds),
        f"channel history and member search both fill the daily counts ({len(adds)} calls)",
    )
    # When track_messages is off (for example under the Keyword tracker preset), CrawlRun.flush and run_member still save and credit non-empty tallies.
    kw_only = MessageStats(words=0, attachments=0, emojis=0, keywords={"bruh": 3}, messages=0)
    record = {"kind": "server", "members": {30, 31}, "cutoff": 10**18, "totals": "{}", "channels": {}}
    crawl = A.CrawlRun(7, record, A.LiveCoverage([], {}, 10**18), set())
    crawl.tally(30).add(5, recent, kw_only, scope.day_of(recent))
    crawl.tally(31).add(5, recent, MessageStats(0, 0, 0, {}, messages=0), scope.day_of(recent))
    check(crawl.credited_count() == 1, "a crawl with track_messages off still credits members whose keywords counted")
    flushed = crawl.flush()
    check(
        30 in flushed and 31 not in flushed and 30 in crawl.credited and 31 not in crawl.credited,
        "and flush hands over keyword-only counts while leaving empty tallies out",
    )
    async with db._flush_lock:
        async with db.db_session:
            await db._write_results(db.db, 7, flushed)
            await db.db.commit()
    check(
        (await L.run(db, L.Query(7, "kw:bruh", user_id=30))).total == 3,
        "and those keyword-only counts land in the database",
    )
    check(
        any(
            ast.unparse(node) == "{target.id: tally.activity} if tally.has_counts else {}"
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.IfExp)
        ),
        "run_member also saves whenever tally.has_counts is true",
    )


async def main():
    db, conn, added = old_database()
    await old_data(db, conn, added)
    await update_note(db, conn)
    await settings_panel(db)
    await after_any_command(db, conn)
    await reanalysis_hides_note(db, conn)
    await analysis_days(db)
    print(f"wc_upgrade_compat_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
