"""Checks Counter.on_message_edit early return and per-guild forget_kept isolation."""

import asyncio
from datetime import datetime, UTC
import os
import sys
import types

sys.path.insert(0, os.getcwd())
from cogs import counter as C
from cogs.utils import database as D
from cogs.utils.list_history import ListHistory
from cogs.utils.rules import ServerRules

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def _msg(content="hello world", att_ids=(1,), sticker_ids=(2,), guild_id=10, channel_id=20, author_id=30, bot=False):
    return types.SimpleNamespace(
        content=content,
        attachments=[types.SimpleNamespace(id=i) for i in att_ids],
        stickers=[types.SimpleNamespace(id=i) for i in sticker_ids],
        guild=types.SimpleNamespace(id=guild_id),
        channel=types.SimpleNamespace(id=channel_id),
        author=types.SimpleNamespace(id=author_id, bot=bot),
        webhook_id=None,
        id=999,
        created_at=datetime.now(UTC),
        is_system=lambda: False,
    )


async def test_on_message_edit_early_return() -> None:
    calls = {"tracked": 0, "coverage": 0, "keywords": 0, "rules": 0, "apply": 0}

    class FakeDB:
        async def get_guild_tracking_config(self, guild_id):
            calls["tracked"] += 1
            return {20}, set()

        async def get_kept_history(self, guild_id):
            calls["coverage"] += 1
            return [(0, None)], {}, ListHistory()

        def counting_since(self):
            return 0

        async def get_keywords(self, guild_id):
            calls["keywords"] += 1
            return []

        async def get_rules(self, guild_id):
            calls["rules"] += 1
            return ServerRules()

    bot = types.SimpleNamespace(
        db=FakeDB(),
        user=types.SimpleNamespace(id=999),
        blacklisted=set(),
        tree=types.SimpleNamespace(add_command=lambda *a, **k: None),
    )
    cog = C.Counter(bot)

    async def fake_apply(*args, **kwargs):
        calls["apply"] += 1

    cog._apply = fake_apply

    # 1. Link embed unfurl / pin toggle: content, attachment IDs, sticker IDs unchanged -> 0 DB calls.
    before = _msg("check https://example.com", att_ids=(1,), sticker_ids=(2,))
    after = _msg("check https://example.com", att_ids=(1,), sticker_ids=(2,))
    await cog.on_message_edit(before, after)
    check(sum(calls.values()) == 0, f"unchanged message edit triggers 0 DB/apply calls ({calls})")

    # 2. Content edit -> hits tracking & apply.
    after_text = _msg("check https://example.com updated text", att_ids=(1,), sticker_ids=(2,))
    await cog.on_message_edit(before, after_text)
    check(
        calls["tracked"] == 1 and calls["coverage"] == 1 and calls["apply"] == 1,
        f"real text edit still counts delta ({calls})",
    )

    # 3. Attachment removal -> hits tracking & apply.
    after_att = _msg("check https://example.com", att_ids=(), sticker_ids=(2,))
    await cog.on_message_edit(before, after_att)
    check(calls["apply"] == 2, f"attachment ID change still counts delta ({calls})")

    # 4. Sticker swapped for another -> measured again, but the counts are the same, so nothing is written.
    after_stk = _msg("check https://example.com", att_ids=(1,), sticker_ids=(3,))
    await cog.on_message_edit(before, after_stk)
    check(
        calls["tracked"] == 3 and calls["apply"] == 2, f"sticker swap is measured but writes no zero change ({calls})"
    )

    # 5. Sticker removed -> hits tracking & apply.
    after_no_stk = _msg("check https://example.com", att_ids=(1,), sticker_ids=())
    await cog.on_message_edit(before, after_no_stk)
    check(calls["apply"] == 3, f"sticker removal still counts delta ({calls})")


