"""The counting rules: a server with no settings counts ordinary messages the plainest way, each setting and keyword rule changes only what it says, and the settings and keyword rules round-trip through the real database methods.

That is checked on thousands of generated messages against `helpers/plain_counts.py`. The database part runs `save_settings`, `save_keyword_rule`, `add_keywords`, `replace_keywords`, `remove_keywords`, `apply_preset` and `get_rules` on SQLite (the fake MySQL translation). Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_rules_engine_check.py
"""

import asyncio
import logging
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone, UTC
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import plain_counts  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402
from cogs import count as C  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import mysql as M  # noqa: E402
from cogs.utils import rules as R  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


TRACKED = R.Place(5, frozenset({5, 50}), "text", True, True)
UNTRACKED = R.Place(6, frozenset({6, 60}), "text", False, True)
HUMAN = R.Author(7, frozenset({70}))
PIECES = [
    "hi",
    "Hello",
    "c++",
    ":3",
    "https://x.y/z",
    "<@123>",
    "<#55>",
    "<:wave:42>",
    "😀",
    "👍🏽",
    "a",
    "bruh",
    "BRUH",
    "bruhh",
    "#1",
    "```code here```",
    "`x`",
    "lol",
    "!cmd",
    "it's",
    "🇵🇱",
    "word,",
    "(bruh)",
]
KEYWORDS = ["bruh", "c++", ":3", "#1", "hello world", "lol"]


def rules_with(**settings):
    keywords = tuple(R.KeywordRule(k) for k in KEYWORDS)
    return R.ServerRules(R.GuildRules(**settings), keywords)


def parity():
    rng = random.Random(4)
    defaults = rules_with()
    mismatches = 0
    for _ in range(4000):
        text = " ".join(rng.choice(PIECES) for _ in range(rng.randint(0, 14)))
        files, stickers = rng.randint(0, 3), rng.randint(0, 2)
        old = plain_counts.measure(text, files + stickers, KEYWORDS)
        new = defaults.measure(text, files, stickers, TRACKED, HUMAN)
        if (old.words, old.attachments, old.emojis, old.keywords, old.messages) != (
            new.words,
            new.attachments,
            new.emojis,
            new.keywords,
            new.messages,
        ):
            mismatches += 1
    check(mismatches == 0, f"default rules count 4000 random messages the plainest way ({mismatches} differ)")
    # The proof fails when a default changes (a mutation): links as words off by default would change the word count.
    mutated = rules_with(words_skip_links=True)
    differs = any(
        mutated.measure(t, 0, 0, TRACKED, HUMAN).words != plain_counts.measure(t, 0, KEYWORDS).words
        for t in ("see https://x.y now",)
    )
    check(differs, "mutation: changing a default breaks parity")


def needs_no_discord():
    """The rules are plain Python, so anything can read and apply them without loading discord.py first."""
    code = "import sys, cogs.utils.rules; print('discord' in sys.modules)"
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    check(ran.stdout.strip() == "False", f"the rules load without discord.py ({ran.stdout.strip() or ran.stderr})")


def metrics():
    text = "bruh look 😀 <:wa:1> https://a.b"
    base = rules_with().measure(text, 2, 1, TRACKED, HUMAN)
    check(
        (base.words, base.messages, base.attachments, base.emojis, base.keywords) == (5, 1, 4, 2, {"bruh": 1}),
        f"all metrics on ({base})",
    )
    for name, expect in (
        ("track_words", lambda s: s.words == 0 and s.attachments == 4),
        ("track_messages", lambda s: s.messages == 0 and s.words == 5),
        ("track_files", lambda s: s.attachments == 2),
        ("track_stickers", lambda s: s.attachments == 3),
        ("track_links", lambda s: s.attachments == 3),
        ("track_unicode_emojis", lambda s: s.emojis == 1),
        ("track_custom_emojis", lambda s: s.emojis == 1),
        ("track_keywords", lambda s: s.keywords == {} and s.words == 5),
    ):
        stats = rules_with(**{name: False}).measure(text, 2, 1, TRACKED, HUMAN)
        check(expect(stats), f"{name} off changes only its own metric ({stats})")
    nothing = R.GuildRules(**{s.name: False for s in R.SETTINGS if s.name.startswith("track_")})
    check(
        not nothing.counts_anything() and R.ServerRules(nothing).measure(text, 2, 1, TRACKED, HUMAN) is None,
        "everything off counts nothing",
    )


def says_what_it_does():
    """A message that adds nothing measures as None, there is a reason exactly when it does, and a quick setup's text is what it changes."""
    tracker = R.PRESETS["keywords_only"][2]
    only_files = dict.fromkeys(tracker, False) | {"track_files": True}
    reach = (R.KeywordRule("bruh", channel_mode="everywhere"), R.KeywordRule("here", channel_mode="tracked"))
    wrong = []
    for name, settings, keywords, place, content, files, counts in (
        ("the Keyword tracker, no keyword in it", tracker, reach, TRACKED, "hello", 1, False),
        ("the Keyword tracker, a keyword in it", tracker, reach, TRACKED, "bruh", 0, True),
        ("the Keyword tracker without keywords", tracker, (), TRACKED, "bruh", 0, False),
        ("a channel that isn't counted, a keyword that reaches it", {}, reach, UNTRACKED, "bruh", 0, True),
        ("a channel that isn't counted, one that doesn't", {}, reach, UNTRACKED, "here", 0, False),
        ("only files, one in it", only_files, reach, TRACKED, "", 1, True),
        ("only files, none in it", only_files, reach, TRACKED, "bruh", 0, False),
        ("a message without text", {}, reach, TRACKED, "", 0, True),
        ("everything off", dict.fromkeys(tracker, False), reach, TRACKED, "bruh", 1, False),
    ):
        rules = R.ServerRules(R.GuildRules(**settings), keywords)
        measured = rules.measure(content, files, 0, place, HUMAN)
        reason = R.not_counted_reason(rules, HUMAN, content, place, files, 0)
        if (measured is not None, reason == "") != (counts, counts):
            wrong.append((name, measured, reason))
    check(not wrong, f"Message Stats gives a reason exactly when a message adds nothing ({wrong})")
    quiet = R.ServerRules(R.GuildRules(**(dict.fromkeys(tracker, False) | {"track_voice": True})))
    said = R.not_counted_reason(quiet, HUMAN, "hi", TRACKED)
    check("for messages" in said, f"with only voice time on, the reason is about messages ({said!r})")
    silent, changes = R.PRESETS["silent"][1:3]
    check(
        changes == {"private_replies": True} and "Counts everything" not in silent and "stays as it is" in silent,
        f"Silent tracking says that it leaves what is counted alone ({silent!r})",
    )
    check("while tracking is on" in R.PRESETS["keywords_only"][1], "the Keyword tracker says that it needs tracking on")


def words():
    text = "hi https://a.b <@1> <:ee:2> ```a b c``` `d` ok it"
    check(R.count_words(text, R.GuildRules()) == 10, "words: every piece by default")
    check(R.count_words(text, R.GuildRules(words_skip_links=True)) == 9, "words: links skipped")
    check(R.count_words(text, R.GuildRules(words_skip_mentions=True)) == 9, "words: mentions skipped")
    check(R.count_words(text, R.GuildRules(words_skip_custom_emojis=True)) == 9, "words: custom emojis skipped")
    check(R.count_words(text, R.GuildRules(words_skip_code=True)) == 6, "words: code skipped")
    check(
        R.count_words(text, R.GuildRules(min_word_length=3)) == 2,
        f"words: short words skipped ({R.count_words(text, R.GuildRules(min_word_length=3))})",
    )


