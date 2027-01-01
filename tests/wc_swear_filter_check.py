"""Checks that the swear filter finds what its word list says and that no message can freeze the bot.

Python's regex engine holds the interpreter while it matches, so a pattern that backtracks over a long message stops the gateway, every command and the website, also when the matching runs in another thread. The long messages here are built to make a pattern split one run of letters in every possible way, and each must be read in milliseconds.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_swear_filter_check.py
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import sys
import time
from functools import cache
from itertools import groupby
from unittest import mock

sys.path.insert(0, os.path.abspath("."))

from cogs import analyze_chat, swear_jar  # noqa: E402
from cogs.utils import swear_filter  # noqa: E402

FAILS: list[str] = []
# What reading one message may take. It really takes milliseconds, the rest is room for a busy machine; a pattern that backtracks needs much longer at the lengths used here.
MESSAGE_SECONDS = 0.25
# How late the event loop may run while a message is read. One read by a pattern that backtracks holds it for seconds.
LATE_SECONDS = 1.0
NITRO_LENGTH = 4000
# Where the letters A to Z of these styles begin.
SQUARES = {"white squares": 0x1F130, "black circles": 0x1F150, "black squares": 0x1F170}
# A letter or digit that is part of a word. Japanese ones aren't, because Japanese is written without spaces.
WORD = r"[^\W_\u3040-\u30ff]"


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def plain_pattern(entry: swear_filter.Entry) -> str:
    """What an entry means, written the obvious way: too slow for a long message, right for a short one."""
    core = ""
    for char, run in groupby(entry.letters):
        core += (r"\s" if char == " " else re.escape(char)) + f"{{{len(list(run))},}}"
    letters = r"[^\W\d_\u3040-\u30ff]*"
    main = {"exact": core + "(?:e?s)?", "prefix": core + letters, "anywhere": letters + core + letters}[entry.kind]
    if " " not in entry.letters and len(entry.letters) >= 3:
        if len(entry.letters) == 3:
            spaced = "[ ._-]".join(re.escape(char) for char in entry.letters)
        else:
            between = "[ .,/_-]{1,3}"
            runs = ((re.escape(char), len(list(run))) for char, run in groupby(entry.letters))
            spaced = between.join(f"{char}(?:{between}{char}){{{size - 1},}}" for char, size in runs)
        main = f"(?:{main}|{spaced})"
    return main


@cache
def plain_patterns(entries: tuple[swear_filter.Entry, ...]) -> dict[int, re.Pattern[str]]:
    patterns = {}
    for tier in {entry.tier for entry in entries if entry.kind != "spelling"}:
        parts = "|".join(plain_pattern(e) for e in entries if e.tier == tier and e.kind != "spelling")
        patterns[tier] = re.compile(rf"(?<!{WORD})(?:{parts})(?!{WORD})")
    return patterns


def plain_matches(entries: tuple[swear_filter.Entry, ...], normalized: str) -> dict[int, list[tuple[int, int]]]:
    return {
        tier: [match.span() for match in pattern.finditer(normalized)]
        for tier, pattern in plain_patterns(entries).items()
    }


def matches(matcher: swear_filter.SwearMatcher, normalized: str) -> dict[int, list[tuple[int, int]]]:
    found: dict[int, list[tuple[int, int]]] = {tier: [] for tier in matcher.patterns}
    for start, end, tier in sorted(matcher.spans(normalized)):
        # A word and its spaced-out form may be found in one place, which counts once.
        if not found[tier] or start >= found[tier][-1][1]:
            found[tier].append((start, end))
    return found


def test_known_words() -> None:
    matcher = swear_filter.matcher_for(())
    cases = {
        "fuck": 1,
        "FUUUCCKKK!!": 1,
        "motherfuckers": 1,
        "unfuckable fuckfuck": 2,
        "f.u.c.k and f u c k": 2,
        "sh!t bullshit $hit": 3,
        "f*ck sh*tty": 2,
        "crap crappy crapppppy": 3,
        "ass asses asssss": 3,
        "spierdalaj kurwa wkurwiony": 3,
        "sod off": 1,
        "fuck2": 0,
        "2fuck": 0,
        "class assess passion scrap": 0,
        "shiitake crappie Pissarro": 0,
        "the quick brown fox": 0,
        "https://example.com/fuck <@123> <:shit:123>": 0,
    }
    for text, hits in cases.items():
        found = matcher.find(text)
        check(len(found) == hits, f"{text!r} has {hits} swears ({found})")
    for entry in swear_filter.DEFAULT_ENTRIES:
        if entry.kind == "anywhere":
            check(
                re.fullmatch("[a-z]+", entry.letters) is not None,
                f"the default entry {entry.key} is plain letters, which its pattern relies on",
            )


def in_font(text: str, capital_a: int, step: int = 1) -> str:
    """The text in capitals of one of Unicode's letter styles, the way "font" generators write it."""
    return "".join(chr(capital_a + step * (ord(c) - 65)) if "A" <= c <= "Z" else c for c in text.upper())


