"""Settings read from the environment (a .env file is loaded on import) and the constants shared by the bot and the website."""

from __future__ import annotations
import hashlib
import logging
import math
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# The folder main.py is in.
ROOT = Path(__file__).resolve().parents[2]


def _env(key: str, default: str = "") -> str:
    """Reads a variable trimmed, and falls back to the default when it is missing or blank."""
    return os.getenv(key, "").strip() or default


def _parse_port(raw: str, default: int) -> int:
    """A port number, for the website and MySQL: `default` when it is unset or not a plain number from 1 to 65535. The length is checked first, because int() refuses thousands of digits. Botzilla's Runtime.parse_port does the same."""
    raw = raw.strip()
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 5):
        return default
    return int(raw) if 1 <= int(raw) <= 65535 else default


def _parse_ids(raw: str) -> list[int]:
    """The server IDs in a comma-separated list. An entry that isn't a plain number of up to 20 digits, the longest a Discord ID can be, is skipped. Botzilla's AllowedGuilds.ids does the same."""
    parts = (part.strip() for part in raw.split(","))
    return [int(part) for part in parts if part.isascii() and part.isdigit() and len(part) <= 20]


API_TOKEN = _env("API_TOKEN")
SUPPORT_URL = _env("BOT_SERVER", "https://discord.gg/prUsgFHvRS")
# Where people can write for help, next to the support server. Discord link buttons can't open a mail program, so views show it as text.
SUPPORT_EMAIL = _env("SUPPORT_EMAIL", "support@wordcounter.dev")
WEBHOOK_URL = _env("BOT_WEBHOOK_URL")
# The servers where the owner commands exist, from a comma-separated list. Parts that aren't server IDs are ignored.
ALLOWED_GUILD_IDS: list[int] = _parse_ids(_env("ALLOWED_GUILDS"))

SITE_URL = _env("BASE_URL", "https://wordcounter.dev").rstrip("/")
# Turns on limiting the website's requests by visitor address, and says where the address is: `cloudflare` reads CF-Connecting-IP on connections from Cloudflare's ranges or with a verified enforcing X-Origin-Secret (for NATted origins), and limits nothing by address on any other connection, whose address may be a proxy's; a custom header name trusts that header only from TRUSTED_PROXY_CIDRS; `peer` uses the public connecting address directly. Unset, nothing is limited by address.
CLIENT_IP_HEADER = _env("CLIENT_IP_HEADER")
TRUSTED_PROXY_CIDRS = _env("TRUSTED_PROXY_CIDRS")
WEB_HOST = _env("WEB_HOST", "0.0.0.0")
WEB_PORT = _parse_port(_env("WEB_PORT"), _parse_port(_env("SERVER_PORT"), 8080))
MYSQL_HOST = _env("MYSQL_HOST")
MYSQL_PORT = _parse_port(_env("MYSQL_PORT"), 3306)
MYSQL_USER = _env("MYSQL_USER")
# The password is read as it is, without trimming.
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DB = _env("MYSQL_DB", "wordcounter")


def _parse_pool_max(raw: str) -> int:
    """Clamps MYSQL_POOL_MAX to 1..15, falling back to 4 when unset or not a plain integer. Botzilla's Runtime.parse_pool_max does the same."""
    try:
        return min(15, max(1, int(raw)))
    except ValueError:
        return 4


# The most MySQL connections open at once, so that many database blocks can run side by side: 4 if it isn't set, and never below 1 or above 15. The default is one below the 5 connections the host allows a database user, which leaves one for a look at the database by hand; the host refuses a connection past its limit with error 1203.
MYSQL_POOL_MAX = _parse_pool_max(_env("MYSQL_POOL_MAX"))
# TLS for the MySQL connections: disabled (the default), required, verify_ca or verify_identity (runtime.build_ssl_context), with MYSQL_SSL_CA the CA file the last two check the server's certificate against (the system's CAs when it is empty).
MYSQL_SSL_MODE = _env("MYSQL_SSL_MODE", "disabled").lower()
MYSQL_SSL_CA = _env("MYSQL_SSL_CA")


