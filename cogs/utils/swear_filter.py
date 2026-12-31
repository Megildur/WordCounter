"""Finds swears in message text for the swear jar.

A server's word list (the defaults in swear_words.py plus its changes in jar_words) is compiled into a SwearMatcher. Text is cleaned first (lowercase, no accents, lookalike letters and leetspeak mapped, links and mentions dropped), and spaced-out spellings are matched too, so sh!t and f.u.c.k are still caught. Nothing here uses Discord or the database: the swear jar cog, /analyze_chat and the settings pages call it.
"""

from __future__ import annotations
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import groupby, islice
from typing import Any
from collections.abc import Iterable, Mapping, Sequence
from cogs.utils.swear_words import LANGUAGE_COLUMNS, LANGUAGES, SAFE_PHRASES, SAFE_WORDS, SPELLING_ONLY

# The most swears one message can add to the fines and to the swear counts. fine_for keeps the priciest ones.
MAX_FINED_PER_MESSAGE = 3
WORD_LIMIT = 40
# The most different censored words (with a * in them) looked up in one message, so one full of them is still read quickly. It is more than fit in a message of 2,000 characters.
MAX_STAR_TOKENS = 500
# What `_star_tier` gives a censored word that stands for a harmless one. No tier has this number.
HARMLESS = 0
# The longest censored token that is looked up. A word on the list is at most WORD_LIMIT letters, and an ending may follow it.
STAR_TOKEN_LIMIT = WORD_LIMIT + 10
# The harmless words by their first letter and length, which a censored token shares with the word it stands for.
SAFE_BY_START: dict[tuple[str, int], list[str]] = defaultdict(list)
for _word in SAFE_WORDS:
    SAFE_BY_START[_word[0], len(_word)].append(_word)

