"""Fails when a `from module import name` (relative or absolute, on any number of lines) names something the repo's own module no longer binds. Ruff's unused-import fix removes an import a module only passes on to others, and nothing but this or a crash at load time shows it (2026-12-09, Botzilla: removing re-exports broke ten imports and 76 tests). A module with a star import or a module-level __getattr__ is taken to provide any name. Checks the tracked .py files of the current directory's repo."""

import ast
import subprocess
import sys


def module_name(path):
    name = path[:-3].replace("/", ".")
    return name[: -len(".__init__")] if name.endswith(".__init__") else name


def bound_names(tree):
    names, anything = set(), False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                anything |= alias.name == "*"
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Global):
            names.update(node.names)
    anything |= any(isinstance(n, ast.FunctionDef) and n.name == "__getattr__" for n in tree.body)
    return names, anything


def main():
    listed = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout.split("\n")
    files = [f for f in listed if f]
    trees = {f: ast.parse(open(f, encoding="utf-8-sig").read()) for f in files}
    modules = {module_name(f): f for f in files}
    provides = {m: bound_names(trees[f]) for m, f in modules.items()}
    broken, checked = [], 0
    for path, tree in trees.items():
        me = module_name(path)
        package = me if path.endswith("__init__.py") else me.rpartition(".")[0]
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                base = package
                for _ in range(node.level - 1):
                    base = base.rpartition(".")[0]
                target = f"{base}.{node.module}" if node.module else base
            else:
                target = node.module
            if target not in provides:
                continue
            names, anything = provides[target]
            for alias in node.names:
                checked += 1
                if alias.name == "*" or anything or alias.name in names or f"{target}.{alias.name}" in modules:
                    continue
                broken.append(f"{path}:{node.lineno} imports {alias.name} from {target}, which doesn't define it")
    print(f"{checked} imported names checked, {len(broken)} missing")
    for line in broken:
        print("  FAIL " + line)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
