"""A server's banner settings and where its banner stands, mixed into WordCounterDatabase.

One row per server that has opened the banner settings: the settings (`server_banner.BannerSettings`), the fingerprint and time of the last banner sent to Discord, and why it is paused, if it is. A server with no row has the defaults, off. Public methods open their own database block, so don't call them from inside one.
"""

from __future__ import annotations
from dataclasses import dataclass, field, replace
from typing import Any

from cogs.utils.mysql import TABLE_OPTIONS
from cogs.utils.server_banner import BannerSettings, checked

BANNER_SCHEMA = tuple(
    statement + TABLE_OPTIONS
    for statement in (
        """CREATE TABLE IF NOT EXISTS server_banners (
        guild_id BIGINT PRIMARY KEY,
        enabled TINYINT NOT NULL DEFAULT 0,
        show_text TINYINT NOT NULL DEFAULT 1,
        show_voice TINYINT NOT NULL DEFAULT 1,
        show_overall TINYINT NOT NULL DEFAULT 1,
        show_counters TINYINT NOT NULL DEFAULT 1,
        text_metric VARCHAR(16) NOT NULL DEFAULT 'messages',
        timeframe VARCHAR(16) NOT NULL DEFAULT '7d',
        refresh_minutes SMALLINT NOT NULL DEFAULT 30,
        accent VARCHAR(16) NOT NULL DEFAULT 'orange',
        title VARCHAR(64) NOT NULL DEFAULT '',
        fingerprint CHAR(64) NULL,
        uploaded_at DOUBLE NULL,
        paused VARCHAR(16) NOT NULL DEFAULT '',
        INDEX idx_server_banners_enabled (enabled))""",
    )
)
SETTING_COLUMNS = (
    "enabled",
    "show_text",
    "show_voice",
    "show_overall",
    "show_counters",
    "text_metric",
    "timeframe",
    "refresh_minutes",
    "accent",
    "title",
)
_SELECT = f"SELECT guild_id, {', '.join(SETTING_COLUMNS)}, fingerprint, uploaded_at, paused FROM server_banners"


@dataclass(frozen=True)
class BannerRow:
    guild_id: int
    settings: BannerSettings = field(default_factory=BannerSettings)
    fingerprint: str | None = None
    uploaded_at: float | None = None
    paused: str = ""


def _row(values: tuple) -> BannerRow:
    """The row as `_SELECT` reads it. A value that is missing gets its default, because one server's broken row would otherwise stop every server's banner."""
    guild_id, enabled, show_text, show_voice, show_overall, show_counters, metric, timeframe, refresh, accent, title = (
        values[:11]
    )
    fingerprint, uploaded_at, paused = values[11:]
    settings = checked(
        BannerSettings(
            bool(enabled),
            bool(show_text),
            bool(show_voice),
            bool(show_overall),
            bool(show_counters),
            str(metric),
            str(timeframe),
            int(refresh or BannerSettings().refresh_minutes),
            str(accent),
            str(title or ""),
        )
    )
    return BannerRow(
        int(guild_id),
        settings,
        fingerprint or None,
        float(uploaded_at) if uploaded_at is not None else None,
        paused or "",
    )


class BannerQueries:
    async def banner(self, guild_id: int) -> BannerRow:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(f"{_SELECT} WHERE guild_id = ?", (guild_id,))
            row = await cursor.fetchone()
        return _row(tuple(row)) if row else BannerRow(guild_id)

    async def enabled_banners(self) -> list[BannerRow]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(f"{_SELECT} WHERE enabled = 1 ORDER BY guild_id", ())
            rows = await cursor.fetchall()
        return [_row(tuple(row)) for row in rows]

    async def change_banner_settings(self, guild_id: int, **changes: Any) -> BannerRow:
        """Saves only the settings named, over the ones the database holds now, so a change made on another panel or on the website meanwhile stays. Returns the row as it is then."""
        await self.ensure_connected()
        async with self._guild_lock(guild_id):
            row = await self.banner(guild_id)
            settings = await self.save_banner_settings(guild_id, replace(row.settings, **changes), lock_held=True)
        return replace(row, settings=settings, fingerprint=None)

    async def save_banner_settings(
        self, guild_id: int, settings: BannerSettings, *, lock_held: bool = False
    ) -> BannerSettings:
        """Saves all the settings (made valid by `checked`) and forgets the last banner's fingerprint, so the next update sends a banner even when the numbers are the same as before. Returns what was saved. Pass `lock_held` when the caller has the server's `_guild_lock`, which every write here takes so that none brings back a row a deletion is taking away."""
        settings = checked(settings)
        values = [getattr(settings, name) for name in SETTING_COLUMNS]
        updates = ", ".join(f"{name} = VALUES({name})" for name in SETTING_COLUMNS)
        # _write runs executemany, which only fills the VALUES list, so the update part reuses the inserted values with VALUES(column).
        await self._write(
            [
                (
                    f"INSERT INTO server_banners (guild_id, {', '.join(SETTING_COLUMNS)}) VALUES ({', '.join(['?'] * (len(SETTING_COLUMNS) + 1))}) "
                    f"ON DUPLICATE KEY UPDATE {updates}, fingerprint = NULL",
                    [(guild_id, *values)],
                )
            ],
            guild=guild_id,
            lock_held=lock_held,
        )
        return settings

    async def note_banner_upload(self, guild_id: int, fingerprint: str, at: float) -> None:
        await self._write(
            [
                (
                    "UPDATE server_banners SET fingerprint = ?, uploaded_at = ?, paused = '' WHERE guild_id = ?",
                    [(fingerprint, at, guild_id)],
                )
            ],
            guild=guild_id,
        )

    async def note_banner_paused(self, guild_id: int, reason: str) -> None:
        """Records why the banner isn't being updated (a key of server_banner.PAUSE_TEXT)."""
        await self._write(
            [("UPDATE server_banners SET paused = ? WHERE guild_id = ?", [(reason, guild_id)])], guild=guild_id
        )
