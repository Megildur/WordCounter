"""Checks the swear jar's rules in cogs/utils/jar.py and the default word lists in cogs/utils/swear_words.py: what typing a word into the add, remove and tier forms changes, that no word is on a list twice, where the jar listens, how amounts are shown and read, what clean days pay, and that Discord's forms and the website's agree.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_jar_rules_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.abspath("tests/helpers"))

import discord  # noqa: E402

import wc_sqlite_db  # noqa: E402
import web_site  # noqa: E402
from cogs import swear_jar  # noqa: E402
from cogs.utils import jar, rules, swear_filter, swear_store, swear_words  # noqa: E402
from cogs.utils.server_settings import parse_keywords  # noqa: E402
from web import core as web_core  # noqa: E402
from web import dashboard as web_dashboard  # noqa: E402
from web import swearjar as web_swearjar  # noqa: E402

FAILS: list[str] = []
MILD, EXPLICIT, SLUR = swear_words.MILD, swear_words.EXPLICIT, swear_words.SLUR
ENGLISH = ("en",)
BOTH = ("en", "pl")
GUILD = 1


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def same(found: object, expected: object, msg: str) -> None:
    check(found == expected, f"{msg} ({found})")


def apply(overrides: list, changes: list, forget: list) -> list:
    """The jar_words rows after a change was saved."""
    rows = {key: (key, tier, gone) for key, tier, gone in overrides}
    rows.update({key: (key, tier, gone) for key, tier, gone in changes})
    return [row for key, row in rows.items() if key not in forget]


def find(overrides: list, text: str, languages: tuple[str, ...] = BOTH) -> list[int]:
    return swear_filter.matcher_for(tuple(overrides), languages).find(text)


def test_word_lists() -> None:
    """No default word is there twice or already caught by another one, so taking a word off really takes it off."""
    entries = swear_filter.DEFAULT_ENTRIES
    check(len({entry.key for entry in entries}) == len(entries), "no default word has the same key as another")
    check(set(swear_words.LANGUAGES) == set(swear_words.LANGUAGE_COLUMNS), "every language has its settings column")
    check(set(swear_words.TIER_NAMES) == {MILD, EXPLICIT, SLUR}, "every tier has a name")
    alone = {entry.key: swear_filter.SwearMatcher([entry]) for entry in entries}
    still = {
        entry.key: other.key
        for entry in entries
        for other in entries
        if other is not entry and other.language == entry.language and alone[other.key].find(entry.word)
    }
    # A letter may be stretched, so a shorter word catches these in their plain form. They are there for their endings and their censored forms (ji**aboo).
    expected = {"fukk*": "fuk", "spazz*": "spaz", "jiggaboo*": "jigaboo*"}
    same(still, expected, "a word taken off a list isn't still fined because of another one")
    for key, kind in (("dupę", "spelling"), ("=pedał", "spelling"), ("~fuck", "anywhere"), ("crap*", "prefix")):
        found = [entry.kind for entry in entries if entry.key == key]
        same(found, [kind], f"{key} is on the list once, as {kind}")
    for phrase in swear_words.SAFE_PHRASES:
        found = swear_filter.matcher_for(()).find(phrase)
        check(found == [], f"the harmless phrase {phrase!r} costs nothing")
    needless = [
        word
        for word in swear_words.SAFE_WORDS
        if word not in ("nasrallah", "jeebies")
        and not any(p.search(word) for p in swear_filter.matcher_for((), ENGLISH).patterns.values())
    ]
    check(not needless, f"every harmless word is there because a pattern hits it ({needless})")


def test_typed_words() -> None:
    """What the forms do with a typed word, in a server that has English on, or English and Polish."""
    for name, action, words, tier, rows, languages, expected in (
        # Adding.
        ("a new word", "add", ["Yeet"], 3, [], ENGLISH, ([("yeet", 3, False)], [], [])),
        ("a word typed twice", "add", ["yeet", "YEET"], 3, [], ENGLISH, ([("yeet", 3, False)], [], [])),
        ("a default word", "add", ["hell"], 3, [], ENGLISH, ([("hell", 3, False)], [], [])),
        ("a removed default word", "add", ["hell"], 1, [("hell", 1, True)], ENGLISH, ([], ["hell"], [])),
        ("two forms of one Polish word", "add", ["dupa", "dupą"], 2, [], BOTH, ([("dupa", 2, False)], [], [])),
        ("dupe, which is dupę without its accent", "add", ["dupe"], 3, [], ENGLISH, ([("dupe", 3, False)], [], [])),
        ("dupe with Polish on", "add", ["dupe"], 3, [], BOTH, ([("dupe", 3, False)], [], [])),
        ("pedal with Polish on", "add", ["pedal"], 3, [], BOTH, ([("pedal", 3, False)], [], [])),
        ("pedał with Polish on", "add", ["pedał"], 2, [], BOTH, ([("=pedał", 2, False)], [], [])),
        ("a Polish word with Polish off", "add", ["dupa"], 3, [], ENGLISH, ([("+dupa", 3, False)], [], [])),
        ("words no jar can match", "add", ["a *", "foo'", "bar-", "*yeet*", "2"], 3, [], ENGLISH, None),
        # Removing.
        ("a default word", "remove", ["damn"], None, [], ENGLISH, ([("damn*", 1, True)], [], [])),
        ("a word shown as *fuck*", "remove", ["*fuck*"], None, [], ENGLISH, ([("~fuck", 2, True)], [], [])),
        ("an own word", "remove", ["yeet"], None, [("yeet", 3, False)], ENGLISH, ([], ["yeet"], [])),
        ("a word that isn't there", "remove", ["yeet"], None, [], ENGLISH, ([], [], ["yeet"])),
        ("a removed word", "remove", ["hell"], None, [("hell", 1, True)], ENGLISH, ([], [], ["hell"])),
        (
            "an own word that is Polish too",
            "remove",
            ["dupa"],
            None,
            [("+dupa", 3, False)],
            ENGLISH,
            ([], ["+dupa"], []),
        ),
        ("a Polish word with Polish off", "remove", ["dupa"], None, [], ENGLISH, ([("dupa", 1, True)], [], [])),
        # Moving.
        ("a default word", "tier", ["hell"], 2, [], ENGLISH, ([("hell", 2, False)], [], [])),
        ("a removed word", "tier", ["hell"], 2, [("hell", 1, True)], ENGLISH, ([], [], ["hell"])),
        ("a removed word to its own tier", "tier", ["hell"], 1, [("hell", 1, True)], ENGLISH, ([], [], ["hell"])),
        ("a moved word back", "tier", ["hell"], 1, [("hell", 2, False)], ENGLISH, ([], ["hell"], [])),
        ("an own word", "tier", ["yeet"], 1, [("yeet", 3, False)], ENGLISH, ([("yeet", 1, False)], [], [])),
        (
            "an own word that is Polish too",
            "tier",
            ["dupa"],
            1,
            [("+dupa", 3, False)],
            ENGLISH,
            ([("+dupa", 1, False)], [], []),
        ),
    ):
        found = jar.word_changes(action, words, tier, rows, languages)[:3]
        same(found, expected or ([], [], words), f"{action} {name}: {words} with {'+'.join(languages)} on")

    # What the change does to the next message.
    for text, languages in (("dupa", ENGLISH), ("dupe", ENGLISH), ("dupe", BOTH), ("pedal", BOTH), ("dupę", ENGLISH)):
        rows = apply([], *jar.word_changes("add", [text], 3, [], languages)[:2])
        same(find(rows, text, languages), [3], f"{text} is fined after it was added with {'+'.join(languages)} on")
        shown = [word for words in jar.listed_words(rows, jar.YOURS).values() for _, word, _ in words]
        same(shown, [text], f"and {text} is shown among the server's own words")
        rows = apply(rows, *jar.word_changes("remove", [text], None, rows, languages)[:2])
        same(find(rows, text, languages), [], f"and {text} isn't fined after it was removed")
    rows = apply([], *jar.word_changes("remove", ["dupa"], None, [], BOTH)[:2])
    same(find(rows, "dupa dupą"), [], "a removed Polish word isn't fined in any form")
    # Words saved before the forms refused them, and default words that were on the list twice.
    same(find([("a *", 3, False)], "apple and all a", ENGLISH), [3], "a saved 'a *' matches a, not every word with one")
    same(find([("foo'", 3, False)], "foo' foo", ENGLISH), [3, 3], "a saved word with a mark at its end is found")
    same(find([("dupą", 2, False)], "dupą"), [2], "a word that was a default one keeps the tier the server gave it")
    same(find([("dupą", 1, True)], "crap"), [1], "and one the server had removed changes nothing")


def test_what_an_edit_did() -> None:
    """An edit saves only rows that aren't there already, and counts each word once, for what became of it."""
    rows = [("yeet", 3, False), ("hell", 2, False), ("damn*", 1, True)]
    for name, edit, saved, counts in (
        ("new, moved and known words", jar.word_changes("add", ["pog", "yeet", "hell"], 2, rows), 2, (1, 0, 1)),
        ("words that are there", jar.word_changes("add", ["yeet"], 3, rows), 0, (0, 0, 0)),
        ("a default word in its own tier", jar.word_changes("add", ["crap"], 1, []), 0, (0, 0, 0)),
        ("a removed word", jar.word_changes("add", ["damn"], 1, rows), 1, (1, 0, 0)),
        ("a removed word in another tier", jar.word_changes("add", ["damn"], 2, rows), 1, (1, 0, 0)),
        ("one word in two forms", jar.word_changes("remove", ["dupa", "dupą", "DUPA"], None, []), 1, (0, 1, 0)),
        ("a tier it has", jar.word_changes("tier", ["yeet", "hell"], 2, rows), 1, (0, 0, 1)),
        ("ticked words", jar.picked_changes("tier", ["yeet", "hell", "nope"], 1, rows), 2, (0, 0, 2)),
        ("ticked words to remove", jar.picked_changes("remove", ["yeet", "hell", "damn*"], None, rows), 2, (0, 2, 0)),
        ("words put back", jar.picked_changes("back", ["damn*", "yeet", "damn*"], None, rows), 1, (1, 0, 0)),
    ):
        found = tuple(map(len, (edit.added, edit.removed, edit.moved)))
        same((len(edit.changes) + len(edit.forget), found), (saved, counts), f"{name}: rows saved, and what they did")


