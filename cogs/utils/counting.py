"""What counts as a word, an attachment, an emoji and a keyword hit in one message.

Pure counting with no database access, shared by the live counter (`cogs/counter.py`) and `/analyze_chat`, so a message counted live and one counted from history give the same numbers.
"""

from __future__ import annotations
import re
from dataclasses import dataclass
from functools import lru_cache
from collections.abc import Iterable
import discord

from cogs.utils.emoji import count_emojis

LINK_PREFIXES = ("http://", "https://")


def count_links(text: str) -> int:
    return sum(1 for word in text.split() if word.strip("<>()\"'").lower().startswith(LINK_PREFIXES))


@lru_cache(maxsize=4096)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    # Every message is checked against every keyword, so each pattern is compiled once and kept in a cache of 4096 patterns. Edges that start/end on a word character require `\b`; edges that start/end on a symbol (such as `c++` or `:3`) require whitespace/string boundaries so symbols still match standalone tokens without matching inside words.
    lowered = keyword.lower()
    left = r"\b" if re.match(r"\w", lowered[0]) else r"(?<!\S)"
    right = r"\b" if re.match(r"\w", lowered[-1]) else r"(?!\S)"
    return re.compile(left + re.escape(lowered) + right)


def count_keywords(text: str, keywords: Iterable[str]) -> dict[str, int]:
    """Returns {keyword: hits} for each keyword that appears at least once, matched as a whole word without regard to case."""
    if not text:
        return {}
    lowered = text.lower()
    counts: dict[str, int] = {}
    for keyword in keywords:
        hits = len(_keyword_pattern(keyword).findall(lowered))
        if hits:
            counts[keyword] = hits
    return counts


@dataclass(frozen=True, slots=True)
class MessageStats:
    """The counts one message adds.

    `words` is the number of whitespace-separated pieces, so a link or an emoji on its own is a word. `attachments` is uploaded files plus stickers plus links in the text. `keywords` maps each keyword found to its hit count. `messages` is 1, or 0 when the message adds keyword hits only (a server's rules can count a keyword where nothing else is counted). This is the default measure; a server's own rules measure through `rules.ServerRules.measure`, which returns the same shape.
    """

    words: int
    attachments: int
    emojis: int
    keywords: dict[str, int]
    messages: int = 1

    @classmethod
    def measure(cls, content: str, file_count: int, keywords: Iterable[str]) -> MessageStats:
        """Measures raw text with the number of files and stickers given separately, for callers that have message data but no `discord.Message`."""
        content = content or ""
        return cls(
            words=len(content.split()),
            # Links count as attachments, the same as uploaded files and stickers.
            attachments=file_count + count_links(content),
            emojis=count_emojis(content),
            keywords=count_keywords(content, keywords),
        )

    @classmethod
    def of(cls, message: discord.Message, keywords: Iterable[str]) -> MessageStats:
        return cls.measure(message.content, len(message.attachments) + len(message.stickers), keywords)


# A message that counts for nothing.
NOTHING = MessageStats(0, 0, 0, {}, messages=0)
