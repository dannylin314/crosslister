"""No class may define the same method twice.

A second `_form_values` silently shadowed the first, so a draft-completion
check read the wrong three fields and reported filled fields as missing.
Python accepts this happily; nothing but a test will catch it.
"""
import ast
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent / "app"
SOURCES = sorted(ROOT.rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.name))
def test_no_class_defines_a_method_twice(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        seen = {}
        for child in node.body:
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # A property and its setter legitimately share a name.
            decorators = {ast.unparse(d) for d in child.decorator_list}
            if any(".setter" in d or ".getter" in d or "overload" in d
                   for d in decorators):
                continue
            if child.name in seen:
                pytest.fail(
                    f"{path.name}: {node.name}.{child.name} defined twice "
                    f"(lines {seen[child.name]} and {child.lineno}) — the second "
                    f"silently wins")
            seen[child.name] = child.lineno
