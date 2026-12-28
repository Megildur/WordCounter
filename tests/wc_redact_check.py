"""Checks cogs/utils/redact.py: no secret from the settings, no webhook or interaction token and no sign-in header reaches a log line, an outage line or an error card, whatever text an error came with, and ordinary text is left alone.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_redact_check.py
"""

import ast
import logging
import os
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402

from cogs.utils import config, redact, resilience  # noqa: E402

FAILS = []

WEBHOOK_TOKEN = "Zq3-made_up.webhookToken0123456789"
WEBHOOK = f"https://discord.com/api/webhooks/123456789012345678/{WEBHOOK_TOKEN}"
SECRETS = {
    "API_TOKEN": "made-up-bot-token.0123456789",
    "MYSQL_PASSWORD": "pa ss/w'ord\\1",
    "DISCORD_CLIENT_SECRET": "made-up-client-secret",
    "SESSION_SECRET": "made-up-session-secret",
    "SESSION_SECRET_RAW": "made-up-session-secret",
    "SESSION_SECRET_PREVIOUS": "made-up-session-secret-before",
    "ORIGIN_SECRET": "made-up-origin-secret",
    "WEBHOOK_URL": WEBHOOK,
}


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def settings():
    """The settings' own secrets are read from .env, so every check brings its own."""
    with mock.patch.multiple(config, **SECRETS):
        for name, secret in SECRETS.items():
            text = redact.redact_secrets(f"it said {secret} and went on")
            check(secret not in text and text.endswith(" and went on"), f"{name} is hidden wherever it is quoted")
        password = SECRETS["MYSQL_PASSWORD"]
        check("made-up" not in redact.redact_secrets("made-up-session-secret-before"), "the longer secret goes first")
        check("w%27ord" not in redact.redact_secrets("pa%20ss%2Fw%27ord%5C1"), "so is one written for an address")
        check("ord" not in redact.redact_secrets(repr({"key": password}))[8:], "so is one shown with its escapes")
    with mock.patch.multiple(config, **dict.fromkeys(SECRETS, "")):
        check(redact.redact_secrets("a line") == "a line", "a setting left empty hides nothing")
    with mock.patch.multiple(config, **dict.fromkeys(SECRETS, "a")):
        check(redact.redact_secrets("a line") == "a line", "nor does one too short to be a secret")


def shapes():
    with mock.patch.multiple(config, **dict.fromkeys(SECRETS, "")):
        for text, secret, kept in (
            (f"Connection timeout to host {WEBHOOK}?wait=true", WEBHOOK_TOKEN, "webhooks/123456789012345678/"),
            ("POST /interactions/99/aW50ZXJhY3Rpb24-token_x/callback", "aW50ZXJhY3Rpb24", "/callback"),
            ("headers={'Authorization': 'Bot abc.def.ghi'}", "abc.def.ghi", "Authorization"),
            ("authorization: Bearer abcdef", "abcdef", "authorization"),
            ("sent Bearer abcdefghijklmnopqrstuvwxyz now", "abcdefghijklmnop", " now"),
            ("mysql://bot:hunter2@db.example:3306/x", "hunter2", "@db.example:3306/x"),
            ('{"access_token": "abc123", "scope": "identify"}', "abc123", "identify"),
            ("grant?client_secret=abc123&code=1", "abc123", "&code=1"),
        ):
            shown = redact.redact_secrets(text)
            check(secret not in shown and kept in shown, f"hidden with the rest kept: {shown}")
        for text in (
            "Bot is missing permissions",
            "Error [ab12cd] in Command 'stats' by someone (1) in 'A server' (2), #general (3)",
            "https://wordcounter.dev:8080/dashboard/1?tab=words",
            "Synced 24 commands globally",
        ):
            check(redact.redact_secrets(text) == text, f"left as it is: {text}")
        started = time.perf_counter()
        for piece in ("webhooks/1", "authorization ", "Bearer ", "://a:", "Bot aaaaaaaa", "authorization", " "):
            redact.redact_secrets(piece * 20_000)
        took = time.perf_counter() - started
        check(took < 2, f"long texts are read once ({took:.2f} s)")


def lines():
    error = aiohttp.ConnectionTimeoutError(f"Connection timeout to host {WEBHOOK}")
    check(resilience.is_transient_error(error), "a webhook that times out counts as an outage")
    check(WEBHOOK_TOKEN not in resilience.describe(error), "and the outage's line doesn't hold its address")
    long = aiohttp.ConnectionTimeoutError("x" * 95 + WEBHOOK)
    check(WEBHOOK_TOKEN[:4] not in resilience.describe(long), "nor does one cut in the middle of it")
    formatter = redact.RedactingFormatter("%(message)s")
    try:
        raise error
    except aiohttp.ClientError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "Posting to %s failed", (WEBHOOK,), sys.exc_info())
    text = formatter.format(record)
    check("Traceback" in text and "Posting to" in text, "a log line keeps its message and its traceback")
    check(WEBHOOK_TOKEN not in text, "with the address's token hidden in both")


def every_log_file():
    root = Path.cwd()
    plain = []
    for path in [*root.glob("*.py"), *root.glob("cogs/**/*.py"), *root.glob("web/**/*.py")]:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in ("logging.Formatter", "Formatter"):
                plain.append(f"{path.relative_to(root)}:{node.lineno}")
    check(not plain, f"every log is written through RedactingFormatter {plain}")


settings()
shapes()
lines()
every_log_file()
print()
print(f"{len(FAILS)} failed" if FAILS else "All checks passed.")
sys.exit(1 if FAILS else 0)
