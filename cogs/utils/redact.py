"""Hides secrets in text that is logged or shown. An exception's text can hold one: aiohttp's timeouts and address errors quote the whole address they were for, and a Discord webhook's address is all that is needed to post to it."""

from __future__ import annotations
import logging
import re
from urllib.parse import quote
from cogs.utils import config

HIDDEN = "[hidden]"
# The settings that are secrets, by their names in config.py. They are read when text is redacted, so nothing here keeps a copy.
SECRET_SETTINGS = (
    "API_TOKEN",
    "MYSQL_PASSWORD",
    "DISCORD_CLIENT_SECRET",
    "SESSION_SECRET",
    "SESSION_SECRET_RAW",
    "SESSION_SECRET_PREVIOUS",
    "ORIGIN_SECRET",
    "WEBHOOK_URL",
)
# A setting shorter than this is left alone: hiding a password such as "a" would hide every "a" in the log.
SHORTEST_SECRET = 6
# Secrets known by where they stand, for the ones that aren't settings: the token in the address of a webhook or of an answer to an interaction, a value named like a sign-in, a sign-in header's value alone, and the password in an address. Each reads the text once, however long it is.
SECRET_SHAPES = (
    (re.compile(r"((?:webhooks|interactions)/\d++/)[\w.\-=]+"), rf"\1{HIDDEN}"),
    (
        re.compile(
            r"((?:authorization|access_token|refresh_token|client_secret)[\"']?\s*+[:=]\s*+[\"']?)(?:(?:Bot|Bearer|Basic)\s++)?[^\s\"',&}]+",
            re.IGNORECASE,
        ),
        rf"\1{HIDDEN}",
    ),
    (re.compile(r"\b(Bot|Bearer|Basic)\s++[\w.~+/\-]{20,}=*"), rf"\1 {HIDDEN}"),
    (re.compile(r"(://[^\s:/@]*+:)[^\s/@]++@"), rf"\1{HIDDEN}@"),
)


def redact_secrets(text: str) -> str:
    """Returns `text` with every secret in it replaced by "[hidden]": the settings' own, as they are, as an address writes them and as `repr` does, and whatever stands where one belongs (SECRET_SHAPES)."""
    forms = set()
    for name in SECRET_SETTINGS:
        secret = getattr(config, name)
        if len(secret) >= SHORTEST_SECRET:
            forms.update((secret, quote(secret, safe=""), quote(secret), repr(secret)[1:-1]))
    # The longest first, so a secret that begins with another one is hidden whole.
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, HIDDEN)
    for shape, hidden in SECRET_SHAPES:
        text = shape.sub(hidden, text)
    return text


class RedactingFormatter(logging.Formatter):
    """The formatter of every log WordCounter writes. It works on the finished line, so a traceback's text is covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))
