"""Fails when a view that can time out, or that is redrawn in place, holds a DynamicItem.

discord.py keeps one list of DynamicItem classes for every message. A view that holds one beside ordinary controls takes the class off that list when it times out, is stopped, or is shown again without it (discord.py issue #10560), so that button then stops answering on every message in every server. WordCounter has no DynamicItem yet, and nearly all its views time out, so this reads the parsed code of every module to catch the first one put in the wrong place.

Run from the WordCounter repo root:
    python tests/wc_dynamic_items_check.py
"""

import ast
import asyncio
import re
import sys
from pathlib import Path

import discord
from discord.ext import commands

ROOT = Path(__file__).resolve().parent.parent
FAILS = []

# Functions that make a DynamicItem and give it to another function's view, with the function (or method) that makes that view: {"cogs/x.py:make_button": "cogs/x.py:card"}.
HANDED_ON: dict[str, str] = {}


def check(ok, label):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)


def called(call):
    """The name a call is made by, without what it hangs off."""
    return getattr(call.func, "id", None) or getattr(call.func, "attr", "")


def calls_in(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def base_names(node):
    return re.findall(r"\w+", " ".join(ast.unparse(base) for base in node.bases))


class Code:
    """Every class and function of some parsed files."""

    def __init__(self, sources):
        self.classes = {}
        self.scopes = {}
        for path, text in sources.items():
            for node in ast.parse(text).body:
                if isinstance(node, ast.ClassDef):
                    self.classes.setdefault(node.name, []).append(node)
                self._add(path, node, "")
        self.items = self._below("DynamicItem")
        self.views = self._below("LayoutView") | self._below("View") | {"LayoutView", "View"}

    def _add(self, path, node, inside):
        """A module's functions, its view classes whole, and any other class by its methods."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self.scopes[f"{path}:{inside}{node.name}"] = node
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                self._add(path, child, f"{node.name}.")

    def _below(self, top):
        found = {top}
        while more := {
            n for n, nodes in self.classes.items() if n not in found and any(found & set(base_names(c)) for c in nodes)
        }:
            found |= more
        return found - {top}

    def is_view(self, node):
        return isinstance(node, ast.ClassDef) and node.name in self.views

    def makers(self):
        """The view classes, functions and methods that make a DynamicItem, leaving out the items themselves."""
        for name, node in self.scopes.items():
            owner = name.split(":")[1].split(".")[0]
            if owner in self.items or (owner in self.views and not self.is_view(node)):
                continue
            if isinstance(node, ast.ClassDef) and not self.is_view(node):
                continue
            if any(called(call) in self.items for call in calls_in(node)):
                yield name, node

    def lasts(self, node):
        """Whether every view this makes (or, for a view class, is) never times out. None when it makes no view."""
        if isinstance(node, ast.ClassDef):
            starts = [c for c in calls_in(node) if ast.unparse(c.func) == "super().__init__"]
            told = [k.value for c in starts for k in c.keywords if k.arg == "timeout"]
            if told:
                return all(ast.unparse(value) == "None" for value in told)
            above = [c for base in base_names(node) for c in self.classes.get(base, []) if self.is_view(c)]
            return bool(above) and all(self.lasts(c) for c in above)
        made = [c for c in calls_in(node) if called(c) in ("LayoutView", "View")]
        if not made:
            return None
        return all(any(k.arg == "timeout" and ast.unparse(k.value) == "None" for k in c.keywords) for c in made)

    def redrawn(self, node):
        """The methods of a view class that empty it and are called from anywhere but its `__init__` (or a base's)."""
        if not isinstance(node, ast.ClassDef):
            return []
        family = [node, *(c for base in base_names(node) for c in self.classes.get(base, []) if self.is_view(c))]
        methods = [m for c in family for m in c.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        empties = {m.name for m in methods if any(called(c) in ("clear_items", "remove_item") for c in calls_in(m))}
        return sorted(
            {m.name for m in methods if m.name != "__init__" and any(called(c) in empties for c in calls_in(m))}
        )

    def problems(self, handed_on):
        for name, node in self.makers():
            lasts = self.lasts(node)
            if lasts is None:
                holder = self.scopes.get(handed_on.get(name, ""))
                if holder is None:
                    yield f"{name} makes a DynamicItem for a view made elsewhere: say where in HANDED_ON"
                    continue
                lasts = self.lasts(holder)
            if not lasts:
                yield f"{name} puts a DynamicItem in a view that can time out"
            for method in self.redrawn(node):
                yield f"{name}.{method} redraws a view that holds a DynamicItem in place"


def every_module():
    files = [*ROOT.glob("*.py"), *(ROOT / "cogs").rglob("*.py"), *(ROOT / "web").rglob("*.py")]
    # The shims build one to look at how discord.py treats it, and never send it.
    code = Code(
        {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in files if p.name != "discord_shims.py"}
    )
    problems = list(code.problems(HANDED_ON))
    check(not problems, f"no view that times out or is redrawn holds a DynamicItem {problems}")
    seen = {"AuthorOnlyView", "SectionMenu", "ButtonPaginator"} & code.views
    check(len(seen) == 3 and len(code.scopes) > 500, f"the scan sees the bot's views ({sorted(seen)})")
    makers = dict(code.makers())
    stale = [name for name in HANDED_ON if name not in makers]
    check(not stale, f"HANDED_ON names only what makes a DynamicItem {stale}")


ITEM = """
class Forever(discord.ui.DynamicItem[discord.ui.Button], template="x"):
    pass
"""
BAD = {
    "a view with a timeout": "def card():\n    view = discord.ui.LayoutView(timeout=60)\n    view.add_item(Forever(1))\n",
    "a view with the default timeout": "def card():\n    view = discord.ui.LayoutView()\n    view.add_item(Forever(1))\n",
    "a panel class": "class Panel(discord.ui.LayoutView):\n    def __init__(self):\n        super().__init__(timeout=PANEL)\n        self.add_item(Forever(1))\n",
    "a panel whose base sets the timeout": "class Base(discord.ui.LayoutView):\n    def __init__(self):\n        super().__init__(timeout=9)\nclass Panel(Base):\n    def draw(self):\n        self.add_item(Forever(1))\n",
    "a view made elsewhere": "def button():\n    return Forever(1)\n",
    "a card redrawn in place": "class Card(discord.ui.LayoutView):\n    def __init__(self):\n        super().__init__(timeout=None)\n        self.draw()\n    def draw(self):\n        self.clear_items()\n        self.add_item(Forever(1))\n    def turn(self):\n        self.draw()\n",
}
GOOD = "class Card(discord.ui.LayoutView):\n    def __init__(self):\n        super().__init__(timeout=None)\n        self.draw()\n    def draw(self):\n        self.clear_items()\n        self.add_item(Forever(1))\ndef card():\n    view = discord.ui.LayoutView(timeout=None)\n    view.add_item(Forever(1))\n"


def the_scan_itself():
    for name, text in BAD.items():
        check(len(list(Code({"x.py": ITEM + text}).problems({}))) == 1, f"the scan finds {name}")
    check(list(Code({"x.py": ITEM + GOOD}).problems({})) == [], "the scan passes cards that stay up")


class Forever(discord.ui.DynamicItem[discord.ui.Button], template=r"wcforever:(?P<n>[0-9]+)"):
    def __init__(self, n):
        super().__init__(discord.ui.Button(label="Forever", custom_id=f"wcforever:{n}"))


async def what_discord_py_does():
    """discord.py still forgets the class. When this fails, issue #10560 is fixed and this file can go."""
    store = commands.Bot(command_prefix="!", intents=discord.Intents.none())._connection._view_store
    store.add_dynamic_items(Forever)
    view = discord.ui.LayoutView(timeout=60)
    view.add_item(discord.ui.ActionRow(Forever(1), discord.ui.Button(label="Next", custom_id="next")))
    store.add_view(view, 555)
    check(Forever in store._dynamic_items.values(), "discord.py knows the class while the view is up")
    view.stop()
    check(
        Forever not in store._dynamic_items.values(),
        "and forgets it with the view (if this fails, issue #10560 is fixed and this file can go)",
    )


if __name__ == "__main__":
    every_module()
    the_scan_itself()
    asyncio.run(what_discord_py_does())
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)
