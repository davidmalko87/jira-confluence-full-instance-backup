"""
Offline checks of the project's own rules for its source.

Console output is ASCII-only (CONTRIBUTING, "Ground rules"): on an old Windows
code page anything else shows up garbled. Notification texts may use Unicode.
"""
import ast
from pathlib import Path

import pytest

MODULES = sorted((Path(__file__).resolve().parents[1] / "backup").glob("*.py"))
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _docstrings(tree):
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, *FUNCTIONS))]
    return {id(n.body[0].value) for n in nodes
            if n.body and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)}


def _non_ascii(tree, skip=frozenset()):
    return [f"line {n.lineno}: {n.value[:60]!r}" for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and not n.value.isascii() and id(n) not in skip]


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_console_text_is_ascii(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if path.name != "notify.py":
        assert _non_ascii(tree, _docstrings(tree)) == []
        return
    for call in ast.walk(tree):          # here only what is printed or raised, not the messages
        if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(
                call.func, "attr", "")) in ("print", "exit", "RuntimeError", "add_argument"):
            assert _non_ascii(call) == []


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_functions_have_type_hints(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, FUNCTIONS):
            args = node.args
            named = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            bare = [a.arg for a in named
                    if a and a.annotation is None and a.arg not in ("self", "cls")]
            assert node.returns is not None and not bare, f"{node.name}, line {node.lineno}: {bare}"