LEET = str.maketrans(
    {"@": "a", "4": "a", "$": "s", "5": "s", "1": "i", "!": "i", "|": "i", "3": "e", "0": "o", "7": "t"}
)
_LATIN_LETTER = re.compile("[a-z]")
# Leetspeak that is a word without a letter or a digit in it, like @$$. Numbers stay numbers.
_ALL_LEET = re.compile(r"(?=.*@)(?=.*\$)[@$!|]+")
# Special Latin letters and letter styles that NFKD doesn't break down, mapped to plain ones so a word can't hide behind them: small capitals, and white letters in black circles and squares.
SPECIAL = {
    **str.maketrans({"ł": "l", "ß": "ss", "ø": "o", "æ": "ae", "đ": "d", "ı": "i", "ɡ": "g", "ɑ": "a"}),
    **str.maketrans("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ", "abcdefghijklmnoprstuvwyz"),
    **{start + n: chr(ord("a") + n) for start in (0x1F150, 0x1F170) for n in range(26)},
}
# Cyrillic and Greek letters that look like Latin ones. They count as those only next to Latin letters or on their own (`_latin`), because words written in Cyrillic alone mean something else: ракі is Ukrainian for crayfish.
CYRILLIC = str.maketrans("аеорсухкіјѕԁһӏ", "aeopcyxkijsdhi")
LOOKALIKES = CYRILLIC | str.maketrans("αβγεηικμνορτυχω", "abyenikuvoptuxw")
# Characters nobody sees, or that only change how the letter before them is drawn: the format characters and enclosing marks of Unicode (its categories Cf and Me), and the variation selectors, joiners and Hangul fillers, which are in other ones. Some draw nothing, so a word with one inside looks as it always does.
_UNSEEN = "\u00ad\u034f\u0488-\u0489\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u115f-\u1160\u180b-\u180f\u1abe\u200b-\u200f\u202a-\u202e\u2060-\u206f\u20dd-\u20e0\u20e2-\u20e4\u3164\ua670-\ua672\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb\U000e0001\U000e0020-\U000e007f\U000e0100-\U000e01ef"
INVISIBLE = re.compile(f"[{_UNSEEN}]+")
# Custom emoji, mentions, channel links, timestamps, slash commands and URLs. They are removed before matching so a name inside one isn't fined.
NOISE = re.compile(r"<a?:\w+:\d+>|<[@#][!&]?\d+>|<t:\d+(?::\w)?>|</[^<>:\n]{1,110}:\d+>|https?://\S+", re.IGNORECASE)
# The Markdown that hides, strikes through, underlines or sets text in code, which Discord also draws when it stands in the middle of a word. Stars are read in `_with_censored`, because they censor words too.
MARKDOWN = ("||", "~~", "__", "`")
_ITALIC = re.compile(r"(?<!\w)_([^\W_]+)_(?=[^\W_])")
EDGE = "\"'`()[]{}<>.,;:?!~|"
# Scripts that are written without spaces, or with endings joined to the word: Thai, Lao, Burmese, Khmer, Korean, Japanese and Chinese. A word in them is found anywhere in a sentence, so their letters don't count as part of the word next to them.
_JOINED = r"\u0e00-\u0eff\u1000-\u109f\u1100-\u11ff\u1780-\u17ff\u3040-\u30ff\u3130-\u318f\u3400-\u9fff\uac00-\ud7ff\uf900-\ufaff\U00020000-\U0003ffff"
# A character that is part of a word, one that isn't, and a letter that can continue one.
_WORD = rf"[^\W_{_JOINED}]"
_NO_WORD = rf"[\W_{_JOINED}]"
_LETTER = rf"[^\W\d_{_JOINED}]"
# Letters that stand alone with a few of these marks between them, like f.u.c.k.
_SPACED_OUT = re.compile(rf"(?<!{_WORD})[^\W_](?:[ .,/_-]{{1,3}}[^\W_](?!{_WORD}))++")
_PIECE = re.compile(r"[^\W_]|[ .,/_-]+")
_SINGLE_GAPS = (" ", ".", "_", "-")
# Words with a ! or a | between them, which may also be the i of one word.
_EXCLAIMED = re.compile(r"[^\W_]++(?:[!|]++[^\W_]++)++")
_STARS = re.compile(r"\*+")
_WORD_CHAR = re.compile(_WORD)
# A run of letters, digits and stars.
_RUN = re.compile(r"(?:[^\W_]|\*)++")
_STRETCHED = re.compile(r"(.)\1{2,}")
_PHRASES = re.compile(
    rf"(?<!{_WORD})(?:{'|'.join(phrase.replace(' ', r'[\s-]+') for phrase in SAFE_PHRASES)})(?!{_WORD})"
)
# A word that is made of Japanese syllables only, like ashita or aishiteru, and isn't just the swear with an ending.
_JAPANESE = re.compile(
    r"(?!shi+t+([aeiou])\1*s?\Z)(?!.*shi+t+i)(?:[aeiou]|n(?![aeiouy])|([kstp])(?=\2)|(?:[kgsztdnhbpmrywfj]y?|sh|ch|ts)[aeiou])++"
)
# A server's own word: it starts with a letter and ends with a letter or digit, and a * may follow that.
CUSTOM_WORD = re.compile(r"[^\W\d_](?:[\w' -]*[^\W_])?\*?")
# The marker in front of a server's own word that is also a key of a default list, which `own_key` adds.
OWN = "+"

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
    """The text without what isn't a word of it: mentions, emoji and links, and the marks of a spoiler or other Markdown, which can stand in the middle of a word."""
    if "<" in text or "://" in text:
        text = NOISE.sub(" ", text)
    for mark in MARKDOWN:
        if text.count(mark) > 1:
            text = text.replace(mark, "")
    return _ITALIC.sub(r"\1", text) if "_" in text else text


def _latin(run: re.Match[str]) -> str:
    letters = run.group()
    if len(letters.strip("*")) == 1 or any("a" <= char <= "z" for char in letters):
        return letters.translate(LOOKALIKES)
    return letters


def fold(text: str) -> str:
    """Lowercases text, strips accents and characters nobody sees, and maps letters from other fonts and lookalike letters to plain Latin ones. The capitals of Unicode's letter styles have no small form of their own, so they become plain letters before the text is lowercased."""
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFKD", INVISIBLE.sub("", text)).lower().translate(SPECIAL)
    return _RUN.sub(_latin, "".join(char for char in text if not unicodedata.combining(char)))


def _spelling(text: str) -> str:
    """Lowercases text and maps letters from other fonts to plain ones, but keeps the accents, for the entries that match one exact spelling."""
    return unicodedata.normalize("NFKC", INVISIBLE.sub("", text)).lower()


