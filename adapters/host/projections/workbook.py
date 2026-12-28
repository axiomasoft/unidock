"""Read-only projections over one D18 XLSX sheet, no workbook or network access."""

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from adapters.wire import NUMERIC
from adapters.wire import parse_numeric as numeric
from adapters.wire import require as _require

CELL = re.compile(r"(\$?)([A-Z]{1,3})(\$?)([1-9][0-9]{0,6})")
TOKEN = re.compile(r"ROUND|SUM|\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}|[0-9]+(?:\.[0-9]+)?|[-+*/(),:]")
PRIORITY = {"+": 1, "-": 1, "*": 2, "/": 2}


def require(ok, reason="unsupported"):
    _require(ok, reason)


def coords(ref, dx=0, dy=0):
    m = CELL.fullmatch(ref)
    if m is None:
        raise ValueError("bad_reference")
    x = 0
    for ch in m[2]:
        x = x * 26 + ord(ch) - 64
    x += 0 if m[1] else dx
    y = int(m[4]) + (0 if m[3] else dy)
    require(1 <= x <= 16384 and 1 <= y <= 1048576, "bad_reference")
    return x, y


def name(x, y):
    result = ""
    while x:
        x, r = divmod(x - 1, 26)
        result = chr(65 + r) + result
    return result + str(y)


@dataclass(frozen=True)
class Calculation:
    state: str
    dependencies: tuple[str, ...]
    value: Fraction | None = None


class Expression:
    """Bounded arithmetic grammar. No eval, external links, names or macros."""

    def __init__(self, formula, offset, fetch):
        require(0 < len(formula) <= 2048, "unsupported")
        self.tokens = TOKEN.findall(formula)
        require(len(self.tokens) <= 256 and "".join(self.tokens) == formula)
        self.tokens.append("")
        self.i = 0
        self.offset = offset
        self.fetch = fetch

    def take(self, expected=None):
        tok = self.tokens[self.i]
        require(tok and (expected is None or tok == expected))
        self.i += 1
        return tok

    def parse(self, level=0, depth=0):
        require(depth < 24, "limit")
        tok = self.take()
        if tok in ("+", "-"):
            result = self.parse(3, depth + 1) * (-1 if tok == "-" else 1)
        elif tok == "(":
            result = self.parse(0, depth + 1)
            self.take(")")
        elif tok == "ROUND":
            self.take("(")
            value = self.parse(0, depth + 1)
            self.take(",")
            places = self.take()
            require(places.isdigit() and len(places) <= 2 and int(places) <= 12)
            self.take(")")
            scale = 10 ** int(places)
            result = Fraction(int(abs(value) * scale + Fraction(1, 2)), scale) * (-1 if value < 0 else 1)
        elif tok == "SUM":
            self.take("(")
            a, b = coords(self.take(), *self.offset)
            self.take(":")
            c, d = coords(self.take(), *self.offset)
            self.take(")")
            require(a <= c and b <= d and (c - a + 1) * (d - b + 1) <= 1024, "limit")
            result = Fraction()
            for y in range(b, d + 1):
                for x in range(a, c + 1):
                    result += self.fetch(name(x, y))
                    require(max(result.numerator.bit_length(), result.denominator.bit_length()) <= 1024, "limit")
        elif CELL.fullmatch(tok):
            result = self.fetch(name(*coords(tok, *self.offset)))
        else:
            result = numeric(tok)
        while PRIORITY.get(self.tokens[self.i], 0) > level:
            op = self.take()
            rhs = self.parse(PRIORITY[op], depth + 1)
            if op == "+":
                result += rhs
            elif op == "-":
                result -= rhs
            elif op == "*":
                result *= rhs
            else:
                require(rhs, "zero_divisor")
                result /= rhs
            require(max(result.numerator.bit_length(), result.denominator.bit_length()) <= 1024, "limit")
        return result

    def run(self):
        value = self.parse()
        require(self.tokens[self.i] == "")
        return value


