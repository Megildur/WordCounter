"""Discord login and sessions for the dashboard.

The session is a signed cookie holding the Discord user's id, name and avatar and a random session id, checked with an HMAC keyed by SESSION_SECRET. A hash of the session id is also saved in the `web_sessions` table (cogs/utils/web_sessions.py), and the cookie only counts while that row exists, so a login can be ended from the server. The login is Discord OAuth with the `identify` and `guilds` scopes, so the site learns who someone is and which servers they are in. The server list is read once at login, cut down to the servers the person owns or manages, and kept only in memory for the dashboard's "Add WordCounter" list (`WebSessionQueries.remember_web_servers`). It never decides who may open or change a server: that is checked live against the bot's own view of the member.
"""

from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import posixpath
import re
import secrets
import time
from typing import Any
from collections.abc import Collection, Mapping
from urllib.parse import unquote, unquote_plus, urlencode
import aiohttp
from cogs.utils.config import (
    DISCORD_CLIENT_SECRET,
    SESSION_SECRET,
    SESSION_SECRET_PREVIOUS,
    SESSION_SECRET_RAW,
    SITE_URL,
)
from cogs.utils.http import get_session, json_answer

log = logging.getLogger("web.auth")

# On https the cookies carry the __Host- prefix, which makes the browser refuse to take them from, or give them to, anything but this exact host: no other subdomain can plant or overwrite them. The prefix needs the Secure flag, so a local http copy keeps the plain names.
SECURE = SITE_URL.startswith("https://")
_PREFIX = "__Host-" if SECURE else ""
SESSION_COOKIE = f"{_PREFIX}wordcounter_session"
STATE_COOKIE = f"{_PREFIX}wordcounter_login"
SESSION_MAX_AGE = 86400 * 30
STATE_MAX_AGE = 600
STATE_CLOCK_SKEW = 30
# A PKCE code_verifier as RFC 7636 (section 4.1) allows it. ASCII only, because Discord hashes its bytes and so does pkce_challenge.
PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
MIN_SECRET_LENGTH = 32
API = "https://discord.com/api/v10"
REDIRECT_URI = f"{SITE_URL}/callback"
LOGIN_SCOPE = "identify guilds"
# The part of it the website can't do without: a login Discord granted less than this is refused.
NEEDED_SCOPES = {"identify", "guilds"}
# The biggest answers read from Discord during a login. A person can be in 200 servers, so their list gets more room than a token or a profile.
MAX_ANSWER_BYTES = 256 * 1024
MAX_SERVERS_BYTES = 4 * 1024 * 1024
# How long each of a login's calls waits for Discord, as in Botzilla's oauth.py.
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=8)
# A name goes into the login cookie, and browsers drop a cookie over 4 KB. Discord's own limit is 32.
MAX_NAME_LENGTH = 64
# What Discord answers to prompt=none when the person has never authorized the app, or isn't logged in to Discord.
CONSENT_ERRORS = ("consent_required", "interaction_required", "login_required")
# Who Discord says it is in the `iss` it adds to its answer (RFC 9207), as its /.well-known/oauth-authorization-server names it.
DISCORD_ISSUER = "https://discord.com"
# The longest address a login returns to. It goes to Discord inside the state, where every character can take three, and an address that is too long is refused there.
NEXT_LIMIT = 512
# Pages a login never returns to: the login's own, which would start it over or end it, and the two that lead to another site.
NO_RETURN = ("/login", "/callback", "/logout", "/invite", "/support")
# Discord's permission bits for Manage Server and Administrator.
MANAGE_GUILD = 0x20
ADMINISTRATOR = 0x8
# An icon hash is lowercase letters and digits, with an a_ in front when the icon moves. It goes into a URL, so anything else is left out.
ICON_HASH = re.compile(r"[a-z0-9_]{1,64}")

User = dict[str, Any]


def set_cookie(response: Any, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, httponly=True, samesite="Lax", secure=SECURE, path="/")


def drop_cookie(response: Any, name: str) -> None:
    # The same flags as when it was set: a browser ignores the deletion of a __Host- cookie that lacks Secure or Path=/.
    response.del_cookie(name, path="/", secure=SECURE, httponly=True, samesite="Lax")


def secret_keys() -> tuple[str, ...]:
    """(primary,) or (primary, previous) signing secrets, the second accepted while a new one is brought in. Empty when there is none to sign with, which closes logins."""
    if not SESSION_SECRET:
        return ()
    if SESSION_SECRET_PREVIOUS and not _same(SESSION_SECRET_PREVIOUS, SESSION_SECRET):
        return (SESSION_SECRET, SESSION_SECRET_PREVIOUS)
    return (SESSION_SECRET,)