def _apply_leet(text: str) -> str:
    """Maps leetspeak characters in words that contain ASCII letters or are all signs like @$$, keeping plain numbers untouched."""
    return " ".join(
        token.translate(LEET) if _LATIN_LETTER.search(token) or _ALL_LEET.fullmatch(token) else token
        for token in text.split()
    )


def normalize(text: str) -> str:
    """Cleans message text for matching and returns its words joined by a space, or by two where there was punctuation between them.

    Mentions, custom emoji, timestamps, links and spoiler marks are dropped, text is folded and punctuation is trimmed from the edges of each word. Leetspeak is mapped to letters, but a * is left alone so that censored words like f*ck can be recognised in find.
    """
    parts: list[str] = []
    apart = False
    for token in fold(_visible(text)).split():
        # Most words are plain letters, with nothing to trim or map.
        if token.isalpha():
            if parts:
                parts.append("  " if apart else " ")
            parts.append(token)
            apart = False
            continue
        rest = token.lstrip(EDGE)
        word = rest.rstrip(EDGE)
        if word and parts:
            parts.append("  " if apart or len(rest) < len(token) else " ")
        if word:
            parts.append(_apply_leet(word))
        apart = len(word) < len(rest) or not word
    return "".join(parts)


def parse_entry(raw: str, tier: int) -> Entry:
    """Reads one list entry into an Entry. The marker decides what it matches.

    - A leading ~ matches inside longer words.
    - A leading = matches that exact spelling, accents included.
    - A trailing * matches the word and anything that continues it. After a space it would match every word with those first letters, so there it says nothing.
    - A plain word matches itself, with an optional s or es. The SPELLING_ONLY words match as if they had a =.
    - A leading + only tells a server's own word from a default one with the same key (`own_key`).
    """
    key = raw.strip().lower()
    word = key.removeprefix(OWN)
    if word.startswith("~"):
        kind, word = "anywhere", word[1:]
    elif word.startswith("=") or word in SPELLING_ONLY:
        kind, word = "spelling", word.removeprefix("=")
    elif word.endswith("*") and not word.endswith(" *"):
        kind, word = "prefix", word[:-1]
    else:
        kind, word = "exact", word.removesuffix(" *")
    letters = _spelling(word) if kind == "spelling" else _apply_leet(fold(word)).strip(EDGE)
    return Entry(key, word, kind, letters, tier)


def _plain(char: str) -> bool:
    """True for the characters the lookarounds in SwearMatcher count as part of a word: letters and digits, but not the letters of scripts written without spaces."""
    return _WORD_CHAR.match(char) is not None


def _core(letters: str) -> tuple[str, str]:
    """The pattern for a word's letters, each one allowed to repeat ("fuuuck"), as its first letter and the rest.

    Matching holds the interpreter, so a pattern that tries a long message over and over freezes the bot and the website, even from another thread. Three things keep the time in step with the message's length:
    - A run of the same letter, like the two o's in "poop", is one `o{2,}` and not `o+o+`.
    - A run takes every repeat and gives none back (`++`), because what follows a shorter run is the same letter again, which can't go on the match. Only a last character that `_plain` doesn't count as part of a word may give some back, because a match may end in the middle of its run.
    - A first character like that isn't tried again from the middle of its run, where the lookarounds would allow a start.
    """
    runs = [(char, len(list(run))) for char, run in groupby(letters)]
    first = re.escape(letters[0])
    parts = [] if _plain(letters[0]) else [rf"(?<!{_NO_WORD}{first}{first})(?<!\A{first}{first})"]
    for index, (char, size) in enumerate(runs):
        unit = r"\s" if char == " " else re.escape(char)
        keep = "+" if index < len(runs) - 1 or _plain(char) else ""
        # The first letter itself is read before this pattern starts.
        least = size if index else size - 1
        parts.append(f"{unit}{{{least},}}" + keep)
    return first, "".join(parts)


