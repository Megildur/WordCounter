"""Settings read from the environment (a .env file is loaded on import) and the constants shared by the bot and the website."""

from __future__ import annotations
import contextlib
import hashlib
import logging
import math
import os
import re
import time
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


def full_address(raw: str) -> str:
    """A domain or URL with its scheme in front, https when it names none. The scheme is always in small letters, because whether the site is on https is told from how its address starts. Botzilla's Links.full_address does the same."""
    scheme, separator, rest = raw.partition("://")
    return f"{scheme.lower()}://{rest}" if separator and scheme.lower() in ("http", "https") else f"https://{raw}"


def site_url() -> str:
    """The website's public address from BASE_URL, without a slash at the end."""
    return full_address(_env("BASE_URL", "https://wordcounter.dev")).rstrip("/")


SITE_URL = site_url()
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


def signing_secret(chosen: str, token: str, site: str) -> str:
    """What login cookies, CSRF tokens and OAuth states are signed with: SESSION_SECRET when it is set. Without it a website on https has none, so logins are closed there, and a local http copy uses a hash of the bot token. Botzilla's oauth.get_secret_key does the same."""
    if chosen:
        return chosen
    if site.startswith("https://") or not token:
        return ""
    return hashlib.sha256(f"wordcounter-session:{token}".encode()).hexdigest()


# At least 32 random characters. SESSION_SECRET_PREVIOUS is the old value while a new one is brought in, so nobody is signed out by the change.
SESSION_SECRET_RAW = _env("SESSION_SECRET")
SESSION_SECRET_PREVIOUS = _env("SESSION_SECRET_PREVIOUS")
SESSION_SECRET = signing_secret(SESSION_SECRET_RAW, API_TOKEN, SITE_URL)

DEFAULT_CLIENT_ID = 1551875701748277299
INVITE_PERMISSIONS = 277295131712
PRIVACY_URL = f"{SITE_URL}/privacy"
TERMS_URL = f"{SITE_URL}/terms"
SOURCE_URL = "https://github.com/Megildur/WordCounter"
BOTZILLA_URL = "https://bot-zilla.app"
DEVELOPER_ID = 1535886540847325305
DEVELOPER_INVITE_URL = _env("DEVELOPER_INVITE_URL", "https://discord.gg/2X4fUapJ")
# The Privacy Policy (section 03) promises log files are deleted after this many days.
LOG_RETENTION_DAYS = 90


class RetentionFileHandler(TimedRotatingFileHandler):
    """Starts a new log file at midnight and deletes the old ones by age, at each start and each midnight. TimedRotatingFileHandler's backupCount counts files, not days, so while the bot is off for a week it would keep logs longer than the Privacy Policy allows. Botzilla's LogRetention.py has the same handler."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, when="midnight", backupCount=0, encoding="utf-8", errors="replace", delay=True)
        self.prune()

    def doRollover(self) -> None:
        super().doRollover()
        self.prune()

    def prune(self) -> None:
        """Deletes this log's dated files that were last written to more than LOG_RETENTION_DAYS days ago, and nothing else."""
        cutoff = time.time() - LOG_RETENTION_DAYS * 86_400
        log_file = Path(self.baseFilename)
        dated = re.compile(re.escape(log_file.name) + r"\.\d{4}-\d{2}-\d{2}", re.ASCII)
        # A file or folder that can't be read or deleted now doesn't stop the bot; the next midnight tries again.
        with contextlib.suppress(OSError):
            for path in list(log_file.parent.iterdir()):
                with contextlib.suppress(OSError):
                    if dated.fullmatch(path.name) and path.stat().st_mtime < cutoff:
                        path.unlink()


def daily_log_handler(filename: str) -> logging.Handler:
    """A log file that starts anew at midnight and is deleted once it is LOG_RETENTION_DAYS days old. A name without a folder is kept beside main.py, not in the folder the bot was started from, so every start writes to and deletes the same files. The file is made with its first line, and a character UTF-8 can't hold (half of an emoji) becomes a question mark instead of losing the line."""
    return RetentionFileHandler(ROOT / filename)


def invite_url(client_id: int | None = None) -> str:
    """The bot's invite link with the permissions it needs. Uses DEFAULT_CLIENT_ID when no ID is passed."""
    return f"https://discord.com/oauth2/authorize?client_id={client_id or DEFAULT_CLIENT_ID}&permissions={INVITE_PERMISSIONS}&scope=bot+applications.commands&integration_type=0"


def guild_invite_url(guild_id: int, client_id: int | None = None) -> str:
    """The invite link with one server already picked and locked. Discord only honours guild_id when the link asks for the bot scope, which is why it is built on `invite_url` and not on a custom link."""
    return f"{invite_url(client_id)}&guild_id={int(guild_id)}&disable_guild_select=true"
