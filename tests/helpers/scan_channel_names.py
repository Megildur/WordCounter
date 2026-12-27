"""Finds the places in a file that write a channel's or category's name without asking whether Discord hides that channel. It reads the parsed code, never the text, and is the same file in both bots.

An expression counts as a channel by what it is called (`channel`, `hub`, `log_channel`), by the attribute or lookup it comes from (`.category`, `get_channel(...)`, a loop over `guild.text_channels`) or by its annotation. Three ways of writing its name are found: `.name`, `getattr(x, "name", ...)`, and the channel itself inside `str()` or an f-string, which discord.py writes as the name. A place is fine when the function it is in, or one around it, also asks about that same expression. It doesn't check that the question comes first or that its answer is used, and what goes only to the log is skipped.
"""

import ast
import re
from typing import NamedTuple

NAMED = re.compile(r"^(?:.*_)?(?:channel|ch|thread|parent|category|hub)$")
ATTRIBUTES = {"channel", "category", "parent", "voice_channel", "text_channel"}
LOOKUPS = {"get_channel", "get_channel_or_thread", "get_thread", "fetch_channel", "picked_channel", "resolve"}
LISTS = {"channels", "text_channels", "voice_channels", "stage_channels", "forums", "categories", "threads"}
ANNOTATED = re.compile(r"\b(?:\w*Channel|Thread)\b")
NOT_A_CHANNEL = re.compile(r"\b(?:ChannelSelect|ChannelType|ChannelOption)\b")
ASKS = {"is_obfuscated_channel", "is_hidden", "member_can_see"}
LOG_CALLS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


class Told(NamedTuple):
    """One place that writes a channel's name: its function (`Class.method`), its line, and the channel as the code spells it."""

    where: str
    line: int
    channel: str


def _called(node: ast.AST) -> str:
    """The last part of what a call calls (`guild.get_channel(...)` gives `get_channel`), or nothing."""
    if not isinstance(node, ast.Call):
        return ""
    return getattr(node.func, "attr", None) or getattr(node.func, "id", "")


def _bare(node: ast.AST) -> ast.AST:
    """The expression without an `await`, a `:=` or an `or` fallback around it."""
    while True:
        if isinstance(node, ast.Await | ast.NamedExpr):
            node = node.value
        elif isinstance(node, ast.BoolOp):
            node = node.values[0]
        else:
            return node


def _is_text(node: ast.AST) -> bool:
    """Whether the expression is text by the way it is written: a string, a mention, or a choice with one of them."""
    node = _bare(node)
    if isinstance(node, ast.IfExp):
        return _is_text(node.body) or _is_text(node.orelse)
    if isinstance(node, ast.Attribute):
        return node.attr == "mention"
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


class _Reader(ast.NodeVisitor):
    def __init__(self) -> None:
        self.names: list[str] = []
        self.known: list[dict[str, bool]] = [{}]
        self.asked: list[set[str]] = [set()]
        self.found: list[Told] = []

    def is_channel(self, node: ast.AST) -> bool:
        node = _bare(node)
        if isinstance(node, ast.IfExp):
            return self.is_channel(node.body) or self.is_channel(node.orelse)
        if isinstance(node, ast.Name):
            for names in reversed(self.known):
                if node.id in names:
                    return names[node.id]
            return bool(NAMED.match(node.id))
        if isinstance(node, ast.Attribute):
            return node.attr in ATTRIBUTES or bool(NAMED.match(node.attr))
        return _called(node) in LOOKUPS

    def is_list(self, node: ast.AST) -> bool:
        """Whether going through this gives channels, also when it is sorted, sliced or copied first."""
        node = _bare(node)
        if isinstance(node, ast.Call) and _called(node) in {"sorted", "list", "tuple", "reversed", "set"} and node.args:
            return self.is_list(node.args[0])
        if isinstance(node, ast.Subscript):
            return self.is_list(node.value)
        return isinstance(node, ast.Attribute) and node.attr in LISTS

    def learn(self, target: ast.AST, is_channel: bool, value: ast.AST | None = None) -> None:
        """Remembers what a name holds: a channel, or text that is written out already (`hub = f"<#{hub_id}>"`), whatever the name says. An ID in a list of channels (`for channel_id in rule.channels`) is neither."""
        if not isinstance(target, ast.Name):
            return
        if is_channel and not target.id.endswith("id"):
            self.known[-1][target.id] = True
        elif target.id.endswith("id") or (value is not None and _is_text(value)):
            self.known[-1][target.id] = False

    def _tell(self, node: ast.AST, channel: ast.AST) -> None:
        spelled = ast.unparse(_bare(channel))
        if not any(spelled in asked for asked in self.asked):
            self.found.append(Told(".".join(self.names) or "the file itself", node.lineno, spelled))

    def _inside(self, node: ast.AST) -> None:
        """Reads one function with the channels it is given and the questions it asks."""
        known: dict[str, bool] = {}
        spec = node.args
        for given in (*spec.posonlyargs, *spec.args, *spec.kwonlyargs):
            if given.annotation is not None:
                written = ast.unparse(given.annotation)
                if ANNOTATED.search(written):
                    known[given.arg] = not NOT_A_CHANNEL.search(written)
        self.known.append(known)
        self.asked.append(
            {ast.unparse(_bare(given)) for call in ast.walk(node) if _called(call) in ASKS for given in call.args}
        )
        self.generic_visit(node)
        self.asked.pop()
        self.known.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.names.append(node.name)
        self.generic_visit(node)
        self.names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.names.append(node.name)
        self._inside(node)
        self.names.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._inside(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self.learn(target, self.is_channel(node.value), node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.learn(node.target, self.is_channel(node.value))
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self.learn(node.target, self.is_list(node.iter))
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def _comprehension(self, node: ast.AST) -> None:
        for part in node.generators:
            self.learn(part.target, self.is_list(part.iter))
        self.generic_visit(node)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "name" and isinstance(node.ctx, ast.Load) and self.is_channel(node.value):
            self._tell(node, node.value)
        self.generic_visit(node)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        if self.is_channel(node.value):
            self._tell(node, node.value)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        called = _called(node)
        if called in LOG_CALLS and "log" in ast.unparse(node.func).lower():
            return
        if called == "getattr" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
            if node.args[1].value == "name" and self.is_channel(node.args[0]):
                self._tell(node, node.args[0])
        if called == "str" and node.args and self.is_channel(node.args[0]):
            self._tell(node, node.args[0])
        self.generic_visit(node)


def told_names(code: str) -> list[Told]:
    """Every place in this code that writes a channel's name without asking about that channel, in the order they are written."""
    reader = _Reader()
    reader.visit(ast.parse(code))
    return reader.found