def test_ticked_words() -> None:
    changes = jar.key_changes("remove", ["hell", "yeet"], None)
    same(changes, ([("hell", 1, True)], ["yeet"]), "ticked words: a default one is hidden and an own one deleted")
    changes = jar.key_changes("tier", ["hell", "yeet"], 1)
    same(changes, ([("yeet", 1, False)], ["hell"]), "ticked words: one back at its own tier needs no row")


def test_word_pages() -> None:
    """The pages show every word a server has once, in the tier it's fined at and the tab it belongs to, with where it came from."""
    defaults = {code: sum(map(len, tiers.values())) for code, (_, tiers) in swear_words.LANGUAGES.items()}
    same(jar.default_counts(), defaults, "the default words of each language are counted")
    changed = [("yeet", 2, False), ("+dupa", 3, False), ("hell", 3, False), ("crap*", 1, True), ("gone", 2, True)]
    counts = {"en": defaults["en"] - 1, "pl": defaults["pl"], "yours": 2}
    same(jar.tab_counts(changed), counts, "a word taken off isn't counted, and an own one is")
    same(jar.moved_words(changed), {"hell": SLUR}, "one default word was moved")
    same(jar.moved_words([("hell", MILD, False)]), {}, "a word saved at its own tier wasn't")
    same(jar.removed_words(changed), [("crap*", "crap*", "Mild")], "one default word was taken off")
    same(jar.removed_words(changed, "pl"), [], "and it isn't a Polish one")
    pages = {tab: jar.listed_words(changed, tab) for tab in jar.WORD_TABS}
    for tab, tiers in pages.items():
        same(sum(map(len, tiers.values())), counts[tab], f"{jar.tab_name(tab)} lists as many words as its tab says")
    listed = [(tier, row) for tiers in pages.values() for tier, rows in tiers.items() for row in rows]
    everything = [(tier, row) for tier, rows in jar.listed_words(changed).items() for row in rows]
    same(sorted(listed) == sorted(everything), True, "the tabs together list what is fined, and no word twice")
    notes = {key: (tier, shown, note) for tier, (key, shown, note) in listed}
    for key, expected in (
        ("yeet", (EXPLICIT, "yeet", "yours")),
        ("+dupa", (SLUR, "dupa", "yours")),
        ("hell", (SLUR, "hell", "moved from Mild")),
        ("=pedał", (SLUR, "pedał", "this spelling only")),
        ("~fuck", (EXPLICIT, "*fuck*", "")),
    ):
        same(notes.get(key), expected, f"{key} as the page shows it")
    names = [jar.tab_name(tab) for tab in jar.WORD_TABS]
    same(names, ["English", "Polish", "Your words"], "the tabs have names")
    found = [jar.word_tab(value) for value in ("pl", "yours", "xx", "", None)]
    same(found, ["pl", "yours", "en", "en", "en"], "an unknown tab opens the first")
    for typed, tier in (
        ("1", MILD),
        (" 2 ", EXPLICIT),
        ("SLURS", SLUR),
        ("explicit", EXPLICIT),
        ("4", None),
        ("", None),
    ):
        same(jar.parse_tier(typed), tier, f"the tier typed as {typed!r}")
    settings = priced("money", 25)
    same(jar.prices(settings), {MILD: 1, EXPLICIT: 4, SLUR: 10}, "each tier has its price")
    most = swear_filter.MAX_FINED_PER_MESSAGE
    fined = swear_filter.fine_for([MILD] * most + [SLUR], jar.prices(settings))
    same(fined, (most, most + 9), f"a message is fined for its {most} priciest swears")