class Sheet:
    def __init__(self, items):
        self.rows: dict[int, Any] = {}
        self.cells: dict[str, Any] = {}
        self.results: dict[str, Calculation] = {}
        self.strings: dict[str, str] = {}
        self.spans: dict[str, str] = {}
        self.remaining = 1_000_000
        identity = None
        for item in items:
            addr, block = item["address"], item["value"]
            index = block["row"]
            part = addr["part"]
            current = tuple(addr[k] for k in ("rev", "snap", "space", "part"))
            identity = identity or current
            prefix = "" if part == "sheet1" else part + "-"
            require(
                current == identity
                and addr["v"] == 1
                and addr["ref"] == f"{prefix}row{index}"
                and index not in self.rows
                and addr["selector"] == {"kind": "record", "path": [str(index)]},
                "inconsistent_sheet",
            )
            self.rows[index] = addr
            for span in block.get("merge_spans", ()):
                root = span.partition(":")[0]
                require(root not in self.spans, "ambiguous_merge")
                self.spans[root] = span
            for key, cell in block["cells"].items():
                require(key == cell["cell"] and "$" not in key and coords(key)[1] == index, "inconsistent_cell")
                if cell["formula"] or cell["cache"]["state"] != "absent":
                    self.cells[key] = cell
                    if cell["type"] == "s":
                        self.strings[key] = block["strings"][key]

    def address(self, ref):
        require(ref in self.cells, "missing")
        return dict(self.rows[coords(ref)[1]], selector={"cell": ref})

    def calculate(self, key, active=()):
        """Follow actual dependencies. A cache alone cannot validate a formula."""
        if key in self.results:
            return self.results[key]
        require(key not in active, "cycle")
        require(len(active) < 32, "depth")
        cell = self.cells.get(key)
        if cell is None:
            raise ValueError("missing")
        formula = cell["formula"]
        if not formula:
            require(cell["type"] == "n" and cell["cache"]["state"] == "present", "non_numeric")
            return Calculation("literal", (), numeric(cell["cache"]["lexeme"]))
        refs: list[str] = []

        def fetch(ref):
            self.remaining -= 1
            require(self.remaining >= 0 and len(refs) < 1024, "limit")
            refs.append(ref)
            result = self.calculate(ref, active + (key,))
            require(result.value is not None, "unresolved_dependency")
            return result.value

        try:
            kind = formula["attributes"].get("t", "normal")
            require(kind in ("normal", "shared"))
            source = formula["source"]
            dx, dy = 0, 0
            if kind == "shared":
                master = cell["master_cell"]
                anchor = self.cells.get(master)
                if not (
                    anchor
                    and anchor["master_cell"] == master
                    and anchor["formula"]
                    and anchor["formula"]["attributes"].get("si") == formula["attributes"].get("si")
                    and self.rows[coords(master)[1]]["ref"] == cell["master_anchor"]
                ):
                    raise ValueError("bad_master")
                source = anchor["formula"]["source"]
                x, y = coords(key)
                mx, my = coords(master)
                dx, dy = x - mx, y - my
            value = Expression(source, (dx, dy), fetch).run()
            cache = cell["cache"]
            if cache["state"] != "present" or cell["type"] != "n":
                state = "no_numeric_cache"
            else:
                state = "equal" if value == numeric(cache["lexeme"]) else "different"
            answer = Calculation(state, tuple(refs), value)
        except ValueError as exc:
            answer = Calculation(str(exc), tuple(refs))
        self.results[key] = answer
        return answer

    def project(self, layout):
        """Columns and types come from the caller. Empty optional cells retain their slots."""
        require(
            layout
            and all(
                re.fullmatch("[A-Z]{1,3}", col)
                and coords(col + "1")
                and kind in ("text", "number", "code", "text?", "number?", "code?")
                for col, kind in layout.items()
            ),
            "bad_layout",
        )
        for index in sorted(self.rows):
            fields: list[dict[str, Any] | None] = []
            for col, kind in layout.items():
                ref = col + str(index)
                cell = self.cells.get(ref)
                if cell is None and kind.endswith("?"):
                    fields.append(None)
                    continue
                if (
                    not cell
                    or cell["cache"]["state"] != "present"
                    or cell["type"] not in ("s", "str", "inlineStr", "n")
                ):
                    break
                vis = cell["visibility"]
                if vis["sheet"] != "visible" or vis["row"] or vis["col"] or cell["merge_origin"] not in (None, ref):
                    break
                if cell["formula"] and self.calculate(ref).state != "equal":
                    break
                value = self.strings.get(ref, cell["cache"]["lexeme"])
                stripped = value.strip()
                is_num = bool(NUMERIC.fullmatch(stripped.replace(",", ".")))
                base = kind.rstrip("?")
                if not stripped:
                    break
                if base == "number" and not is_num:
                    break
                if base == "text" and is_num:
                    break
                if base == "code" and not re.fullmatch(r"[A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9._/-]{0,31}", stripped):
                    break
                fields.append(
                    dict(address=self.address(ref), value=value, style=cell["style"], merged=self.spans.get(ref))
                )
            else:
                if any(fields):
                    yield index, fields
