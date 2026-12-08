"""The fixes from the overhaul's review, each held by a check: Message Stats keeps Message Word Count's plain word count whatever the server's rules, settings saves at the same time both land, keyword alerts forget their totals after a reset or deletion, keywords added under the Keyword tracker count everywhere, the keyword picker pages past 25, WordCounter never counts itself, the private-answer reason reaches every lookup, date errors say what is wrong, the website's rule pages recheck Manage Server, a keyword re-added in another case gets its counts back, and long keywords can be picked in /count.

Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_review_fixes_check.py
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import wc_sqlite_db  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs import count as C  # noqa: E402
from cogs.utils import rules as R  # noqa: E402

FAILS = []
GUILD_ID = 1


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def text_of(item):
    if isinstance(item, discord.ui.TextDisplay):
        return item.content + "\n"
    return "".join(text_of(child) for child in getattr(item, "children", []))


def interaction(guild_id=GUILD_ID):
    state = {"done": False}

    async def defer(**_):
        state["done"] = True
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, name="G"), guild_id=guild_id, channel=None, user=SimpleNamespace(id=1),
        response=SimpleNamespace(is_done=lambda: state["done"], defer=AsyncMock(side_effect=defer), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock(), delete_original_response=AsyncMock(),
    )


async def message_stats(db):
    menus = C.Menus.__new__(C.Menus)
    menus.cog = SimpleNamespace(bot=SimpleNamespace(db=db))
    place = R.Place(5, frozenset({5}), "text", True, True)
    text = "one two three four five six seven eight nine ten"

    async def shown(author_id=7, roles=(), content=text):
        inter = interaction()
        message = SimpleNamespace(content=content, attachments=[], stickers=[], channel=None, webhook_id=None, author=SimpleNamespace(id=author_id, roles=[SimpleNamespace(id=r) for r in roles], bot=False, mention=f"<@{author_id}>"))
        with patch.object(C, "place_of", lambda *a, **k: place), patch.object(C, "reply_privately", AsyncMock(return_value=(False, ""))):
            await menus.message_stats_callback(inter, message)
        return text_of(inter.followup.send.call_args.kwargs["view"].children[0])

    page = await shown()
    check("has **10** words" in page and "**10** words ·" in page and "Added to this server's stats" in page, "Message Stats: a plain message has its 10 words")
    await db.save_settings(GUILD_ID, {"ignore_prefixes": "!"}, ignored_roles=[70], ignored_users=[8])
    for who, roles, content, why in ((8, (), text, "This member's messages"), (7, (70,), text, "a role whose messages"), (7, (), "!" + text, "command prefix")):
        page = await shown(who, roles, content)
        check("has **10** words" in page and "**10** words ·" in page and why in page, f"Message Stats still shows 10 words when it isn't counted ({why})")
    await db.apply_preset(GUILD_ID, "keywords_only")
    page = await shown()
    check("has **10** words" in page and "**10** words ·" in page, "Message Stats shows the words under the Keyword tracker too")
    await db.save_settings(GUILD_ID, {"track_keywords": False})
    check("Every kind of count is turned off" in await shown(), "and says so when nothing at all is counted")


async def concurrent_saves():
    """Two saves that start together, each statement slowed so they overlap, both land."""
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    plain = wc_sqlite_db.SqliteSession.execute

    async def slow(self, sql, args=()):
        await asyncio.sleep(0.01)
        return await plain(self, sql, args)
    with patch.object(wc_sqlite_db.SqliteSession, "execute", slow):
        await asyncio.gather(db.save_settings(GUILD_ID, {"track_words": False}), db.save_settings(GUILD_ID, {"show_global": True}), db.save_settings(GUILD_ID, {}, command_channels=[9]))
        settings = (await db.get_rules(GUILD_ID)).settings
        check(not settings.track_words and settings.show_global and settings.command_channels == frozenset({9}), "three settings saves at once all land")
        rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
        await asyncio.gather(db.save_keyword_rule(GUILD_ID, R.replace(rule, match_mode="contains")), db.save_settings(GUILD_ID, {"private_replies": True}))
        rules = await db.get_rules(GUILD_ID)
        check(rules.keyword("bruh").match_mode == "contains" and rules.settings.private_replies and rules.settings.show_global, "a keyword rule and a setting saved together both land")


async def alert_totals():
    """A milestone's running total starts again from the database after the server's counts are deleted, however they were."""
    from cogs.utils.alerts import KeywordAlerts
    db, _ = make_db()
    await db.add_keywords(GUILD_ID, ["bruh"])
    rule = (await db.get_rules(GUILD_ID)).keyword("bruh")
    alerts = KeywordAlerts(SimpleNamespace(db=db))

    async def said(times):
        await db.apply_activity(GUILD_ID, 7, 5, 2026, 12, messages=1, keywords={"bruh": times})
        return await alerts._total(GUILD_ID, rule, times)
    check(await said(10) == (0, 10), "the first total is read from the database")
    check(await said(5) == (10, 15), "then kept and added to")
    for name, clear in (("a reset", db.reset_counts(GUILD_ID)), ("a re-analysis", db.allow_reanalysis(GUILD_ID)), ("a server wipe", db.reset_entire_server(GUILD_ID, counts=True, jar=False))):
        await said(3)
        await clear
        if name == "a server wipe":
            await db.add_keywords(GUILD_ID, ["bruh"])
        check(await said(10) == (0, 10), f"after {name} the total starts again from the database")
    other = db.counts_version(2)
    db.note_counts_cleared()
    check(db.counts_version(2) != other, "a data deletion (every server) changes every server's version")


async def keyword_adds():
    """Keywords added under the Keyword tracker count everywhere; a keyword added again in another case gets its counts back; global numbers match a keyword in any case."""
    from cogs.utils import lookup as L
    db, conn = make_db()
    await db.add_keywords(GUILD_ID, ["alpha"])
    await db.apply_preset(GUILD_ID, "keywords_only")
    await db.add_keywords(GUILD_ID, ["beta"])
    modes = {k.keyword: k.channel_mode for k in (await db.get_rules(GUILD_ID)).keywords}
    check(modes == {"alpha": "everywhere", "beta": "everywhere"}, f"a keyword added after the Keyword tracker counts in every channel ({modes})")
    await db.apply_preset(GUILD_ID, "full")
    await db.add_keywords(GUILD_ID, ["gamma"])
    check((await db.get_rules(GUILD_ID)).keyword("gamma").channel_mode == "server", "once other counts are on, new keywords follow the server's channels again")
    await db.add_keywords(2, ["Hello"])
    await db.apply_activity(2, 7, 5, 2026, 12, messages=1, keywords={"Hello": 7})
    await db.remove_keywords(2, ["Hello"])
    added, _ = await db.add_keywords(2, ["hello"])
    rules = await db.get_rules(2)
    check(added == ["Hello"] and rules.keyword("Hello") is not None, f"a keyword added again in another case takes back the spelling of its counts ({added})")
    check((await L.run(db, L.Query(2, "kw:Hello"))).total == 7, "so its counts come back")
    for guild_id, spelling in ((3, "BRUH"), (4, "bruh"), (5, "Bruh"), (6, "bruh"), (7, "bRuh")):
        conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, ?, 2)", (guild_id, spelling))
    L._global_kept.clear()
    total = await L.run(db, L.Query(3, "kw:BRUH", scope="global"))
    check(not total.refused and total.total == 10 and total.servers == 5, f"a global keyword count adds up every server's spelling ({total.total} from {total.servers})")


async def own_messages():
    """With bots counted, other bots' messages count and WordCounter's own never do."""
    from cogs.counter import Counter
    db, conn = make_db()
    conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (?, 1)", (GUILD_ID,))
    await db.save_settings(GUILD_ID, {"count_bots": True})
    counter = Counter.__new__(Counter)
    counter.bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999))
    guild = SimpleNamespace(id=GUILD_ID, get_channel=lambda cid: None, get_channel_or_thread=lambda cid: None)
    channel = SimpleNamespace(id=5, category_id=None)

    def message(author_id):
        return SimpleNamespace(guild=guild, channel=channel, is_system=lambda: False, author=SimpleNamespace(id=author_id, bot=True))
    with patch("cogs.counter.place_of", lambda *a, **k: R.Place(5, frozenset({5}), "text", True, True)):
        check(await counter._context(message(999)) is None, "WordCounter never counts its own messages")
        check(await counter._context(message(555)) is not None, "another bot's message still reaches the counting rules")


async def private_reasons():
    """Every lookup that answers privately because of command channels says why: none throws the reason away, and the shared helper sends it."""
    import re
    from cogs.utils.components import explain_private
    for path in ("cogs/count.py", "cogs/counter.py", "cogs/counter_cmds.py", "cogs/keyword.py"):
        source = open(path, encoding="utf-8").read()
        callers = re.findall(r"(\w+), (\w+) = await reply_privately", source)
        dropped = [why for _, why in callers if why == "_"]
        check(callers and not dropped and all(source.count(why) >= 2 for _, why in callers), f"{path}: every reply_privately reason is shown ({len(callers)} callers)")
    inter = interaction()
    await explain_private(inter, "Answered privately: this server keeps WordCounter's public answers in <#9>.")
    sent = inter.followup.send.call_args.kwargs
    check(sent.get("ephemeral") is True and "<#9>" in text_of(sent["view"].children[0]), "the reason goes privately to the person who asked")
    quiet = interaction()
    await explain_private(quiet, "")
    check(not quiet.followup.send.called, "and nothing is sent without one")


def dates():
    """Typed dates: a start in the future says so, week forms aren't dates, one-digit months and days are."""
    from datetime import date, datetime, timezone
    from cogs.utils import lookup as L
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    try:
        L.window("all", now=now, start=date(2027, 1, 1))
        check(False, "a start date in the future is refused")
    except ValueError as error:
        check("is in the future" in str(error), f"a start date in the future says so ({error})")
    for typed, wanted in (("2026-12-08", date(2026, 12, 8)), ("2026/1/5", date(2026, 1, 5)), ("2026.03.09", date(2026, 3, 9))):
        check(L.parse_day(typed) == wanted, f"{typed} is a date")
    for typed in ("2026W501", "20261208", "2026-13-01", "2026-02-30", "yesterday"):
        try:
            L.parse_day(typed)
            check(False, f"{typed} is refused")
        except ValueError as error:
            check("isn't a date" in str(error), f"{typed} is refused with how to write a date")