def who_and_where():
    rules = rules_with()
    check(rules.measure("hi", 0, 0, TRACKED, R.Author(1, bot=True)) is None, "bots not counted by default")
    check(
        rules_with(count_bots=True).measure("hi", 0, 0, TRACKED, R.Author(1, bot=True)) is not None,
        "bots counted when on",
    )
    check(
        rules_with(count_bots=True).measure("hi", 0, 0, TRACKED, R.Author(1, bot=True, webhook=True)) is None,
        "webhooks need their own switch",
    )
    check(
        rules_with(count_webhooks=True).measure("hi", 0, 0, TRACKED, R.Author(1, bot=True, webhook=True)) is not None,
        "webhooks counted when on",
    )
    check(
        R.ServerRules(R.GuildRules(ignored_users=frozenset({7}))).measure("hi", 0, 0, TRACKED, HUMAN) is None,
        "ignored member not counted",
    )
    check(
        R.ServerRules(R.GuildRules(ignored_roles=frozenset({70}))).measure("hi", 0, 0, TRACKED, HUMAN) is None,
        "ignored role not counted",
    )
    check(
        rules_with(ignore_prefixes="! ?").measure("!play bruh", 0, 0, TRACKED, HUMAN) is None, "command prefix skipped"
    )
    check(
        rules_with(ignore_prefixes="! ?").measure("hey !", 0, 0, TRACKED, HUMAN) is not None, "prefix only at the start"
    )
    for kind, setting in (("thread", "count_threads"), ("forum_post", "count_forums"), ("voice", "count_voice_chats")):
        place = R.Place(5, frozenset({5}), kind, True, True)
        check(
            rules.measure("hi", 0, 0, place, HUMAN) is not None
            and rules_with(**{setting: False}).measure("hi", 0, 0, place, HUMAN) is None,
            f"{setting} switches {kind} off",
        )
    check(
        rules.measure("hi", 0, 0, R.Place(5, frozenset({5}), "text", True, False), HUMAN) is None,
        "tracking off counts nothing, keywords included",
    )
    reason = R.not_counted_reason
    check(reason(rules, HUMAN, "hi", TRACKED) == "", "a counted message has no reason")
    check(
        "Bot" in reason(rules, R.Author(1, bot=True), "hi", TRACKED)
        and "channel" in reason(rules, HUMAN, "hi", UNTRACKED),
        "reasons: a bot, an uncounted channel",
    )
    check(
        "prefix" in reason(rules_with(ignore_prefixes="!"), HUMAN, "!x", TRACKED)
        and "off" in reason(rules, HUMAN, "hi", R.Place(5, frozenset({5}), "text", True, False)),
        "reasons: a prefix, tracking off",
    )
    check(
        R.rule_badges(R.KeywordRule("x")) == []
        and R.rule_badges(R.KeywordRule("x", channel_mode="everywhere", alert_mode="milestone", alert_step=50))
        == ["every channel", "milestone every 50"],
        "badges say only what differs",
    )


def keyword_rules():
    def one(rule, text, place=TRACKED, author=HUMAN):
        stats = R.ServerRules(R.GuildRules(), (rule,)).measure(text, 0, 0, place, author)
        return stats.keywords.get(rule.keyword, 0) if stats else 0

    check(one(R.KeywordRule("bruh"), "bruh BRUH bruhh") == 2, "whole word, any case")
    check(one(R.KeywordRule("bruh", once_per_message=True), "bruh bruh") == 1, "once per message")
    check(one(R.KeywordRule("Bruh", case_sensitive=True), "bruh Bruh BRUH") == 1, "case sensitive")
    check(one(R.KeywordRule("ok", match_mode="contains"), "okay book ok") == 3, "contains")
    check(one(R.KeywordRule("br*h", match_mode="wildcard"), "bruh bruuuh brh br-uh") == 3, "wildcard *")
    check(one(R.KeywordRule("b?t", match_mode="wildcard"), "bat bit boot b t") == 2, "wildcard ?")
    check(one(R.KeywordRule("hello world"), "say hello world twice hello  world") == 1, "phrase as a whole")
    started = time.perf_counter()
    one(R.KeywordRule("a*a*a*b", match_mode="wildcard"), "a" * 4000)
    check(
        time.perf_counter() - started < 1.0,
        f"a bad pattern on a long message stays fast ({time.perf_counter() - started:.3f}s)",
    )
    check(R.validate_keyword_rule(R.KeywordRule("a*b*c*d*e", match_mode="wildcard")), "more than three * refused")
    check(R.validate_keyword_rule(R.KeywordRule("x", channel_mode="only")), "'only' needs a channel")
    check(R.validate_keyword_rule(R.KeywordRule("x", people_mode="only")), "'only' people needs someone")
    check(not R.validate_keyword_rule(R.KeywordRule("x")), "default rule is valid")

    picked = frozenset({60})
    check(one(R.KeywordRule("bruh"), "bruh", UNTRACKED) == 0, "server mode: not where the server doesn't count")
    check(
        one(R.KeywordRule("bruh", channel_mode="everywhere"), "bruh", UNTRACKED) == 1,
        "everywhere: counted where the server doesn't count",
    )
    check(
        one(R.KeywordRule("bruh", channel_mode="only", channels=picked), "bruh", UNTRACKED) == 1,
        "only: counted in a picked category the server ignores",
    )
    check(one(R.KeywordRule("bruh", channel_mode="only", channels=picked), "bruh", TRACKED) == 0, "only: not elsewhere")
    check(
        one(R.KeywordRule("bruh", channel_mode="exclude", channels=frozenset({50})), "bruh", TRACKED) == 0,
        "exclude: not in the excluded category",
    )
    check(
        one(
            R.KeywordRule("bruh", channel_mode="exclude", channels=frozenset({50})),
            "bruh",
            R.Place(9, frozenset({9}), "text", True, True),
        )
        == 1,
        "exclude: still elsewhere",
    )
    stats = R.ServerRules(R.GuildRules(), (R.KeywordRule("bruh", channel_mode="everywhere"),)).measure(
        "bruh hi", 1, 0, UNTRACKED, HUMAN
    )
    check(
        stats is not None and (stats.words, stats.messages, stats.attachments) == (0, 0, 0),
        "outside the server's channels only the keyword counts",
    )
    check(
        one(R.KeywordRule("bruh", people_mode="only", users=frozenset({7})), "bruh") == 1
        and one(R.KeywordRule("bruh", people_mode="only", users=frozenset({8})), "bruh") == 0,
        "people: only",
    )
    check(one(R.KeywordRule("bruh", people_mode="ignore", roles=frozenset({70})), "bruh") == 0, "people: ignore a role")
    check(
        R.matching_changed(R.KeywordRule("x"), R.KeywordRule("x", once_per_message=True))
        and not R.matching_changed(R.KeywordRule("x"), R.KeywordRule("x", alert_mode="every")),
        "only matching changes move a keyword's rules_at",
    )


def quickest(work, tries=3):
    """The fewest milliseconds the work took, so a busy machine doesn't make it look slow."""
    times = []
    for _ in range(tries):
        started = time.perf_counter()
        work()
        times.append((time.perf_counter() - started) * 1000)
    return min(times)


def one_message_is_quick():
    """However many keywords a server has and whatever they are, one message holds the bot up for a moment at most: nothing else runs while a message is searched. The limits are several times what each takes here, and far under what a pattern that tries every split of a word takes."""

    def takes(keywords, text, place=TRACKED, **fields):
        rules = R.ServerRules(R.GuildRules(), tuple(R.KeywordRule(keyword, **fields) for keyword in keywords))
        assert not [problem for rule in rules.keywords for problem in R.validate_keyword_rule(rule)]
        return quickest(lambda: rules.measure(text, 0, 0, place, HUMAN))

    long_words = ("a" * 105 + " ") * 37
    text = " ".join(f"w{n % 311}x" for n in range(700))[:4000]
    for name, keywords, content, fields, limit in (
        ("one *?*?*?a", ["*?*?*?a"], long_words, {"match_mode": "wildcard"}, 8),
        ("100 like *?*?*?z1", [f"*?*?*?z{n}" for n in range(100)], long_words, {"match_mode": "wildcard"}, 60),
        ("100 like a*a*a*z1", [f"a*a*a*z{n}" for n in range(100)], long_words, {"match_mode": "wildcard"}, 60),
        (
            "100 like a*a*a*z1 whose letters are all there",
            [f"a*a*a*z{n}" for n in range(100)],
            long_words + " ".join(f"z{n}" for n in range(100)),
            {"match_mode": "wildcard"},
            150,
        ),
        (
            "100 like नa*a*a*z1 in Hindi",
            [f"नa*a*a*z{n}" for n in range(100)],
            ("न" + "aे" * 52 + " ") * 30 + " ".join(f"z{n}" for n in range(100)),
            {"match_mode": "wildcard"},
            150,
        ),
        ("4,500 words", [f"kw{n}" for n in range(4500)], text, {}, 40),
        ("500 phrases", [f"kw{n} more" for n in range(500)], text, {}, 8),
    ):
        took = takes(keywords, content, **fields)
        check(took < limit, f"{name} on a message of {len(content)} characters: {took:.1f} ms, at most {limit}")
    pattern = mock.Mock(wraps=re.compile("a b"))
    with mock.patch.object(R, "keyword_pattern", return_value=pattern):
        rules = R.ServerRules(R.GuildRules(), (R.KeywordRule("a b", once_per_message=True),))
        found = rules.measure("a b " * 1000, 0, 0, TRACKED, HUMAN).keywords
    check(
        found == {"a b": 1} and pattern.search.called and not pattern.findall.called,
        f"a keyword counted once per message is searched for up to the first ({pattern.method_calls[:1]})",
    )
    place = R.Place(6, frozenset({6}), "text", False, True)
    outside = takes([f"kw{n}" for n in range(500)], text, place)
    check(outside < 0.1, f"where no keyword counts none is looked for ({outside:.3f} ms)")


