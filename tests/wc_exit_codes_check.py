"""Every suite in this folder exits with an error when one of its checks fails, so a suite run on its own can't look green while it prints FAIL. It reads the parsed code: which lists or counters a suite's checks record a failure in (its own, or those of a helper file it imports), and whether an exit code, a raise or an assert depends on each of them. A check that can't fail (`or True`, an assert on a tuple) fails here too. Made-up suites of each style, right and wrong, are read first, so a rule that stops matching fails here instead of passing everything. Botzilla's tests/test_exit_codes.py is the same.

Run from the repo root: python tests/wc_exit_codes_check.py
"""

import ast
import pathlib
import re
import sys

TESTS = pathlib.Path(__file__).resolve().parent
FOLDERS = (TESTS, TESTS / "helpers")
SUITES = "wc_*_check.py"

FAILS = []
FAIL_TEXT = re.compile(r"\s*FAIL\b")
EXITS = {"sys.exit", "os._exit", "SystemExit", "exit", "quit"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SAFE = {"bool": bool, "len": len, "int": int, "min": min, "max": max, "sum": sum, "any": any, "all": all}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def prints_fail(node):
    """Whether the node prints a line that starts with FAIL (the totals say FAILED, which doesn't count)."""
    return any(
        isinstance(call, ast.Call)
        and ast.unparse(call.func) == "print"
        and any(isinstance(n, ast.Constant) and FAIL_TEXT.match(str(n.value)) for n in ast.walk(call))
        for call in ast.walk(node)
    )


def recorded(statement):
    """The name a statement records something in (`X.append(...)`, `X.add(...)`, `X += ...`), or None."""
    if isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name):
        return statement.target.id
    call = statement.value if isinstance(statement, ast.Expr) else None
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in ("append", "add"):
        return call.func.value.id if isinstance(call.func.value, ast.Name) else None
    return None


def recorded_beside(block, in_if):
    """The names a list of statements records failures in: what is written right after a line that prints FAIL, there or in an `if` of its own, or right before one in an `if` (elsewhere, a line before it can be about anything)."""
    found = set()
    for first, second in zip(block, block[1:], strict=False):
        if prints_fail(first):
            found |= {recorded(s) for s in (second.body if isinstance(second, ast.If) else [second])}
        if in_if and prints_fail(second):
            found.add(recorded(first))
    return found - {None}