def _any_of(entries: Iterable[Entry], start: str = "") -> str:
    """The pattern for any of the words, grouped by their first letter, so most words of a message are passed over after one look at how they begin. `start` is a check to make right after the first letter, with {first} standing for it."""
    groups: dict[str, dict[str, None]] = defaultdict(dict)
    for entry in entries:
        first, rest = _core(entry.letters)
        groups[first][rest] = None
    return "|".join(f"{first}{start.replace('{first}', first)}(?:{'|'.join(rests)})" for first, rests in groups.items())


def _word_pattern(entries: Sequence[Entry]) -> re.Pattern[str]:
    """One pattern for all the words of a tier but the spelling entries. The lookarounds stop a match from starting or ending inside a longer word."""
    kinds: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        kinds[entry.kind].append(entry)
    parts = []
    if exact := kinds["exact"]:
        parts.append(f"(?:{_any_of(exact)})(?:e?s)?")
    if prefix := kinds["prefix"]:
        parts.append(f"(?:{_any_of(prefix)}){_LETTER}*+")
    if anywhere := kinds["anywhere"]:
        # These words are all letters (no default ~ entry has anything else, and no form saves one), so a match is always a whole run of letters. Checking first where that run ends, and trying a word only where its first letter starts, reads a long run once instead of once for every way to split it.
        inside = _any_of(anywhere, "(?<!{first}{first})")
        parts.append(rf"(?={_LETTER}++(?!{_WORD})){_LETTER}*?(?:{inside}){_LETTER}*+")
    return re.compile(rf"(?<!{_WORD})(?:{'|'.join(parts)})(?!{_WORD})")


def _spaced_pattern(entries: Iterable[Entry]) -> re.Pattern[str] | None:
    """One pattern for all the words of a tier that also count spaced out, like f u c k or f.u.c.k: single words of three or more letters. It reads what `_spaced_out` returns. The letters of a long one may repeat (f u u c k), and a run of them is only read from its start."""
    groups: dict[str, dict[str, None]] = defaultdict(dict)
    for entry in entries:
        letters = entry.letters
        if len(letters) == 3 and letters.isalnum():
            groups[letters[0]][letters[1:]] = None
        elif len(letters) > 3 and letters.isalnum():
            first, *runs = ((char, len(list(run))) for char, run in groupby(letters))
            rest = [(first[0], first[1] - 1), *runs]
            start = rf"(?<!{first[0]}{first[0]})(?<!{first[0]},{first[0]}),?"
            groups[first[0]][start + "".join(f"(?:{char},?){{{size},}}+" for char, size in rest)] = None
    if not groups:
        return None
    return re.compile("|".join(f"{first}(?:{'|'.join(rests)})" for first, rests in groups.items()))


def _spaced_out(normalized: str) -> Iterable[tuple[str, list[int]]]:
    """Yields each run of single letters with something between them, as the letters alone and where each one stands. A comma among them is a gap of more than one space, point, - or _, which only words of four or more letters may have: "F, A, G" is a list. Punctuation after a letter leaves two spaces (`normalize`)."""
    for run in _SPACED_OUT.finditer(normalized):
        pieces = [
            (match.group(), run.start() + match.start())
            for match in _PIECE.finditer(run.group())
            if match.group() not in _SINGLE_GAPS
        ]
        yield "".join(piece if piece.isalnum() else "," for piece, _ in pieces), [at for _, at in pieces]


def _readings(entry: Entry) -> list[Entry]:
    """The entry, and for a word with Cyrillic letters that look like Latin ones also the entry as `fold` reads it with one Latin letter in it (xуй for хуй)."""
    mapped = entry.letters.translate(CYRILLIC)
    return [entry] if mapped == entry.letters else [entry, replace(entry, letters=mapped)]