def same_as_defined():
    """Every keyword is counted as its definition says, found here the slow and simple way."""

    def defined(keyword, mode, text):
        if mode == "contains":
            return len(re.findall(re.escape(keyword), text))
        source = re.escape(keyword).replace(r"\*", r"\w*").replace(r"\?", r"\w")
        left = r"(?<![^\W_])" if keyword[0] in " -" else r"(?<!\w)_{0,3}"
        right = r"(?![^\W_])" if keyword[-1] in " -" else r"_{0,3}(?!\w)"
        return len(re.findall(f"{left}(?:{source}){right}", text))

    rng = random.Random(33)
    differ = []
    for _ in range(6000):
        mode = rng.choice(("word", "contains", "wildcard"))
        letters = "aab -" + ("**?" if mode == "wildcard" else "")
        keyword = "".join(rng.choice(letters) for _ in range(rng.randint(1, 7)))
        if mode == "word":
            keyword = f"a{keyword}b"
        elif not keyword.strip("*? "):
            continue
        text = "".join(rng.choice("aaabb -__") for _ in range(rng.randint(0, 30)))
        rule = R.KeywordRule(keyword, match_mode=mode)
        found = R.ServerRules(R.GuildRules(), (rule,)).measure(text, 0, 0, TRACKED, HUMAN).keywords.get(keyword, 0)
        if found != defined(keyword, mode, text):
            differ.append((mode, keyword, text, found, defined(keyword, mode, text)))
    check(not differ, f"6,000 random keywords are found as they are defined ({len(differ)} differ, {differ[:3]})")


def hits(keyword, text, mode="word", **fields):
    """How often a keyword is counted in a message."""
    rule = R.KeywordRule(keyword, match_mode=mode, **fields)
    return R.ServerRules(R.GuildRules(), (rule,)).measure(text, 0, 0, TRACKED, HUMAN).keywords.get(keyword, 0)


def where_a_keyword_ends():
    """A keyword is found next to whatever isn't part of the word: formatting, punctuation, another emoji. The letters, accents and vowel signs of any script are part of it."""

    def compare(name, cases):
        wrong = [(case, found) for case in cases if (found := hits(*case[:-1])) != case[-1]]
        check(not wrong, f"{name} ({len(cases)} cases, wrong: {wrong})")

    compare(
        "words in italics and underlined, which Discord writes with underscores",
        [
            ("amazing", "That was _amazing_!", 1),
            ("hello", "__hello__ there", 1),
            ("hello", "___hello___ _hello_ hello", 3),
            ("hello", "_hello there_", 1),
            ("there", "_hello there_", 1),
            ("hello there", "so __hello there__", 1),
            ("hello", "_**hello**_ **_hello_** ||_hello_||", 3),
            ("amaz*", "That was _amazing_!", "wildcard", 1),
            ("*zing", "That was _amazing_!", "wildcard", 1),
            ("?mazing", "That was _amazing_!", "wildcard", 1),
            ("amazin?", "That was __amazing__!", "wildcard", 1),
            ("snake", "snake_case my_snake ____snake____", 0),
            ("snake_case", "_snake_case_ snake_case", 2),
            ("_x", "_x a_x __x", 1),
            ("_x_", "_x_ a_x_", 1),
            ("__", "__ a__b", 1),
        ],
    )
    compare(
        "keywords with a symbol at an end",
        [
            ("c++", "I love c++!", 1),
            ("c++", "c++, rust, python", 1),
            ("c++", "try (c++) or _c++_ or **c++**", 3),
            ("c++", "c++a c++1 xc++", 0),
            (":3", "(:3) :3! foo:3 :33", 2),
            ("#1", "we are (#1)! #12 a#1", 1),
            ("$100", "($100) $1000 US$100", 1),
            ("c++*", "c++! c++17", "wildcard", 2),
            ("-_-", "-_- (-_-) a-_-", 2),
        ],
    )
    compare(
        "emoji keywords",
        [
            ("😀", "😀😀", 2),
            ("😀", "😀! lol😀 😀lol", 3),
            ("<:pepe:123>", "<:pepe:123><:pepe:123>", 2),
            ("<:Pepe:123>", "hi<:Pepe:123>! <:Pepe:1234>", 1),
            ("👍", "👍 👍🏽 👍👍", 3),
            ("👩", "👩 👩‍💻", 1),
            ("💻", "💻 👩‍💻", 1),
            ("🏴", "🏴 🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f", 1),
            ("❤️", "❤ ❤️ ❤️❤️", 4),
            ("❤", "❤️!", 1),
            ("gg 🎉", "gg 🎉🎉", 1),
        ],
    )
    compare(
        "words that end in a vowel sign or an accent of its own",
        [
            ("नमस्ते", "नमस्ते! नमस्ते", 2),
            ("สวัสดี", "สวัสดี!", 1),
            ("नमस्त", "नमस्ते", 0),
            ("नमस्ते दोस्त", "(नमस्ते दोस्त)", 1),
            ("नम*", "_नमस्ते_!", "wildcard", 1),
            ("cafe", "cafe\u0301", 0),
            ("the cafe", "the cafe\u0301", 0),
            ("x", "x\u030c x", 1),
            ("+", "\u0947+ +", 1),
        ],
    )


def ways_to_type():
    """The same text is found whichever way a keyboard wrote it: accents as one character or two, letters whose lowercase differs by place, and characters nobody sees."""
    for name, keyword, text, wanted in (
        ("an accent typed as a character of its own", "caf\u00e9", "cafe\u0301 CAFE\u0301 caf\u00e9", 3),
        ("a keyword with an accent of its own", "cafe\u0301", "caf\u00e9 CAF\u00c9", 2),
        ("the Turkish capital İ", "istanbul", "İSTANBUL I\u0307stanbul Istanbul", 3),
        ("a keyword with the Turkish capital İ", "İstanbul", "istanbul İSTANBUL", 2),
        ("the Greek final sigma", "οδυσσευσ", "ΟΔΥΣΣΕΥΣ οδυσσευς", 2),
        ("a keyword with a final sigma", "Οδυσσευς", "ΟΔΥΣΣΕΥΣ οδυσσευς", 2),
        ("a zero-width space inside", "bruh", "b\u200bruh br\u2060uh \ufeffbruh br\u00aduh", 4),
        ("a phrase with a zero-width space", "hello there", "hello \u200bthere", 1),
        ("ß is not ss", "strasse", "straße", 0),
        ("ß", "straße", "STRAßE straße", 2),
    ):
        found = {mode: hits(keyword, text, mode) for mode in R.MATCH_MODES}
        check(set(found.values()) == {wanted}, f"{name}: {wanted} in every kind of match ({found})")
    exact = hits("Caf\u00e9", "Cafe\u0301 cafe\u0301 Ca\u200bf\u00e9", case_sensitive=True)
    check(exact == 2, f"exact case goes by capitals only, not by how the accent was typed ({exact})")
    same = [("caf\u00e9", "CAFE\u0301"), ("İzmir", "izmir"), ("ΟΔΟΣ", "οδος"), ("οδοσ", "οδος"), ("❤", "❤️")]
    apart = [("straße", "strasse"), ("cafe", "caf\u00e9"), ("a", "b")]
    check(
        all(R.folded(one) == R.folded(other) for one, other in same)
        and not any(R.folded(one) == R.folded(other) for one, other in apart),
        f"two spellings are one keyword when they count the same ({[list(map(R.folded, pair)) for pair in same]})",
    )
    check(
        hits("\u200b", "a\u200bb \u200b") == 0 and hits("\u200b", "a\u200bb", "contains") == 0,
        "a keyword nobody can see is never found",
    )
    marks = "a" + "\u0345" * 1300 + "\u0301" * 1300 + "\u0327" * 1300
    took = quickest(lambda: hits("a b", marks))
    check(took < 8, f"a message of accents only is read as fast as any other ({took:.1f} ms)")


