"""Finds swears in message text for the swear jar.

A server's word list (the defaults in swear_words.py plus its changes in jar_words) is compiled into a SwearMatcher. Text is cleaned first (lowercase, no accents, lookalike letters and leetspeak mapped, links and mentions dropped), and spaced-out spellings are matched too, so sh!t and f.u.c.k are still caught. Nothing here uses Discord or the database: the swear jar cog, /analyze_chat and the settings pages call it.
"""

from __future__ import annotations
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import groupby
from typing import Any
from collections.abc import Iterable, Mapping, Sequence
from cogs.utils.swear_words import LANGUAGE_COLUMNS, LANGUAGES, SAFE_WORDS

# The most swears one message can add to the fines and to the swear counts. fine_for keeps the priciest ones.
MAX_FINED_PER_MESSAGE = 3
WORD_LIMIT = 40
# Cap distinct censored tokens (*-masked) evaluated per message so pathological messages stay bounded.
MAX_STAR_TOKENS = 40

LEET = {"@": "a", "4": "a", "$": "s", "5": "s", "1": "i", "!": "i", "|": "i", "3": "e", "0": "o", "7": "t"}
# Cyrillic lookalikes and special Latin letters that accent stripping doesn't break down, mapped to plain Latin ones so a word can't hide behind them.
CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
        "к": "k",
        "і": "i",
        "ј": "j",
        "ѕ": "s",
        "ԁ": "d",
        "ł": "l",
        "ß": "ss",
        "ø": "o",
        "æ": "ae",
        "đ": "d",
    }
)
INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
# Custom emoji, mentions, channel links, timestamps and URLs. They are removed before matching so a name inside one isn't fined.
NOISE = re.compile(r"<a?:\w+:\d+>|<[@#][!&]?\d+>|<t:\d+(?::\w)?>|https?://\S+")
SPOILER = "||"
EDGE = "\"'`()[]{}<>.,;:?!~|"
SEPARATOR = "[ ._-]"
CUSTOM_WORD = re.compile(r"[^\W\d_][\w' -]*\*?", re.UNICODE)

Override = tuple[str, int, bool]
# Where a match starts and ends in the cleaned text, and its tier.
Span = tuple[int, int, int]


@dataclass(frozen=True)
class Entry:
    """One word on the list.

    `key` is the word as typed, with its marker, and is what jar_words stores. `word` is the key without the marker, `kind` is exact, prefix, anywhere or spelling, and `letters` is what gets matched (folded with leetspeak normalized, except for spelling entries).
    """

    key: str
    word: str
    kind: str
    letters: str
    tier: int
    language: str = ""


def _visible(text: str) -> str:
    """The text without what isn't a word of it: mentions, emoji and links, and the marks around a spoiler, which can stand in the middle of a word."""
    text = NOISE.sub(" ", text)
    return text.replace(SPOILER, "") if text.count(SPOILER) > 1 else text


def fold(text: str) -> str:
    """Lowercases text, strips accents and zero-width characters, and maps letters from other fonts and lookalike letters to plain Latin ones. The capitals of Unicode's letter styles have no small form of their own, so they become plain letters before the text is lowercased."""
    text = unicodedata.normalize("NFKD", text.translate(INVISIBLE)).lower().translate(CONFUSABLES)
    return "".join(char for char in text if not unicodedata.combining(char))


def _spelling(text: str) -> str:
    """Lowercases text and maps letters from other fonts to plain ones, but keeps the accents, for the entries that match one exact spelling."""
    return unicodedata.normalize("NFKC", text.translate(INVISIBLE)).lower()


def _apply_leet(text: str) -> str:
    """Maps leetspeak characters in words that contain ASCII letters, keeping plain numbers untouched."""
    words = []
    for token in text.split():
        if any("a" <= char <= "z" for char in token):
            token = "".join(LEET.get(char, char) for char in token)
        words.append(token)
    return " ".join(words)


def normalize(text: str) -> str:
    """Cleans message text for matching and returns its words joined by single spaces.

    Mentions, custom emoji, timestamps, links and spoiler marks are dropped, text is folded and punctuation is trimmed from the edges of each word. Leetspeak is mapped to letters, but a * is left alone so that censored words like f*ck can be recognised in find.
    """
    words = []
    for token in fold(_visible(text)).split():
        token = token.strip(EDGE)
        if token:
            words.append(token)
    return _apply_leet(" ".join(words))


