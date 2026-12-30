"""What counts as an emoji in a message: Discord's custom ones, and Unicode's own by the lists it publishes, so a copyright sign or an arrow in plain text isn't one and every keycap, flag and joined picture is one. `is_unicode_emoji` and `is_custom_emoji` are the one check for an emoji typed into a form."""

from __future__ import annotations
import re

CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:\w{2,32}:\d+>", re.ASCII)


def _chars(ranges: str) -> str:
    """The inside of a regex character class for code points written as hex, like "A9 AE 2194-2199"."""
    out = []
    for part in ranges.split():
        low, _, high = part.partition("-")
        out.append(rf"\U{int(low, 16):08X}" + (rf"-\U{int(high, 16):08X}" if high else ""))
    return "".join(out)


# Unicode's list of emoji that are drawn as a picture by default (Emoji_Presentation, Unicode 17), taken from the Unicode character database. Left out: the regional indicators, which only form flags (below). The whole U+1FA70 to U+1FAFF block is taken, which holds only emoji, so one added in a later Unicode version works without a new list; the cost is that a code point reserved there passes too.
_PICTURES = _chars(
    "231A-231B 23E9-23EC 23F0 23F3 25FD-25FE 2614-2615 2648-2653 267F 2693 26A1 26AA-26AB 26BD-26BE 26C4-26C5 26CE 26D4 26EA 26F2-26F3 26F5 26FA 26FD 2705 270A-270B 2728 274C 274E 2753-2755 2757 2795-2797 27B0 27BF 2B1B-2B1C 2B50 2B55 1F004 1F0CF 1F18E 1F191-1F19A 1F201 1F21A 1F22F 1F232-1F236 1F238-1F23A 1F250-1F251 1F300-1F320 1F32D-1F335 1F337-1F37C 1F37E-1F393 1F3A0-1F3CA 1F3CF-1F3D3 1F3E0-1F3F0 1F3F4 1F3F8-1F43E 1F440 1F442-1F4FC 1F4FF-1F53D 1F54B-1F54E 1F550-1F567 1F57A 1F595-1F596 1F5A4 1F5FB-1F64F 1F680-1F6C5 1F6CC 1F6D0-1F6D2 1F6D5-1F6D8 1F6DC-1F6DF 1F6EB-1F6EC 1F6F4-1F6FC 1F7E0-1F7EB 1F7F0 1F90C-1F93A 1F93C-1F945 1F947-1F9FF 1FA70-1FAFF"
)
# Emoji that are drawn as plain text by default, like the heart, the copyright sign and the arrows (Emoji=Yes but not Emoji_Presentation). They are an emoji only with the emoji selector (U+FE0F) after them, or a skin tone for the ones that take one. Left out: the digits, # and *, which are emoji only inside a keycap.
_TEXT_STYLE = _chars(
    "A9 AE 203C 2049 2122 2139 2194-2199 21A9-21AA 2328 23CF 23ED-23EF 23F1-23F2 23F8-23FA 24C2 25AA-25AB 25B6 25C0 25FB-25FC 2600-2604 260E 2611 2618 261D 2620 2622-2623 2626 262A 262E-262F 2638-263A 2640 2642 265F-2660 2663 2665-2666 2668 267B 267E 2692 2694-2697 2699 269B-269C 26A0 26A7 26B0-26B1 26C8 26CF 26D1 26D3 26E9 26F0-26F1 26F4 26F7-26F9 2702 2708-2709 270C-270D 270F 2712 2714 2716 271D 2721 2733-2734 2744 2747 2763-2764 27A1 2934-2935 2B05-2B07 3030 303D 3297 3299 1F170-1F171 1F17E-1F17F 1F202 1F237 1F321 1F324-1F32C 1F336 1F37D 1F396-1F397 1F399-1F39B 1F39E-1F39F 1F3CB-1F3CE 1F3D4-1F3DF 1F3F3 1F3F5 1F3F7 1F43F 1F441 1F4FD 1F549-1F54A 1F56F-1F570 1F573-1F579 1F587 1F58A-1F58D 1F590 1F5A5 1F5A8 1F5B1-1F5B2 1F5BC 1F5C2-1F5C4 1F5D1-1F5D3 1F5DC-1F5DE 1F5E1 1F5E3 1F5E8 1F5EF 1F5F3 1F5FA 1F6CB 1F6CD-1F6CF 1F6E0-1F6E5 1F6E9 1F6F0 1F6F3"
)
# The emoji a skin tone can follow (Emoji_Modifier_Base).
_SKIN_BASES = _chars(
    "261D 26F9 270A-270D 1F385 1F3C2-1F3C4 1F3C7 1F3CA-1F3CC 1F442-1F443 1F446-1F450 1F466-1F478 1F47C 1F481-1F483 1F485-1F487 1F48F 1F491 1F4AA 1F574-1F575 1F57A 1F590 1F595-1F596 1F645-1F647 1F64B-1F64F 1F6A3 1F6B4-1F6B6 1F6C0 1F6CC 1F90C 1F90F 1F918-1F91F 1F926 1F930-1F939 1F93C-1F93E 1F977 1F9B5-1F9B6 1F9B8-1F9B9 1F9BB 1F9CD-1F9CF 1F9D1-1F9DD 1FAC3-1FAC5 1FAF0-1FAF8"
)
# The two-letter regions that have a flag (RGI_Emoji_Flag_Sequence); any other pair of regional indicators shows two letters, not a flag.
_REGIONS = frozenset(
    "AC AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CP CQ CR CU CV CW CX CY CZ DE DG DJ DK DM DO DZ EA EC EE EG EH ER ES ET EU FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU IC ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TA TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM UN US UY UZ VA VC VE VG VI VN VU WF WS XK YE YT ZA ZM ZW".split()
)