class DummyCursor:
    rowcount = 1
    lastrowid = 0
    description = None

    def __init__(self):
        self._result = types.SimpleNamespace(has_next=False)

    def mogrify(self, sql, args=None):
        return sql

    async def execute(self, sql, params=()):
        # sql_batch joins a batch's statements with a semicolon and a newline, and real MySQL gives one result set per statement, so the extra ones are reported through nextset.
        self._sets_left = sql.count(";\n")

    async def nextset(self):
        if getattr(self, "_sets_left", 0) > 0:
            self._sets_left -= 1
            return True
        return None

    async def fetchall(self):
        return []

    async def fetchone(self):
        return (0,)

    async def close(self):
        pass


class DummyConn:
    connected = True

    def get_transaction_status(self):
        return False

    def cursor(self):
        return DummyCursor()

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def ping(self, reconnect=False):
        pass


class DummyPool:
    def __init__(self):
        self.conn = DummyConn()

    async def acquire(self):
        return self.conn

    def release(self, conn):
        pass


async def test_per_guild_forget_kept() -> None:
    db = D.WordCounterDatabase(types.SimpleNamespace())
    db.pool = DummyPool()
    db._config_kept[1] = (1e12, {10}, set())
    db._config_kept[2] = (1e12, {20}, set())
    db._keywords_kept[1] = (1e12, ["alpha"])
    db._keywords_kept[2] = (1e12, ["beta"])

    # Writing to guild 1's channels invalidates ONLY guild 1, keeping guild 2 cached.
    await db.add_watched_channels(1, [11])
    check(1 not in db._config_kept and 1 not in db._keywords_kept, "guild 1 cache evicted on guild 1 write")
    check(2 in db._config_kept and 2 in db._keywords_kept, "guild 2 cache preserved on guild 1 write")
    check(
        db._kept_epoch == 0 and db._guild_epochs.get(1) == 1 and db._guild_epochs.get(2, 0) == 0,
        "only guild 1 epoch bumped once",
    )

    # Session._note without kept_scope still invalidates globally.
    async with db.db_session:
        await db.db.execute("DELETE FROM keyword WHERE guild_id = ?", (2,))
    check(
        2 not in db._config_kept and 2 not in db._keywords_kept and db._kept_epoch == 1,
        "unscoped write invalidates all guilds",
    )


def test_kept_caches_are_bounded() -> None:
    db = D.WordCounterDatabase(types.SimpleNamespace())
    saved, D.MAX_KEPT_GUILDS = D.MAX_KEPT_GUILDS, 3
    try:
        for guild in (1, 2, 3):
            D._keep_bounded(db._config_kept, guild, (1e12, {guild}, set()))
        # Guild 1 is used again, so guild 2 is now the one used longest ago.
        D._touch(db._config_kept, 1)
        D._keep_bounded(db._config_kept, 4, (1e12, {4}, set()))
        check(
            list(db._config_kept) == [3, 1, 4],
            f"the kept settings hold MAX_KEPT_GUILDS servers and drop the one used longest ago ({list(db._config_kept)})",
        )
        for guild in (1, 2, 3):
            db.forget_kept(guild)
        check(
            db._kept_epoch == 0 and len(db._guild_epochs) == 3,
            "change counts within the limit leave the shared count alone",
        )
        began = db._epoch_for(1)
        db.forget_kept(1)
        db.forget_kept(4)
        check(
            len(db._guild_epochs) == 3 and 2 not in db._guild_epochs and db._kept_epoch == 1,
            f"a fourth server drops the oldest change count and moves the shared count on ({dict(db._guild_epochs)}, {db._kept_epoch})",
        )
        stale = db._epoch_for(2)
        check(
            stale != (0, 1) and began != db._epoch_for(1),
            "a read that began before a dropped server's last change can no longer match its epoch",
        )
    finally:
        D.MAX_KEPT_GUILDS = saved


async def main() -> int:
    await test_on_message_edit_early_return()
    await test_per_guild_forget_kept()
    test_kept_caches_are_bounded()
    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