def parse_entry(raw: str, tier: int) -> Entry:
    """Reads one list entry into an Entry. The marker decides what it matches.

    - A leading ~ matches inside longer words.
    - A leading = matches that exact spelling, accents included.
    - A trailing * matches the word and anything that continues it.
    - A plain word matches itself, with an optional s or es.
    """
    key = raw.strip().lower()
    if key.startswith("~"):
        kind, word = "anywhere", key[1:]
    elif key.startswith("="):
        kind, word = "spelling", key[1:]
    elif key.endswith("*"):
        kind, word = "prefix", key[:-1]
    else:
        kind, word = "exact", key
    letters = _spelling(word) if kind == "spelling" else _apply_leet(fold(word))
    return Entry(key, word, kind, letters, tier)


def _plain(char: str) -> bool:
    """True for a-z and 0-9, the characters the lookarounds in SwearMatcher count as part of a word."""
    return "a" <= char <= "z" or "0" <= char <= "9"


def _core(letters: str) -> str:
    """The pattern for a word's letters, each one allowed to repeat ("fuuuck").

    Matching holds the interpreter, so a pattern that tries a long message over and over freezes the bot and the website, even from another thread. Three things keep the time in step with the message's length:
    - A run of the same letter, like the two o's in "poop", is one `o{2,}` and not `o+o+`.
    - A run takes every repeat and gives none back (`++`), because what follows a shorter run is the same letter again, which can't go on the match. Only a last letter outside a-z and 0-9 may give some back: the lookarounds don't count it as part of a word, so a match may end in the middle of its run.
    - A first letter outside a-z and 0-9 isn't tried again from the middle of its run, where the lookarounds would allow a start.
    """
    runs = [(char, len(list(run))) for char, run in groupby(letters)]
    parts = []
    if letters and not _plain(letters[0]):
        first = re.escape(letters[0])
        parts.append(rf"(?<![^a-z0-9]{first})(?<!\A{first})")
    for index, (char, size) in enumerate(runs):
        unit = r"\s" if char == " " else re.escape(char)
        keep = "+" if index < len(runs) - 1 or _plain(char) else ""
        parts.append((f"{unit}+" if size == 1 else f"{unit}{{{size},}}") + keep)
    return "".join(parts)


def entry_pattern(entry: Entry) -> str:
    if entry.kind == "spelling":
        return re.escape(entry.letters)
    core = _core(entry.letters)
    if entry.kind == "exact":
        main = core + "(?:e?s)?"
    elif entry.kind == "prefix":
        main = core + "[a-z]*+"
    else:
        # The word is all letters (no default ~ entry has anything else), so a match is always a whole run of a-z. Checking first where that run ends, and trying the word only where its first letter starts, reads a long run once instead of once for every way to split it.
        main = rf"(?=[a-z]++(?![a-z0-9]))[a-z]*?(?<!{entry.letters[0]}){core}[a-z]*+"
    # Single words of three or more letters also match when spaced out, like f u c k or f.u.c.k.
    if " " not in entry.letters and len(entry.letters) >= 3:
        main = f"(?:{main}|{SEPARATOR.join(re.escape(char) for char in entry.letters)})"
    return main


def _same(part: str, letters: str) -> bool:
    """Returns True if `part` fits `letters` one for one, with * standing for any letter. The first character must be real, and so must at least two characters in all."""
    return (
        len(part) == len(letters)
        and part[0] != "*"
        and sum(char != "*" for char in part) >= 2
        and all(a == "*" or a == b for a, b in zip(part, letters))
    )


def _wild_match(token: str, entry: Entry) -> int:
    """Matches a censored token such as f*ck against an entry the same way the entry's kind would match plain text. Returns how many of the token's characters the entry's word stands for, or 0 if it doesn't fit."""
    size = len(entry.letters)
    if entry.kind == "exact":
        fits = any(
            token.endswith(suffix) and _same(token[: len(token) - len(suffix)], entry.letters)
            for suffix in ("", "s", "es")
        )
        return len(token) if fits else 0
    if entry.kind == "prefix":
        fits = len(token) >= size and _same(token[:size], entry.letters)
    else:
        fits = any(_same(token[start : start + size], entry.letters) for start in range(len(token) - size + 1))
    return size if fits else 0