class Module:
    """One parsed test file: where it records failures, what it takes from other test files, and what its names and functions can hold."""

    def __init__(self, name, source, load):
        self.name, self.load = name, load
        self.nodes = list(ast.walk(ast.parse(source)))
        self.parents = {child: node for node in self.nodes for child in ast.iter_child_nodes(node)}
        self.functions, self.values, self.imported, self.aliases = {}, {}, {}, {}
        # Worked out once each: a function's stores, and whether a name or function tells of a failure.
        self.stores, self.recorded_by, self.told = set(), {}, {}
        for node in self.nodes:
            if isinstance(node, FUNCTIONS):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.values.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.take(node)
            elif isinstance(node, ast.Import):
                self.aliases.update({alias.asname or alias.name: alias.name for alias in node.names})
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if isinstance(block, list):
                    self.stores |= recorded_beside(block, isinstance(node, ast.If))

    def take(self, node):
        """Notes what a `from file import ...` brings in; a `*` brings in what that file defines and imports itself."""
        for alias in node.names:
            other = self.load(node.module) if alias.name == "*" else None
            if other:
                self.imported.update({name: (other.name, name) for name in (*other.functions, *other.values)})
                self.imported.update(other.imported)
                self.aliases.update(other.aliases)
            elif alias.name != "*":
                self.imported[alias.asname or alias.name] = (node.module, alias.name)

    def origin(self, node):
        """(file, name) of what a name or an `alias.name` stands for, followed through imports to the test file that defines it, or None when it isn't from one."""
        if isinstance(node, ast.Name):
            if node.id not in self.imported:
                # `check = F.check` is that file's check.
                given = [v for v in self.values.get(node.id, []) if isinstance(v, ast.Attribute)]
                return (self.origin(given[0]) if given else None) or (self.name, node.id)
            file, name = self.imported[node.id]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.aliases:
            file, name = self.aliases[node.value.id], node.attr
        else:
            return None
        other = self.load(file)
        return other.origin(ast.Name(name)) if other else None

    def store(self, node):
        """The store a name or an `alias.name` stands for, as (file, name), or None."""
        where = self.origin(node)
        module = self.load(where[0]) if where else None
        return where if module and where[1] in module.stores else None

    def records(self, function):
        """The stores a function of this file records failures in, through the functions it calls too."""
        if function not in self.recorded_by:
            found = self.recorded_by[function] = set()
            for part in (part for node in self.functions.get(function, []) for part in ast.walk(node)):
                if isinstance(part, ast.stmt) and recorded(part) in self.stores:
                    found.add((self.name, recorded(part)))
                elif isinstance(part, ast.Call):
                    found |= self.called(part)
        return self.recorded_by[function]

    def called(self, call):
        """The stores a call records failures in."""
        where = self.origin(call.func)
        module = self.load(where[0]) if where else None
        return module.records(where[1]) if module else set()

    def all_stores(self):
        """Every store this suite's checks record a failure in, its own and those of the helpers it calls."""
        found = {(self.name, name) for name in self.stores}
        for node in self.nodes:
            if isinstance(node, ast.Call):
                found |= self.called(node)
        return found

    def guards(self, node):
        """The conditions a statement runs under, as (condition, whether it has to hold), up to its own function."""
        while node in self.parents and not isinstance(node, FUNCTIONS):
            above = self.parents[node]
            if isinstance(above, ast.If) and node is not above.test:
                yield above.test, node in above.body
            node = above

    def failing(self, part, store):
        """Whether a name, an `alias.name` or a call stands for a failure when `store` holds one: it is the store itself, a name given a value that tells, or a function that returns one."""
        found = self.store(part)
        if found:
            return found == store
        if isinstance(part, ast.Call) and ast.unparse(part.func) == "asyncio.run" and part.args:
            return self.failing(part.args[0], store)
        if isinstance(part, ast.Name):
            answers = [(value, value) for value in self.values.get(part.id, [])]
            key = (part.id, store)
        elif isinstance(part, ast.Call) and isinstance(part.func, ast.Name):
            nodes = [node for function in self.functions.get(part.func.id, []) for node in ast.walk(function)]
            answers = [(node.value, node) for node in nodes if isinstance(node, ast.Return) and node.value]
            key = (part.func.id + "()", store)
        else:
            return False
        if key not in self.told:
            self.told[key] = False
            self.told[key] = any(self.tells(value, store, node) for value, node in answers)
        return self.told[key]

    def outcome(self, expression, store, holding):
        """What an expression comes to while `store` holds `holding` and every other store is empty (None when it depends on something else), and whether it reads the store at all."""
        module, read = self, []

        class Fill(ast.NodeTransformer):
            def visit(self, part):
                if isinstance(part, (ast.Name, ast.Attribute, ast.Call)):
                    if module.failing(part, store):
                        read.append(part)
                        return ast.parse(repr(holding), mode="eval").body
                    if module.store(part):
                        return ast.parse(repr(type(holding)()), mode="eval").body
                return self.generic_visit(part)

        filled = Fill().visit(ast.parse(ast.unparse(expression), mode="eval"))
        try:
            return eval(compile(ast.fix_missing_locations(filled), "exit", "eval"), {"__builtins__": SAFE}), bool(read)
        except Exception:
            return None, bool(read)

    def tells(self, value, store, node):
        """Whether `value`, reached where `node` stands, comes out as a failure when `store` holds one (in a list, or as a count): it counts as true, and it or a condition around it reads the store."""
        for holding in (["failed"], 1):
            result, read = self.outcome(value, store, holding)
            if not result:
                continue
            reached = True
            for condition, holds in self.guards(node):
                met, reads = self.outcome(condition, store, holding)
                read |= reads
                reached &= not reads or bool(met) == holds
            if read and reached:
                return True
        return False

    def endings(self):
        """Everything that ends the process with a code or an error, as (what decides it, the node)."""
        for node in self.nodes:
            if isinstance(node, ast.Call) and ast.unparse(node.func) in EXITS:
                yield (node.args[0] if node.args else ast.Constant(0)), node
            elif isinstance(node, ast.Assert):
                yield ast.UnaryOp(ast.Not(), node.test), node
            elif isinstance(node, ast.Raise) and node.exc and not ast.unparse(node.exc).startswith("SystemExit"):
                yield ast.Constant(1), node