def test_where_the_jar_listens() -> None:
    """Tracking decides first, an exception for the channel, its parent or its category next, and an age-restricted channel is left out with everything in it."""
    channels = {
        100: SimpleNamespace(id=100, category_id=50, is_nsfw=lambda: False),
        200: SimpleNamespace(id=200, category_id=50, is_nsfw=lambda: True),
        300: SimpleNamespace(id=300, category_id=None),
    }
    server = SimpleNamespace(id=GUILD, get_channel=channels.get, get_channel_or_thread=channels.get)
    # Archived threads, which only their ids are known of.
    parents = {101: 100, 201: 200}
    # The one entry on the watch list in whole server mode.
    everywhere = {1}
    for name, channel, watched, ignored, picked, skip, expected in (
        ("a channel in whole server mode", 100, everywhere, set(), {}, True, (True, 100)),
        ("an ignored one", 100, everywhere, {100}, {}, True, (False, 100)),
        ("one that isn't on the list of watched ones", 100, {300}, set(), {}, True, (False, 100)),
        ("a watched one", 100, {100}, set(), {}, True, (True, 100)),
        ("an included one that isn't tracked", 100, {300}, set(), {100: "include"}, True, (True, 100)),
        ("one in an included category", 100, {300}, set(), {50: "include"}, True, (True, 100)),
        ("one in an excluded category", 100, everywhere, set(), {100: "include", 50: "exclude"}, True, (False, 100)),
        ("an age-restricted one", 200, {200}, set(), {200: "include"}, True, (False, 200)),
        ("an age-restricted one that counts", 200, {200}, set(), {}, False, (True, 200)),
        ("a channel without an age restriction to ask for", 300, everywhere, set(), {}, True, (True, 300)),
        ("an archived thread", 101, {100}, set(), {}, True, (True, 100)),
        ("an archived thread of an excluded channel", 101, everywhere, set(), {100: "exclude"}, True, (False, 100)),
        ("an archived thread in an age-restricted channel", 201, everywhere, set(), {}, True, (False, 200)),
        ("the same where they count", 201, everywhere, set(), {}, False, (True, 200)),
    ):
        found = jar.jar_checks(server, channel, watched, ignored, picked, skip, parents)
        same(found, expected, f"{name}: whether the jar listens, and where it counts")
    found = jar.jar_checks(server, channels[200], everywhere, set(), {}, True)
    same(found, (False, 200), "an age-restricted channel given as itself is left out too")


def priced(currency: str, worth: int, **names: str) -> dict:
    """A server's settings with a unit worth so many cents or tokens."""
    column = "unit_cents" if currency == "money" else "tokens_per_unit"
    return {**swear_store.JAR_DEFAULTS, "currency": currency, column: worth, **names}


