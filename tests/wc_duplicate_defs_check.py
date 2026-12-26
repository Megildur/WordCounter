"""Fails when a class or module defines the same function name twice, so the later one silently replaces the earlier (v4.1.3 shipped with two WordCounterDatabase._plan_activity and every message failed), and when a file can't be parsed. Property setters and typing overloads are allowed. Reads the files git tracks, or the ones it is given as arguments."""

import ast
import pathlib
import subprocess
import sys

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def allowed(node):
    for dec in node.decorator_list:
        text = ast.unparse(dec)
        if text.endswith((".setter", ".deleter", ".getter")) or text in ("overload", "typing.overload"):
            return True
    return False


def scan(body, where, path, found):
    seen = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not allowed(node):
            if node.name in seen:
                found.append(f"{path}:{node.lineno} {where}{node.name} (first at line {seen[node.name]})")
            else:
                seen[node.name] = node.lineno
        if isinstance(node, ast.ClassDef):
            scan(node.body, f"{where}{node.name}.", path, found)


def problems(source, path):
    """The names a file defines twice, or why it can't be read."""
    found = []
    try:
        scan(ast.parse(source).body, "", path, found)
    except (SyntaxError, ValueError) as error:
        found.append(f"{path} can't be parsed: {error}")
    return found


def main(files):
    if not files:
        listed = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout
        files = listed.splitlines()
        check(len(files) > 100, f"the scan reads every tracked Python file ({len(files)})")
    found = [line for file in files for line in problems(pathlib.Path(file).read_bytes(), file)]
    check(not found, f"no class or module defines one name twice ({found})")

    twice = b"class A:\n    def a(self): ...\n    @property\n    def b(self): ...\n    @b.setter\n    def b(self, v): ...\n    async def a(self): ...\n"
    check(
        problems(twice, "made_up") == ["made_up:7 A.a (first at line 2)"],
        "a method defined twice is caught, a property's setter isn't",
    )
    check(
        len(problems(b"def a(:\n", "made_up")) == 1 and len(problems(b"a = '\xff'\n", "made_up")) == 1,
        "a file that can't be parsed is caught, not passed over",
    )
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