def _same(part: str, letters: str) -> bool:
    """Returns True if `part` fits `letters` one for one, with * standing for any letter. The first character must be real, and so must at least two characters in all."""
    if len(part) != len(letters) or part[0] != letters[0] or len(part) - part.count("*") < 2:
        return False
    for char, letter in zip(part, letters, strict=True):
        if char != letter and char != "*":
            return False
    return True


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
        normal: dict[int, list[Entry]] = defaultdict(list)
        spelled: dict[int, list[str]] = defaultdict(list)
        readings = [reading for entry in self.entries if entry.kind != "spelling" for reading in _readings(entry)]
        for entry in readings:
            normal[entry.tier].append(entry)
        for entry in self.entries:
            if entry.kind == "spelling":
                spelled[entry.tier].append(re.escape(entry.letters))
        self.patterns = {tier: _word_pattern(entries) for tier, entries in normal.items()}
        self.spaced = {tier: pattern for tier, entries in normal.items() if (pattern := _spaced_pattern(entries))}
        # Spelling entries depend on accents, so they are matched on the raw text instead and get their own patterns.
        self.spelled = {
            tier: re.compile(rf"(?<!{_WORD})(?:{'|'.join(parts)})(?!{_WORD})") for tier, parts in spelled.items()
        }
        # The entries a censored token like f*ck can match, by their first letter: single words that aren't spelling entries. A ~ word may begin anywhere in the token.
        self.starrable: dict[str, list[Entry]] = defaultdict(list)
        self.starrable_inside = [entry for entry in readings if entry.kind == "anywhere"]
        for entry in readings:
            if entry.kind != "anywhere" and " " not in entry.letters:
                self.starrable[entry.letters[0]].append(entry)
        # The server's own words, which count even where they are harmless words otherwise.
        own = [entry for entry in readings if not entry.language]
        self.own_words = frozenset(entry.letters + end for entry in own for end in ("", "s", "es"))
        self.own_beginnings = tuple(entry.letters for entry in own if entry.kind == "prefix")

    def _harmless(self, word: str) -> bool:
        """True for a word that a pattern hits but that means no harm, unless the server put it on its own list."""
        return (
            word in SAFE_WORDS
            or _STRETCHED.sub(r"\1\1", word) in SAFE_WORDS
            or ("shit" in word and _JAPANESE.fullmatch(word) is not None)
        ) and not self._own(word)

    def _own(self, word: str) -> bool:
        return word in self.own_words or word.startswith(self.own_beginnings)

    def _outside_phrases(self, normalized: str, hits: list[Span]) -> list[Span]:
        """Returns the matches that aren't part of a harmless phrase like "spick and span"."""
        if not hits:
            return hits
        phrases = [match for match in _PHRASES.finditer(normalized) if not self._own(" ".join(match.group().split()))]
        kept = []
        at = 0
        for hit in hits:
            while at < len(phrases) and phrases[at].end() <= hit[0]:
                at += 1
            if at == len(phrases) or hit[0] < phrases[at].start():
                kept.append(hit)
        return kept

    def spans(self, normalized: str) -> list[Span]:
        """Every place in the cleaned text that fits a word on the list, by tier. Places of different tiers, or of a word and its spaced-out form, may overlap."""
        found = [
            (match.start(), match.end(), tier)
            for tier, pattern in self.patterns.items()
            for match in pattern.finditer(normalized)
        ]
        for letters, places in _spaced_out(normalized):
            found += [
                # The gap after the last letter isn't part of the word.
                (places[match.start()], places[match.end() - 1 - match.group().endswith(",")] + 1, tier)
                for tier, pattern in self.spaced.items()
                for match in pattern.finditer(letters)
            ]
        return found

    def find(self, text: str) -> list[int]:
        tiers = self._read(text)
        if "!" in text or "|" in text:
            # In sh!t the ! is an i, but in no!ass it stands between two words, which are read apart when they are no swear together.
            for words in islice(_EXCLAIMED.findall(_visible(text)), MAX_STAR_TOKENS):
                if not self._read(words):
                    tiers += self._read(words.replace("!", " ").replace("|", " "))
        return tiers

    def _read(self, text: str) -> list[int]:
        """The tier of each swear in the text, with every ! and | in a word read as an i."""
        if not text:
            return []
        normalized = normalize(text)
        spans = [span for span in self.spans(normalized) if not self._harmless(normalized[span[0] : span[1]])]
        hits = self._with_censored(normalized, self._outside_phrases(normalized, _without_overlaps(spans)))
        tiers = [tier for _, _, tier in hits]
        # A spelling entry has a letter with an accent in it.
        if self.spelled and not text.isascii():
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
        """Returns the matches with the censored words like f*ck added, which are checked one by one because the patterns don't treat a * as a letter. A word the patterns found a swear in already (fuck*ing) isn't counted again and only gets the higher tier, and a harmless one (piss*rro) doesn't count at all. Each different word is looked up once, only the first MAX_STAR_TOKENS of them, and none longer than STAR_TOKEN_LIMIT, so a message full of stars is still read quickly."""
        if "*" not in normalized:
            return hits
        kept: list[Span] = []
        waiting = 0
        star_cache: dict[tuple[str, bool], int | None] = {}
        for word in re.finditer(r"\S+", normalized):
            token = word.group().strip("*")
            if "*" not in token or len(token) > STAR_TOKEN_LIMIT or not token.replace("*", "").isalpha():
                continue
            while waiting < len(hits) and hits[waiting][1] <= word.start():
                kept.append(hits[waiting])
                waiting += 1
            inside = []
            while waiting < len(hits) and hits[waiting][0] < word.end():
                inside.append(hits[waiting])
                waiting += 1
            # Stars in two places may be Markdown: **f**uck.
            key = token, len(_STARS.findall(word.group())) > 1
            if key not in star_cache and len(star_cache) < MAX_STAR_TOKENS:
                star_cache[key] = self._star_tier(*key)
            tier = star_cache.get(key)
            if tier == HARMLESS:
                continue
            if tier is not None:
                start, end, plain_tier = inside[0] if inside else (word.start(), word.end(), tier)
                inside[:1] = [(start, end, max(tier, plain_tier))]
            kept.extend(inside)
        return kept + hits[waiting:]

    def _star_tier(self, token: str, markdown: bool) -> int | None:
        """The tier of the word that fits the most of a censored token, so da**y is darky and not a word that only begins like damn. If several fit it equally well, the mildest one counts. Returns HARMLESS when a harmless word fits it, with the stars left out or standing for its letters. With `markdown`, the word that is left without the stars comes first."""
        letters = token.replace("*", "")
        if self._harmless(letters) or any(
            _same(token, word) and not self._own(word) for word in SAFE_BY_START.get((token[0], len(token)), ())
        ):
            return HARMLESS
        if markdown and (tiers := [tier for tier, pattern in self.patterns.items() if pattern.match(letters)]):
            return max(tiers)
        entries = (*self.starrable.get(token[0], ()), *self.starrable_inside)
        matches = [(-fits, entry.tier) for entry in entries if (fits := _wild_match(token, entry))]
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