def client_secret_status() -> str | None:
    """Startup warning when DISCORD_CLIENT_SECRET is unset. Visitors are only told that login isn't set up."""
    return None if DISCORD_CLIENT_SECRET else "DISCORD_CLIENT_SECRET isn't set: logging in with Discord is turned off."


def secret_status() -> str | None:
    """Startup warning when SESSION_SECRET is unset or shorter than MIN_SECRET_LENGTH characters."""
    if not SESSION_SECRET_RAW:
        if SECURE:
            return f"SESSION_SECRET isn't set: website logins are closed on https until a dedicated secret of at least {MIN_SECRET_LENGTH} random characters is set."
        return f"SESSION_SECRET isn't set: falling back to a hash of API_TOKEN on http. Set a dedicated SESSION_SECRET of at least {MIN_SECRET_LENGTH} random characters."
    if len(SESSION_SECRET_RAW) < MIN_SECRET_LENGTH:
        return f"SESSION_SECRET is only {len(SESSION_SECRET_RAW)} characters long; use at least {MIN_SECRET_LENGTH} random characters."
    return None


def _same(first: str, second: str) -> bool:
    """Compares two strings in constant time. They are compared as bytes, because compare_digest raises TypeError for a str with non-ASCII characters, and a cookie or form field can hold any text, even a lone surrogate."""
    return hmac.compare_digest(first.encode("utf-8", "surrogatepass"), second.encode("utf-8", "surrogatepass"))


def _subkey(secret: str, purpose: str) -> bytes:
    """Derives an isolated HMAC subkey for `purpose` ('session-key', 'csrf-key', 'oauth-state-key') from `secret`."""
    return hmac.new(secret.encode("utf-8"), purpose.encode("ascii"), hashlib.sha256).digest()


