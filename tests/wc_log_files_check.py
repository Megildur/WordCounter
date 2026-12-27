"""Checks where WordCounter's log files are kept and what can be written to them, without Discord or a database.

- A log file is kept beside main.py, whatever folder the bot was started from, and is made with its first line, not when `main` is imported.
- Text that UTF-8 can't hold (half of an emoji, as a cut-off name can end in) is logged with a replacement, in the file and on the console, instead of losing the line.

Run from the WordCounter repo root:
    python tests/wc_log_files_check.py
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from cogs.utils import config

failed = 0

# Imports `main` as a process of its own does, with the log files' folder moved out of the repo, and logs a line that ends in half of an emoji.
STARTED = """
import json, logging, sys
from pathlib import Path
repo, root, report = sys.argv[1:]
sys.path.insert(0, repo)
from cogs.utils import config
config.ROOT = Path(root)
import main
made = [path.name for folder in (root, ".") for path in Path(folder).glob("*.log")]
logging.getLogger("check").info("joined caf\\u00e9 \\ud83d")
main.log_listener.stop()
Path(report).write_text(json.dumps({"made by the import": made}), encoding="utf-8")
"""


def check(ok, message):
    global failed
    print("PASS" if ok else "FAIL", message)
    failed += not ok


def main():
    check(getattr(config, "ROOT", None) == REPO, "the log files' folder is the one main.py is in")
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
        check(made == [], f"importing main makes no log file ({made})")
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