def test_amounts() -> None:
    """Money and tokens are shown to the last cent and read as people type them, and anything else is refused instead of guessed at."""
    quarters, tokens = priced("money", 25), priced("tokens", 3, token_name="coin", token_plural="coins")
    for settings, units, expected in (
        (quarters, 0, "$0.00"),
        (quarters, 1, "$0.25"),
        (quarters, -5, "-$1.25"),
        (quarters, 4_000_000, "$1,000,000.00"),
        (priced("money", 100_000), 2**63 - 1, "$9,223,372,036,854,775,807,000.00"),
        (priced("money", 1), -(2**63 - 1), "-$92,233,720,368,547,758.07"),
        (tokens, 1, "3 coins"),
        (tokens, -400, "-1,200 coins"),
        ({**tokens, "tokens_per_unit": 1}, 1, "1 coin"),
        ({**tokens, "tokens_per_unit": 1}, 0, "0 coins"),
    ):
        same(jar.money(settings, units), expected, f"{units} units of {jar.unit_label(settings)}")
    for typed, cents in (
        ("0.25", 25),
        (" $0.25 ", 25),
        ("$ 5", 500),
        (".5", 50),
        ("5.", 500),
        ("1", 100),
        ("$1,000", 100_000),
        ("1,000.00", 100_000),
        ("0.01", 1),
        ("1000.01", None),
        ("0", None),
        ("0.00", None),
        ("", None),
        ("$", None),
        (".", None),
        # Not to the cent, so there is no telling which cent is meant.
        ("1.005", None),
        ("0.006", None),
        ("1000.004", None),
        ("-1", None),
        ("$-1", None),
        ("$+1", None),
        ("$$1", None),
        ("1e2", None),
        ("1_000", None),
        ("1,00", None),
        ("0,25", None),
        ("1,2,3", None),
        ("nan", None),
        ("inf", None),
        ("١٠", None),
        ("５", None),
        ("9" * 5000, None),
        ("1" + ",000" * 1500, None),
    ):
        same(jar.parse_unit_cents(typed), cents, f"a unit worth {typed[:20]!r}")
    for settings, typed, units in (
        (quarters, "50", 200),
        (quarters, "$1,000", 4000),
        (quarters, "0.26", 2),
        (quarters, "0.01", 1),
        (quarters, "2,500,000.00", 10_000_000),
        (quarters, "2,500,000.01", None),
        (quarters, "1.005", None),
        (quarters, "0", None),
        (quarters, "-5", None),
        (quarters, "1,2,3", None),
        (quarters, "1e2", None),
        (quarters, "1" * 400, None),
        (tokens, "9", 3),
        (tokens, "10", 4),
        (tokens, "1,000", 334),
        (tokens, "30,000,000", 10_000_000),
        (tokens, "30,000,001", None),
        (tokens, "0", None),
        (tokens, "10.5", None),
        (tokens, "0.0001", None),
        (tokens, "$50", None),
        (tokens, "1_000", None),
        (tokens, "٥٠", None),
        (tokens, "9" * 5000, None),
    ):
        same(jar.parse_amount(settings, typed), units, f"a goal of {typed[:20]!r} {settings['currency']}")
    for typed, tiers in (
        (("1", "4", "10"), (1, 4, 10)),
        ((" 1 ", "1000", "1,000"), (1, 1000, 1000)),
        (("0", "4", "10"), None),
        (("1", "4", "1001"), None),
        (("1", "4"), None),
        (("1", "4", "10", "20"), None),
        (("1", "4", ""), None),
        (("1", "4", "1.5"), None),
        (("1", "4", "-1"), None),
        (("١", "٢", "٣"), None),
        (("1", "2", "５"), None),
        (("1", "2", "²"), None),
        (("1", "2", "9" * 5000), None),
    ):
        expected = dict(zip(("tier1", "tier2", "tier3"), tiers, strict=True)) if tiers else None
        same(jar.parse_prices(typed), expected, f"prices of {[value[:9] for value in typed]}")
    for (name, plural, count), expected in (
        (("coin", "coins", "5"), ("coin", "coins", 5)),
        ((" Jar  Dime ", "Jar\nDimes", "10,000"), ("Jar Dime", "Jar Dimes", 10_000)),
        (("a" * 29 + "   b", "b" * 40, "1"), ("a" * 29, "b" * 30, 1)),
        # A picture made of several characters stays whole.
        (("❤️", "👩‍🚀", "1"), ("❤️", "👩‍🚀", 1)),
        (("co\u202ein", "co\u200bins", "1"), ("coin", "coins", 1)),
        (("\u200b", "coins", "1"), None),
        (("coin", "\ufe0f\u200d", "1"), None),
        (("coin", " ", "1"), None),
        (("coin", "coins", "0"), None),
        (("coin", "coins", "10001"), None),
        (("coin", "coins", "５"), None),
    ):
        columns = ("token_name", "token_plural", "tokens_per_unit")
        expected = dict(zip(columns, expected, strict=True)) if expected else None
        same(jar.parse_tokens(name, plural, count), expected, f"tokens called {ascii(name[:12])}, {count} each")


def test_days() -> None:
    """What clean days pay, how long a debt takes, and which day and week it is."""
    paid = {day: jar.credit_for(day) for day in (1, 6, 7, 8, 14, 29, 30, 31, 59, 60, 61, 90, 365)}
    bonuses = {7: 4, 30: 11, 60: 11, 90: 11}
    same(paid, {day: bonuses.get(day, 1) for day in paid}, "a clean day pays 1, and more on days 7, 30, 60 and 90")
    for debt, streak, expected in (
        (0, 5, "0"),
        (1, 0, "1"),
        (6, 0, "6"),
        (10, 0, "7"),
        (4, 6, "1"),
        (11, 0, "8"),
        # Every 30 days past day 30 pay 40, so this is 91 times 30 days and 20 more, on day 30.
        (91 * 40 + 20, 30, "2,750"),
        (121 * 40 + 20, 30, "3,650"),
        (121 * 40 + 21, 30, "3,650+"),
        (10**12, 0, "3,650+"),
    ):
        same(jar.days_to_clear(debt, streak), expected, f"the days a debt of {debt} takes from a streak of {streak}")
    # Thursday the 31st of December 2026, as day 0 was a Thursday.
    thursday = 20_818
    same(jar.utc_day(thursday * 86400.0), thursday, "a day begins at midnight UTC")
    same(jar.utc_day(thursday * 86400.0 + 86399.5), thursday, "and lasts until the next midnight")
    for day, monday in ((thursday, thursday - 3), (thursday - 3, thursday - 3), (thursday - 4, thursday - 10)):
        same(jar.week_start(day), monday * 86400.0, f"the week of day {day} begins on its Monday")
    same(jar.week_index(thursday + 4) - jar.week_index(thursday + 3), 1, "a new week begins after Sunday")


