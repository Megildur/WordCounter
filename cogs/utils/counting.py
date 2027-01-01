"""What one message adds to the counts.

The live counter (`cogs/counter.py`) and `/analyze_chat` both get it from `rules.ServerRules.measure`, so a message counted live and one counted from history give the same numbers.
"""

from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MessageStats:
    """The counts one message adds.

    `words` is the number of whitespace-separated pieces, so a link or an emoji on its own is a word unless the server leaves it out. `attachments` is uploaded files plus stickers plus links in the text. `keywords` maps each keyword found to its hit count. `messages` is 1, or 0 when the server doesn't count messages or the message adds keyword hits only (a server's rules can count a keyword where nothing else is counted).
    """

    words: int
    attachments: int
    emojis: int
    keywords: dict[str, int]
    messages: int = 1


# A message that counts for nothing.
NOTHING = MessageStats(0, 0, 0, {}, messages=0)
