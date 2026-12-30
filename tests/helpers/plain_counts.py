"""The plainest way to count a message: words between spaces, links as attachments, and each keyword as a whole word in any case.

A server with no settings of its own counts ordinary messages this way, so the checks hold the counting rules (cogs/utils/rules.py) up against it. It is written out on its own, and shares only the emoji table with the bot, so a fault in the rules can't hide in both.
"""

import re

from cogs.utils.counting import MessageStats
from cogs.utils.emoji import count_emojis

LINK_PREFIXES = ("http://", "https://")


def hits(keyword, text):
    """How often the keyword is in the text. An edge that is a letter or digit ends at the word's edge, and one that is a symbol (such as in `c++` or `:3`) at a space."""
    left = r"\b" if keyword[0].isalnum() else r"(?<!\S)"
    right = r"\b" if keyword[-1].isalnum() else r"(?!\S)"
    return len(re.findall(left + re.escape(keyword.lower()) + right, text.lower()))


def measure(text, files, keywords):
    """What a message with this text and this many files and stickers adds."""
    words = text.split()
    links = sum(word.strip("<>()\"'").lower().startswith(LINK_PREFIXES) for word in words)
    found = {keyword: hits(keyword, text) for keyword in keywords}
    return MessageStats(
        words=len(words),
        attachments=files + links,
        emojis=count_emojis(text),
        keywords={keyword: count for keyword, count in found.items() if count},
    )
