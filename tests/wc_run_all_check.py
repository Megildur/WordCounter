"""run_all.py, which decides whether the checks passed: made-up checks that fail in each way are all reported, in name order, several at once or one at a time, and only a run where every check passes ends without an error. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_run_all_check.py
"""

import contextlib
import io
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_all  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


NAME = run_all.PATTERN.replace("*", "{}")
GOOD = {"a_good": "print('PASS fine')", "e_good": "print('nothing FAIL about this')"}
BAD = {
    "b_slow_exit": "import sys, time\ntime.sleep(0.5)\nprint('PASS one')\nprint('last words')\nsys.exit(1)",
    "c_printed": "print('FAIL a check that failed')\nprint('ALL PASSED')",
    "d_raised": "raise ValueError('broken')",
    "f_silent": "import os\nos._exit(3)",
    "g_hangs": "import time\ntime.sleep(60)",
}
REASONS = {
    "b_slow_exit": "last words",
    "c_printed": "FAIL a check that failed",
    "d_raised": "ValueError: broken",
    "f_silent": "exit 3",
    "g_hangs": "timed out after 6 s",
}


def run(files, *args):
    """Runs run_all over a folder with only these files, and returns (its exit code, the lines it printed)."""
    with tempfile.TemporaryDirectory() as folder:
        tests = Path(folder) / "tests"
        tests.mkdir()
        for name, source in files.items():
            (tests / NAME.format(name)).write_text(source, "utf-8")
        printed = io.StringIO()
        with (
            mock.patch.multiple(run_all, ROOT=Path(folder), TESTS=tests, TIMEOUT_SECONDS=6),
            contextlib.redirect_stdout(printed),
        ):
            code = run_all.main(list(args))
    return code, printed.getvalue().splitlines()


def main():
    for args in ((), ("--serial",)):
        how = "one at a time" if args else "several at once"
        code, lines = run({**BAD, **GOOD}, *args)
        expected = [f"FAILED: tests/{NAME.format(name)}: {REASONS[name]}" for name in sorted(BAD)]
        check(lines[:-1] == expected, f"{how}: each failing test is named with its reason, in order ({lines[:-1]})")
        check(code == 1, f"{how}: a failing test ends the run with an error ({code})")
        check(
            re.match(rf"passed {len(GOOD)}, failed {len(BAD)} \({len(GOOD) + len(BAD)} ", lines[-1]) is not None,
            f"{how}: the totals are right ({lines[-1]})",
        )
        code, lines = run(GOOD, *args)
        check(code == 0 and len(lines) == 1, f"{how}: a run where every test passes ends without an error ({lines})")
    code, _ = run({})
    check(code == 1, f"a folder without tests is an error, not a pass ({code})")


if __name__ == "__main__":
    main()
    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)
