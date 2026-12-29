"""The website's login sessions: one row for each signed-in browser, so a login can be ended from this side.

The cookie is signed and carries a random session id. Only a SHA-256 of that id is stored here, next to the Discord user ID, when the session began and when it ends, so a copy of the table can't be used to sign in. A cookie whose row is gone is refused, which is how signing out, "sign out everywhere", a deletion of someone's data and a ban end a login at once. The look-up is kept in memory for a little while, so the dashboard doesn't ask the database on every click.

The list of servers a person owns or manages, which Discord sends at login, is also kept here, in memory only and for an hour. It is never written to the database, and every place that ends a login or deletes someone's data drops it too.
"""

from __future__ import annotations
import asyncio
import logging
import time
from typing import Any
from cogs.utils.mysql import TABLE_OPTIONS

# user_id is an integer `_id` column, so /owner export_data and delete_data find these rows like any other.
WEB_SESSION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS web_sessions (
        token_hash CHAR(64) PRIMARY KEY, user_id BIGINT NOT NULL, created BIGINT NOT NULL, expires BIGINT NOT NULL,
        KEY idx_web_sessions_user (user_id), KEY idx_web_sessions_expires (expires))"""
    + TABLE_OPTIONS,
)

log = logging.getLogger(__name__)

# Drops all but a person's newest sessions and the one just begun, which is named so that it stays even when others began in the same second or the clock was set back. MySQL won't delete from a table it also reads in a subquery, so the ones to keep are listed in a derived table, and the LIMIT inside it keeps MySQL from folding it back into the DELETE.
KEEP_NEWEST = (
    "DELETE FROM web_sessions WHERE user_id = ? AND token_hash <> ? AND token_hash NOT IN ("
    "SELECT token_hash FROM (SELECT token_hash FROM web_sessions WHERE user_id = ? AND token_hash <> ? "
    "ORDER BY created DESC, token_hash DESC LIMIT ?) AS newest)"
)
CLEAR_EXPIRED = "DELETE FROM web_sessions WHERE expires < ? ORDER BY expires LIMIT ?"
INSERT_SESSION = "INSERT INTO web_sessions (token_hash, user_id, created, expires) VALUES (?, ?, ?, ?)"
INSERT_SESSION_IF_MISSING = (
    "INSERT IGNORE INTO web_sessions (token_hash, user_id, created, expires) VALUES (?, ?, ?, ?)"
)
END_SESSION = "DELETE FROM web_sessions WHERE token_hash = ?"

# How long a session found in the table is trusted without asking again, and how long one found missing is remembered. A session can't come back, so a missing one is remembered longer.
ALIVE_SECONDS = 30.0
GONE_SECONDS = 300.0
KEPT_LIMIT = 5000
# Someone who signs in on more browsers than this loses the oldest sessions.
SESSIONS_PER_USER = 10
# Clears at most this many ended rows, at most once per EXPIRED_PRUNE_SECONDS, so concurrent logins don't contend on idx_web_sessions_expires.
EXPIRED_BATCH = 500
EXPIRED_PRUNE_SECONDS = 300.0
# How long a person's server list from Discord is kept, and how many people's lists at most. The oldest is dropped first when the limit is reached.
SERVERS_SECONDS = 3600.0
SERVERS_LIMIT = 2000


class WebSessionQueries:
    """Mixed into WordCounterDatabase. Public methods open their own database block. `_web_kept`, `_web_looking`, `_web_epoch`, `_web_pruned` and `_web_servers` are set up in its __init__: {token hash: (until when it is trusted, on the monotonic clock, the user ID, or None when the session doesn't exist)}, the one used longest ago first; {token hash: the look-up under way}; a number that goes up whenever sessions are ended, so a login whose save was cut off can tell that its own may have been ended meanwhile; when ended rows were last cleared out (monotonic); and {user ID: (when it was kept, their servers, the timer that drops them)}."""

    def _keep_web_session(self, token_hash: str, owner: int | None, seconds: float) -> None:
        self._web_kept[token_hash] = (time.monotonic() + seconds, owner)
        self._web_kept.move_to_end(token_hash)
        while len(self._web_kept) > KEPT_LIMIT:
            self._web_kept.popitem(last=False)

    def _drop_web_session(self, token_hash: str) -> None:
        # A look-up under way that is taken out of `_web_looking` still answers those who wait for it, but its answer, which may be older than what just changed, isn't kept.
        self._web_kept.pop(token_hash, None)
        self._web_looking.pop(token_hash, None)

    def _drop_web_person(self, user_id: int) -> None:
        for token_hash in [key for key, (_, owner) in self._web_kept.items() if owner == user_id]:
            del self._web_kept[token_hash]
        # Whose session a look-up under way will find isn't known yet, so none of them is kept.
        self._web_looking.clear()

    async def create_web_session(
        self, token_hash: str, user_id: int, lifetime: int, replace_hash: str | None = None
    ) -> None:
        """Records a new session that ends `lifetime` seconds from now, ends the one it replaces (`replace_hash`, the session the same browser came with, whoever's it was), drops someone's oldest sessions beyond SESSIONS_PER_USER, and clears out up to EXPIRED_BATCH ended rows at most once per EXPIRED_PRUNE_SECONDS, all in one round trip. Raises when the session couldn't be saved, or when its first save went wrong while sessions were being ended (one ended during the second try isn't noticed here, only not remembered as alive): dropping and clearing are tidying, and if they fail the login still stands."""
        now = int(time.time())
        row = (token_hash, user_id, now, now + lifetime)
        statements: list[tuple[str, tuple[Any, ...]]] = [(INSERT_SESSION, row)]
        if replace_hash is not None:
            # Before the limit is applied, so signing in again on one of SESSIONS_PER_USER browsers doesn't sign out another.
            statements.append((END_SESSION, (replace_hash,)))
        statements.append((KEEP_NEWEST, (user_id, token_hash, user_id, token_hash, SESSIONS_PER_USER - 1)))
        epoch = self._web_epoch
        await self.ensure_connected()
        pruned, clock = self._web_pruned, time.monotonic()
        prune = clock - pruned >= EXPIRED_PRUNE_SECONDS
        if prune:
            # Set before the connection is waited for, so logins at the same moment don't all clear the same rows.
            self._web_pruned = clock
            statements.append((CLEAR_EXPIRED, (now, EXPIRED_BATCH)))
        sent = False
        try:
            async with self.db_session:
                sent = True
                outcomes = await self.db.run_many(statements)
                await self.db.commit()
            if outcomes[-2 if prune else -1].rowcount:
                # KEEP_NEWEST ended sessions of this person, and which ones isn't known.
                self._drop_web_person(user_id)
        except BaseException as error:
            if prune:
                self._web_pruned = pruned
            if sent:
                # The commit may have gone through without its answer arriving.
                self._drop_web_person(user_id)
            # Without a connection nothing was sent, and asking for another would only double the wait. When sessions were ended meanwhile (a ban, "Log out everywhere"), this one may have been among them, so it isn't put back.
            if not sent or not isinstance(error, Exception) or epoch != self._web_epoch:
                raise
            # The batch can fail without the session being the problem: the connection dropping, or a tidying statement failing. The block was rolled back, so the session is saved by itself in a block of its own (unless the commit went through after all), and only a failure there fails the login.
            await self.ensure_connected()
            async with self.db_session:
                # INSERT IGNORE in one statement, so a commit that went through after all (or a second login on another connection) can't make it fail on the duplicate key.
                await self.db.execute(INSERT_SESSION_IF_MISSING, row)
                await self.db.commit()
            log.warning("Saved a login session but couldn't tidy the old ones: %s", error)
            if replace_hash is not None:
                try:
                    await self.revoke_web_session(replace_hash)
                except Exception as still:
                    log.warning("Couldn't end the login session a new one replaces: %s", still)
        finally:
            if replace_hash is not None:
                self._drop_web_session(replace_hash)
        if epoch == self._web_epoch:
            # The page the login goes to asks for it within a moment.
            self._keep_web_session(token_hash, user_id, min(ALIVE_SECONDS, lifetime))

    async def web_session_user(self, token_hash: str) -> int | None:
        """Returns the user ID a session belongs to, or None when it doesn't exist or has ended. The answer is kept for ALIVE_SECONDS or GONE_SECONDS, and requests that ask at the same moment share one look-up. Raises when the database can't be read, and the caller decides what that means."""
        kept = self._web_kept.get(token_hash)
        if kept is not None:
            if time.monotonic() < kept[0]:
                self._web_kept.move_to_end(token_hash)
                return kept[1]
            del self._web_kept[token_hash]
        task = self._web_looking.get(token_hash)
        if task is None:
            task = self._web_looking[token_hash] = asyncio.create_task(self._look_up_web_session(token_hash))
            task.add_done_callback(lambda done: self._looked_up_web_session(token_hash, done))
        # Shielded, so a visitor who leaves doesn't end the look-up for the others who wait for it.
        return await asyncio.shield(task)

    async def _look_up_web_session(self, token_hash: str) -> int | None:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                "SELECT user_id FROM web_sessions WHERE token_hash = ? AND expires > ?", (token_hash, int(time.time()))
            )
            row = await cursor.fetchone()
        owner = int(row[0]) if row else None
        if self._web_looking.get(token_hash) is asyncio.current_task():
            self._keep_web_session(token_hash, owner, GONE_SECONDS if owner is None else ALIVE_SECONDS)
        return owner

    def _looked_up_web_session(self, token_hash: str, task: asyncio.Task[int | None]) -> None:
        if self._web_looking.get(token_hash) is task:
            del self._web_looking[token_hash]
        if not task.cancelled():
            # Read here too, because everyone who waited for it may have left, and asyncio would log an error that nobody read.
            task.exception()

    async def revoke_web_session(self, token_hash: str) -> None:
        """Ends one session. Memory drops it before the row goes, and again afterwards even when the delete raises: a look-up may have read the row meanwhile, and the row can be gone without its answer arriving."""
        self._web_epoch += 1
        self._drop_web_session(token_hash)
        try:
            await self._write([(END_SESSION, [(token_hash,)])])
        finally:
            self._web_epoch += 1
            self._drop_web_session(token_hash)

    async def revoke_web_sessions(self, user_id: int) -> None:
        """Ends every session of one person, on every browser. Memory drops them before and after, as in `revoke_web_session`."""
        self.forget_web_sessions(user_id)
        try:
            await self._write([("DELETE FROM web_sessions WHERE user_id = ?", [(user_id,)])])
        finally:
            self.forget_web_sessions(user_id)

    def forget_web_sessions(self, user_id: int | None = None) -> None:
        """Drops what is kept in memory about sessions and server lists, for one person or for everyone, so a login doesn't outlive the rows `delete_by_id` or a ban removed."""
        self._web_epoch += 1
        self.forget_web_servers(user_id)
        if user_id is None:
            self._web_kept.clear()
            self._web_looking.clear()
        else:
            self._drop_web_person(user_id)

    def drop_web_server(self, guild_id: int) -> None:
        """Removes a deleted or banned server from every kept server list without dropping other users' lists."""
        for user_id, (stamp, servers, timer) in list(self._web_servers.items()):
            kept = [server for server in servers if server.get("id") != guild_id]
            if len(kept) != len(servers):
                self._web_servers[user_id] = (stamp, kept, timer)

    def remember_web_servers(self, user_id: int, servers: list[dict[str, Any]]) -> None:
        """Keeps the servers `user_id` owns or manages (what `auth.managed_servers` returns) for SERVERS_SECONDS, and drops them when the time is up even if nobody opens the dashboard again, since the Privacy Policy says an hour. Only the dashboard's "Add WordCounter" list reads it: it decides nothing about who may open or change a server."""
        self.forget_web_servers(user_id)
        while len(self._web_servers) >= SERVERS_LIMIT:
            self.forget_web_servers(next(iter(self._web_servers)))
        stamp = time.monotonic()
        try:
            timer = asyncio.get_running_loop().call_later(SERVERS_SECONDS, self._expire_web_servers, user_id, stamp)
        except RuntimeError:
            # Called with no event loop running, so there is nothing to time it: `web_servers` still refuses it once it is old.
            timer = None
        self._web_servers[user_id] = (stamp, servers, timer)

    def _expire_web_servers(self, user_id: int, stamp: float) -> None:
        # Only the list this timer was set for, never a newer one the same person has loaded since.
        kept = self._web_servers.get(user_id)
        if kept is not None and kept[0] == stamp:
            del self._web_servers[user_id]

    def web_servers(self, user_id: int) -> list[dict[str, Any]] | None:
        """Returns the kept server list, or None when there isn't one (never loaded, expired, logged out or the bot restarted)."""
        kept = self._web_servers.get(user_id)
        if kept is None:
            return None
        if time.monotonic() - kept[0] >= SERVERS_SECONDS:
            self.forget_web_servers(user_id)
            return None
        return kept[1]

    def forget_web_servers(self, user_id: int | None = None) -> None:
        """Drops one person's kept server list, or everyone's, and cancels the timers that would have dropped them."""
        for key in list(self._web_servers) if user_id is None else [user_id]:
            kept = self._web_servers.pop(key, None)
            if kept is not None and kept[2] is not None:
                kept[2].cancel()
