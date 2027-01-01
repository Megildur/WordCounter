"""Checks where WordCounter's log files are kept, for how long, and what can be written to them, without Discord or a database.

- A log file is kept beside main.py, whatever folder the bot was started from, and is made with its first line, not when `main` is imported.
- Text that UTF-8 can't hold (half of an emoji, as a cut-off name can end in) is logged with a replacement, in the file and on the console, instead of losing the line.
- A log file is deleted 90 days after its last line, as the Privacy Policy says, however few files there are, and no other file is.

Run from the WordCounter repo root:
    python tests/wc_log_files_check.py
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from cogs.utils import config

failed = 0

# Imports `main` as a process of its own does, with the log files' folder moved out of the repo, and logs a line that ends in half of an emoji. The listener is stopped before the files are looked at, so whatever the import logged has been written by then. discord.py is set to warn that both voice libraries are missing, as it does on the host, where they aren't installed: making the bot turns that off, or the two warnings would be the log's first lines.
STARTED = """
import json, logging, sys
from pathlib import Path
import discord
repo, root, report = sys.argv[1:]
sys.path.insert(0, repo)
discord.VoiceClient.warn_nacl = discord.VoiceClient.warn_dave = True
from cogs.utils import config
config.ROOT = Path(root)
import main
main.log_listener.stop()
made = [path.name for folder in (root, ".") for path in Path(folder).glob("*.log")]
main.log_listener.start()
logging.getLogger("check").info("joined caf\\u00e9 \\ud83d")
main.log_listener.stop()
Path(report).write_text(json.dumps({"made by the import": made}), encoding="utf-8")
"""


def check(ok, message):
    global failed
    print("PASS" if ok else "FAIL", message)
    failed += not ok


def dated(folder, name, days_ago):
    """A file last written to `days_ago` days ago."""
    path = Path(folder, name)
    path.write_text("an old line\n", encoding="utf-8")
    written = time.time() - days_ago * 86_400
    os.utime(path, (written, written))
    return path


def deleted_by_age():
    with tempfile.TemporaryDirectory() as root, mock.patch.object(config, "ROOT", Path(root)):
        # Few files, because the bot was off for a while: a limit on how many there are would keep every one of them.
        old, recent = dated(root, "discord.log.2026-01-05", 91), dated(root, "discord.log.2026-01-07", 89)
        others = [
            dated(root, name, 200) for name in ("discord.log.zip", "discord.log.2026-01-01.bak", "other.log.2026-01-01")
        ]
        handler = config.daily_log_handler("discord.log")
        try:
            check(not old.exists(), "a log file from more than 90 days ago is deleted at the start, even a single one")
            check(recent.exists(), "one from 89 days ago is kept")
            check(all(path.exists() for path in others), "and so is every file that isn't one of its own")
            aged = dated(root, "discord.log.2026-01-06", 91)
            handler.emit(logging.LogRecord("check", logging.INFO, "", 0, "today's line", None, None))
            handler.doRollover()
            check(not aged.exists() and recent.exists(), "they are deleted at midnight too, while the bot runs")
        finally:
            handler.close()


def main():
    check(getattr(config, "ROOT", None) == REPO, "the log files' folder is the one main.py is in")
    deleted_by_age()
    with tempfile.TemporaryDirectory() as scratch:
        root, elsewhere = Path(scratch, "root"), Path(scratch, "elsewhere")
        root.mkdir()
        elsewhere.mkdir()
        report = Path(scratch, "report.json")
        run = subprocess.run(
            [sys.executable, "-c", STARTED, str(REPO), str(root), str(report)],
            cwd=elsewhere,
            capture_output=True,
            timeout=60,
            check=False,
        )
        errors = run.stderr.decode("utf-8", "replace")
        check(run.returncode == 0 and report.exists(), f"main can be imported from another folder ({errors[-300:]})")
        made = json.loads(report.read_text(encoding="utf-8"))["made by the import"] if report.exists() else None
        check(made == [], f"importing main makes no log file, and no warning about voice ({made})")
        check(not list(elsewhere.iterdir()), "nothing is written to the folder the bot was started from")
        kept = root / "discord.log"
        text = kept.read_text(encoding="utf-8") if kept.exists() else ""
        check("joined café ?" in text, f"the line is in the log file beside main.py ({text[-200:]!r})")
        console = run.stdout.decode("utf-8", "replace")
        check("joined café ?" in console, f"and on the console ({console[-200:]!r})")
        check("Logging error" not in errors, "and no line failed to be written")
    print("FAILED" if failed else "OK", failed)
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