async def web_rechecks():
    """Every handler of the website's rule pages refuses a person without Manage Server by itself, even if the guard before it let them through."""
    os.environ.setdefault("API_TOKEN", "test-bot-token")
    from web import rules_pages as W
    handlers = [route.handler for route in W.routes]
    refused = 0
    with patch.object(W, "member_access", AsyncMock(return_value=(SimpleNamespace(id=GUILD_ID), None, False))), patch.object(W, "manager_only", lambda request: "refused"):
        for handler in handlers:
            refused += await handler(SimpleNamespace(match_info={"guild_id": str(GUILD_ID), "page": "counted"})) == "refused"
    check(len(handlers) == 8 and refused == 8, f"all {len(handlers)} rule page handlers recheck Manage Server ({refused} refused)")


def long_keywords():
    """A keyword longer than an autocomplete value can hold is still found from its cut value, unless two keywords start the same."""
    from cogs.utils import lookup as L
    long_one = "a" * 150
    rules = R.ServerRules(R.GuildRules(), (R.KeywordRule(long_one), R.KeywordRule("bruh")))
    cut = (L.KEYWORD_PREFIX + long_one)[:C.CHOICE_LIMIT]
    check(C.resolve_metric(rules, cut) == L.KEYWORD_PREFIX + long_one, "a 150-character keyword picked from the suggestions is found")
    twins = R.ServerRules(R.GuildRules(), (R.KeywordRule(long_one), R.KeywordRule(long_one + "b")))
    check(C.resolve_metric(twins, cut) is None, "a cut value two keywords start is refused rather than guessed")
    check(C.resolve_metric(rules, "kw:bruh") == "kw:bruh" and C.resolve_metric(rules, "BRUH") == "kw:bruh", "short keywords resolve as before")


