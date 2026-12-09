"""Runs every offline check in tests/ (wc_*_check.py) from the repo root, each in its own Python process, and prints one line per failing file, then the totals. Exits 1 when any fails.

A check fails when it exits with an error or prints a line starting with FAIL. None of them needs a .env file, the network or a database. Run from the repo root (CI runs it the same way):
    python tests/run_all.py
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
TIMEOUT_SECONDS = 600
FAILED_LINE = re.compile(r"^FAIL\b", re.MULTILINE)


def main() -> int:
    files = sorted(TESTS.glob("wc_*_check.py"))
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    passed, failed = 0, []
    began = time.monotonic()
    for path in files:
        try:
            done = subprocess.run(
                [sys.executable, str(path)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=TIMEOUT_SECONDS,
            )
            output = done.stdout + done.stderr
            ok = done.returncode == 0 and not FAILED_LINE.search(output)
            reason = (
                next((line for line in output.splitlines() if FAILED_LINE.match(line)), None)
                or (output.strip().splitlines() or [f"exit {done.returncode}"])[-1]
            )
        except subprocess.TimeoutExpired:
            ok, reason = False, f"timed out after {TIMEOUT_SECONDS} s"
        if ok:
            passed += 1
        else:
            failed.append(path.name)
            print(f"FAILED: {path.relative_to(ROOT).as_posix()}: {reason[:300]}")
    print(f"passed {passed}, failed {len(failed)} ({len(files)} checks in {time.monotonic() - began:.0f} s)")
    return 1 if failed or not files else 0


if __name__ == "__main__":
    sys.exit(main())