def _sign(value: str, purpose: str = "session-key", secret: str | None = None) -> str:
    master = SESSION_SECRET if secret is None else secret
    if not master:
        raise RuntimeError("SESSION_SECRET must be set to sign login cookies")
    # surrogatepass, because aiohttp turns a byte that isn't valid UTF-8 into a lone surrogate, which a strict encode refuses.
    return hmac.new(_subkey(master, purpose), value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def _verify_any(value: str, signature: str, purpose: str, *, hex_len: int | None = None) -> bool:
    for master in secret_keys():
        expected = _sign(value, purpose=purpose, secret=master)
        if hex_len is not None:
            expected = expected[:hex_len]
        if _same(signature, expected):
            return True
    return False


def new_session_id() -> str:
    return secrets.token_urlsafe(32)


def session_hash(session_id: str) -> str:
    """What the table stores instead of the session id, so a copy of the table can't be used to sign in."""
    return hashlib.sha256(session_id.encode("utf-8", "surrogatepass")).hexdigest()


def sign_session(user: User, session_id: str) -> str:
    """Returns the cookie value "payload.signature": the user, the session id and a timestamp as base64 JSON, signed with the session subkey. It is signed, not encrypted, so the browser can read the contents but can't change them."""
    payload = base64.urlsafe_b64encode(
        json.dumps({**user, "sid": session_id, "ts": int(time.time())}).encode()
    ).decode()
    return f"{payload}.{_sign(payload, purpose='session-key')}"


def _whole(value: Any, limit: int) -> int | None:
    """Returns `value` as an int from 0 up to `limit` - 1, when it is an int or a string of ASCII digits, otherwise None. A bool, a float (which can be infinity or not a number), a minus sign or digits like the Arabic ones are all refused, because Discord sends none of them and int() on some of them raises."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit()) or len(value) > 20:
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 <= value < limit:
        return None
    return value


def _signed_contents(token: str | None) -> User | None:
    """The contents of a cookie this website signed (primary or previous rotation key) for a user with a session id, whatever its age; None for anything else."""
    if not token or "." not in token or not secret_keys():
        return None
    payload, signature = token.rsplit(".", 1)
    # compare_digest takes the same time wherever the strings differ, so the signature can't be found out a piece at a time.
    if not _verify_any(payload, signature, "session-key"):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
    except ValueError:
        return None
    if not isinstance(data, dict) or not _whole(data.get("id"), 2**63):
        return None
    session_id = data.get("sid")
    if not isinstance(session_id, str) or not 16 <= len(session_id) <= 64:
        return None
    return data


def read_session(token: str | None) -> User | None:
    """Returns the user from a session cookie whose signature matches (primary or previous rotation key), which is under SESSION_MAX_AGE (30 days) old and has a session id. A missing cookie, a wrong signature, bad contents, an old one or one from before sessions were kept in the table gives None. This only reads the cookie: `check_session` also asks whether the session still exists."""
    data = _signed_contents(token)
    if data is None:
        return None
    ts = data.get("ts", 0)
    if not isinstance(ts, (int, float)) or time.time() - ts > SESSION_MAX_AGE:
        return None
    return data


async def check_session(db: Any, token: str | None) -> tuple[User | None, bool, bool]:
    """Returns (the user, whether the session is known to be over, whether it couldn't be checked). The user is the one in a session cookie that is valid and whose session still exists, or None. A session that has ended gives (None, True, False), so the browser's cookie can be cleared, and so does a cookie that no longer counts (past SESSION_MAX_AGE, or not signed by this website with a key it still accepts); a signed one also has its session row ended, so it can't linger in the table. A valid cookie whose session the database can't be asked about gives (None, False, True): nobody is let in on a guess, nobody's cookie is thrown away over a blip, and the page can say the database is down instead of sending a signed-in person to log in again. Without a cookie, or while no signing key is set (when no cookie can be read), the database isn't asked and nothing is cleared."""
    user = read_session(token)
    if user is None:
        if not token or not secret_keys():
            return None, False, False
        stale = _signed_contents(token)
        if stale is not None:
            try:
                await db.revoke_web_session(session_hash(stale["sid"]))
            except Exception:
                log.warning("Couldn't end an old login session", exc_info=True)
        return None, True, False
    try:
        owner = await db.web_session_user(session_hash(user["sid"]))
    except Exception:
        log.warning("Couldn't check a login session", exc_info=True)
        return None, False, True
    if owner == int(user["id"]):
        return user, False, False
    return None, True, False


def csrf_token(user: User) -> str:
    """The form token for a signed-in user: an HMAC of their id and session id using the isolated CSRF subkey, so each login has its own and nothing is stored."""
    return _sign(f"csrf:{user['id']}:{user['sid']}", purpose="csrf-key")


def check_csrf(user: User, token: str | None) -> bool:
    return isinstance(token, str) and bool(token) and _verify_any(f"csrf:{user['id']}:{user['sid']}", token, "csrf-key")


def safe_next(path: str | None, default: str = "/dashboard") -> str:
    """`path` when a login may return to it, otherwise `default`. Only a page of this site in plain ASCII, so ?next= can't be used as an open redirect: `//` and a backslash are refused because browsers read them as another site, and so is a tab, line break or any other space or control character, because browsers drop those from a URL, which turns `/<tab>/host` into `//host`. The pages in NO_RETURN and anything over NEXT_LIMIT are refused too."""
    if not path or len(path) > NEXT_LIMIT or not path.isascii():
        return default
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return default
    if any(char.isspace() or not char.isprintable() for char in path):
        return default
    # Read as the page it opens: a browser works out "/x/../login", and the server decodes "/%6cogin".
    page = posixpath.normpath(unquote(re.split("[?#]", path, maxsplit=1)[0]))
    return default if page in NO_RETURN else path


def after_login(next_url: str) -> str:
    """Where a finished login sends the browser: `next_url` with msg=login_success as its only `msg`, so a link to /login can't choose the notice someone sees once they are signed in. The rest of the address stays as it was written."""
    address, mark, fragment = next_url.partition("#")
    page, _, query = address.partition("?")
    kept = [part for part in query.split("&") if part and unquote_plus(part.partition("=")[0]) != "msg"]
    return f"{page}?{'&'.join([*kept, 'msg=login_success'])}{mark}{fragment}"


def pkce_challenge(verifier: str) -> str:
    """Computes the RFC 7636 S256 PKCE code_challenge for `verifier`."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def state_verifier(cookie_value: str | None) -> str | None:
    """The PKCE code_verifier kept beside the nonce in STATE_COOKIE, or None when it isn't one RFC 7636 allows."""
    verifier = (cookie_value or "").partition(".")[2]
    return verifier if PKCE_VERIFIER.fullmatch(verifier) else None


def _state_contents(nonce: str, issued: int, retry: str, verifier: str, next_url: str) -> str:
    """What a state's signature covers. The verifier goes in as its challenge, so one login's cookie can't be completed with another's verifier, and nothing the state shows gives the verifier away."""
    return f"{nonce}:{issued}:{retry}:{pkce_challenge(verifier)}:{next_url}"


def new_state(next_url: str, *, retry: bool = False, now: float | None = None) -> tuple[str, str]:
    """Returns (the STATE_COOKIE value 'nonce.verifier', the signed state 'nonce.issued.retry.mac:next_url'). `retry` marks the one more try, with the consent screen, that a login gets; it is signed, so a browser can't take a second. The Botzilla website uses the same format."""
    clean_next = safe_next(next_url)
    nonce = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(32)
    issued = int(time.time() if now is None else now)
    used = "1" if retry else "0"
    mac = _sign(_state_contents(nonce, issued, used, verifier, clean_next), purpose="oauth-state-key")[:32]
    return f"{nonce}.{verifier}", f"{nonce}.{issued}.{used}.{mac}:{clean_next}"


def check_state(
    state: str | None, cookie_value: str | None, *, now: float | None = None
) -> tuple[str, str, bool] | None:
    """(the safe return path, the PKCE code_verifier, whether the consent retry is used) when `state` was signed here for this cookie's nonce and verifier within the last STATE_MAX_AGE seconds; otherwise None."""
    verifier = state_verifier(cookie_value)
    if not state or not cookie_value or verifier is None or ":" not in state or not secret_keys():
        return None
    header, next_url = state.split(":", 1)
    parts = header.split(".")
    if len(parts) != 4:
        return None
    sent_nonce, issued_raw, retry, sent_mac = parts
    cookie_nonce = cookie_value.split(".", 1)[0]
    if not sent_nonce or not cookie_nonce or not _same(sent_nonce, cookie_nonce) or retry not in ("0", "1"):
        return None
    issued = _whole(issued_raw, 2**63)
    if issued is None:
        return None
    current = time.time() if now is None else now
    age = current - issued
    if age < -STATE_CLOCK_SKEW or age > STATE_MAX_AGE:
        return None
    contents = _state_contents(sent_nonce, issued, retry, verifier, next_url)
    if not _verify_any(contents, sent_mac, "oauth-state-key", hex_len=32):
        return None
    return safe_next(next_url), verifier, retry == "1"


def validate_callback_query(query: Mapping[str, str]) -> str | None:
    """What is wrong with the parameters /callback was sent, in words that repeat none of them, or None when they can be read. No name may come twice (RFC 6749, section 3.1), and an `iss` has to be Discord's exactly (RFC 9207), so an answer another sign-in service gave can't be passed off as Discord's. One with no `iss` is let through."""
    if len(set(query)) != len(query):
        return "a parameter sent twice"
    if query.get("iss", DISCORD_ISSUER) != DISCORD_ISSUER:
        return "an iss that isn't Discord's"
    return None


def login_url(client_id: int, state: str, prompt: str = "none", code_challenge: str | None = None) -> str:
    # The default value asks Discord to skip its consent screen when it can. If Discord answers with one of CONSENT_ERRORS, the callback sends the person back once, with "consent" and a new state.
    query = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": LOGIN_SCOPE,
        "prompt": prompt,
        "state": state,
    }
    if code_challenge:
        query["code_challenge"] = code_challenge
        query["code_challenge_method"] = "S256"
    return f"https://discord.com/oauth2/authorize?{urlencode(query)}"


def avatar_url(raw: dict[str, Any]) -> str:
    user_id = _whole(raw.get("id"), 2**63)
    avatar = raw.get("avatar")
    if user_id and isinstance(avatar, str) and ICON_HASH.fullmatch(avatar):
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.{'gif' if avatar.startswith('a_') else 'png'}?size=128"
    # No custom avatar: Discord's default pictures are numbered 0 to 5, picked from the id.
    idx = (user_id >> 22) % 6 if user_id else 0
    return f"https://cdn.discordapp.com/embed/avatars/{idx}.png"


def managed_servers(raw: Any) -> list[dict[str, Any]] | None:
    """Cuts Discord's /users/@me/guilds answer down to the servers the person owns or has Manage Server or Administrator in, as [{id, name, icon_url}] sorted by name, or None when the answer isn't a list at all (which means "not loaded", not "manages nothing"). An entry that isn't shaped as expected is skipped, because the answer is only read, never trusted: the id has to be a positive 63-bit number as the database needs, the permissions a non-negative 64-bit one, and the icon hash is checked before it goes into a URL."""
    if not isinstance(raw, list):
        return None
    servers = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        guild_id = _whole(entry.get("id"), 2**63)
        # Discord sends permissions as a string of digits. A missing value counts as none, and a value that is there but isn't a whole number skips the entry.
        permissions = 0 if entry.get("permissions") in (None, "") else _whole(entry.get("permissions"), 2**64)
        if not guild_id or permissions is None:
            continue
        if not (entry.get("owner") is True or permissions & (MANAGE_GUILD | ADMINISTRATOR)):
            continue
        icon = entry.get("icon")
        icon_url = (
            f"https://cdn.discordapp.com/icons/{guild_id}/{icon}.png?size=128"
            if isinstance(icon, str) and ICON_HASH.fullmatch(icon)
            else None
        )
        servers.append(
            {
                "id": guild_id,
                "name": _clean_name(entry.get("name"), 100) or "Unnamed server",
                "icon_url": icon_url,
            }
        )
    servers.sort(key=lambda server: server["name"].lower())
    return servers


async def _ask_discord(method: str, path: str, max_bytes: int, **request: Any) -> Any:
    """The JSON Discord answers a login's call with, or None (and a line in the log) when it refuses, can't be reached, or sends something that isn't JSON or is over `max_bytes`."""
    try:
        async with get_session().request(method, f"{API}{path}", timeout=HTTP_TIMEOUT, **request) as resp:
            if resp.status == 429:
                wait, scope = resp.headers.get("Retry-After"), resp.headers.get("X-RateLimit-Scope")
                log.warning("Discord %s is rate limited (429): retry after %s s, scope %s", path, wait, scope)
                return None
            if resp.status != 200:
                log.warning("Discord %s failed with status %s", path, resp.status)
                return None
            _, answer = await json_answer(resp, max_bytes, True)
    except (TimeoutError, aiohttp.ClientError, ValueError) as error:
        log.warning("Discord %s failed: %s", path, error)
        return None
    if answer is None:
        log.warning("Discord %s sent no JSON, or more than %s bytes", path, max_bytes)
    return answer


def _clean_name(value: Any, limit: int = MAX_NAME_LENGTH) -> str:
    """A name from Discord without spaces around it, cut to `limit`; "" when it isn't text. Half of a character pair, which JSON allows, is left out, because no page or cookie can be written with it."""
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", "ignore").decode().strip()[:limit].rstrip()


async def fetch_login(
    code: str, client_id: int, banned: Collection[int] = (), code_verifier: str | None = None
) -> tuple[User | None, list[dict[str, Any]] | None]:
    """Trades the OAuth `code` for a token, reads the Discord user and the servers they manage, and returns (user, servers).

    The user is {id, username, name, avatar_url}, or None when the login failed or wasn't granted NEEDED_SCOPES. The servers are `managed_servers` of the list, or None when Discord didn't give a list (an error, a timeout or an answer that isn't a list), which doesn't fail the login: the dashboard just offers to load it again. A person in `banned` gets None for the servers without asking Discord, since nothing is kept for them.

    The token is used for these two requests and then dropped, never stored. The id is kept as a string.
    """
    if not DISCORD_CLIENT_SECRET:
        return None, None
    form = {
        "client_id": str(client_id),
        "client_secret": DISCORD_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    }
    if code_verifier:
        form["code_verifier"] = code_verifier
    granted = await _ask_discord("POST", "/oauth2/token", MAX_ANSWER_BYTES, data=form)
    if not isinstance(granted, dict):
        return None, None
    # An answer that names no scope granted all that was asked for (RFC 6749, section 5.1).
    scope = granted.get("scope", LOGIN_SCOPE)
    if not isinstance(scope, str) or not NEEDED_SCOPES.issubset(scope.split()):
        log.warning("A Discord login wasn't granted every scope the website needs, so it is refused")
        return None, None
    token = granted.get("access_token")
    if not isinstance(token, str) or not token:
        log.warning("Discord token exchange returned no access token")
        return None, None
    headers = {"Authorization": f"Bearer {token}"}
    raw = await _ask_discord("GET", "/users/@me", MAX_ANSWER_BYTES, headers=headers)
    if raw is None:
        return None, None
    user_id = _whole(raw.get("id"), 2**63) if isinstance(raw, dict) else None
    if not user_id:
        log.warning("Discord /users/@me returned an invalid user id")
        return None, None
    username = _clean_name(raw.get("username"))
    user = {
        "id": str(user_id),
        "username": username,
        "name": _clean_name(raw.get("global_name")) or username,
        "avatar_url": avatar_url(raw),
    }
    if user_id in banned:
        return user, None
    return user, managed_servers(await _ask_discord("GET", "/users/@me/guilds", MAX_SERVERS_BYTES, headers=headers))