def words_and_links():
    """The word settings know a link, code, a mention and an emoji the way Discord writes them, with whatever formatting or punctuation is around them."""

    def compare(name, cases, count):
        wrong = [(text, found, wanted) for text, wanted in cases if (found := count(text)) != wanted]
        check(not wrong, f"{name} ({len(cases)} cases, wrong: {wrong})")

    def words(**settings):
        return lambda text: R.count_words(text, R.GuildRules(**settings))

    links = [
        ("https://example.com HTTP://EXAMPLE.COM/x (https://a.b) <https://a.b>", 4),
        ("[click](https://example.com)", 1),
        ("[click here](https://example.com)", 1),
        ("[click](<https://example.com>)", 1),
        ("[https://a.com](https://b.com)", 1),
        ("[a](https://a.com)[b](https://b.com)", 2),
        ("||https://example.com|| **https://a.b** _https://a.b_ ~~https://a.b~~", 4),
        ('"https://a.b", https://a.b, see:https://a.b', 3),
        ("https://[::1]/x", 1),
        ("type https:// first", 0),
        ("https://) http://| https://.", 0),
        ("ftp://a.b https:/a.b https example.com", 0),
    ]
    compare("links", links, lambda text: rules_with().measure(text, 0, 0, TRACKED, HUMAN).attachments)
    compare(
        "words without links",
        [
            ("[click](https://example.com)", 0),
            ("see [this page](https://example.com) now", 3),
            ("||https://example.com|| **https://a.b**", 0),
            ("type https:// first", 3),
        ],
        words(words_skip_links=True),
    )
    compare(
        "words without code",
        [
            ("``hello world``", 0),
            ("``a ` b`` c", 1),
            ("````hello world````", 0),
            ("`hello\nworld`", 0),
            ("a ```py\nx = 1\n``` b `c` d", 3),
            ("```x``` y ````z````", 1),
            ("don` t", 2),
            ("``a` b", 2),
            ("`a b", 2),
            ("```a b", 2),
            ("`a``b`", 0),
        ],
        words(words_skip_code=True),
    )
    compare(
        "words without mentions",
        [
            ("Hey <@123456>, hi", 2),
            ("Thanks <@123456>!", 1),
            ("See <#987654>. <@&5>", 1),
            ("**<@123456>** ||<@!123456>|| (<@1>)", 0),
            ("@everyone, hi", 1),
            ("@here! @everyone", 0),
            ("<@123><@456>", 0),
            ("Use </count:1234567890>", 1),
            ("Use </settings view:1234567890> or </a b c:1>.", 2),
            ("<id:customize> <id:browse>", 0),
            ("<@123>hello me@everyone.com @heretic", 3),
            ("<@123>😀", 1),
            ("! ... ||", 3),
        ],
        words(words_skip_mentions=True),
    )
    compare(
        "words without custom emojis",
        [
            ("<:aa:1><:bb:2>", 0),
            ("<:pepe:123>! ||<a:pepe:123>||", 0),
            ("<:pepe:123>hi 😀", 2),
            ("<@1><:pepe:1>", 1),
        ],
        words(words_skip_custom_emojis=True),
    )
    both = words(words_skip_custom_emojis=True, words_skip_mentions=True)
    check(both("<@1><:pepe:1>, hi") == 1, f"a mention with an emoji on it, both skipped ({both('<@1><:pepe:1>, hi')})")
    for least, text, wanted in (
        (5, "||hi|| hello ||hello||", 2),
        (3, "--- -hi- >hi `hi` hey", 1),
        (3, "（hi） hi。 「hey」 hey！", 2),
        (4, "a\u0301\u0302\u0303 cafe\u0301", 1),
        (3, "it's c++ don’t 100% x", 4),
        (2, "नि", 0),
        (3, "今天天气 今天", 1),
    ):
        found = words(min_word_length=least)(text)
        check(found == wanted, f"words of {least} letters or more in {text!r}: {found}, {wanted} expected")
    everything = R.GuildRules(
        words_skip_links=True,
        words_skip_mentions=True,
        words_skip_custom_emojis=True,
        words_skip_code=True,
        min_word_length=3,
    )
    slow = {}
    for name, text in {
        "backticks": "`" * 4000,
        "growing runs of backticks": "".join("`" * n + "a" for n in range(1, 89)),
        "open code": "`a``b" * 800,
        "open mentions": "<@1" * 1333,
        "open commands": "</a b" * 800,
        "open links": "[a](https://" * 333,
        "mentions": "<@1>" * 1000,
        "accents": "\u0301" * 4000,
        "signs": "||" * 2000,
        "one-letter words": "a " * 2000,
    }.items():
        server = R.ServerRules(everything)
        if (took := quickest(lambda text=text: server.measure(text, 0, 0, TRACKED, HUMAN))) > 15:
            slow[name] = round(took, 1)
    check(not slow, f"the longest message takes a moment with every word setting on {slow}")


def refused_rules():
    """A rule that could never work, or that would count every word anybody writes, isn't saved."""
    K = R.KeywordRule
    fine = [
        K("a" * 255),
        K("ab*", match_mode="wildcard"),
        K("+*", match_mode="wildcard"),
        K("a" + "?" * 16, match_mode="wildcard"),
        K("what?????????????????"),
        K("x", alert_channel_id=5),
        *(K("x", alert_reaction=emoji) for emoji in ("", "🎉", "❤️", "👍🏽", "🇵🇱", "🇵", "1️⃣", "👩‍💻", "👩‍❤️‍💋‍👩")),
        K("x", alert_reaction="🏴\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"),
        K("x", alert_reaction="<:pepe:123456789012345678>"),
        K("x", alert_reaction="<a:" + "n" * 32 + ":12345678901234567890>"),
    ]
    wrong = {str(rule)[:70]: said for rule in fine if (said := R.validate_keyword_rule(rule))}
    check(not wrong, f"rules that work are taken ({len(fine)} rules, refused: {wrong})")
    for what, rules in {
        "keyword": [
            K(""),
            K("  "),
            K("\u200b"),
            K("", match_mode="contains"),
            K("a" * 256),
            K("* *", match_mode="wildcard"),
            K("?\t*", match_mode="wildcard"),
            K("*\u200b?", match_mode="wildcard"),
            K("a" + "?" * 17, match_mode="wildcard"),
        ],
        "reaction": [
            K("x", alert_reaction=text)
            for text in (
                "not an emoji at all",
                "😀😀",
                "😀\n",
                " 😀",
                "a",
                "1",
                "❤",
                "🇵🇱🇵🇱",
                flag_of("QQ"),
                "<:pepe:1>",
                "<:p:123456789012345678>",
                "<:pepe:١٢٣٤٥٦٧٨٩٠١٢٣٤٥٦٧٨>",
                "😀" * 65,
            )
        ],
        "number": [
            K("x", alert_channel_id=-5),
            K("x", alert_channel_id=2**63),
            K("x", alert_channel_id=True),
            K("x", alert_step=True),
            K("x", alert_cooldown=False),
            K("x", alert_cooldown=True),
        ],
    }.items():
        passed = [str(rule)[:90] for rule in rules if len(R.validate_keyword_rule(rule)) != 1]
        check(not passed, f"a {what} that can't work is refused, with one reason ({len(rules)} rules, not: {passed})")
    bad = {}
    for stored, wanted in (("gg", ""), ("😀😀", ""), ("❤", "❤️"), ("🎉", "🎉"), (" 🎉 ", "🎉"), ("<:pepe:1>", "")):
        rules, _ = stored_rules([("bruh", {"alert_reaction": stored})])
        if (found := rules.keywords[0].alert_reaction) != wanted:
            bad[stored] = found
    check(not bad, f"a stored reaction Discord would refuse every time isn't asked for {bad}")


def flag_of(region):
    return "".join(chr(0x1F1E6 + ord(letter) - 65) for letter in region)


