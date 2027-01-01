"""Shrink-only ceilings on broad exception handlers in production packages."""

import ast
from collections import Counter
from pathlib import Path

# (all broad handlers, subset also catching process control exceptions).
# Nested budgets keep the OCR request boundary separate from older plugins.
BROAD_EXCEPT_BUDGET = {
    "adapters": (55, 10),
    "adapters/ocr": (32, 0),
    "adapters/ocr/service": (2, 0),
    "adapters/ocr/engines/registry.py": (0, 0),
    "tools": (7, 3),
    "ops": (3, 2),
    "extensions": (5, 0),
}


def broad_counts(source: str) -> tuple[int, int]:
    broad = control = 0
    for handler in ast.walk(ast.parse(source)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        if handler.type is None:
            broad += 1
            control += 1
            continue
        names = {node.id for node in ast.walk(handler.type) if isinstance(node, ast.Name)}
        names.update(node.attr for node in ast.walk(handler.type) if isinstance(node, ast.Attribute))
        if "BaseException" in names:
            control += 1
            broad += 1
        elif "Exception" in names:
            broad += 1
    return broad, control


def check_exception_budget(root: Path) -> None:
    broad: Counter[str] = Counter()
    control: Counter[str] = Counter()
    for package in ("adapters", "tools", "ops", "extensions"):
        for path in (root / package).rglob("*.py"):
            total, critical = broad_counts(path.read_text(encoding="utf-8"))
            for scope in BROAD_EXCEPT_BUDGET:
                if path.is_relative_to(root / scope):
                    broad[scope] += total
                    control[scope] += critical
    for scope, (limit, critical_limit) in BROAD_EXCEPT_BUDGET.items():
        if broad[scope] > limit or control[scope] > critical_limit:
            raise SystemExit(
                f"Repo check failed: {scope} broad handlers {broad[scope]}/{limit}, "
                f"including bare or BaseException {control[scope]}/{critical_limit}"
            )