def problems(module):
    """Why a suite could pass with a failed check, as a list of sentences."""
    found = []
    endings, stores = list(module.endings()), module.all_stores()
    for file, name in sorted(stores):
        if not any(module.tells(value, (file, name), node) for value, node in endings):
            found.append(f"no exit code depends on {name}" + (f" of {file}.py" if file != module.name else ""))
    calls = [(ast.unparse(node.func), node) for node in module.nodes if isinstance(node, ast.Call)]
    # unittest.main() exits by itself, unless it is told not to: then the exit code has to ask its result.
    unittests = [{k.arg for k in node.keywords} for name, node in calls if name == "unittest.main"]
    asked = any("wasSuccessful" in ast.unparse(value) for value, _ in endings)
    # A raise doesn't count here, because a suite's stand-ins raise too.
    decided = any(
        not isinstance(value, ast.Constant) or (value.value and list(module.guards(node)))
        for value, node in endings
        if not isinstance(node, ast.Raise)
    )
    if any("exit" in keywords for keywords in unittests) and not asked:
        found.append("unittest is told not to exit, and no exit code asks its result")
    elif not stores and not decided and not unittests:
        found.append("nothing in it can end with an error")
    if "os._exit" in dict(calls) and "sys.stdout.flush" not in dict(calls):
        found.append("os._exit drops the FAIL lines that weren't written out yet: call sys.stdout.flush() before it")
    for node in module.nodes:
        if isinstance(node, ast.Assert):
            tested = node.test
            if isinstance(tested, ast.Tuple) and tested.elts:
                found.append(f"line {node.lineno}: an assert on a tuple always passes")
        elif isinstance(node, ast.Call) and node.args and module.called(node):
            tested = node.args[0]
        else:
            continue
        if isinstance(tested, ast.BoolOp) and isinstance(tested.op, ast.Or):
            always = [v.value for v in tested.values if isinstance(v, ast.Constant) and v.value]
            if always:
                found.append(f"line {node.lineno}: `or {always[0]!r}` makes the check always pass")
    return found


def loader(sources=None):
    """Returns load(name), which parses a test file once and gives its Module, or None for anything that isn't a file of this folder or its helpers. `sources` holds made-up files by name instead."""
    kept = {}

    def load(name):
        if name not in kept:
            kept[name] = None
            if sources is not None:
                source = sources.get(name)
            else:
                path = next((folder / f"{name}.py" for folder in FOLDERS if (folder / f"{name}.py").is_file()), None)
                source = path.read_text(encoding="utf-8") if path else None
            if source is not None:
                kept[name] = Module(name, source, load)
        return kept[name]

    return load