def settings_values():
    check(R.with_settings(R.GuildRules(), {"track_words": "0"}).track_words is False, "text '0' turns a switch off")
    for bad in (
        {"nope": 1},
        {"min_word_length": 99},
        {"default_timeframe": "decade"},
        {"ignore_prefixes": "x" * 99},
        {"utc_offset": "east"},
    ):
        try:
            R.with_settings(R.GuildRules(), bad)
            check(False, f"refused {bad}")
        except ValueError as error:
            check(bool(str(error)), f"refused {bad}: {error}")
    kinds = {setting.kind: setting for setting in R.SETTINGS}
    check(set(kinds) == {"bool", "int", "choice", "text"}, f"these are the kinds of setting there are ({set(kinds)})")
    words, shortest, prefixes = (R.SETTING_BY_NAME[n] for n in ("track_words", "min_word_length", "ignore_prefixes"))

    def read(setting, raw):
        try:
            return R.setting_value(setting, raw)
        except ValueError:
            return ValueError

    wrong = [
        (setting.name, raw, read(setting, raw))
        for setting, raw, want in (
            *((words, raw, True) for raw in (True, 1, "1", " On ", "yes", "TRUE")),
            *((words, raw, False) for raw in (False, 0, "0", "off", "no", "")),
            *((words, raw, ValueError) for raw in (None, 2, -1, 1.0, [1], [], "maybe", "2")),
            *((shortest, raw, 5) for raw in (5, "5", " 5 ", "+5", "05")),
            *((shortest, raw, ValueError) for raw in (None, True, 5.0, "1_0", "\u0665", "", "5.0", "9" * 5000)),
            (prefixes, " !  ? ", "! ?"),
            *((prefixes, raw, ValueError) for raw in (None, 0, ["!"])),
            (replace(words, kind="colour"), "1", ValueError),
        )
        if read(setting, raw) is not want and read(setting, raw) != want or type(read(setting, raw)) is not type(want)
    ]
    check(not wrong, f"a value of the wrong kind is refused, not turned into something else ({wrong})")
    check(
        R.GuildRules.from_row({"min_word_length": "999"}).min_word_length == 1,
        "a stored value out of range falls back to the default",
    )
    check(
        R.counting_changed(R.GuildRules(), R.GuildRules(track_words=False))
        and not R.counting_changed(R.GuildRules(), R.GuildRules(show_global=True)),
        "only counting settings move rules_at",
    )
    check(
        R.day_number(datetime(2026, 12, 31, 23, 30, tzinfo=UTC), 60) == 20270101
        and R.day_number(datetime(2026, 1, 1, 0, 30, tzinfo=UTC), -60) == 20251231,
        "day in the server's time zone",
    )
    elsewhere = datetime(2026, 12, 18, 23, 30, tzinfo=timezone(timedelta(hours=2)))
    found = [(R.day_number(when, 60), R.hour_number(when, 60)) for when in (elsewhere, elsewhere.astimezone(UTC))]
    check(found == [(20261218, 22)] * 2, f"a moment given in another time zone is the same moment ({found})")


def stored_rules(keywords=(), settings=(), ignored=(), scope=(), roles=(), users=()):
    """(the rules read from these rows, with each keyword row given as the keyword and the columns that differ from the defaults; the log lines), or the error reading them raised."""
    names = R.rule_fields()
    plain = {name: getattr(R.KeywordRule(""), name) for name in names}
    rows = [(keyword, *({**plain, **columns}[name] for name in names)) for keyword, columns in keywords]
    logger = logging.getLogger("cogs.utils.rules")
    with mock.patch.object(logger, "warning") as warned:
        try:
            return R.rules_from_rows(settings, ignored, ignored, ignored, rows, scope, roles, users), warned.mock_calls
        except (TypeError, ValueError, AttributeError) as error:
            return error, warned.mock_calls


def unreadable_rows():
    """A stored value that can't be used falls back to its default, whatever it is, so it never stops a server from counting or turns a rule around."""
    bad = {}
    for name, value, wanted in (
        ("rules_at", "abc", 0),
        ("rules_at", "12.5", 0),
        ("rules_at", "²", 0),
        ("rules_at", "9" * 5000, 0),
        ("rules_at", "-5", 0),
        ("rules_at", None, 0),
        ("rules_at", " 77 ", 77),
        ("update_notice", "²", (False, 0)),
        ("update_notice", "9" * 5000, (False, 0)),
        ("update_notice", "00", (False, 0)),
        ("update_notice", " 1 ", (True, 0)),
        ("update_notice", "1700000000000", (True, 1700000000000)),
    ):
        try:
            rules = R.GuildRules.from_row({name: value})
            found = rules.rules_at if name == "rules_at" else (rules.update_notice, rules.update_notice_reset)
        except ValueError as error:
            found = type(error).__name__
        if found != wanted:
            bad[f"{name}={str(value)[:12]}"] = found
    check(not bad, f"a stored time or note that isn't a number counts as none {bad}")

    bad = {}
    plain = R.KeywordRule("bruh")
    for name, value, wanted in (
        *((name, None, getattr(plain, name)) for name in R.rule_fields()),
        *((name, "x", getattr(plain, name)) for name in R.rule_fields()),
        ("case_sensitive", "0", False),
        ("case_sensitive", "false", False),
        ("once_per_message", "1", True),
        ("once_per_message", 1, True),
        ("alert_step", 0, 100),
        ("alert_step", "25", 25),
        ("alert_cooldown", -1, 60),
        ("alert_cooldown", 0, 0),
        ("alert_cooldown", 86_401, 60),
        ("alert_channel_id", -5, 0),
        ("alert_channel_id", 2**64, 0),
        ("alert_channel_id", 55, 55),
        ("rules_at", 99, 99),
    ):
        rules, _ = stored_rules([("bruh", {name: value})])
        found = rules if isinstance(rules, Exception) else getattr(rules.keywords[0], name)
        if found != wanted or type(found) is not type(wanted):
            bad[f"{name}={value}"] = found
    check(not bad, f"a keyword's stored column that can't be used reads as its default {bad}")

    rules, _ = stored_rules([("bruh", {"people_mode": "legacy"})], users=[("bruh", 7)])
    check(
        not isinstance(rules, Exception)
        and rules.measure("bruh", 0, 0, TRACKED, HUMAN).keywords == {"bruh": 1}
        and rules.keywords[0].people_mode == "everyone",
        "a stored choice nobody knows doesn't start leaving out the members it listed",
    )

    rules, warned = stored_rules([("", {}), (None, {}), (" ", {"match_mode": "contains"}), ("bruh", {})])
    try:
        found = rules.measure("bruh and more", 0, 0, TRACKED, HUMAN).keywords
    except (IndexError, AttributeError) as error:
        found = type(error).__name__
    check(found == {"bruh": 1}, f"a stored keyword without text is passed over and the others count ({found})")
    check(len(warned) == 1 and "3" in str(warned[0]), f"which the log says once ({len(warned)} lines)")
    for mode in R.MATCH_MODES:
        try:
            found = R.ServerRules(R.GuildRules(), (R.KeywordRule("", match_mode=mode),))
            found = found.measure("hello there", 0, 0, TRACKED, HUMAN).keywords
        except IndexError as error:
            found = type(error).__name__
        check(found == {}, f"and a rule without text finds nothing ({mode}: {found})")

    rules, _ = stored_rules([("**", {"match_mode": "wildcard"}), ("a*b*c*d*e", {"match_mode": "wildcard"})])
    check(
        not isinstance(rules, Exception)
        and rules.measure("abcde and more", 0, 0, TRACKED, HUMAN).keywords == {"a*b*c*d*e": 1},
        "a stored pattern of nothing but * doesn't count every word, and one with more * than are allowed now still counts",
    )

    bad_ids = [(None,), ("x",), ("²",), (0,), (-4,), (2**64,), (70,), ("71",)]
    listed = [("bruh", value) for (value,) in bad_ids]
    rules, warned = stored_rules(
        [("bruh", {"channel_mode": "only", "people_mode": "only"})], (), bad_ids, listed, listed, listed
    )
    ids = frozenset({70, 71})
    check(
        not isinstance(rules, Exception)
        and {getattr(rules.settings, name) for name in R.SETTING_LISTS} == {ids}
        and {getattr(rules.keywords[0], name) for name in ("channels", "roles", "users")} == {ids},
        f"a stored entry that can't be an ID is left off its list and the rest stay ({str(rules)[:80]})",
    )
    check(len(warned) == 1, f"which the log says once as well ({len(warned)} lines)")
    check(not stored_rules([("bruh", {})], [("track_words", "1")], [(70,)])[1], "and rows that are fine aren't logged")

    pick = random.Random(20261230)
    junk = (None, "", " ", "0", "1", "²", "x", "-1", -1, 0, 1, 2, 7, 2**64, 1.5, "9" * 5000, "\0", "*", "**", "\u200b")
    junk += tuple(mode for modes in (R.MATCH_MODES, R.CHANNEL_MODES, R.PEOPLE_MODES, R.ALERT_MODES) for mode in modes)
    names = (*R.SETTING_BY_NAME, "rules_at", R.UPDATE_NOTICE, "nobody_knows")
    texts = ("", "bruh gg * x 0 1", "\u200b \0", "_x_ 😀😀 <@1>, `x` [a](https://b.c)", "९ ß İ ς")
    sound = dict.fromkeys((setting.name for setting in R.SETTINGS if setting.name.startswith("track_")), "1")
    failed = []
    for _ in range(400):
        # A keyword is a text column, so it is text or nothing; every other value is anything at all.
        words = [*pick.sample([value for value in junk if value is None or isinstance(value, str)], 4), "bruh"]
        keywords = [(word, {name: pick.choice(junk) for name in R.rule_fields()}) for word in words]
        settings = [(name, pick.choice(junk)) for name in names if name not in sound]
        ids = [(pick.choice(junk),) for _ in range(3)]
        listed = [(pick.choice(words), pick.choice(junk)) for _ in range(6)]
        rules, _ = stored_rules(keywords, [*settings, *sound.items()], ids, listed, listed, listed)
        try:
            for text in texts:
                rules.measure(text, 1, 0, TRACKED, HUMAN)
                R.not_counted_reason(rules, HUMAN, text, UNTRACKED)
            for rule in rules.keywords:
                R.rule_badges(rule)
        except Exception as error:
            failed.append((keywords, settings, type(rules).__name__, error))
    check(not failed, f"400 servers with nothing but broken rows go on counting ({len(failed)} don't: {failed[:1]})")


