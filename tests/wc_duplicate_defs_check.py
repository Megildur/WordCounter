"""Fails when a class or module defines the same function name twice, so the later one silently replaces the earlier (v4.1.3 shipped with two WordCounterDatabase._plan_activity and every message failed). Property setters and typing overloads are allowed. Pass repo roots as arguments; with none it checks the current directory."""

import ast
import pathlib
import sys

SKIP = {"venv", ".venv", ".git", "node_modules", "__pycache__", "scratch"}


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


def main(roots):
    found, files = [], 0
    for root in roots:
        for path in pathlib.Path(root).rglob("*.py"):
            if SKIP & set(path.parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            files += 1
            scan(tree.body, "", path, found)
    print(f"{files} files checked, {len(found)} duplicate definitions")
    for line in found:
        print("  " + line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["."]))