@lru_cache(maxsize=256)
def matcher_for(overrides: tuple[Override, ...], languages: tuple[str, ...] = ALL_LANGUAGES) -> SwearMatcher:
    """Returns the matcher for a word list, built once and kept for the 256 most recently used lists, at about a third of a megabyte each. Servers that changed nothing share one. `overrides` is a tuple so it can be a cache key."""
    return SwearMatcher(build_entries(overrides, languages))


def default_keys_for(word: str, languages: Iterable[str] = ALL_LANGUAGES) -> list[str]:
    """Returns the keys of the default entries of `languages` that spell the same as `word`, ignoring accents, leetspeak and the ~ = * markers. An entry that matches one exact spelling only counts for that spelling. Empty if it isn't a default word."""
    bare = word.strip().lstrip("~=*").rstrip("*")
    exact, folded = _spelling(bare), _apply_leet(fold(bare))
    allowed = set(languages)
    return [
        entry.key
        for entry in DEFAULT_ENTRIES
        if entry.language in allowed and entry.letters == (exact if entry.kind == "spelling" else folded)
    ]


def custom_key(word: str) -> str | None:
    """Returns a server's own word cleaned up as a list key, or None if it is empty, longer than WORD_LIMIT, has characters a word can't have, or has only letters that fold to nothing (a lone accent, say), which leaves nothing to match."""
    cleaned = " ".join(unicodedata.normalize("NFC", word).lower().split())
    if not cleaned or len(cleaned) > WORD_LIMIT or not CUSTOM_WORD.fullmatch(cleaned):
        return None
    if not parse_entry(cleaned, 0).letters.strip():
        return None
    return cleaned


def own_key(key: str) -> str:
    """The key jar_words stores for a server's own word. One that is a default word too, of a language the server has off, gets a + in front, or its row would change the default word instead."""
    return OWN + key if key in DEFAULT_KEYS else key