def test_goals() -> None:
    """The largest goal can be opened in both forms, and a goal shows how full it is from 0 to 100 percent."""
    for progress, target, expected in (
        (0, 200, 0),
        (1, 200, 0),
        (199, 200, 99),
        (200, 200, 100),
        (900, 200, 100),
        (-40, 200, 0),
        (5, 0, 100),
    ):
        same(jar.goal_percent({"progress": progress, "target": target}), expected, f"{progress} of {target} in percent")


class FakeRole:
    """A role with a place in the server's list, its permissions and how many members have it."""

    def __init__(self, position: int, holders: int = 0, managed: bool = False, **permissions: bool) -> None:
        self.position, self.managed = position, managed
        self.permissions = discord.Permissions(**permissions)
        self.guild = SimpleNamespace(default_role=SimpleNamespace(permissions=discord.Permissions()))
        self.members = [None] * holders
        self.mention = f"<@&{position}>"

    def is_default(self) -> bool:
        return self.position == 0

    def __ge__(self, other: FakeRole) -> bool:
        return self.position >= other.position


def test_roles() -> None:
    """The jar gives its roles to whoever earns them, so a role with any power over other members, or out of reach of WordCounter or of the person picking it, is refused."""
    harmless = (
        "view_channel send_messages embed_links attach_files add_reactions read_message_history connect speak stream "
        "change_nickname use_application_commands external_emojis create_public_threads send_polls create_instant_invite"
    ).split()
    same(jar.staff_powers(FakeRole(1, **dict.fromkeys(harmless, True))), [], "a role for chatting has no power")
    for power, name in (
        ("administrator", "Administrator"),
        ("ban_members", "Ban Members"),
        ("manage_guild", "Manage Server"),
        ("moderate_members", "Moderate Members"),
        ("mention_everyone", "Mention Everyone"),
        ("view_audit_log", "View Audit Log"),
        ("move_members", "Move Members"),
        ("mute_members", "Mute Members"),
        ("deafen_members", "Deafen Members"),
        ("manage_nicknames", "Manage Nicknames"),
        ("manage_events", "Manage Events"),
        ("pin_messages", "Pin Messages"),
        ("view_guild_insights", "View Server Insights"),
        ("create_events", "Create Events"),
        ("create_expressions", "Create Expressions"),
        ("bypass_slowmode", "Bypass Slowmode"),
    ):
        same(jar.staff_powers(FakeRole(1, **{power: True})), [name], f"{power} is a power, by its name")
    copied = FakeRole(1, mention_everyone=True, mute_members=True, ban_members=True)
    copied.guild.default_role.permissions = discord.Permissions(mention_everyone=True, ban_members=True)
    same(
        jar.staff_powers(copied),
        ["Ban Members", "Mute Members"],
        "what @everyone may do already is no power, unless Discord asks moderators two-factor authentication for it",
    )
    copied.guild.default_role = None
    same(len(jar.staff_powers(copied)), 3, "with @everyone not loaded, all of them count")
    bot = SimpleNamespace(guild_permissions=discord.Permissions(manage_roles=True), top_role=FakeRole(10))
    weak = SimpleNamespace(guild_permissions=discord.Permissions(), top_role=FakeRole(10))
    server = SimpleNamespace(id=GUILD, me=bot, owner_id=7)
    owner, manager = SimpleNamespace(id=7, top_role=FakeRole(1)), SimpleNamespace(id=8, top_role=FakeRole(5))
    loud = FakeRole(2, mention_everyone=True, mute_members=True, ban_members=True, view_audit_log=True)
    for name, guild, role, member, single, expected in (
        ("a plain role", server, FakeRole(2), manager, False, None),
        ("no role", server, None, None, False, "no longer exists"),
        ("@everyone", server, FakeRole(0), None, False, "can't be given out by bots"),
        ("a bot's own role", server, FakeRole(2, managed=True), None, False, "can't be given out by bots"),
        ("a role while Manage Roles is off", SimpleNamespace(id=1, me=weak), FakeRole(2), None, False, "Manage Roles"),
        ("a role in a server that isn't loaded", SimpleNamespace(id=1, me=None), FakeRole(2), None, False, "Manage"),
        ("WordCounter's highest role", server, FakeRole(10), None, False, "Move WordCounter's role above"),
        ("a role with a power", server, FakeRole(2, mute_members=True), None, False, "permissions (Mute Members)"),
        ("a role at the picker's highest", server, FakeRole(5), manager, False, "at or above your highest role"),
        ("the same for the owner", server, FakeRole(5), owner, False, None),
        ("a member who left", server, FakeRole(2), SimpleNamespace(id=9), False, "at or above your highest role"),
        ("a Potty Mouth role 10 have", server, FakeRole(2, holders=10), None, True, None),
        ("one 11 have", server, FakeRole(2, holders=11), None, True, "held by too many members"),
        ("a clean streak role 11 have", server, FakeRole(2, holders=11), None, False, None),
    ):
        said = jar.role_problem(guild, role, member, single_holder=single)
        check(said is None if expected is None else expected in (said or ""), f"{name}: {said}")
    check(jar.role_problem(server, loud).count(",") == 3, "at most three powers are named")


