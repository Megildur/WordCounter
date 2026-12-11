"""Fails when a `from module import name` (relative or absolute, on any number of lines) names something the repo's own module no longer binds at module level (a local of the same name inside one of its functions doesn't count). Ruff's unused-import fix removes an import a module only passes on to others, and nothing but this or a crash at load time shows it (2026-12-09, Botzilla: removing re-exports broke ten imports and 76 tests, and emptying tests/voice_fakes.py broke the two TTS tests that star-import it). A file that star-imports a repo module must get from it every name it reads and doesn't bind itself. A module with a star import of its own or a module-level __getattr__ is taken to provide any name. Checks the tracked .py files of the current directory's repo."""

import ast
import builtins
import subprocess
import sys


def module_name(path):
    name = path[:-3].replace("/", ".")
    return name[: -len(".__init__")] if name.endswith(".__init__") else name


def bound_names(tree):
    names, anything = {"__file__", "__name__", "__doc__", "__spec__", "__package__", "__builtins__"}, False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                anything |= alias.name == "*"
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Global):
            names.update(node.names)
    anything |= any(isinstance(n, ast.FunctionDef) and n.name == "__getattr__" for n in tree.body)
    return names, anything


SCOPES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def provided_names(tree):
    """The names another module can import from this one: those bound at module level (inside if, try, with and for blocks too) and those a function declares `global`. A name bound only inside a function or class body, as an argument, a local or an attribute, is not one, or a module that loses a function would still pass for providing it because one of its functions has a local of the same name."""
    names, anything = {"__file__", "__name__", "__doc__", "__spec__", "__package__", "__builtins__"}, False
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, SCOPES):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                anything |= alias.name == "*"
                names.add(alias.asname or alias.name.split(".")[0])
        pending.extend(ast.iter_child_nodes(node))
    names.update(name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names)
    anything |= any(isinstance(n, ast.FunctionDef) and n.name == "__getattr__" for n in tree.body)
    return names, anything


def main():
    listed = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout.split("\n")
    files = [f for f in listed if f]
    trees = {f: ast.parse(open(f, encoding="utf-8-sig").read()) for f in files}
    modules = {module_name(f): f for f in files}
    provides = {m: provided_names(trees[f]) for m, f in modules.items()}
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
            if target not in provides and not node.level:
                # A test puts its own folder on sys.path, so `from voice_fakes import *` means tests/voice_fakes.py.
                target = f"{path.rpartition('/')[0].replace('/', '.')}.{target}"
            if target not in provides:
                continue
            names, anything = provides[target]
            if anything:
                continue
            if [alias.name for alias in node.names] == ["*"]:
                # Every name the file reads that it doesn't bind itself must come from the star-imported module.
                own, _ = bound_names(tree)
                used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
                for name in sorted(used - own - set(dir(builtins))):
                    checked += 1
                    if name not in names:
                        broken.append(
                            f"{path}:{node.lineno} reads {name}, which the star import from {target} no longer provides"
                        )
                continue
            for alias in node.names:
                checked += 1
                if alias.name in names or f"{target}.{alias.name}" in modules:
                    continue
                broken.append(f"{path}:{node.lineno} imports {alias.name} from {target}, which doesn't define it")
    print(f"{checked} imported names checked, {len(broken)} missing")
    for line in broken:
        print("  FAIL " + line)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
