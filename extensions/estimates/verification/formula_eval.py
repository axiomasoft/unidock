"""Safe recursive-descent quantity formula evaluator (exact Decimal, zero regex, zero eval)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

MAX_EXPRESSION_LENGTH = 512
MAX_NESTING_DEPTH = 32
MAX_TOKENS = 256
_INTERMEDIATE_PREC = 34
_QTY_QUANT = Decimal("0.0000001")
_ALLOWED_PUNCT = frozenset(".,+-*/() \t\r\n")
_WS = frozenset(" \t\r\n")


@dataclass(frozen=True)
class QuantityFormulaResult:
    valid: bool
    value: Decimal | None = None
    raw_value: Decimal | None = None
    error_code: str | None = None
    error_message: str | None = None


def _err(code: str, message: str) -> QuantityFormulaResult:
    return QuantityFormulaResult(valid=False, error_code=code, error_message=message)


def _tokenize(text: str) -> list[tuple[str, str]] | QuantityFormulaResult:
    tokens: list[tuple[str, str]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _WS:
            i += 1
            continue
        if ch == "(":
            tokens.append(("lparen", "("))
            i += 1
        elif ch == ")":
            tokens.append(("rparen", ")"))
            i += 1
        elif ch in "+-*/":
            tokens.append(("op", ch))
            i += 1
        elif "0" <= ch <= "9":
            start = i
            digits: list[str] = []
            while i < n and "0" <= text[i] <= "9":
                digits.append(text[i])
                i += 1
            if len(digits) <= 3:
                while (
                    i + 3 < n
                    and text[i] == " "
                    and "0" <= text[i + 1] <= "9"
                    and "0" <= text[i + 2] <= "9"
                    and "0" <= text[i + 3] <= "9"
                    and (i + 4 >= n or not ("0" <= text[i + 4] <= "9"))
                ):
                    digits.extend((text[i + 1], text[i + 2], text[i + 3]))
                    i += 4
            if i < n and text[i] in ".,":
                digits.append(".")
                i += 1
                frac_start = i
                while i < n and "0" <= text[i] <= "9":
                    digits.append(text[i])
                    i += 1
                if i == frac_start:
                    return _err("invalid_number", f"Некорректное десятичное число в позиции {start}.")
                if i < n and text[i] in ".,":
                    return _err("invalid_number", f"Лишний десятичный разделитель в позиции {i}.")
            num_str = "".join(digits)
            try:
                Decimal(num_str)
            except InvalidOperation:
                return _err("invalid_number", f"Некорректное число: {num_str}")
            tokens.append(("number", num_str))
        else:
            return _err("invalid_number", f"Неожиданный символ {ch!r} в позиции {i}.")
        if len(tokens) > MAX_TOKENS:
            return _err("too_many_tokens", f"Количество токенов превышает лимит {MAX_TOKENS}.")
    return tokens


class _FormulaError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.cursor = 0
        self.depth = 0

    def parse_expr(self) -> Decimal:
        left = self.parse_term()
        while (
            self.cursor < len(self.tokens)
            and self.tokens[self.cursor][0] == "op"
            and self.tokens[self.cursor][1] in ("+", "-")
        ):
            op = self.tokens[self.cursor][1]
            self.cursor += 1
            right = self.parse_term()
            left = left + right if op == "+" else left - right
        return left

    def parse_term(self) -> Decimal:
        left = self.parse_unary()
        while (
            self.cursor < len(self.tokens)
            and self.tokens[self.cursor][0] == "op"
            and self.tokens[self.cursor][1] in ("*", "/")
        ):
            op = self.tokens[self.cursor][1]
            self.cursor += 1
            right = self.parse_unary()
            if op == "*":
                left = left * right
            else:
                if right == 0:
                    raise _FormulaError("division_by_zero", "Деление на ноль в формуле объёмов.")
                left = left / right
        return left

    def parse_unary(self) -> Decimal:
        if (
            self.cursor < len(self.tokens)
            and self.tokens[self.cursor][0] == "op"
            and self.tokens[self.cursor][1] in ("+", "-")
        ):
            op = self.tokens[self.cursor][1]
            self.cursor += 1
            self.depth += 1
            if self.depth > MAX_NESTING_DEPTH:
                raise _FormulaError(
                    "max_depth_exceeded",
                    f"Превышена максимальная глубина вложенности ({MAX_NESTING_DEPTH}).",
                )
            try:
                val = self.parse_unary()
            finally:
                self.depth -= 1
            return -val if op == "-" else val
        return self.parse_primary()

    def parse_primary(self) -> Decimal:
        if self.cursor >= len(self.tokens):
            raise _FormulaError("unexpected_token", "Неожиданный конец формулы.")
        kind, val = self.tokens[self.cursor]
        if kind == "number":
            self.cursor += 1
            return Decimal(val)
        if kind == "lparen":
            self.cursor += 1
            self.depth += 1
            if self.depth > MAX_NESTING_DEPTH:
                raise _FormulaError(
                    "max_depth_exceeded",
                    f"Превышена максимальная глубина скобок ({MAX_NESTING_DEPTH}).",
                )
            try:
                expr_val = self.parse_expr()
            finally:
                self.depth -= 1
            if self.cursor >= len(self.tokens) or self.tokens[self.cursor][0] != "rparen":
                raise _FormulaError("unmatched_parenthesis", "Незакрытая скобка в формуле.")
            self.cursor += 1
            return expr_val
        raise _FormulaError("unexpected_token", f"Неожиданный токен {val!r}.")


def evaluate_quantity_formula(formula: str) -> QuantityFormulaResult:
    """Evaluate a Russian construction VOR volume formula using exact Decimal arithmetic."""
    if len(formula.encode("utf-8")) > MAX_EXPRESSION_LENGTH:
        return _err("expression_too_long", f"Длина формулы превышает лимит {MAX_EXPRESSION_LENGTH} байт.")
    trimmed = formula.strip(" \t\r\n")
    if not trimmed:
        return _err("empty_formula", "Формула объёмов пуста.")
    normalized = trimmed.replace("\u00a0", " ").replace("\u202f", " ")
    for ch in normalized:
        if not ("0" <= ch <= "9" or ch in _ALLOWED_PUNCT):
            return _err(
                "invalid_character",
                "Формула содержит недопустимые символы (разрешены только числа, запятая/точка, скобки и +-*/).",
            )
    tokens = _tokenize(normalized)
    if isinstance(tokens, QuantityFormulaResult):
        return tokens
    if not tokens:
        return _err("empty_formula", "Формула не содержит токенов.")
    parser = _Parser(tokens)
    try:
        with localcontext() as ctx:
            ctx.prec = _INTERMEDIATE_PREC
            raw = parser.parse_expr()
            if parser.cursor < len(tokens):
                return _err("unexpected_token", f"Лишний токен {tokens[parser.cursor][1]!r} в формуле.")
            rounded = raw.quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)
    except _FormulaError as exc:
        return _err(exc.code, exc.message)
    except (InvalidOperation, ArithmeticError) as exc:
        return _err("arithmetic_error", str(exc))
    return QuantityFormulaResult(valid=True, value=rounded, raw_value=raw)
