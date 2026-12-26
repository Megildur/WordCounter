"""Verify Group 2 hygiene in WordCounter: pinned direct imports, Quicksync safety, Server_log mentions, Status resilience, and nettrace parity."""

from __future__ import annotations
import ast
import asyncio
import pathlib
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import discord

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import Quicksync  # noqa: E402
import Server_log  # noqa: E402
import Status  # noqa: E402

IMPORT_TO_DIST = {
    "PIL": "pillow",
    "aiohttp": "aiohttp",
    "asyncmy": "asyncmy",
    "discord": "discord.py",
    "dotenv": "python-dotenv",
    "jinja2": "jinja2",
    "multidict": "multidict",
}


def check_requirements() -> None:
    reqs = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        assert "==" in line, f"Unpinned requirement: {line}"
        name, ver = line.split("==", 1)
        reqs[name.split("[", 1)[0].strip().lower()] = ver.strip()

    stdlib = set(sys.stdlib_module_names)
    local = {p.stem for p in ROOT.glob("*.py")} | {
        p.name for p in ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")
    }
    direct = set()
    for p in ROOT.rglob("*.py"):
        if any(
            part.startswith(".") or part in {"venv", "__pycache__", "tools", "tests"}
            for part in p.relative_to(ROOT).parts
        ):
            continue
        tree = ast.parse(p.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib and top not in local:
                        direct.add(top)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                if top not in stdlib and top not in local:
                    direct.add(top)

    for mod in sorted(direct):
        dist = IMPORT_TO_DIST.get(mod, mod).lower()
        assert dist in reqs and reqs[dist], f"Direct import {mod!r} ({dist}) not pinned in requirements.txt"
    assert reqs.get("discord.py") == "2.7.1"
    # discord.py hands every message from and to Discord to orjson when it is installed, and orjson 3.13.0 has known memory bugs with no fixed release.
    assert "orjson" not in reqs, "orjson is back in requirements.txt: see the comment there on why it is left out"


async def check_utilities() -> None:
    # 1. Quicksync logs exception without leaking error string
    bot = SimpleNamespace(tree=SimpleNamespace(sync=AsyncMock(side_effect=RuntimeError("SECRET_TOKEN"))))
    cog = Quicksync.QuickSync(bot)
    status_msg = SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(
        author=MagicMock(
            spec=discord.Member, guild_permissions=SimpleNamespace(administrator=True), is_timed_out=lambda: False
        ),
        guild=SimpleNamespace(id=100, me=SimpleNamespace()),
        channel=SimpleNamespace(permissions_for=lambda _me: SimpleNamespace(send_messages=True)),
        send=AsyncMock(return_value=status_msg),
    )
    with patch.object(Quicksync, "ALLOWED_GUILD_IDS", {100}):
        await Quicksync.QuickSync.quicksync.callback(cog, ctx)
    assert ctx.send.call_args.kwargs.get("allowed_mentions").to_dict() == discord.AllowedMentions.none().to_dict()
    edited_view = status_msg.edit.call_args.kwargs["view"]
    rendered = "\n".join(c.content for c in edited_view.walk_children() if isinstance(c, discord.ui.TextDisplay))
    assert "SECRET_TOKEN" not in rendered and "error is in the log" in rendered

    # 2. Server_log webhook send passes AllowedMentions.none()
    logger_cog = Server_log.ServerJoinLogger(SimpleNamespace())
    try:
        mock_wh = SimpleNamespace(send=AsyncMock())
        with (
            patch.object(Server_log, "WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc"),
            patch.object(Server_log, "get_session", return_value=object()),
            patch.object(discord.Webhook, "from_url", return_value=mock_wh),
        ):
            await logger_cog.send_webhook_message(discord.ui.LayoutView())
        assert (
            mock_wh.send.call_args.kwargs.get("allowed_mentions").to_dict() == discord.AllowedMentions.none().to_dict()
        )
    finally:
        await logger_cog.cog_unload()

    # 3. Status.cycle catches unexpected exception without escaping
    status_cog = Status.Status.__new__(Status.Status)
    status_cog.bot = SimpleNamespace(
        db=SimpleNamespace(get_global_totals=AsyncMock(side_effect=RuntimeError("boom"))),
        guilds=[],
        change_presence=AsyncMock(),
    )
    status_cog.last = None
    await Status.Status.cycle.coro(status_cog)  # should not raise

    # 4. nettrace.py matches Botzilla NetTrace.py behavior
    wc_nt = (ROOT / "cogs" / "utils" / "nettrace.py").read_text(encoding="utf-8")
    bz_nt_path = ROOT.parent / "botzilla" / "Source" / "Utils" / "NetTrace.py"
    if bz_nt_path.exists():
        bz_nt = bz_nt_path.read_text(encoding="utf-8")
        assert "route_of" in wc_nt and "route_of" in bz_nt
        assert re.findall(r"def \w+", wc_nt) == re.findall(r"def \w+", bz_nt)


async def main() -> None:
    check_requirements()
    await check_utilities()
    print("wc_group2_hygiene_check: ALL PASSED")


if __name__ == "__main__":
    asyncio.run(main())