def missed(texts: dict[str, str]) -> list[str]:
    """The keys whose text the default lists find nothing in."""
    matcher = swear_filter.matcher_for(())
    return [key for key, text in texts.items() if not matcher.find(text)]


def test_dressed_up_words() -> None:
    """Every word on the list is found inside a spoiler and in letters from another font."""
    words = {entry.key: entry.word for entry in swear_filter.DEFAULT_ENTRIES}
    for name, dress in {
        "a spoiler": "||{}||",
        "a spoiler in a sentence": "you ||{}||!",
        "a spoiler with more text in it": "||what a {}||",
        "single bars": "|{}|",
        "a table": "| {} | {} |",
    }.items():
        passed_by = missed({key: dress.replace("{}", word) for key, word in words.items()})
        check(not passed_by, f"every word is found in {name} (missed: {len(passed_by)}, {passed_by[:5]})")
    fonts = {
        "bold": 0x1D400,
        "bold italic": 0x1D468,
        "sans bold": 0x1D5D4,
        "monospace": 0x1D670,
        "bold fraktur": 0x1D56C,
        "full width": 0xFF21,
        "circled": 0x24B6,
    }
    for name, start in fonts.items():
        passed_by = missed({key: in_font(word, start) for key, word in words.items()})
        check(not passed_by, f"every word is found in {name} capitals (missed: {len(passed_by)}, {passed_by[:5]})")
    matcher = swear_filter.matcher_for(())
    for text, hits in {
        "𝔽𝕌ℂ𝕂": 1,
        "sh|t": 1,
        "||sh|t||": 1,
        "f||uc||k": 1,
        "||fuck|| and ||shit||": 2,
        "a || b || class": 0,
        "||nice|| ||one||": 0,
    }.items():
        check(len(matcher.find(text)) == hits, f"{text!r} has {hits} swears ({matcher.find(text)})")
    own = swear_filter.matcher_for((("𝐅𝐮𝐜𝐤", 3, False),), ())
    check(own.find("fuck") == [3], "a server's own word typed in another font is found in plain letters")


