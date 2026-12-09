r"""Checks that no `async def` in WordCounter's runtime code (everything tracked outside tests/) calls something that blocks the event loop directly: reading or listing the disk (open, Path and os file calls, shutil), time.sleep, subprocess, sqlite3, sync HTTP (urllib.request, requests, http.client) or Pillow's Image.open. Such work goes through asyncio.to_thread, and only what has no native async API does (Pillow drawing, the disk). A nested sync def or lambda is the code that runs in the thread, so it isn't scanned. A mutation (an async def that lists the disk) must fail the scan.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_blocking_calls_check.py
"""

import ast
import pathlib
import subprocess
import sys

FAILS = []
BLOCKING = {
    "open",
    "time.sleep",
    "json.load",
    "json.dump",
    "os.listdir",
    "os.scandir",
    "os.walk",
    "os.stat",
    "os.remove",
    "os.rename",
    "os.replace",
    "os.makedirs",
    "os.mkdir",
    "os.unlink",
    "os.path.exists",
    "os.path.isfile",
    "os.path.isdir",
    "os.path.getsize",
    "os.path.getmtime",
    "Image.open",
}
BLOCKING_PREFIXES = (
    "shutil.",
    "subprocess.",
    "urllib.request.",
    "requests.",
    "http.client.",
    "sqlite3.",
    "socket.create_connection",
)
PATH_METHODS = {
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "iterdir",
    "glob",
    "rglob",
    "exists",
    "is_file",
    "is_dir",
    "mkdir",
    "unlink",
    "rmdir",
    "touch",
}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Scan(ast.NodeVisitor):
    def __init__(self, where):
        self.where, self.inside, self.found = where, False, []

    def visit_AsyncFunctionDef(self, node):
        saved, self.inside = self.inside, True
        for child in node.body:
            self.visit(child)
        self.inside = saved

    def _sync(self, node):
        saved, self.inside = self.inside, False
        self.generic_visit(node)
        self.inside = saved

    visit_FunctionDef = _sync
    visit_Lambda = _sync

    def visit_Call(self, node):
        name = ast.unparse(node.func)
        if name.endswith(("to_thread", "run_in_executor")):
            # Its arguments are what runs in the thread.
            return
        if self.inside and (
            name in BLOCKING
            or name.startswith(BLOCKING_PREFIXES)
            or (
                isinstance(node.func, ast.Attribute) and node.func.attr in PATH_METHODS and not name.startswith("self.")
            )
        ):
            self.found.append(f"{self.where}:{node.lineno} {name}")
        self.generic_visit(node)


def scan(source, where):
    finder = Scan(where)
    finder.visit(ast.parse(source))
    return finder.found


def main():
    files = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout.split()
    runtime = [f for f in files if not f.startswith(("tests/", ".github/"))]
    found = []
    for rel in runtime:
        found += scan(pathlib.Path(rel).read_text(encoding="utf-8"), rel)
    check(len(runtime) > 30, f"the scan reads every tracked runtime file ({len(runtime)})")
    check(not found, f"no async def blocks the event loop directly ({found})")
    mutation = "import os, asyncio\nasync def bad():\n    names = os.listdir('cogs')\n    ok = await asyncio.to_thread(os.listdir, 'cogs')\n    def in_thread():\n        return open('x').read()\n"
    check(
        scan(mutation, "mutation") == ["mutation:3 os.listdir"],
        "mutation: a listing on the loop is caught, one passed to to_thread or made in a nested sync def isn't",
    )
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


sys.exit(main())
