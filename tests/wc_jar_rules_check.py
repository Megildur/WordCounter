"""Checks the swear jar's rules in cogs/utils/jar.py and the default word lists in cogs/utils/swear_words.py: what typing a word into the add, remove and tier forms changes, and that no word is on a list twice.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_jar_rules_check.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.abspath("tests/helpers"))

import wc_sqlite_db  # noqa: E402
from cogs import swear_jar  # noqa: E402
from cogs.utils import jar, swear_filter, swear_store, swear_words  # noqa: E402
from cogs.utils.server_settings import parse_keywords  # noqa: E402
from web import core as web_core  # noqa: E402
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
        found = jar.word_changes(action, words, tier, rows, languages)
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


def test_ticked_words() -> None:
    changes = jar.key_changes("remove", ["hell", "yeet"], None)
    same(changes, ([("hell", 1, True)], ["yeet"]), "ticked words: a default one is hidden and an own one deleted")
    changes = jar.key_changes("tier", ["hell", "yeet"], 1)
    same(changes, ([("yeet", 1, False)], ["hell"]), "ticked words: one back at its own tier needs no row")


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
    for name, channel, watched, ignored, rules, skip, expected in (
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
        found = jar.jar_checks(server, channel, watched, ignored, rules, skip, parents)
        same(found, expected, f"{name}: whether the jar listens, and where it counts")
    found = jar.jar_checks(server, channels[200], everywhere, set(), {}, True)
    same(found, (False, 200), "an age-restricted channel given as itself is left out too")


class FakeDatabase:
    """The parts of the database the settings read and write, for one server."""

    def __init__(self, overrides: list | None = None, goal: dict | None = None, **settings: object) -> None:
        self.settings = {**swear_store.JAR_DEFAULTS, **settings}
        self.overrides = list(overrides or [])
        self.goal = goal

    async def jar_settings(self, _guild_id: int) -> dict:
        return dict(self.settings)

    async def jar_word_overrides(self, _guild_id: int) -> list:
        return list(self.overrides)

    async def jar_set_words(self, _guild_id: int, changes: list) -> None:
        self.overrides = apply(self.overrides, changes, [])

    async def jar_forget_words(self, _guild_id: int, forget: list) -> None:
        self.overrides = apply(self.overrides, [], forget)


def settings_menu(db: FakeDatabase, guild: object = None) -> swear_jar.JarSettingsView:
    cog = SimpleNamespace(bot=SimpleNamespace(db=db), invalidate=lambda _guild_id: None)
    return swear_jar.JarSettingsView(cog, guild or SimpleNamespace(id=1, name="Server", icon=None), 2)


async def typed_on_discord(db: FakeDatabase, action: str, words: str, tier: int | None) -> str:
    return await settings_menu(db)._apply_words(action, parse_keywords(words), tier)


async def typed_on_the_website(db: FakeDatabase, words: str, tier: int) -> str:
    form = {"words": words, "tier": str(tier)}
    return await web_swearjar._words(db, SimpleNamespace(id=1), await db.jar_settings(1), "add", form)


async def test_both_places() -> None:
    """Discord's form and the website's go by the languages the server has on, and store the same."""
    for polish in (0, 1):
        discord_db, web_db = FakeDatabase(polish=polish), FakeDatabase(polish=polish)
        said = await typed_on_discord(discord_db, "add", "dupa, yeet, hell", 3)
        code = await typed_on_the_website(web_db, "dupa, yeet, hell", 3)
        expected = [("dupa" if polish else "+dupa", 3, False), ("yeet", 3, False), ("hell", 3, False)]
        same(discord_db.overrides, expected, f"three words added on Discord with Polish {'on' if polish else 'off'}")
        same(web_db.overrides, expected, "and on the website")
        same((said, code), ("Added 3 word(s).", "words_saved"), "and both say so")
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
        same(said, jar.WORDS_FULL if name == "Discord" else "words_full", f"{name} says when the words don't fit")
        same(len(db.overrides), 499, f"{name} adds none of them")
        await add(db, "one")
        same(len(db.overrides), 500, f"{name} adds the last one that fits")
        await add(db, "yeet1, one, hell")
        moved = {key for key, tier, _ in db.overrides if tier == 2}
        same(moved, {"yeet1", "one", "hell"}, f"{name} still moves own and default words of a full list")
        db = FakeDatabase([*rows, *((f"zeet{number}", 3, False) for number in range(300))])
        await add(db, "yeet1")
        same(("yeet1", 2, False) in db.overrides, True, f"{name} still changes a list that was longer before")
    check("500" in web_core.MESSAGES["words_full"][1], "the website's message says how many a server can have")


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
    for name, words in (("the word list", await db.jar_word_overrides(GUILD)), ("the bundle", bundle["overrides"])):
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
    test_ticked_words()
    test_where_the_jar_listens()
    await test_both_places()
    await test_full_list()
    await test_damaged_rows()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all passed' if not FAILS else f'{len(FAILS)} failed'}")
    sys.exit(1 if FAILS else 0)