async def test_handing_out_roles() -> None:
    """A role with a staff permission isn't given to anyone, a moderators' role isn't touched at all, and any other is still taken from whoever has it."""
    bot = SimpleNamespace(guild_permissions=discord.Permissions(manage_roles=True), top_role=FakeRole(10))
    for name, role, gives, takes in (
        ("a plain role", FakeRole(2), True, True),
        ("a role that mutes", FakeRole(2, mute_members=True), False, True),
        ("a moderators' role", FakeRole(2, ban_members=True, mute_members=True), False, False),
        ("a role above WordCounter's", FakeRole(11), False, False),
    ):
        holder = SimpleNamespace(id=1, roles=[role], remove_roles=mock.AsyncMock())
        winner = SimpleNamespace(id=2, roles=[], add_roles=mock.AsyncMock())
        role.id, role.members = 5, [holder]
        guild = SimpleNamespace(
            id=GUILD, name="Server", icon=None, me=bot, owner_id=7, get_role={5: role}.get, get_member={2: winner}.get
        )
        db = SimpleNamespace(jar_top_fined=mock.AsyncMock(return_value=2))
        cog = swear_jar.SwearJar(SimpleNamespace(tree=mock.MagicMock(), db=db, blacklisted=set()))
        moved = winner.add_roles, holder.remove_roles
        await cog._rotate_potty_role(guild, {"potty_role_id": 5, "clean_role_id": 5}, 20_818)
        same([move.await_count for move in moved], [0, 0], f"{name}: not moved while it's the clean streak role too")
        await cog._rotate_potty_role(guild, {"potty_role_id": 5, "clean_role_id": 6}, 20_818)
        same(
            [move.await_count for move in moved],
            [int(gives), int(takes)],
            f"{name}: given on Monday, and taken from last week's holder",
        )
        menu = settings_menu(FakeDatabase(), guild)
        menu.settings = {**swear_store.JAR_DEFAULTS, "potty_role_id": 5}
        container = discord.ui.Container()
        menu._populate_roles_tab(container)
        problem = jar.role_problem(guild, role)
        shown = container.children[0].content
        check(
            shown.count(problem) == 1 if problem else "can't" not in shown,
            f"{name}: the Roles tab says why ({problem})",
        )


class FakeDatabase:
    """The parts of the database the settings read and write, for one server."""

    def __init__(self, overrides: list | None = None, goal: dict | None = None, **settings: object) -> None:
        self.settings = {**swear_store.JAR_DEFAULTS, **settings}
        self.overrides = list(overrides or [])
        self.goal = goal

    async def jar_settings(self, _guild_id: int) -> dict:
        return dict(self.settings)

    async def jar_goal(self, _guild_id: int) -> dict | None:
        return self.goal

    async def jar_lookup(self, _guild_id: int, *, goal: bool = False) -> dict:
        return {"settings": dict(self.settings)} | ({"goal": self.goal} if goal else {})

    async def jar_bundle(self, _guild_id: int, *, include_goal: bool = False) -> dict:
        bundle = {"settings": dict(self.settings), "overrides": list(self.overrides), "rules": {}}
        return bundle | ({"goal": self.goal} if include_goal else {})

    async def jar_edit_words(self, _guild_id: int, plan: object) -> jar.WordEdit:
        edit = plan(list(self.overrides), dict(self.settings))
        self.overrides = apply(self.overrides, edit.changes, edit.forget)
        return edit


def settings_menu(db: FakeDatabase, guild: object = None) -> swear_jar.JarSettingsView:
    cog = SimpleNamespace(bot=SimpleNamespace(db=db), invalidate=lambda _guild_id: None)
    return swear_jar.JarSettingsView(cog, guild or SimpleNamespace(id=1, name="Server", icon=None), 2)


async def typed_on_discord(db: FakeDatabase, action: str, words: str, tier: int | None) -> str:
    return (await settings_menu(db)._apply_words(action, parse_keywords(words), tier))["status_banner"][0]


async def typed_on_the_website(db: FakeDatabase, words: str, tier: int) -> str:
    return await web_site.jar_form(db, SimpleNamespace(id=1), None, "words_add", words=words, tier=str(tier))


async def test_both_places() -> None:
    """Discord's form and the website's go by the languages the server has on, and store the same."""
    for polish in (0, 1):
        discord_db, web_db = FakeDatabase(polish=polish), FakeDatabase(polish=polish)
        said = await typed_on_discord(discord_db, "add", "dupa, yeet, hell", 3)
        code = await typed_on_the_website(web_db, "dupa, yeet, hell", 3)
        expected = [("dupa" if polish else "+dupa", 3, False), ("yeet", 3, False), ("hell", 3, False)]
        same(discord_db.overrides, expected, f"three words added on Discord with Polish {'on' if polish else 'off'}")
        same(web_db.overrides, expected, "and on the website")
        moved = 1 + polish
        done = f"Added {3 - moved} word(s). Moved {moved} word(s) to {swear_words.TIER_NAMES[SLUR]}."
        same((said, code), (done, ("words_saved_moved", "yours")), "and both say so")
    db = FakeDatabase([("hell", 1, True)])
    said = await typed_on_discord(db, "tier", "hell", 2)
    same(
        said, "Nothing changed. Skipped (not on the list): hell", "moving a word that was taken off says it isn't there"
    )
    same(db.overrides, [("hell", 1, True)], "and leaves it off")


async def test_full_list() -> None:
    """A server can add only so many words of its own, on Discord and on the website, and can still change the ones it has."""
    rows = [(f"yeet{number}", 3, False) for number in range(499)]
    for name, typed in (("Discord", typed_on_discord), ("the website", typed_on_the_website)):

        async def add(db: FakeDatabase, words: str, typed=typed) -> object:
            action = ("add",) if typed is typed_on_discord else ()
            return await typed(db, *action, words, 2)

        db = FakeDatabase(rows)
        said = await add(db, "one, two")
        full = jar.WORDS_FULL if name == "Discord" else web_swearjar.Refused({"words": jar.WORDS_FULL})
        same(said, full, f"{name} says when the words don't fit")
        same(len(db.overrides), 499, f"{name} adds none of them")
        await add(db, "one")
        same(len(db.overrides), 500, f"{name} adds the last one that fits")
        await add(db, "yeet1, one, hell")
        moved = {key for key, tier, _ in db.overrides if tier == 2}
        same(moved, {"yeet1", "one", "hell"}, f"{name} still moves own and default words of a full list")
        db = FakeDatabase([*rows, *((f"zeet{number}", 3, False) for number in range(300))])
        await add(db, "yeet1")
        same(("yeet1", 2, False) in db.overrides, True, f"{name} still changes a list that was longer before")
    check("500" in jar.WORDS_FULL, "and how many a server can have")