def planner():
    changes, _, _ = D.WordCounterDatabase._plan_activity(1, 7, 5, 2026, 12, 3, 1, 0, 2, {"hi": 2}, 20261208)
    tables = sorted(table for table, _, _ in changes)
    check(
        tables.count("daily_counts") == 3 and tables.count("daily_keywords") == 1,
        f"a day writes daily rows for each changed metric and keyword ({tables})",
    )
    changes, _, _ = D.WordCounterDatabase._plan_activity(1, 7, 5, 2026, 12, 3, 1, 0, 2, {"hi": 2})
    check(not any(table.startswith("daily") for table, _, _ in changes), "no day, no daily rows (the analysis)")
    check(
        all(M._KEPT_TABLE.search(f"DELETE FROM {table} WHERE guild_id = 1") for table in D.RULE_TABLES),
        "every rules table invalidates the kept rules",
    )
    check(
        not M._KEPT_TABLE.search("DELETE FROM daily_keywords WHERE guild_id = 1"), "count tables don't invalidate them"
    )
    check(
        set(D.RULE_TABLES) <= set(D.TRACKING_TABLES) and set(D.DAILY_TABLES) <= set(D.COUNT_DATA_TABLES),
        "a wipe clears the rules and a reset the daily counts",
    )


async def database_round_trip():
    db, conn = make_db()
    guild = 1

    rules = await db.get_rules(guild)
    check(rules == R.ServerRules(), "a server without rows reads the defaults")
    await db.save_settings(
        guild, {"track_words": False, "show_global": True}, ignored_roles=[70, 71], command_channels=[9]
    )
    rules = await db.get_rules(guild)
    check(
        not rules.settings.track_words
        and rules.settings.show_global
        and rules.settings.ignored_roles == {70, 71}
        and rules.settings.command_channels == {9},
        "settings and lists round-trip",
    )
    check(rules.settings.rules_at > 0, "a counting change sets rules_at")
    stored = conn.execute("SELECT name FROM guild_settings WHERE guild_id = 1 ORDER BY name").fetchall()
    check(
        [row[0] for row in stored] == ["rules_at", "show_global", "track_words"],
        f"only settings off their default are stored ({stored})",
    )
    before = rules.settings.rules_at
    await db.save_settings(guild, {"private_replies": True})
    check((await db.get_rules(guild)).settings.rules_at == before, "a display change keeps rules_at")
    try:
        await db.save_settings(guild, {"min_word_length": 0})
        check(False, "an invalid value is refused")
    except ValueError:
        check(
            (await db.get_rules(guild)).settings.min_word_length == 1,
            "an invalid value is refused before anything is written",
        )

    change = await db.add_keywords(guild, ["Bruh", "bruh", "LOL"])
    check(
        change == (["Bruh", "LOL"], ["bruh"], [], [], [], []),
        f"keywords keep their spelling and repeats in another case are skipped ({change})",
    )
    problem = await db.save_keyword_rule(
        guild,
        R.KeywordRule(
            "Bruh",
            match_mode="contains",
            channel_mode="only",
            channels=frozenset({60}),
            people_mode="ignore",
            users=frozenset({8}),
            alert_mode="milestone",
            alert_step=50,
        ),
    )
    rule = (await db.get_rules(guild)).keyword("Bruh")
    check(
        problem is None
        and rule.match_mode == "contains"
        and rule.channels == {60}
        and rule.users == {8}
        and rule.alert_step == 50,
        "a keyword rule round-trips",
    )
    check(
        await db.save_keyword_rule(guild, R.KeywordRule("nope")) is not None,
        "a rule for an untracked keyword is refused",
    )
    check(
        await db.save_keyword_rule(guild, R.KeywordRule("LOL", channel_mode="only")) is not None,
        "an invalid rule is refused",
    )
    await db.replace_keywords(guild, ["bruh", "new"])
    rules = await db.get_rules(guild)
    check(
        [k.keyword for k in rules.keywords] == ["Bruh", "new"] and rules.keyword("Bruh").match_mode == "contains",
        "a bulk edit keeps existing keywords and their rules, drops the missing and adds the new",
    )
    check(conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 1, "rule lists stay with a kept keyword")
    await db.remove_keywords(guild, ["Bruh"])
    check(
        conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 0
        and conn.execute("SELECT COUNT(*) FROM keyword_users").fetchone()[0] == 0,
        "removing a keyword drops its lists",
    )
    await db.apply_preset(guild, "keywords_only")
    rules = await db.get_rules(guild)
    check(
        not rules.settings.track_messages
        and rules.settings.track_keywords
        and all(k.channel_mode == "everywhere" for k in rules.keywords),
        "the keyword tracker preset",
    )


async def edits_side_by_side():
    """Two managers with the same keyword or settings open: what each changed is saved, and a list is never saved under a mode it wasn't picked for."""
    db, _ = make_db()
    guild = 1
    await db.add_keywords(guild, ["bruh"])

    async def saved_as(**fields):
        """Saves the rule as it is before anyone edits, and returns it."""
        await db.save_keyword_rule(guild, R.KeywordRule("bruh"))
        problem = await db.save_keyword_rule(guild, R.KeywordRule("bruh", **fields))
        assert problem is None, problem
        return await now()

    async def now():
        return (await db.get_rules(guild)).keyword("bruh")

    def ids(*numbers):
        return frozenset(numbers)

    # Member 10 was left out. Someone counts everyone, then only member 20; a menu opened before that adds member 11 to the members left out.
    opened = await saved_as(people_mode="ignore", users=ids(10))
    await saved_as(people_mode="only", users=ids(20))
    problem = await db.save_keyword_rule(guild, R.replace(opened, users=ids(10, 11)), base=opened)
    rule = await now()
    check(
        problem and rule.people_mode == "only" and rule.users == {20},
        f"members picked to leave out are never saved as the only ones counted ({problem}, {rule.people_mode}, {set(rule.users)})",
    )
    opened = await saved_as(people_mode="only", roles=ids(30))
    await saved_as(people_mode="ignore", roles=ids(31))
    problem = await db.save_keyword_rule(guild, R.replace(opened, roles=ids(30, 32)), base=opened)
    rule = await now()
    check(
        problem and rule.people_mode == "ignore" and rule.roles == {31},
        f"roles picked to count are never saved as left out ({problem}, {set(rule.roles)})",
    )
    opened = await saved_as(channel_mode="exclude", channels=ids(100))
    await saved_as(channel_mode="only", channels=ids(200))
    problem = await db.save_keyword_rule(guild, R.replace(opened, channels=ids(100, 101)), base=opened)
    rule = await now()
    check(
        problem and rule.channel_mode == "only" and rule.channels == {200},
        f"channels picked to leave out are never saved as the only ones counted ({problem}, {set(rule.channels)})",
    )
    problem = await db.save_keyword_rule(guild, R.replace(opened, alert_step=7), base=opened)
    rule = await now()
    check(
        problem is None and rule.alert_step == 7 and rule.channels == {200},
        f"a change to something else still saves beside it ({problem}, {rule.alert_step}, {set(rule.channels)})",
    )

    opened = await saved_as(people_mode="ignore", users=ids(10, 12), channel_mode="only", channels=ids(1, 2))
    await db.save_keyword_rule(guild, R.replace(opened, users=ids(10, 12, 13), channels=ids(1, 2, 3)), base=opened)
    problem = await db.save_keyword_rule(guild, R.replace(opened, users=ids(10, 11), channels=ids(2, 4)), base=opened)
    rule = await now()
    check(
        problem is None and rule.users == {10, 11, 13} and rule.channels == {2, 3, 4},
        f"what two people add to and take off the same list both count ({problem}, {sorted(rule.users)}, {sorted(rule.channels)})",
    )
    opened = await saved_as(people_mode="ignore", users=ids(10))
    await db.save_keyword_rule(guild, R.replace(opened, users=ids(10, 11)), base=opened)
    problem = await db.save_keyword_rule(guild, R.replace(opened, people_mode="only", users=ids(20)), base=opened)
    rule = await now()
    check(
        problem is None and rule.people_mode == "only" and rule.users == {20},
        f"a new mode takes the list picked for it and nothing of the old one ({problem}, {set(rule.users)})",
    )

    # The settings' own lists.
    await db.save_settings(guild, {}, ignored_users=[1, 2], ignored_roles=[5], command_channels=[8])
    opened = (await db.get_rules(guild)).settings
    await db.save_settings(guild, {}, ignored_users=[1, 2, 3], command_channels=[8, 9], base=opened)
    await db.save_settings(guild, {}, ignored_users=[2, 4], ignored_roles=[5, 6], command_channels=[], base=opened)
    settings = (await db.get_rules(guild)).settings
    check(
        settings.ignored_users == {2, 3, 4} and settings.ignored_roles == {5, 6} and settings.command_channels == {9},
        f"and so do the ignored members and roles and the command channels ({sorted(settings.ignored_users)}, {sorted(settings.ignored_roles)}, {sorted(settings.command_channels)})",
    )