def test_hidden_words() -> None:
    """A swear is found behind characters nobody sees, lookalike letters, Markdown and marks between its letters, and the same things in harmless text aren't fined."""
    words = {entry.key: entry.word for entry in swear_filter.DEFAULT_ENTRIES}
    unseen = {
        "a variation selector": "\ufe0f",
        "a second kind of selector": "\U000e0101",
        "a grapheme joiner": "\u034f",
        "a right-to-left override": "\u202e",
        "a left-to-right mark": "\u200e",
        "a right-to-left mark": "\u200f",
        "an isolate": "\u2066",
        "an invisible times": "\u2062",
        "a tag space": "\U000e0020",
        "a Hangul filler": "\u3164",
        "a half-width Hangul filler": "\uffa0",
        "a Mongolian separator": "\u180b",
        "an enclosing circle": "\u20dd",
        "a zero-width joiner": "\u200d",
    }
    for name, mark in unseen.items():
        passed_by = missed({key: word[0] + mark + word[1:] + mark for key, word in words.items()})
        check(not passed_by, f"every word is found with {name} in it (missed: {len(passed_by)}, {passed_by[:5]})")
    small = str.maketrans("abcdefghijklmnoprstuvwyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ")
    squares = {name: str.maketrans({chr(97 + n): chr(a + n) for n in range(26)}) for name, a in SQUARES.items()}
    for name, font in {"small capitals": small, **squares}.items():
        plain = {key: word.translate(font) for key, word in words.items() if word.isascii() and "=" not in key}
        passed_by = missed(plain)
        check(not passed_by, f"every word is found in {name} (missed: {len(passed_by)}, {passed_by[:5]})")
    matcher = swear_filter.matcher_for(())
    for text, hits in {
        # Letters of other alphabets among Latin ones.
        "cοοn": 1,
        "αss": 1,
        "shιt": 1,
        "fυck": 1,
        "shıt": 1,
        "nıgger": 1,
        "sһit": 1,
        "bӏtch": 1,
        "niɡɡer": 1,
        # Markdown inside a word.
        "**f**uck": 1,
        "*f*uck you": 1,
        "you __f__uck": 1,
        "_f_uck": 1,
        "~~f~~uck": 1,
        "`f`uck": 1,
        "f**u**ck": 1,
        "s*h*i*t": 1,
        "**b**itch and *f*uck": 2,
        "***d***amn": 1,
        "*f*uck f*ck": 2,
        # Marks between the letters, and letters typed twice.
        "f,u,c,k": 1,
        "f/u/c/k": 1,
        "f..u..c..k": 1,
        "f - u - c - k": 1,
        "f u u c k": 1,
        "f u c k k k": 1,
        "s h i t and f u u c c k": 2,
        "f, u, c, k": 1,
        # Leetspeak without a letter, and a ! that ends a word rather than being its i.
        "@$$": 1,
        "you @$$!": 1,
        "no!ass": 1,
        "no!!ass": 1,
        "what!the!fuck": 1,
        "sh!t bullsh!t b!tch": 3,
    }.items():
        found = matcher.find(text)
        check(len(found) == hits, f"{text!r} has {hits} swears ({found})")
    flood = " ".join(f"a*{first}{second}" for first in "abcdefgh" for second in "abcdefgh")
    check(matcher.find(f"{flood} f*ck n*gger") == [2, 3], "censored words are found behind 64 harmless ones")
    for text in (
        "455",
        "$455 or 455$",
        "$$$",
        "@ $ $",
        "F, A, G",
        "A/S/S",
        "f,a,g",
        "a,b,c,d,e",
        "S/M/L/XL",
        "a_b_c my_as_is __init__ __name__",
        "hello!world",
        "yes!no!maybe",
        "a|b|c",
        "2*3*4 a*b*c",
        "**bold** *italic* __under__ ~~gone~~ `code`",
        "και αυτο",
        "ᴄʟᴀꜱꜱ",
        "🅰️ 🅱️ 🅾️",
        "👩\u200d👩\u200d👧 ❤️",
    ):
        check(matcher.find(text) == [], f"{text!r} costs nothing ({matcher.find(text)})")
    greek = swear_filter.matcher_for((("και", 3, False),), ())
    check(greek.find("και kai") == [3], "a server's own Greek word doesn't match a Latin one that looks like it")