def _parse_flush_seconds(raw: str) -> float:
    """Reads ACTIVITY_FLUSH_SECONDS: a negative number counts as 0, and anything that isn't a finite number (`inf`, `nan`, text) falls back to 2."""
    try:
        seconds = float(raw)
    except ValueError:
        return 2.0
    return max(0.0, seconds) if math.isfinite(seconds) else 2.0


# How long, in seconds, a message's counts wait in memory so they can be written together with others'. 0 writes every message at once.
ACTIVITY_FLUSH_SECONDS = _parse_flush_seconds(_env("ACTIVITY_FLUSH_SECONDS", "2"))
# A secret that a Cloudflare request-header rule adds to every request as `X-Origin-Secret`, so the website can tell the requests that came through the owner's Cloudflare from anyone who reaches the server's address directly. Empty turns the check off. When ORIGIN_SECRET is set, ORIGIN_SECRET_MODE defaults to `enforce` (requests without the secret get a bare 403); set `ORIGIN_SECRET_MODE=log` explicitly while testing a new rule.
ORIGIN_SECRET = _env("ORIGIN_SECRET")
ORIGIN_SECRET_MODE = "log" if _env("ORIGIN_SECRET_MODE").lower() == "log" else "enforce"
DISCORD_CLIENT_SECRET = _env("DISCORD_CLIENT_SECRET")
# Signs login cookies, CSRF tokens and OAuth states via isolated HMAC subkeys (at least 32 random characters). SESSION_SECRET_PREVIOUS allows zero-downtime key rotation. Without SESSION_SECRET it falls back to a hash of API_TOKEN with a startup warning.
SESSION_SECRET_RAW = _env("SESSION_SECRET")
SESSION_SECRET_PREVIOUS = _env("SESSION_SECRET_PREVIOUS")
SESSION_SECRET = SESSION_SECRET_RAW or (
    hashlib.sha256(f"wordcounter-session:{API_TOKEN}".encode()).hexdigest() if API_TOKEN else ""
)

DEFAULT_CLIENT_ID = 1551875701748277299
INVITE_PERMISSIONS = 277295131712
PRIVACY_URL = f"{SITE_URL}/privacy"
TERMS_URL = f"{SITE_URL}/terms"
SOURCE_URL = "https://github.com/Megildur/WordCounter"
BOTZILLA_URL = "https://bot-zilla.app"
DEVELOPER_ID = 1535886540847325305
DEVELOPER_INVITE_URL = _env("DEVELOPER_INVITE_URL", "https://discord.gg/2X4fUapJ")
LOG_RETENTION_DAYS = 90


def daily_log_handler(filename: str) -> logging.Handler:
    """A log file that rotates at midnight and keeps LOG_RETENTION_DAYS files in total (today's plus the rotated ones). A name without a folder is kept beside main.py, not in the folder the bot was started from, so every start writes to and rotates the same files. The file is made with its first line, and a character UTF-8 can't hold (half of an emoji) becomes a question mark instead of losing the line."""
    return TimedRotatingFileHandler(
        ROOT / filename,
        when="midnight",
        backupCount=LOG_RETENTION_DAYS - 1,
        encoding="utf-8",
        errors="replace",
        delay=True,
    )


def invite_url(client_id: int | None = None) -> str:
    """The bot's invite link with the permissions it needs. Uses DEFAULT_CLIENT_ID when no ID is passed."""
    return f"https://discord.com/oauth2/authorize?client_id={client_id or DEFAULT_CLIENT_ID}&permissions={INVITE_PERMISSIONS}&scope=bot+applications.commands&integration_type=0"


def guild_invite_url(guild_id: int, client_id: int | None = None) -> str:
    """The invite link with one server already picked and locked. Discord only honours guild_id when the link asks for the bot scope, which is why it is built on `invite_url` and not on a custom link."""
    return f"{invite_url(client_id)}&guild_id={int(guild_id)}&disable_guild_select=true"