async def test_goal_forms() -> None:
    """Both forms have room for the largest goal there can be, typed with or without its commas, and neither saves a goal without a name anyone can see."""
    page = web_core.ENV.loader.get_source(web_core.ENV, "server_swearjar.html")[0]
    room = int(re.search(r'id="jar-goal-amount".*? maxlength="(.*?)"', page)[1].replace("{{ amount_length }}", "18"))
    same(jar.AMOUNT_LENGTH, 18, "the website's box takes its room from the jar's rules")
    for settings in (priced("money", jar.CENTS_LIMIT), priced("tokens", jar.TOKENS_LIMIT)):
        name = settings["currency"]
        goal = {"label": "Movie night", "target": jar.AMOUNT_LIMIT, "progress": 0, "completed_at": None}
        goal |= {"channel_id": None, "ping": 0}
        menu = settings_menu(FakeDatabase(goal=goal, **settings))
        menu.settings, menu.goal = settings, goal
        sent = mock.AsyncMock()
        await menu._open_goal_modal(SimpleNamespace(response=SimpleNamespace(send_modal=sent)))
        _, amount = sent.await_args.args[0].inputs
        typed = jar.money(settings, jar.AMOUNT_LIMIT).split(" ")[0]
        filled = web_swearjar.goal_view(settings, goal)["target_input"]
        same(jar.parse_amount(settings, amount.default), jar.AMOUNT_LIMIT, f"{name}: Discord's form is filled in")
        same(jar.parse_amount(settings, filled), jar.AMOUNT_LIMIT, f"{name}: and so is the website's")
        check(
            max(len(amount.default), len(typed)) <= amount.max_length,
            f"{name}: {amount.default} and {typed} fit in Discord's box of {amount.max_length}",
        )
        check(max(len(filled), len(typed)) <= room, f"{name}: {filled} and {typed} fit in the website's box of {room}")
    guild = SimpleNamespace(id=GUILD, get_channel=lambda _id: None)
    for label, saved in (("\u200b", None), ("Movie\nnight", "Movie night"), ("a" * 99 + "   b", "a" * 99)):
        db = FakeDatabase()
        db.jar_set_goal = mock.AsyncMock()
        await web_site.jar_form(db, guild, None, "goal_set", label=label, amount="50")
        menu = settings_menu(db, SimpleNamespace(id=GUILD, name="Server", icon=None, me=None))
        menu.settings, menu.refresh_and_edit = db.settings, mock.AsyncMock()
        await menu._save_goal(SimpleNamespace(channel=None), [label, "50"])
        labels = [call.args[1] for call in db.jar_set_goal.await_args_list]
        same(labels, [saved, saved] if saved else [], f"the website and Discord save a goal called {ascii(label[-9:])}")


class Room(discord.TextChannel):
    """A text channel that knows what each member may do in it."""

    def __init__(self, guild: object, channel_id: int, allowed: dict[int, discord.Permissions]) -> None:
        self.guild, self.id, self.name, self.allowed = guild, channel_id, "room", allowed

    def permissions_for(self, member: object) -> discord.Permissions:
        return self.allowed.get(member.id, discord.Permissions())


async def test_goal_channels() -> None:
    """Where a goal can be announced and whether it may ping everyone is the same on Discord and on the website."""
    see, post = discord.Permissions(view_channel=True), discord.Permissions(view_channel=True, send_messages=True)
    loud = discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)
    server = SimpleNamespace(id=GUILD, name="Server", icon=None)
    me = SimpleNamespace(id=9, guild=server, guild_permissions=discord.Permissions(mention_everyone=True))
    admin = SimpleNamespace(id=2, guild=server)
    channels = {
        1: Room(server, 1, {9: post, 2: see}),
        2: Room(server, 2, {9: see, 2: see}),
        3: Room(server, 3, {9: post}),
        4: Room(server, 4, {9: loud, 2: see}),
        5: SimpleNamespace(id=5, guild=server, permissions_for=lambda _member: loud),
    }
    server.me, server.get_channel, server.get_member = me, channels.get, {2: admin, 9: me}.get
    for name, channel_id, fits, pings in (
        ("a channel both can use", 1, True, False),
        ("one WordCounter can't write in", 2, False, False),
        ("one the admin can't see", 3, False, False),
        ("one WordCounter may ping everyone in", 4, True, True),
        ("one that isn't a text channel", 5, False, True),
        ("one that is gone", 6, False, True),
    ):
        channel = channels.get(channel_id)
        same(jar.goal_channel_fits(server, admin, None, channel), fits, f"{name}: can be picked")
        same(jar.can_ping_everyone(server, channel), pings, f"{name}: can ping everyone")
        db = FakeDatabase()
        db.jar_update_goal = mock.AsyncMock()
        goal = {"label": "Pizza", "target": 5, "progress": 0, "channel_id": None, "ping": 0, "completed_at": None}
        goal["started_at"] = 1700000000.5
        db.goal = goal
        await web_site.jar_form(db, server, admin, "goal_update", channel=str(channel_id))
        on_website = db.jar_update_goal.await_count
        menu = settings_menu(db, server)
        menu.goal, menu.refresh_and_edit = goal, mock.AsyncMock()
        press = SimpleNamespace(
            user=admin,
            data={"values": [str(channel_id)]},
            response=SimpleNamespace(defer=mock.AsyncMock(), is_done=lambda: False),
        )
        await menu._on_goal_channel(press)
        same(
            (on_website, db.jar_update_goal.await_count - on_website), (fits, fits), f"{name}: the website and Discord"
        )
    kept = {"channel_id": 3}
    same(jar.goal_channel_fits(server, admin, kept, channels[3]), True, "the saved channel can stay")
    server.me = None
    same(jar.can_announce(server, channels[1]), False, "nothing is announced in a server that isn't loaded")
    same(jar.can_ping_everyone(server, channels[4]), False, "and nobody is pinged")