OWN = 'FAILS = []\ndef check(cond, msg):\n    print(("PASS " if cond else "FAIL ") + msg)\n    if not cond:\n        FAILS.append(msg)\n'
HELPER = OWN + "def fits(view):\n    check(len(view) < 40, 'fits')\n"
ONE = "check(1 == 1, 'adds up')\n"
MAIN = "async def main():\n    " + ONE
LOOP = "failed = 0\nfor n in (1, 2):\n    if n > 2:\n        failed += 1\n        print('FAIL', n)\n"
RIGHT = {
    "exit at the end": OWN + ONE + "sys.exit(1 if FAILS else 0)\n",
    "exit with a bool": OWN + ONE + "raise SystemExit(bool(FAILS))\n",
    "exit behind an if": OWN + ONE + "if FAILS:\n    print('bad')\n    sys.exit(1)\n",
    "main returns the code": OWN + MAIN + "    return 1 if FAILS else 0\nsys.exit(asyncio.run(main()))\n",
    "main returns 1 early": OWN
    + MAIN
    + "    if FAILS:\n        return 1\n    return 0\nsys.exit(asyncio.run(main()))\n",
    "the code in a name": OWN + MAIN + "    return 1 if FAILS else 0\ncode = asyncio.run(main())\nsys.exit(code)\n",
    "os._exit inside main": OWN
    + MAIN
    + "    sys.stdout.flush()\n    os._exit(1 if FAILS else 0)\nasyncio.run(main())\n",
    "a raise at the end": OWN + ONE + "if FAILS:\n    raise AssertionError(FAILS)\n",
    "an assert at the end": OWN + ONE + "assert not FAILS\n",
    "a counter": "bad = 0\ndef check(ok, label):\n    global bad\n    print(('PASS ' if ok else 'FAIL ') + label)\n    bad += not ok\n"
    + ONE
    + "sys.exit(1 if bad else 0)\n",
    "a counter in a loop": LOOP + "sys.exit(bool(failed))\n",
    "a helper's list": "from helper import FAILS, check\n" + ONE + "sys.exit(1 if FAILS else 0)\n",
    "a helper by its module": "import helper as F\nF.fits('')\nsys.exit(1 if F.FAILS else 0)\n",
    "a helper by a star": "from helper import *\n" + ONE + "sys.exit(1 if FAILS else 0)\n",
    "both lists": "import helper as F\n" + OWN + ONE + "F.fits('')\nfailed = FAILS + F.FAILS\nsys.exit(bool(failed))\n",
    "plain asserts": "assert 1 + 1 == 2, 'adds up'\n",
    "unittest": "class T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\nunittest.main(verbosity=2)\n",
}
WRONG = {
    "only prints the total": OWN + ONE + "print('ALL PASSED' if not FAILS else f'FAILED {len(FAILS)}')\n",
    "main's code is dropped": OWN + MAIN + "    return 1 if FAILS else 0\nasyncio.run(main())\n",
    "always exits 0": OWN + ONE + "sys.exit(0)\n",
    "exits 0 when it fails": OWN + ONE + "sys.exit(0 if FAILS else 1)\n",
    "exits 1 when nothing failed": OWN + ONE + "if not FAILS:\n    raise SystemExit(1)\n",
    "a counter nobody reads": LOOP + "print(failed)\n",
    "a helper's list nobody reads": "from helper import FAILS, check\n" + ONE + "print(len(FAILS))\n",
    "a star nobody reads": "from helper import *\n" + ONE,
    "a helper that checks inside": "import helper as F\n" + OWN + ONE + "F.fits('')\nsys.exit(1 if FAILS else 0)\n",
    "os._exit with lines unwritten": OWN + MAIN + "    os._exit(1 if FAILS else 0)\nasyncio.run(main())\n",
    "unittest told not to exit": "class T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\nunittest.main(exit=False)\n",
    "or True": OWN + "check(1 == 2 or True, 'a')\nsys.exit(1 if FAILS else 0)\n",
    "an assert on a tuple": "assert (1 == 2, 'adds up')\n",
    "no check at all": "print('ALL PASSED')\n",
}


def main():
    for style, source in RIGHT.items():
        found = problems(loader({"suite": source, "helper": HELPER})("suite"))
        check(not found, f"a suite that ends well is accepted: {style} ({found})")
    for style, source in WRONG.items():
        found = problems(loader({"suite": source, "helper": HELPER})("suite"))
        check(len(found) == 1, f"a suite that can pass by accident is caught: {style} ({found})")

    load = loader()
    suites = sorted(path.stem for path in TESTS.glob(SUITES))
    recording = sum(bool(load(name).all_stores()) for name in suites)
    check(
        recording > len(suites) * 0.8, f"the scan finds where the suites record failures ({recording} of {len(suites)})"
    )
    found = [f"{name}.py: {problem}" for name in suites for problem in problems(load(name))]
    for line in found:
        check(False, line)
    check(not found, f"every suite ends with an error when a check fails ({len(suites)} read)")
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
