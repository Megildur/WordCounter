"""What counts as an emoji in a message: every kind Unicode has counts once, symbols and letters don't, and taking a custom emoji out never makes one of what stood around it.

The texts go through the measure of a server's rules, as a message does. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_emoji_check.py
"""

import os
import sys
import time

sys.path.insert(0, os.getcwd())
from cogs.utils import rules as R  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


HERE = R.Place(5, frozenset({5}), "text", True, True)
SOMEONE = R.Author(7)


def emojis(text, **settings):
    return R.ServerRules(R.GuildRules(**settings)).measure(text, 0, 0, HERE, SOMEONE).emojis


def flag(letters):
    return "".join(chr(0x1F1E6 + ord(letter) - 65) for letter in letters)


def every_kind():
    """One of each kind counts once, alone and ten in a row."""
    kinds = {
        "keycaps": [f"{key}{selector}\u20e3" for key in "0123456789#*" for selector in ("\ufe0f", "")],
        "squares, cards and squared letters": list("⬛⬜◽◾🀄🃏🆎🆑🆒🆓🆔🆕🆖🆗🆘🆙🆚🈁🈚🈯🈲🈳🈴🈵🈶🈸🈹🈺🉐🉑"),
        "symbols with the emoji selector": [
            symbol + "\ufe0f" for symbol in "↔↕↖↗↘↙↩↪Ⓜ▪▫▶◀◻◼⤴⤵⬅⬆⬇㊗㊙🅰🅱🅾🅿🈂🈷©®™‼⁉ℹ❤♥♠✔☀"
        ],
        "faces and things": list("😀😂🤣🥹🫠🍕🚀🎉🐦👍🔥💯⭐⚡✨⏰"),
        "skin tones": ["👍🏽", "☝🏻", "✌🏿", "🤝🏽", "🧑🏾", "☝\ufe0f🏽"],
        "flags": [flag(region) for region in ("PL", "US", "DE", "EU", "UN", "XK", "GB", "JP")],
        "flags of England, Scotland and Wales": [
            "\U0001f3f4" + "".join(chr(0xE0000 + ord(letter)) for letter in region) + "\U000e007f"
            for region in ("gbeng", "gbsct", "gbwls")
        ],
        "joined pictures": [
            "👨‍👩‍👧‍👦",
            "👩🏽‍❤️‍💋‍👨🏻",
            "👩‍❤‍👨",
            "🏳️‍🌈",
            "🏳‍🌈",
            "🏳️‍⚧️",
            "🏴‍☠️",
            "❤️‍🔥",
            "🐦‍⬛",
            "🙂‍↔️",
            "👁‍🗨",
            "🧔‍♂",
            "🏃🏽‍♀️‍➡️",
        ],
    }
    for name, found in kinds.items():
        wrong = {emoji: emojis(emoji) for emoji in found if emojis(emoji) != 1}
        check(not wrong, f"{name}: {len(found) - len(wrong)} of {len(found)} count once {wrong}")
        wrong = {emoji: emojis(emoji * 10) for emoji in found if emojis(emoji * 10) != 10}
        check(not wrong, f"and ten in a row count ten times {wrong}")


def everything_else():
    """What isn't drawn as an emoji doesn't count."""
    for name, text in (
        ("signs in a sentence", "© 2026 Acme® Foo™ ‼ ⁉ ℹ"),
        ("signs that ask to be text", "©\ufe0e ™\ufe0e ♥\ufe0e ✔\ufe0e"),
        ("card suits, stars and check marks", "♠♣♥♦★☆✓✗"),
        ("keyboard signs", "⌘⌥⌃⌫⏎"),
        ("math", "⌈x⌉ ⌊y⌋ ∑ ∞ ≈ →"),
        ("alchemy and arrows", "\U0001f700\U0001f77f\U0001f800\U0001f8ff"),
        ("letters and digits", "abc 123 # * ąęß 今天 สวัสดี"),
        ("pairs of letters that are no flag", flag("AA") + " " + flag("QQ") + " " + flag("ZZ")),
        ("one letter of a flag", flag("P")),
    ):
        check(emojis(text) == 0, f"{name}: {emojis(text)}")
    counted = sum(emojis(chr(code)) for code in range(0x110000) if not 0xD800 <= code < 0xE000)
    check(counted == 1217, f"{counted} characters count as an emoji alone, of the 1,217 Unicode draws as one")


def custom_ones():
    """Custom emojis, and what is left around them."""
    wave = "<:wave:42>"
    for name, text, wanted in (
        ("a custom and an animated one", f"{wave}<a:dance:1234567890>", 2),
        ("half a flag on each side", flag("U") + wave + flag("S"), 1),
        ("a joiner after one", f"😀{wave}\u200d😀", 3),
        ("digits other than 0 to 9", "<:ab:١٢٣>", 0),
        ("letters outside ASCII", "<:żółw:123>", 0),
        ("a keycap with one between", f"1{wave}\u20e3", 1),
        ("mentions", "<@123> <#5> <@&7>", 0),
    ):
        check(emojis(text) == wanted, f"{name}: {emojis(text)}, {wanted} expected")
    text = f"{wave}😀😀"
    found = [emojis(text, track_custom_emojis=custom, track_unicode_emojis=own) for custom, own in ((1, 0), (0, 1))]
    check(found == [1, 2], f"each kind can be turned off ({found})")


def quick():
    """The longest message takes a moment, whatever it is made of."""
    for name, text in (
        ("plain text", "hello there " * 333),
        ("emojis", "😀" * 4000),
        ("joiners", "😀\u200d" * 2000),
        ("half flags", flag("Q") * 4000),
        ("digits and a selector", "1\ufe0f" * 2000),
        ("open brackets", "<:a" * 1333),
        ("signs", "©" * 4000),
    ):
        took = []
        for _ in range(3):
            began = time.perf_counter()
            emojis(text)
            took.append((time.perf_counter() - began) * 1000)
        check(min(took) < 15, f"{name}: {min(took):.2f} ms")


def main():
    every_kind()
    everything_else()
    custom_ones()
    quick()
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} checks")
        sys.exit(1)
    print("ALL PASSED")


main()