def test_censored_words() -> None:
    """A word with stars in it counts once, at the tier of the word it stands for, and never when it stands for a harmless one."""
    english = swear_filter.matcher_for((), ("en",))
    both = swear_filter.matcher_for(())
    for matcher, name, cases in (
        (
            english,
            "English",
            {
                # The part before or after the star is a swear of its own.
                "fuck*ing": [2],
                "a*fuck": [2],
                "un*fuck*able": [2],
                "fuck*fuck": [2, 2],
                "*fuck*": [2],
                "ass*ole": [2],
                "fuck f*ck fuck*ing sh*t": [2, 2, 2, 2],
                # The word that fits from end to end is meant, not one that only begins like it.
                "p*ssy": [2],
                "p**sy": [2],
                "p*ssies": [2],
                "assh**e": [2],
                "da**ie": [3],
                "da**y": [3],
                "mo**oloid": [3],
                "pi**aninny": [3],
                "ji**aboo": [3],
                "da**ies": [3],
                "da**ed": [1],
                # Two words fit equally well (turd and tard), so it counts as the milder one.
                "t*rd": [1],
                "t**ds": [1],
                # Stars around a word are Discord's way to write it in bold.
                "he**": [],
                "**damn**": [1],
                # Harmless words with a star in them.
                "shiit*ke": [],
                "cr*ppie": [],
                "piss*rro": [],
                "shii*ake f*ck": [2],
            },
        ),
        (
            both,
            "English and Polish",
            {"ch**k": [3], "c*apat": [3], "c*a*nuch": [3], "c**ta": [3], "je**oy": [3], "k*rwa": [2]},
        ),
    ):
        for text, tiers in cases.items():
            found = matcher.find(text)
            check(found == tiers, f"{text!r} counts as {tiers} in {name} ({found})")
    own = swear_filter.matcher_for((("pedal*", 1, False),))
    for text, tiers in {
        "pedał": [3],
        "pedal": [1],
        "pedał pedal": [1, 3],
        "pedał pedał": [3, 3],
        "pedalski": [1],
    }.items():
        found = own.find(text)
        check(sorted(found) == tiers, f"with a word of its own on it too, {text!r} counts as {tiers} ({found})")


# Words and names a pattern on the list would hit, which mean no harm.
HARMLESS = """
shitake Shitakes shiitake mishit mishits mishitting shiite Shiites Shih-tzu shitzu shitzus Cushite Shittim
spices japes tardes monges dickes helles crape crapes crapshoot crapshooter pollack pollacks Jaap moong woops wooops
heebie-jeebies heebies injunction injunctions injunctive squawk squawks squawked squawking squawker squawfish
niggard niggardly niggardliness beanery beaneries Wankel Wankhede skanking pissoir Pissaro Pissarro crappie Slutsk Slutsky Slutskaya Jizzakh
ashita deshita mashita gozaimashita wakarimashita soshite doushite shitsurei aishiteru shiteru sagashite shitteru kuroshitsuji
Yamashita Matsushita Kinoshita Morishita Takeshita Ishitani shitou
Harshit Akshita Rakshit Dikshit Nishit Ishita Kshitij Lakshita Darshit Rishita Harshitha Shital
Nasrallah dupe dupes duped
ракі бракі дракі мракі сіра сіре соса
""".split()
HARMLESS_TEXTS = (
    "Play the notes F, A, G on piano",
    "Signed by J. A. P.",
    "W. O. P. report",
    "Y. I. D. code",
    "C. U. M. committee",
    "My tier list ranks them A, S, S",
    "Grades were A. S. S.",
    "options (a) (s) (s)",
    "HTTPS://example.com/fuck",
    "Http://example.com/shit",
    "(HTTPS://a.b/ass)",
    "try </ass:123456789> or </jar fuck shit:123456789>",
    "spick and span",
    "a spic-and-span kitchen",
    "the honky tonk bar",
    "honky-tonk piano",
    "a chink in the armor",
    "chinks in his armour",
    "my Maine Coon and two maine coons",
    "doo wop",
    "doo-wop night",
    "she graduated magna cum laude",
    "Dick Van Dyke",
    "Moby Dick",
    "buenas tardes",
    "assı ıhell любляhell",
)