_SKIN = r"[\U0001F3FB-\U0001F3FF]"
_REGIONAL_A = 0x1F1E6


def _flags() -> str:
    """The regions as a regular expression of regional indicators: each first letter with the second letters it goes with."""
    after: dict[str, str] = {}
    for first, second in sorted(_REGIONS):
        after[first] = after.get(first, "") + chr(_REGIONAL_A + ord(second) - 65)
    return "|".join(f"{chr(_REGIONAL_A + ord(first) - 65)}[{seconds}]" for first, seconds in after.items())


# A picture after a joiner, where some keyboards leave the emoji selector out (the heart of a kiss, the rainbow flag's flag).
_JOINED = "(?:[" + _SKIN_BASES + r"]\uFE0F?" + _SKIN + "|[" + _PICTURES + _TEXT_STYLE + r"]\uFE0F?)"
# One match is one emoji: a keycap, a flag, or a picture with its skin tone and up to three more joined to it by zero-width joiners, like a family. The flags of England, Scotland and Wales are a black flag with letters that don't show after it, so the flag is the match.
UNICODE_EMOJI_PATTERN = re.compile(
    r"[0-9#*]\uFE0F?\u20E3|"
    + _flags()
    + "|(?:["
    + _SKIN_BASES
    + r"]\uFE0F?"
    + _SKIN
    + "|["
    + _PICTURES
    + r"]\uFE0F?|["
    + _TEXT_STYLE
    + r"](?:\uFE0F|(?=\u200D"
    + _JOINED
    + r")))(?:\u200D"
    + _JOINED
    + "){0,3}+"
)


def count_emojis(text: str, custom: bool = True, standard: bool = True) -> int:
    """How many emojis a text has: Discord's custom ones and Unicode's, each when asked for."""
    found = 0
    if "<" in text:
        # A space stays where a custom emoji was, or the characters around it would join into an emoji nobody wrote.
        text, found = CUSTOM_EMOJI_PATTERN.subn(" ", text)
    total = found if custom else 0
    # Every Unicode emoji has a character outside ASCII.
    if standard and not text.isascii():
        total += len(UNICODE_EMOJI_PATTERN.findall(text))
    return total


# One custom emoji as Discord writes it, with the ID's length checked, for one WordCounter has to use itself.
CUSTOM_EMOJI = re.compile(r"<(a)?:(\w{2,32}):([0-9]{15,25})>", re.ASCII)
_ELEMENT = "(?:[" + _SKIN_BASES + "]" + _SKIN + "|[" + _PICTURES + r"]\uFE0F?|[" + _TEXT_STYLE + r"]\uFE0F)"
# One picture, a keycap, a flag of England, Scotland or Wales (a black flag and tag letters), or up to four pictures joined by zero-width joiners like a family or a woman running.
_UNICODE_EMOJI = re.compile(
    "|".join(
        [
            r"[0-9#*]\uFE0F?\u20E3",
            r"\U0001F3F4\U000E0067\U000E0062(?:\U000E0065\U000E006E\U000E0067|\U000E0073\U000E0063\U000E0074|\U000E0077\U000E006C\U000E0073)\U000E007F",
            _ELEMENT + r"(?:\u200D" + _ELEMENT + "){0,3}",
        ]
    )
)
# A text-style symbol with nothing after it that says how to draw it: not the emoji selector, not the text selector (a person who typed U+FE0E asked for text, so it stays refused), and not a skin tone.
_UNQUALIFIED = re.compile("([" + _TEXT_STYLE + r"])(?![\uFE0F\uFE0E\U0001F3FB-\U0001F3FF])")


def is_unicode_emoji(text: str) -> bool:
    """Whether `text` is exactly one Unicode emoji that Discord takes as a reaction: a picture emoji, a text-style symbol with its emoji selector, a keycap, a flag, or pictures joined by zero-width joiners. A text-style symbol without its selector (a plain heart) is refused, so run what a person typed through `qualify_emoji` first. A joined chain of pictures is judged by its shape only, so a chain no keyboard offers still passes and Discord decides."""
    # Longer than the longest family or flag is something typed, not one emoji.
    if not text or len(text) > 16:
        return False
    letters = [ord(char) - _REGIONAL_A for char in text]
    if all(0 <= letter < 26 for letter in letters):
        # One regional indicator is a reaction of its own; two are a flag only when the pair is a region.
        return len(letters) == 1 or "".join(chr(letter + 65) for letter in letters) in _REGIONS
    return _UNICODE_EMOJI.fullmatch(text) is not None


def qualify_emoji(text: str) -> str:
    """`text` with the emoji selector (U+FE0F) added after every text-style symbol that has none, so a heart typed from a keyboard that doesn't add the selector becomes the emoji it was meant to be. Everything else is left alone, so what isn't an emoji stays refused by `is_unicode_emoji`."""
    return _UNQUALIFIED.sub(lambda match: match.group(1) + "\ufe0f", text)


def is_custom_emoji(text: str) -> bool:
    """Whether `text` is a custom emoji written the way Discord does, `<:name:id>` or `<a:name:id>`, whatever server it belongs to."""
    return CUSTOM_EMOJI.fullmatch(text) is not None


def is_emoji(text: str) -> bool:
    """Whether `text` is exactly one emoji of either kind, so Discord takes it as a reaction when WordCounter can use it."""
    return is_unicode_emoji(text) or is_custom_emoji(text)
