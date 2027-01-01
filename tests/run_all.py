"""Runs every offline check in tests/ (wc_*_check.py) from the repo root, each in its own Python process and up to eight at once, and prints one line per failing file, in name order, then the totals. Exits 1 when any fails.

A check fails when it exits with an error or prints a line starting with FAIL. None of them needs a .env file, the network or a database (the database is a fake, tests/helpers/fake_mysql.py). Run from the repo root (CI runs it the same way):
    python tests/run_all.py
With --serial they run one at a time, which shows whether a failure comes from tests running side by side.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
PATTERN = "wc_*_check.py"
TIMEOUT_SECONDS = 600
WORKERS = min(8, os.cpu_count() or 4)
FAILED_LINE = re.compile(r"^FAIL\b", re.MULTILINE)


def why_failed(path: Path) -> str | None:
    """Runs one file and returns why it failed, or None when it passed."""
    try:
        done = subprocess.run(
            [sys.executable, str(path)],
            cwd=ROOT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {TIMEOUT_SECONDS} s"
    output = done.stdout + done.stderr
    printed = next((line for line in output.splitlines() if FAILED_LINE.match(line)), None)
    if done.returncode == 0 and printed is None:
        return None
    return printed or (output.strip().splitlines() or [f"exit {done.returncode}"])[-1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Runs every offline check in tests/.")
    parser.add_argument("--serial", action="store_true", help="run them one at a time")
    workers = 1 if parser.parse_args(argv).serial else WORKERS
    files = sorted(TESTS.glob(PATTERN))
    began = time.monotonic()
    failed = 0
    with ThreadPoolExecutor(workers) as pool:
        for path, reason in zip(files, pool.map(why_failed, files), strict=True):
            if reason is not None:
                failed += 1
                print(f"FAILED: {path.relative_to(ROOT).as_posix()}: {reason[:300]}", flush=True)
    took = time.monotonic() - began
    print(f"passed {len(files) - failed}, failed {failed} ({len(files)} checks in {took:.0f} s)")
    return 1 if failed or not files else 0


if __name__ == "__main__":
    sys.exit(main())