def labels(menu):
    found = {}

    def walk(item):
        label = getattr(item, "label", None) or getattr(item, "placeholder", None)
        if label:
            found[label] = item
        for child in getattr(item, "children", []):
            walk(child)
    for top in menu.children:
        walk(top)
    return found


async def keyword_picker_pages():
    """/settings can open the rule of every keyword, past the first 25 and over 100 characters, a page at a time."""
    from cogs.counter_cmds import SettingsMenuView
    from cogs.utils.components import TEXT_BUDGET
    db, _ = make_db()
    long_one = "z" * 150
    await db.add_keywords(GUILD_ID, [f"word{n:02d}" for n in range(60)] + [long_one])
    guild = SimpleNamespace(id=GUILD_ID, name="G", icon=None, get_channel=lambda cid: None, roles=[], text_channels=[])
    menu = SettingsMenuView(SimpleNamespace(db=db, get_cog=lambda name: None), guild, 1)
    await menu.load_state()
    menu.active_tab = "keywords"
    menu.build_ui()
    found = labels(menu)
    check("Keywords 1–25 of 61" in found and found["Previous keywords"].disabled and not found["Next keywords"].disabled, "61 keywords: the first page of 25, with Next")
    await found["Next keywords"].callback(interaction())
    await found_next(menu, "Keywords 26–50 of 61", "word25")
    found = labels(menu)
    await found["Next keywords"].callback(interaction())
    found = labels(menu)
    options = [o.value for o in found["Change how a keyword is counted"].options]
    check("Keywords 51–61 of 61" in found and found["Next keywords"].disabled and options[-1] == long_one[:100], "the last page holds the long keyword, cut to 100 characters")
    remove = [o.value for o in found["Remove keywords"].options]
    check(remove == [f"word{n:02d}" for n in range(50, 60)], "the remove select shows the same page (without the keyword too long to remove there)")
    pick = interaction()
    pick.data = {"values": [long_one[:100]]}
    await found["Change how a keyword is counted"].callback(pick)
    check(menu.active_tab == "keyword" and menu.keyword_name == long_one, "picking the cut value opens the 150-character keyword's rule")
    top = menu.children[0]
    count = sum(1 for _ in _walk(top))
    check(count <= 40 and len(text_of(top)) <= TEXT_BUDGET, f"the long keyword's page fits ({count} components)")


def _walk(item):
    yield item
    for child in getattr(item, "children", []):
        yield from _walk(child)


async def found_next(menu, label, first):
    found = labels(menu)
    options = [o.value for o in found["Change how a keyword is counted"].options]
    check(label in found and options[0] == first and len(options) == 25, f"Next shows {label}")
    menu.active_tab = "keywords"
    menu.build_ui()


def help_time_frames():
    """/help's /count page names only time frames /count has."""
    source = open("cogs/help.py", encoding="utf-8").read()
    check("this week" not in source and "the last 7 or 30 days" in source, "/help offers the time frames /count has (no \"this week\")")


async def main():
    db, _ = make_db()
    await message_stats(db)
    await concurrent_saves()
    await alert_totals()
    await keyword_adds()
    await own_messages()
    await private_reasons()
    dates()
    await web_rechecks()
    long_keywords()
    await keyword_picker_pages()
    help_time_frames()
    print(f"wc_review_fixes_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
