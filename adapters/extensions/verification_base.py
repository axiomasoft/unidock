"""Domain-neutral typed verification diagnostic and rule registry base classes."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

CtxT = TypeVar("CtxT")


@dataclass(frozen=True)
class VerificationDiagnostic:
    """Typed diagnostic emitted by any deterministic domain verification rule."""

    code: str
    level: int
    severity: str
    message: str
    non_reaskable: bool = False
    row_index: int | None = None
    expected: str | None = None
    actual: str | None = None
    delta: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "level": self.level,
            "severity": self.severity,
            "message": self.message,
            "non_reaskable": self.non_reaskable,
            "row_index": self.row_index,
            "expected": self.expected,
            "actual": self.actual,
            "delta": self.delta,
        }


@dataclass(frozen=True)
class VerificationRule(Generic[CtxT]):
    """Typed declarative rule binding a rule_id, verification level, and checker callable."""

    rule_id: str
    level: int
    fn: Callable[[CtxT], list[VerificationDiagnostic]]


class VerificationRuleRegistry(Generic[CtxT]):
    """Ordered registry executing typed verification rules over a domain context."""

    def __init__(self, rules: Sequence[VerificationRule[CtxT]] = ()) -> None:
        self._rules: list[VerificationRule[CtxT]] = list(rules)

    def register(self, rule: VerificationRule[CtxT]) -> "VerificationRuleRegistry[CtxT]":
        self._rules.append(rule)
        return self

    def list_rule_ids(self) -> tuple[str, ...]:
        return tuple(r.rule_id for r in self._rules)

    def run(self, ctx: CtxT) -> list[VerificationDiagnostic]:
        out: list[VerificationDiagnostic] = []
        for rule in self._rules:
            out.extend(rule.fn(ctx))
        return out