async def keyword_list_saved_whole():
    """Replacing the keyword list is one change: worked out from what the database holds once nobody else is writing, saved all at once or not at all, and it says what it couldn't take."""
    db, conn = make_db()
    guild = 1

    def tracked():
        return [row[0] for row in conn.execute("SELECT keyword FROM keyword WHERE guild_id = 1 ORDER BY keyword")]

    await db.add_keywords(guild, ["alpha", "beta"])
    # Someone else's change is being saved as the list comes in.
    async with db._guild_lock(guild):
        saving = asyncio.create_task(db.replace_keywords(guild, ["alpha", "gamma"]))
        await asyncio.sleep(0.01)
        await db._write(
            [
                ("DELETE FROM keyword WHERE guild_id = ? AND keyword = ?", [(guild, "alpha")]),
                ("INSERT INTO keyword (guild_id, keyword) VALUES (?, ?)", [(guild, "delta")]),
            ],
            kept_guild=guild,
            lock_held=True,
        )
    await saving
    check(
        tracked() == ["alpha", "gamma"],
        f"the list saved is the list asked for, whatever changed meanwhile ({tracked()})",
    )

    await db.save_keyword_rule(guild, R.KeywordRule("gamma", channel_mode="only", channels=frozenset({60})))
    conn.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON keyword WHEN NEW.keyword = 'brandnew' BEGIN SELECT RAISE(ABORT, 'lost'); END"
    )
    try:
        await db.replace_keywords(guild, ["alpha", "brandnew"])
        check(False, "a keyword that can't be written fails the save")
    except Exception:
        check(
            tracked() == ["alpha", "gamma"] and conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 1,
            f"a save that fails partway takes nothing away ({tracked()})",
        )
    conn.execute("DROP TRIGGER refuse")

    # What the person had in front of them (`seen`) tells their own changes from somebody else's.
    change = await db.replace_keywords(guild, ["alpha", "mine", "Gone"], ["alpha", "gamma", "gone"])
    check(
        tracked() == ["alpha", "mine"] and change.dropped == ["Gone"] and not change.kept,
        f"one taken off by somebody else meanwhile isn't put back, in any case ({tracked()}, {change})",
    )
    await db.add_keywords(guild, ["theirs"])
    change = await db.replace_keywords(guild, ["mine", "gamma"], ["alpha", "MINE"])
    check(
        tracked() == ["gamma", "mine", "theirs"] and change.kept == ["theirs"] and change.total() == 3,
        f"one added by somebody else meanwhile stays, and is said ({tracked()}, {change})",
    )
    said = change.meanwhile()
    check("1 added" in said and "taken off" not in said, f"and the person is told ({said})")
    await db.remove_keywords(guild, ["mine", "theirs"])
    await db.add_keywords(guild, ["alpha"])
    await db.save_keyword_rule(guild, R.KeywordRule("gamma", channel_mode="only", channels=frozenset({60})))

    change = await db.replace_keywords(guild, ["Alpha", "x" * 256, "new", "NEW", " "])
    check(
        change == (["new"], ["Alpha", "NEW"], ["x" * 256], [], [], []) and tracked() == ["alpha", "new"],
        f"a keyword too long to keep is told about, the rest are saved ({change.added}, {change.known}, {tracked()})",
    )
    check(
        conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 0,
        "a keyword taken off the list drops its rule's lists",
    )
    check(
        not any(await db.replace_keywords(guild, [])) and tracked() == [],
        "an empty list removes every keyword",
    )


async def keyword_spellings():
    """Two spellings are one keyword exactly when counting takes them for one, so a keyword on the list is always one its rule can find."""
    db, conn = make_db()
    place = R.Place(5, frozenset({5}), "text", True, True)

    async def said(text):
        return (await db.get_rules(1)).measure(text, 0, 0, place, R.Author(7)).keywords

    await db.add_keywords(1, ["straße"])
    await db.apply_activity(1, 7, 5, 2026, 12, messages=1, keywords={"straße": 3})
    await db.flush_activity()
    change = await db.add_keywords(1, ["strasse"])
    check(change.added == ["strasse"], f"a word counted apart from the ones listed can be added ({change})")
    check(await said("strasse Straße STRASSE") == {"strasse": 2, "straße": 1}, "and each counts its own")
    await db.remove_keywords(1, ["straße", "strasse"])
    change = await db.add_keywords(1, ["STRASSE"])
    check(
        change.added == ["STRASSE"] and await said("STRASSE strasse") == {"STRASSE": 2},
        f"a word never takes the spelling of another one's counts ({change})",
    )
    change = await db.add_keywords(1, ["STRAßE"])
    check(change.added == ["straße"], f"but it does take back its own, in any case ({change})")
    await db.replace_keywords(1, ["strasse"])
    check(await db.get_keywords(1) == ["STRASSE"], "a new list keeps only the spellings that match it")
    check(C.resolve_metric(await db.get_rules(1), "straße") is None, "and /count finds only that one")


async def keywords_there_is_room_for():
    """A server can have only so many keywords, since each message is searched for every one."""
    db, conn = make_db()
    many = [f"word{n:03d}" for n in range(R.KEYWORDS_PER_SERVER + 3)]
    change = await db.add_keywords(1, many)
    check(
        change.added == many[:-3] and change.no_room == many[-3:],
        f"keywords past the most a server can have are left out ({len(change.added)}, {change.no_room})",
    )
    change = await db.add_keywords(1, ["one more", "WORD000", "x" * 256])
    check(
        change == ([], ["WORD000"], ["x" * 256], ["one more"], [], []),
        f"on a full list each is said for its own reason ({change[:2]}, {change.no_room})",
    )
    text = change.left_out()
    check("255 characters" in text and "500 keywords" in text, f"and the person is told both ({text})")
    change = await db.replace_keywords(1, [*many[1:-3], "one more", "and another"])
    check(
        change.added == ["one more"] and change.no_room == ["and another"] and len(await db.get_keywords(1)) == 500,
        f"a keyword taken off the list makes room for one ({change.added}, {change.no_room})",
    )
    # A list from before there was a most.
    conn.executemany("INSERT INTO keyword (guild_id, keyword) VALUES (1, ?)", [(f"old{n}",) for n in range(5)])
    conn.commit()
    db.forget_kept()
    everything = await db.get_keywords(1)
    change = await db.replace_keywords(1, everything[1:])
    check(len(change.known) == 504 and not change.no_room, "a longer list from before keeps what it has")


async def keyword_writes_are_short():
    """Adding keywords reads what it needs in one round trip, and writes nothing when there is nothing new."""
    db, conn = make_db()
    await db.add_keywords(1, ["bruh"])
    trips, commits, counting = counted_trips()
    with counting:
        await db.add_keywords(1, ["BRUH", " "])
        check(len(trips) == 1 and not commits, f"nothing new: one read and no commit ({len(trips)}, {len(commits)})")
        trips.clear()
        await db.replace_keywords(1, ["bruh"])
        check(len(trips) == 1 and not commits, f"the same list again, too ({len(trips)}, {len(commits)})")
        trips.clear()
        await db.add_keywords(1, ["gg"])
        check(len(trips) == 1 and len(commits) == 1, f"a new one: one read, then the insert ({trips}, {len(commits)})")
    try:
        await db.add_keywords(1, ["hello"], "sometimes")
        check(False, "a way to pick channels that doesn't exist is refused")
    except ValueError:
        check(await db.get_keywords(1) == ["bruh", "gg"], "a way to pick channels that doesn't exist is refused")
    await db.apply_preset(1, "keywords_only")
    await db.add_keywords(1, ["hello"])
    check(
        (await db.get_rules(1)).keyword("hello").channel_mode == "everywhere",
        "under the Keyword tracker a new keyword still counts everywhere",
    )


