"""The small helpers /settings, the swear jar settings and the website share (cogs/utils/server_settings.py): typed keyword lists, the reset choices, the leaderboards, and the channel types that are offered for counting.

Typed lists go through the real `add_keywords`, `replace_keywords` and `save_keyword_rule` on SQLite, as the forms send them. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_server_settings_check.py
"""

import asyncio
import os
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import discord

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from wc_sqlite_db import make_db  # noqa: E402
from cogs.utils import jar as J  # noqa: E402
from cogs.utils import rules as R  # noqa: E402
from cogs.utils import server_settings as S  # noqa: E402
from cogs.utils import settings_pages  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import lookup  # noqa: E402
from web import core, dashboard, rules_pages  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


GUILD = 1
HERE = R.Place(5, frozenset({5}), "text", True, True)
SOMEONE = R.Author(7)


def typed_lists():
    """What becomes of a typed list of keywords before it is saved."""
    for typed, wanted in (
        ("Bruh, NASA,AI\ngg", ["Bruh", "NASA", "AI", "gg"]),
        ("Foo, foo, FOO, bar", ["Foo", "bar"]),
        ("STRASSE, straße", ["STRASSE", "straße"]),
        (" , ,\n\n  ,", []),
        ("", []),
        ("good  morning , Good  Morning", ["good  morning"]),
        ("one\r\ntwo", ["one", "two"]),
    ):
        found = S.parse_keywords(typed)
        check(found == wanted, f"{typed!r} is read as {found}")


def jar_words():
    """The swear jar's word forms read their lists the same way, and its words are lowercase whatever is typed."""
    changes, forget, skipped = J.word_changes("add", S.parse_keywords("FooBar, foobar, Baz"), 1, [])[:3]
    check(changes == [("foobar", 1, False), ("baz", 1, False)] and not forget and not skipped, f"added: {changes}")
    overrides = [("foobar", 1, False)]
    changes, forget, skipped = J.word_changes("remove", S.parse_keywords("FOOBAR, Nope"), None, overrides)[:3]
    check("foobar" in [*forget, *(key for key, *_ in changes)] and skipped == ["Nope"], f"removed: {forget}, {skipped}")


async def exact_case():
    """A keyword typed in a form can go by exact case: it is saved as it was typed."""
    db, _ = make_db()
    await db.add_keywords(GUILD, S.parse_keywords("NASA, gg"))
    listed = await db.get_keywords(GUILD)
    check(listed == ["NASA", "gg"], f"keywords are kept as typed ({listed})")
    said = "NASA said nasa, Nasa and NASA"
    for exact, wanted in ((False, 4), (True, 2)):
        rule = (await db.get_rules(GUILD)).keyword("NASA") or R.KeywordRule("NASA")
        problem = await db.save_keyword_rule(GUILD, replace(rule, case_sensitive=exact))
        found = (await db.get_rules(GUILD)).measure(said, 0, 0, HERE, SOMEONE).keywords.get("NASA", 0)
        check(problem is None and found == wanted, f"exact case {exact}: {found} of {said!r} count ({problem})")

    change = await db.add_keywords(GUILD, S.parse_keywords("\u200b, \u2060\ufe0f"))
    kept = await db.get_keywords(GUILD)
    check(not change.added and kept == listed, f"characters nobody sees aren't added as a keyword ({kept})")

    change = await db.replace_keywords(GUILD, S.parse_keywords("nasa, gg, New"), S.parse_keywords(", ".join(listed)))
    listed = await db.get_keywords(GUILD)
    check(
        change.added == ["New"] and sorted(listed) == ["NASA", "New", "gg"],
        f"a list saved with another case keeps the keywords it has as they are ({listed})",
    )
    rule = (await db.get_rules(GUILD)).keyword("NASA")
    check(rule is not None and rule.case_sensitive, "and their rules")


def channel_kinds():
    """Every kind of channel messages or voice time are counted in can be picked, in Discord and on the website, and alerts are offered only the ones a message can be sent to."""
    kinds = discord.ChannelType
    counted = {kinds.text, kinds.news, kinds.forum, kinds.media, kinds.voice, kinds.stage_voice}
    check(set(S.TRACKABLE_CHANNEL_TYPES) == counted, f"channels offered for counting: {S.TRACKABLE_CHANNEL_TYPES}")
    check(isinstance(S.TRACKABLE_CHANNEL_TYPES, tuple), "and the list can't be changed by accident")
    check(set(settings_pages.PICKABLE_CHANNELS) == {*counted, kinds.category}, "a keyword's channels")

    may = discord.Permissions(view_channel=True, send_messages=True)
    channels = [
        SimpleNamespace(
            id=n, name=kind.name, type=kind, position=n, flags=None, send=None, permissions_for=lambda me: may
        )
        for n, kind in enumerate(kinds, 1)
    ]
    guild = SimpleNamespace(
        me=object(),
        channels=channels,
        by_category=lambda: [(None, [channel for channel in channels if channel.type is not kinds.category])],
        get_channel=lambda channel_id: next((channel for channel in channels if channel.id == channel_id), None),
    )
    hidden = next(channel for channel in channels if channel.type is kinds.media)
    for hide in (None, hidden):
        with (
            mock.patch.object(dashboard.components, "member_can_see", lambda member, channel: channel is not hide),
            mock.patch.object(rules_pages, "member_can_see", lambda member, channel: channel is not hide),
            mock.patch.object(rules_pages, "channel_label", lambda guild, channel_id, member: str(channel_id)),
        ):
            offered = {
                guild.get_channel(option["id"]).type
                for group in dashboard.channel_groups(guild, None, False)
                for option in group["options"]
            }
            taken = {channel.type for channel in channels if dashboard.valid_channel(guild, None, channel.id, False)}
            alerts = {
                guild.get_channel(option["id"]).type
                for group in rules_pages.alert_options(guild, None, 0)
                for option in group["options"]
            }
        wanted = counted - ({hide.type} if hide else set())
        what = "without one they can't see" if hide else "all of them"
        check(offered == taken == wanted, f"the website offers and takes the same, {what} ({offered ^ wanted})")
        check(alerts == {kinds.text, kinds.news, kinds.voice}, f"and alerts only where a message can go ({alerts})")


def choices():
    """The reset choices and the leaderboards are each one list that Discord and the website both read, so what it says has to be what is done."""
    for what, (counts, jar, text) in S.WIPES.items():
        words = {"stats": (True, False), "jar": (False, True), "both": (True, True)}[what]
        check((counts, jar) == words, f"the reset {what!r} is stats {counts} and swear jar {jar}")
        kept = [name for name, reset in (("Stats", counts), ("swear jar", jar)) if not reset]
        said = [name for name in ("Stats", "swear jar") if f"{name} was kept" in text or f"{name} and tracking" in text]
        check(said == kept and "cleared" in text, f"and it says that it keeps {kept or 'nothing'} ({text!r})")
        check(core.MESSAGES[f"reset_{what}"] == ("success", text), "in Discord and on the website alike")
    ranked = {*D.LEADERBOARD_TABLES, lookup.OVERALL, "keywords"}
    check(set(S.LEADERBOARDS) == ranked, f"every ranking there is has a tab, and no other ({set(S.LEADERBOARDS)})")
    labels = {**lookup.METRIC_LABELS, lookup.OVERALL: lookup.OVERALL_LABEL}
    check({key: S.LEADERBOARDS[key] for key in labels} == labels, "which is called what /count and the website call it")


async def main():
    typed_lists()
    jar_words()
    choices()
    channel_kinds()
    await exact_case()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


asyncio.run(main())