def test_harmless_words() -> None:
    """Words, names, lists, links and other languages that only look like a swear cost nothing, and real swears next to them still do."""
    english = swear_filter.matcher_for((), ("en",))
    both = swear_filter.matcher_for(())
    fined = [word for word in (*HARMLESS, *HARMLESS_TEXTS) if english.find(word) or both.find(word)]
    check(not fined, f"harmless words and sentences cost nothing (fined: {len(fined)}, {fined[:12]})")
    texts = {
        "s, h, i, t": 1,
        "f u c k and f.a.g": 2,
        "f a g": 1,
        "a_s_s": 1,
        "what the fuck, a chink": 2,
        "chink in the armor, chink": 1,
        "spick": 1,
        "shite shita bullshite shiteee shitty shithead": 6,
        "shittin shittiest shitter": 3,
        "shit*ake": 0,
        "piss*rro": 0,
        "h*nky t*nk": 1,
        "fuсk (with a Cyrillic letter) and shіt": 2,
        "f u с k": 1,
        "f.u.с.k": 1,
        "これfuckです": 1,
        "https://a.b/fuck shit": 1,
        "f*ck, f*ck": 2,
    }
    for text, hits in texts.items():
        check(len(english.find(text)) == hits, f"{text!r} has {hits} swears ({english.find(text)})")
    check(both.find("dupę") == [1] and both.find("w DUPĘ!") == [1], "the Polish dupę is found in its own spelling")

    own = swear_filter.matcher_for(
        (("бля", 3, False), ("хуй*", 2, False), ("сука", 1, False), ("ばか", 1, False), ("ты бля", 1, False)), ()
    )
    for text, tiers in {
        "бля": [3],
        "Бля!": [3],
        "любля": [],
        "блядь": [],
        "хуйня": [2],
        "xуй": [2],
        "хyйня": [2],
        "х*й": [2],
        "сука сyка cyka с у к а": [1, 1, 1, 1],
        "б л я": [3],
        "お前ばかだな": [1],
    }.items():
        found = own.find(text)
        check(found == tiers, f"with words of its own, {text!r} counts as {tiers} ({found})")
    wanted = swear_filter.matcher_for((("ashita", 1, False), ("crape*", 3, False)), ())
    check(wanted.find("ashita, crapes") == [1, 3], "a harmless word a server put on its own list is fined there")


def test_same_matches_as_written_out() -> None:
    """The patterns only have to be quick where the plain ones aren't: on short texts both must find the same."""
    rnd = random.Random(20261213)
    matcher = swear_filter.matcher_for(())
    words = [entry.word for entry in matcher.entries]
    texts = hits = 0
    different: list[str] = []
    for _ in range(7000):
        parts = []
        for _ in range(rnd.randint(1, 4)):
            if rnd.random() < 0.7:
                word = "".join(char * rnd.choice((1, 1, 1, 2, 3)) for char in rnd.choice(words))
            else:
                word = "".join(rnd.choice("fuckshitbearpw2_-.'ж") for _ in range(rnd.randint(1, 8)))
            before = rnd.choice(("", "", "", "un", "f", "k", "2", "ж"))
            word = before + word + rnd.choice(("", "", "", "s", "es", "ing", "kk", "2", "e2", "ж"))
            parts.append(rnd.choice(" ._-").join(word) if rnd.random() < 0.1 else word)
        normalized = swear_filter.normalize(rnd.choice((" ", " ", "", "-")).join(parts))
        expected = plain_matches(matcher.entries, normalized)
        texts += 1
        hits += any(expected.values())
        if matches(matcher, normalized) != expected:
            different.append(normalized)
    check(
        not different and hits > 2000,
        f"the default lists match what their entries say ({texts} texts, {hits} with swears, different: {different[:3]})",
    )

    # One word of a server's own at a time, with letters outside a-z and Japanese ones, which the lookarounds don't count as part of a word.
    hits = 0
    different = []
    for _ in range(2500):
        word = "".join(rnd.choice("бжaばs2'-ℐ") for _ in range(rnd.randint(0, 5)))
        word = rnd.choice("бжaばℐ") + word + rnd.choice(("", "*"))
        entries = [swear_filter.parse_entry(word, 3)]
        matcher = swear_filter.SwearMatcher(entries)
        for _ in range(6):
            text = "".join(rnd.choice("бжaばs2'-ℐ ") * rnd.choice((1, 1, 2)) for _ in range(rnd.randint(0, 5)))
            text += "".join(char * rnd.choice((1, 1, 2)) for char in word.rstrip("*")) + rnd.choice(
                ("", "2", "s", "ば")
            )
            normalized = swear_filter.normalize(text)
            expected = plain_matches(matcher.entries, normalized)
            hits += any(expected.values())
            # A word that begins and ends with the same such letter may be counted once where two stand against each other ("ばaばばaば").
            if matches(matcher, normalized) != expected and word[0] not in word.rstrip("*")[1:]:
                different.append(f"{word} in {normalized}")
    check(
        not different and hits > 2000, f"so do a server's own words ({hits} with a match, different: {different[:3]})"
    )