def counted_trips():
    """(round trips, commits) as they are made, and a patch that counts them."""
    trips, commits = [], []
    real_many, real_commit = SqliteSession.run_many, SqliteSession.commit

    async def run_many(session, statements):
        trips.append([sql for sql, _ in statements])
        return await real_many(session, statements)

    async def commit(session):
        commits.append(1)
        await real_commit(session)

    return trips, commits, mock.patch.multiple(SqliteSession, run_many=run_many, commit=commit)


async def presets_all_or_nothing():
    """A quick setup saves its settings and its keywords together, so one that fails leaves the server as it was."""
    db, conn = make_db()
    await db.add_keywords(1, ["bruh", "gg"])
    await db.save_keyword_rule(1, R.KeywordRule("bruh", channel_mode="only", channels=frozenset({555})))
    before = await db.get_rules(1)
    conn.execute("CREATE TRIGGER refuse BEFORE UPDATE ON keyword BEGIN SELECT RAISE(ABORT, 'no'); END")
    try:
        await db.apply_preset(1, "keywords_only")
        check(False, "a quick setup whose keywords can't be saved is an error")
    except Exception:
        db.forget_kept()
        check(await db.get_rules(1) == before, "a quick setup that fails halfway changes nothing")
    conn.execute("DROP TRIGGER refuse")
    trips, commits, counting = counted_trips()
    with counting:
        saved = await db.apply_preset(1, "keywords_only")
    check(len(trips) == 2 and len(commits) == 1, f"it is one read and one write ({len(trips)}, {len(commits)})")
    rules = await db.get_rules(1)
    check(
        saved == rules.settings
        and not saved.track_words
        and {(r.channel_mode, r.channels) for r in rules.keywords} == {("everywhere", frozenset())}
        and conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 0,
        "a keyword counted everywhere by a quick setup doesn't keep the channels it had",
    )
    tracker = {name: value for name, value in R.PRESETS["keywords_only"][2].items()}
    saved = await db.apply_preset(1, "silent")
    kept = {name: getattr(saved, name) for name in tracker}
    check(
        saved.private_replies and kept == tracker and (await db.get_rules(1)).keywords == rules.keywords,
        f"Silent tracking after the Keyword tracker leaves what is counted as it was ({kept})",
    )
    await db.apply_preset(1, "full")
    rules = await db.get_rules(1)
    check(
        rules.settings.private_replies
        and all(getattr(rules.settings, name) for name in tracker)
        and {rule.channel_mode for rule in rules.keywords} == {"everywhere"},
        "and Full analytics counts everything again, and leaves replies and keywords alone",
    )
    known = set(R.SETTING_BY_NAME)
    check(
        all(set(changes) <= known and mode in (None, *R.CHANNEL_MODES) for _, _, changes, mode in R.PRESETS.values()),
        "a quick setup sets only settings there are",
    )


async def keyword_channels_checked():
    """A keyword's channels belong to the modes that go by them: those need some, and the others keep none."""
    db, conn = make_db()
    await db.add_keywords(1, ["bruh"])
    refused = await db.save_keyword_rule(1, R.KeywordRule("bruh", channel_mode="exclude"))
    check(refused and "except the channels picked" in refused, f"leaving out no channel at all is refused ({refused})")
    await db.save_keyword_rule(1, R.KeywordRule("bruh", channel_mode="only", channels=frozenset({555})))
    only = (await db.get_rules(1)).keyword("bruh")
    problem = await db.save_keyword_rule(1, replace(only, channel_mode="everywhere"), base=only)
    everywhere = (await db.get_rules(1)).keyword("bruh")
    check(
        problem is None
        and everywhere.channels == frozenset()
        and conn.execute("SELECT COUNT(*) FROM keyword_scope").fetchone()[0] == 0,
        f"a keyword set to count everywhere forgets its channels ({problem}, {everywhere.channels})",
    )
    # Left by a version that kept them.
    conn.execute("INSERT OR IGNORE INTO keyword_scope (guild_id, keyword, channel_id) VALUES (1, 'bruh', 555)")
    conn.commit()
    db.forget_kept()
    read = (await db.get_rules(1)).keyword("bruh")
    check(read.channels == frozenset(), "channels its mode doesn't go by aren't read either")
    await db.save_keyword_rule(1, replace(read, alert_mode="every"), base=read)
    saved = (await db.get_rules(1)).keyword("bruh")
    check(
        saved.alert_mode == "every" and saved.rules_at == read.rules_at, "and dropping them isn't a change to the rule"
    )
    for name, rule in (
        ("a channel", R.KeywordRule("bruh", channel_mode="only", channels=frozenset({2**63}))),
        ("a role", R.KeywordRule("bruh", people_mode="only", roles=frozenset({0}))),
        ("a member", R.KeywordRule("bruh", people_mode="ignore", users=frozenset({-5}))),
        ("an alert channel", R.KeywordRule("bruh", alert_channel_id=2**63)),
    ):
        problem = await db.save_keyword_rule(1, rule)
        check(problem and "doesn't exist" in problem, f"{name} that can't exist is refused ({problem})")
    trips, commits, counting = counted_trips()
    with counting:
        await db.save_keyword_rule(1, replace(saved, once_per_message=True), base=saved)
    read_first = " ".join(trips[0])
    check(
        len(trips) == 2 and len(commits) == 1 and "guild_settings" not in read_first and "command_ch" not in read_first,
        f"one keyword's rule is one read of that keyword and one write ({len(trips)}, {read_first[:80]})",
    )


async def settings_lists_checked():
    """What the settings save keeps: rows it doesn't know, and lists of IDs no longer than the menus can show."""
    db, conn = make_db()
    conn.execute("INSERT INTO guild_settings (guild_id, name, value) VALUES (1, 'from_later', 'kept')")
    conn.commit()
    await db.save_settings(1, {"track_words": False}, ignored_roles=[70])
    await db.save_settings(1, {"track_words": True})
    rows = dict(conn.execute("SELECT name, value FROM guild_settings WHERE guild_id = 1").fetchall())
    check(
        rows.pop("from_later", None) == "kept" and set(rows) == {"rules_at"},
        f"a setting this version doesn't know is left alone ({sorted(rows)})",
    )
    trips, commits, counting = counted_trips()
    with counting:
        await db.save_settings(1, {"track_words": True}, ignored_roles=[70])
        same = len(trips), len(commits)
        await db.save_settings(1, {"track_words": False})
    check(same == (1, 0), f"saving what is saved already writes nothing {same}")
    check(
        len(trips) == 3 and len(commits) == 1 and "keyword" not in " ".join(trips[1]),
        f"a save is one read, without the keywords, and one write ({len(trips) - 1}, {len(commits)})",
    )
    for bad in (0, -1, 2**63, "7"):
        try:
            await db.save_settings(1, {}, ignored_users=[bad])
            check(False, f"an ID that can't be one is refused ({bad!r})")
        except ValueError as error:
            check("members to ignore" in str(error), f"an ID that can't be one is refused ({bad!r}: {error})")
    await db.save_settings(1, {}, command_channels=range(1, 26))
    opened = await db.get_rules(1)
    await db.save_settings(1, {}, command_channels=[*range(1, 25), 99], base=opened.settings)
    try:
        await db.save_settings(1, {}, command_channels=[*range(1, 26), 100], base=opened.settings)
        check(False, "a list past the most is refused")
    except ValueError as error:
        check("at most 25 command channels" in str(error), f"a list past the most is refused, merged and all ({error})")
    conn.executemany(
        "INSERT INTO count_ignored_users (guild_id, user_id) VALUES (1, ?)", [(uid,) for uid in range(1, 31)]
    )
    conn.commit()
    db.forget_kept()
    saved = await db.save_settings(1, {}, ignored_users=range(1, 30))
    check(len(saved.ignored_users) == 29, "but a longer one from before can still get shorter")


async def main():
    parity()
    needs_no_discord()
    metrics()
    says_what_it_does()
    words()
    who_and_where()
    keyword_rules()
    one_message_is_quick()
    same_as_defined()
    where_a_keyword_ends()
    ways_to_type()
    words_and_links()
    refused_rules()
    settings_values()
    unreadable_rows()
    planner()
    await database_round_trip()
    await edits_side_by_side()
    await keyword_list_saved_whole()
    await keyword_spellings()
    await keywords_there_is_room_for()
    await keyword_writes_are_short()
    await presets_all_or_nothing()
    await keyword_channels_checked()
    await settings_lists_checked()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


asyncio.run(main())