def _harmless(token: str) -> bool:
    """True for a censored token that a harmless word fits, with its stars left out or standing for its letters."""
    return token.replace("*", "") in SAFE_WORDS or any(_same(token, word) for word in SAFE_WORDS)


def _without_overlaps(spans: Iterable[Span]) -> list[Span]:
    """Returns the (start, end, tier) matches that count, in order. A match that overlaps the last kept one doesn't count again and only raises its tier if it is higher, so a word caught by two patterns is counted once."""
    chosen: list[Span] = []
    for start, end, tier in sorted(spans, key=lambda span: (span[0], -span[2])):
        if chosen and start < chosen[-1][1]:
            if tier > chosen[-1][2]:
                chosen[-1] = (chosen[-1][0], max(end, chosen[-1][1]), tier)
            continue
        chosen.append((start, end, tier))
    return chosen


class SwearMatcher:
    """The compiled word list for one server.

    `find` returns one tier per swear in a text. It doesn't apply the cap of MAX_FINED_PER_MESSAGE, which fine_for does. Build it with matcher_for, which caches.
    """

    def __init__(self, entries: Sequence[Entry]) -> None:
        self.entries = tuple(entries)
        normal: dict[int, list[str]] = defaultdict(list)
        spelled: dict[int, list[str]] = defaultdict(list)
        for entry in self.entries:
            (spelled if entry.kind == "spelling" else normal)[entry.tier].append(entry_pattern(entry))
        # One regex per tier. The lookarounds stop a match from starting or ending inside a longer word.
        self.patterns = {
            tier: re.compile(rf"(?<![a-z0-9])(?:{'|'.join(parts)})(?![a-z0-9])") for tier, parts in normal.items()
        }
        # Spelling entries depend on accents, so they are matched on the raw text instead and get their own patterns.
        self.spelled = {tier: re.compile(rf"(?<!\w)(?:{'|'.join(parts)})(?!\w)") for tier, parts in spelled.items()}
        # The entries a censored token like f*ck can match: single words that aren't spelling entries.
        self.starrable = tuple(entry for entry in self.entries if entry.kind != "spelling" and " " not in entry.letters)

    def find(self, text: str) -> list[int]:
        if not text:
            return []
        normalized = normalize(text)
        # Every pattern hit except exact SAFE_WORDS, harmless words that only contain or start with a listed word.
        spans = [
            (match.start(), match.end(), tier)
            for tier, pattern in self.patterns.items()
            for match in pattern.finditer(normalized)
            if match.group(0) not in SAFE_WORDS
        ]
        hits = self._with_censored(normalized, _without_overlaps(spans))
        tiers = [tier for _, _, tier in hits]
        if self.spelled:
            # A word the patterns found already isn't counted again for its spelling, which only raises its tier if it is higher.
            found: dict[str, list[int]] = defaultdict(list)
            for index, (start, end, _) in enumerate(hits):
                found[normalized[start:end]].append(index)
            raw = _spelling(_visible(text))
            for tier, pattern in self.spelled.items():
                for match in pattern.finditer(raw):
                    if same := found.get(_apply_leet(fold(match.group()))):
                        index = same.pop()
                        tiers[index] = max(tier, tiers[index])
                    else:
                        tiers.append(tier)
        return tiers

    def _with_censored(self, normalized: str, hits: list[Span]) -> list[Span]:
        """Returns the matches with the censored words like f*ck added, which are checked one by one because the patterns don't treat a * as a letter. A word the patterns found a swear in already (fuck*ing) isn't counted again and only gets the higher tier, and a harmless one (piss*rro) doesn't count at all. Each different word is looked up once, and only the first MAX_STAR_TOKENS of them, so a message full of stars is still read quickly."""
        if "*" not in normalized:
            return hits
        kept: list[Span] = []
        waiting = 0
        star_cache: dict[str, int | None] = {}
        for word in re.finditer(r"\S+", normalized):
            token = word.group().strip("*")
            if "*" not in token or not token.replace("*", "").isalpha():
                continue
            while waiting < len(hits) and hits[waiting][1] <= word.start():
                kept.append(hits[waiting])
                waiting += 1
            inside = []
            while waiting < len(hits) and hits[waiting][0] < word.end():
                inside.append(hits[waiting])
                waiting += 1
            if _harmless(token):
                continue
            if token not in star_cache and len(star_cache) < MAX_STAR_TOKENS:
                star_cache[token] = self._star_tier(token)
            tier = star_cache.get(token)
            if tier is not None:
                start, end, plain_tier = inside[0] if inside else (word.start(), word.end(), tier)
                inside[:1] = [(start, end, max(tier, plain_tier))]
            kept.extend(inside)
        return kept + hits[waiting:]

    def _star_tier(self, token: str) -> int | None:
        """The tier of the word that fits the most of a censored token, so da**y is darky and not a word that only begins like damn. If several fit it equally well, the mildest one counts."""
        matches = [(-fits, entry.tier) for entry in self.starrable if (fits := _wild_match(token, entry))]
        return min(matches)[1] if matches else None