async def test_word_boxes() -> None:
    """Discord's box for words and the website's take the same amount."""
    page = web_core.ENV.loader.get_source(web_core.ENV, "server_swearjar.html")[0]
    menu = settings_menu(FakeDatabase())
    sent = mock.AsyncMock()
    await menu._open_words_modal("add")(SimpleNamespace(response=SimpleNamespace(send_modal=sent)))
    same(sent.await_args.args[0].inputs[0].max_length, jar.WORDS_LENGTH, "Discord's box takes its room from the rules")
    check('name="words" maxlength="{{ words_length }}"' in page, "and so does the website's")
    db = FakeDatabase()
    text = "aaa\r\nyeet" + "," * (jar.WORDS_LENGTH - 8)
    await typed_on_the_website(db, text, 2)
    same([key for key, _, _ in db.overrides], ["aaa", "yeet"], "the website reads as much as fits in its box")
    said = await typed_on_the_website(db, f"{text},", 2)
    same(list(said.errors), ["words"], "and refuses more than that, rather than leaving some of it out")


def test_numbers() -> None:
    """One reader takes the numbers that forms, addresses, Discord and the database hand over."""
    for value, expected in (
        ("5", 5),
        (5, 5),
        ("0", 0),
        (str(2**63 - 1), 2**63 - 1),
        (str(2**63), None),
        (2**63, None),
        ("5" * 5000, None),
        ("-5", None),
        (-5, None),
        (" 5", None),
        ("5.0", None),
        (5.0, None),
        ("²", None),
        ("٥", None),
        ("", None),
        (None, None),
        (True, None),
    ):
        same(rules.whole_number(value), expected, f"the whole number in {str(value)[:20]!r}")
    same(rules.whole_number("300", 256), None, "a limit of its own")
    same([rules.stored_number(raw) for raw in (" 7 ", 7, "x", None)], [7, 7, None, None], "a stored value is trimmed")
    check(web_dashboard.whole_number is rules.whole_number, "the website reads numbers with the same one")


async def test_damaged_rows() -> None:
    """A row with a value no form saves, from a change by hand or an old version, doesn't stop the server's jar, its settings or its members' pages: a setting goes back to its default and a word is left out."""
    db, conn = wc_sqlite_db.make_db()
    damaged = {"currency": "gold", "unit_cents": 0, "tokens_per_unit": -5, "tier1": -5, "tier2": 0}
    await db.jar_update(GUILD, enabled=1, tier3=7, token_name="", token_plural=" ", **damaged)
    rows = [("yeet", 99), ("", 3), ("~(", 3), ("~\\", 3), ("~[z", 3), ("hell", 0), ("damn*", 3), ("fine", 2)]
    conn.executemany("INSERT INTO jar_words (guild_id, word, tier) VALUES (?, ?, ?)", [(GUILD, *row) for row in rows])
    conn.execute("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, 'crap*', 0, 1)", (GUILD,))
    conn.commit()
    defaults = swear_store.JAR_DEFAULTS
    expected = {**{name: defaults[name] for name in (*damaged, "token_name", "token_plural")}, "tier3": 7, "enabled": 1}
    bundle = await db.jar_bundle(GUILD)
    page = await db.dashboard_member_bundle(GUILD, 5, 0.0)
    for name, settings in (
        ("the settings", await db.jar_settings(GUILD)),
        ("the jar's own read", bundle["settings"]),
        ("a member's page", page["jar_settings"]),
    ):
        same({key: settings[key] for key in expected}, expected, f"{name}: damaged values are the defaults again")
        same(jar.money(settings, -4), "-$1.00", f"{name}: a debt of 4 units is shown as money")
        same(jar.parse_amount(settings, "10"), 40, f"{name}: a goal of $10 is 40 units")
    edited = []
    await db.jar_edit_words(GUILD, lambda rows, _: edited.extend(rows) or jar.WordEdit([], [], []))
    for name, words in (("an edit of the word list", edited), ("the bundle", bundle["overrides"])):
        same(find(words, "yeet hell damn fine crap", ENGLISH), [MILD, SLUR, EXPLICIT], f"{name}: whole rows still work")
        listed = [key for tier in jar.listed_words(words, jar.YOURS).values() for key, _, _ in tier]
        check(
            "fine" in listed and "yeet" not in listed, f"{name}: the words page opens, without the damaged ({listed})"
        )
        same([key for key, _, _ in jar.removed_words(words)], ["crap*"], f"{name}: a removed word stays removed")
        priced = swear_filter.fine_for(find(words, "yeet hell damn", ENGLISH), jar.prices(bundle["settings"]))
        same(priced, (2, 8), f"{name}: a message is fined at the prices that hold")
    same(swear_store.word_rows([(None, 3, 0), ("yeet", None, 0)]), [], "a word or a tier that is missing is left out")
    missing = swear_store.settings_from([[None] * len(defaults)])
    same(missing["tier1"], defaults["tier1"], "a price that is missing is the default")
    same(swear_store.settings_from([]), dict(defaults), "a server with no row has the defaults")


async def main() -> None:
    test_word_lists()
    test_typed_words()
    test_what_an_edit_did()
    test_ticked_words()
    test_word_pages()
    test_where_the_jar_listens()
    test_amounts()
    test_days()
    test_goals()
    test_roles()
    await test_handing_out_roles()
    await test_both_places()
    await test_full_list()
    await test_goal_forms()
    await test_goal_channels()
    await test_word_boxes()
    test_numbers()
    await test_damaged_rows()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all passed' if not FAILS else f'{len(FAILS)} failed'}")
    sys.exit(1 if FAILS else 0)