def test_own_words() -> None:
    matcher = swear_filter.matcher_for((("ℐ", 3, False),), ())
    check(matcher.find("ℐℐ") == [3], "a word whose letter is a capital without a small form is found in a run of it")
    # These letters fold to nothing, so a word made of them would match the gaps between words.
    for word in ("\u037a", "\ufe70", "\ufe70*"):
        check(swear_filter.custom_key(word) is None, f"{word!a} can't be added, since nothing is left of it to match")
        saved = swear_filter.matcher_for(((word, 3, False),), ())
        check(saved.find("hey - you s es \U0001f600 f*ck") == [], f"and {word!a} saved before matches nothing")
    check(swear_filter.custom_key("Жopa*") == "жopa*", "other words still can")


def slow_messages(length: int) -> dict[str, tuple[swear_filter.SwearMatcher, str]]:
    """Messages whose one long word almost matches, so a pattern that backtracks tries every way to split it."""
    half = length // 2
    default = swear_filter.matcher_for(())
    own, japanese = (
        swear_filter.matcher_for(
            tuple((f"{first}{chr(0x432 + i)}{end}", 3, False) for i in range(14) for end in ("", "*")), ()
        )
        for first in "бは"
    )
    return {
        "a word found anywhere (fff...uc...kkk2)": (default, "f" * (half - 2) + "uc" + "k" * (half - 1) + "2"),
        "another one (kkk...ur...www2)": (default, "k" * (half - 2) + "ur" + "w" * (half - 1) + "2"),
        "the same word over and over (fuckfuck...2)": (default, "fuck" * (length // 4 - 1) + "2"),
        "one letter (ffff...)": (default, "f" * length),
        "a word's beginning (crappp...2)": (default, "cra" + "p" * (length - 4) + "2"),
        "censored words (a*a*a*...)": (default, "a*" * half),
        "different censored words": (default, " ".join(f"f*{n:x}k" for n in range(4096, 4096 + length // 7))),
        "words with a ! between them": (default, "sh!p a!b " * (length // 9)),
        "one long word full of !": (default, "a!" * half),
        "letters with marks between them (f,f,f...)": (default, "f,./" * (length // 4)),
        "Markdown that never ends": (default, "_a" * half),
        "marks on one letter": (default, "f" + "\u0301" * (length - 1)),
        "characters nobody sees": (default, "f\ufe0f" * half),
        "spaced letters (f f f ...)": (default, "f " * half),
        "a server's own words in another alphabet": (own, "б" * length),
        "own words with a letter that isn't part of the word next to it": (japanese, "は" * length),
        "a long harmless word (shitashitashita...)": (default, "shita" * (length // 5)),
        "harmless phrases": (default, "moby dick " * (length // 10)),
        "slash commands that never end": (default, "</a" * (length // 3)),
    }


def test_long_messages() -> None:
    # A pattern that backtracks takes up to 64 times as long for 4 times the length, so a shorter message shows it before a long one would hang the check. One long word is also read at 16 times the longest message, or at 8 times for the own words, of which every one is tried at each letter: only a pattern that goes over it once is still quick there.
    short, long, longer, longest = (slow_messages(NITRO_LENGTH * times // 4) for times in (1, 4, 32, 64))
    for name in long:
        sizes = [short[name], long[name]]
        if long[name][1].isalnum():
            sizes.append((longest if long[name][1].isascii() else longer)[name])
        for matcher, text in sizes:
            # The best of five, so one that the machine held up doesn't count.
            seconds = []
            while len(seconds) < 5 and min(seconds, default=MESSAGE_SECONDS) >= MESSAGE_SECONDS:
                started = time.perf_counter()
                matcher.find(text)
                seconds.append(time.perf_counter() - started)
            quick = min(seconds) < MESSAGE_SECONDS
            if not quick:
                break
        check(quick, f"{name}: {len(text)} characters read in {min(seconds) * 1000:.1f} ms")


def test_long_lists() -> None:
    """What a message costs doesn't grow with the length of a server's own list, and every server's list stays built."""
    own = tuple(
        (f"{first}{second}yeet{end}", 3, False) for first in "bcdghj" for second in "aeiou" for end in range(30)
    )
    looked = []
    look = swear_filter._wild_match
    message = " ".join(f"f{first}*{second}t" for first in "aeiou" for second in "bcdghjkl")
    with mock.patch.object(swear_filter, "_wild_match", lambda *args: looked.append(args) or look(*args)):
        swear_filter.matcher_for(own).find(message)
        with_own = len(looked)
        looked.clear()
        swear_filter.matcher_for(()).find(message)
        same_words = len(looked)
        looked.clear()
        swear_filter.matcher_for(()).find("f*" * 2000)
    check(
        with_own == same_words <= 40 * 60,
        f"40 censored words are compared with the words they can be, not with all {len(own)} own ones ({with_own}, {same_words})",
    )
    check(not looked, f"a censored word longer than any on the list isn't compared at all ({len(looked)})")
    lists = [((f"yeet{number}", 3, False),) for number in range(200)]
    built = [swear_filter.matcher_for(rows, ()) for rows in lists]
    kept = sum(matcher is swear_filter.matcher_for(rows, ()) for matcher, rows in zip(built, lists, strict=True))
    check(kept == len(lists), f"the lists of {len(lists)} servers are each built once ({kept} kept)")


async def test_loop_keeps_running() -> None:
    """The swear jar reads a long message in a thread and /analyze_chat reads it on the event loop: neither may hold the loop up."""
    matcher, text = slow_messages(1400)["a word found anywhere (fff...uc...kkk2)"]
    late = 0.0
    running = True

    async def tick() -> None:
        nonlocal late
        while running:
            started = time.perf_counter()
            await asyncio.sleep(0.005)
            late = max(late, time.perf_counter() - started)

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0.02)
    check(await swear_jar._find_swears(matcher, text) == [], "the swear jar finds no swear in the message")
    run = object.__new__(analyze_chat.CrawlRun)
    run.matcher, run.swears = matcher, {}
    run.add_swears(1, 2, text)
    await asyncio.sleep(0.02)
    running = False
    await ticker
    check(late < LATE_SECONDS, f"the event loop kept running meanwhile (late by at most {late * 1000:.0f} ms)")


async def main() -> None:
    test_known_words()
    test_dressed_up_words()
    test_hidden_words()
    test_censored_words()
    test_harmless_words()
    test_same_matches_as_written_out()
    test_own_words()
    test_long_messages()
    test_long_lists()
    await test_loop_keeps_running()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all passed' if not FAILS else f'{len(FAILS)} failed'}")
    sys.exit(1 if FAILS else 0)