def fine_for(tiers: Iterable[int], prices: Mapping[int, int]) -> tuple[int, int]:
    """Returns (how many swears are fined, their total price in units) for the tiers found in one message.

    Only the MAX_FINED_PER_MESSAGE priciest swears count. `prices` maps each tier to its price in units.
    """
    counted = sorted((prices[tier] for tier in tiers), reverse=True)[:MAX_FINED_PER_MESSAGE]
    return len(counted), sum(counted)


DEFAULT_ENTRIES: tuple[Entry, ...] = tuple(
    replace(parse_entry(raw, tier), language=code)
    for code, (_, words) in LANGUAGES.items()
    for tier, raws in words.items()
    for raw in raws
)
DEFAULT_KEYS = {entry.key for entry in DEFAULT_ENTRIES}
DEFAULT_LANGUAGE = {entry.key: entry.language for entry in DEFAULT_ENTRIES}
ALL_LANGUAGES: tuple[str, ...] = tuple(LANGUAGES)


def languages_for(settings: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(code for code, column in LANGUAGE_COLUMNS.items() if settings.get(column))


def build_entries(overrides: Iterable[Override], languages: Iterable[str] = ALL_LANGUAGES) -> list[Entry]:
    """Returns the entries a server's matcher is built from.

    `overrides` are the server's jar_words rows as (key, tier, removed). A removed row hides a default word. Any other row moves a default word to another tier, or adds a word of the server's own. Default words of languages that are turned off are left out.
    """
    allowed = set(languages)
    removed = {key for key, _, gone in overrides if gone}
    tiers = {key: tier for key, tier, gone in overrides if not gone}
    entries = [
        replace(entry, tier=tiers.pop(entry.key, entry.tier))
        for entry in DEFAULT_ENTRIES
        if entry.key not in removed and entry.language in allowed
    ]
    own = (parse_entry(key, tier) for key, tier in tiers.items() if key not in DEFAULT_LANGUAGE)
    # A word saved before `custom_key` refused the ones that fold to nothing would match the gaps between words.
    entries.extend(entry for entry in own if entry.letters.strip())
    return entries


@lru_cache(maxsize=64)
def matcher_for(overrides: tuple[Override, ...], languages: tuple[str, ...] = ALL_LANGUAGES) -> SwearMatcher:
    """Returns the matcher for a word list, built once and kept for the 64 most recently used lists. `overrides` is a tuple so it can be a cache key."""
    return SwearMatcher(build_entries(overrides, languages))


def default_keys_for(word: str) -> list[str]:
    """Returns the keys of the default entries that spell the same as `word`, ignoring accents, leetspeak and the ~ = * markers. Empty if it isn't a default word."""
    folded = _apply_leet(fold(word.strip().lstrip("~=").rstrip("*")))
    return [entry.key for entry in DEFAULT_ENTRIES if _apply_leet(fold(entry.word)) == folded]


def custom_key(word: str) -> str | None:
    """Returns a server's own word cleaned up as a list key, or None if it is empty, longer than WORD_LIMIT, has characters a word can't have, or has only letters that fold to nothing (a lone accent, say), which leaves nothing to match."""
    cleaned = " ".join(word.strip().lower().split())
    if not cleaned or len(cleaned) > WORD_LIMIT or not CUSTOM_WORD.fullmatch(cleaned):
        return None
    if not parse_entry(cleaned, 0).letters.strip():
        return None
    return cleaned
