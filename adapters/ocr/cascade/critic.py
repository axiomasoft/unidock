"""Exact rational arithmetic critic delegating table localization to `adapters.ocr.verifier`."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, ROUND_HALF_UP, localcontext
from fractions import Fraction
import re
from typing import Any

from adapters.ocr.verifier import (
    MathAuditReport,
    MathFactor,
    MathGraph,
    MathNode,
    default_address,
    format_fraction,
    preimage_interval,
    round_fraction,
    verify_math_graph,
)

_STRICT_DECIMAL = re.compile(r"([+−-]?)(?:([0-9]{1,3}(?: [0-9]{3})+)|([0-9]+))([.,][0-9]+)?")


def parse_decimal(text: str | None) -> Decimal | None:
    """Parse unambiguous numeric lexemes (supports spaces/NBSP, comma decimal and Unicode minus)."""
    if text is None or not isinstance(text, str):
        return None
    cleaned = text.strip().replace("\u00a0", " ").replace("\u202f", " ")
    if not cleaned or len(cleaned) > 80 or "\n" in cleaned:
        return None
    match = _STRICT_DECIMAL.fullmatch(cleaned)
    if not match:
        return None
    sign, grouped, plain, frac = match.groups()
    whole = (grouped or plain).replace(" ", "")
    if frac and "." in frac and not grouped and len(frac) == 4 and len(whole) <= 3:
        return None
    raw = sign.replace("−", "-") + whole + (frac.replace(",", ".") if frac else "")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _matches_quantized(expected: Decimal, actual: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 256
        if expected == actual:
            return "exact"
        try:
            if expected.quantize(actual, rounding=ROUND_HALF_UP) == actual:
                return "rounded"
        except InvalidOperation:
            return "mismatch"
    return "mismatch"


def _decimals_of(value: Decimal) -> int:
    exp = value.as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


def _exact_ctx():
    return localcontext(Context(prec=256, traps=[Inexact]))


def check_product(qty_text: str, price_text: str, total_text: str) -> str:
    qty, price, total = parse_decimal(qty_text), parse_decimal(price_text), parse_decimal(total_text)
    if qty is None or price is None or total is None:
        return "unparsed"
    try:
        with _exact_ctx():
            expected = qty * price
    except Inexact:
        return "unparsed"
    return _matches_quantized(expected, total)


def check_sum(part_texts: Sequence[str], total_text: str) -> str:
    total = parse_decimal(total_text)
    parts = [parse_decimal(t) for t in part_texts]
    if total is None or not parts or any(p is None for p in parts):
        return "unparsed"
    try:
        with _exact_ctx():
            acc = sum((p for p in parts if p is not None), Decimal(0))
    except Inexact:
        return "unparsed"
    return _matches_quantized(acc, total)


def check_percentage(base_text: str, rate_pct_text: str, amount_text: str) -> str:
    base = parse_decimal(base_text)
    rate = parse_decimal(rate_pct_text.rstrip("%").strip() if isinstance(rate_pct_text, str) else None)
    amount = parse_decimal(amount_text)
    if base is None or rate is None or amount is None:
        return "unparsed"
    try:
        with _exact_ctx():
            expected = base * rate / Decimal(100)
    except Inexact:
        return "unparsed"
    return _matches_quantized(expected, amount)


@dataclass(frozen=True)
class ArithmeticFinding:
    kind: str  # "product" | "horizontal_sum" | "vertical_sum" | "percentage"
    cells: tuple[int, ...]
    status: str  # "exact" | "rounded" | "mismatch" | "unparsed"

    def to_dict(self) -> dict:
        return dict(kind=self.kind, cells=list(self.cells), status=self.status)


@dataclass(frozen=True)
class ArithmeticReport:
    findings: tuple[ArithmeticFinding, ...]
    cell_status: dict[int, str]
    checked: int
    consistent: int
    mismatch: int
    math_audit: dict[str, Any] | None = None

    def to_dict(self) -> dict:
        out: dict[str, Any] = dict(
            checked=self.checked,
            consistent=self.consistent,
            mismatch=self.mismatch,
            findings=[f.to_dict() for f in self.findings],
            cell_status={str(k): v for k, v in sorted(self.cell_status.items())},
        )
        if self.math_audit is not None:
            out["math_audit"] = self.math_audit
        return out


def _compile_table_math_graph(
    cell_texts: Mapping[int, str],
    *,
    products: Sequence[tuple[int, int, int]],
    horizontal_sums: Sequence[tuple[Sequence[int], int]],
    vertical_sums: Sequence[tuple[Sequence[int], int]],
    percentages: Sequence[tuple[int, int, int]],
    policy: str,
    rounding_mode: str,
) -> tuple[MathGraph, dict[int, str]]:
    idx_to_nid: dict[int, str] = {}
    nodes: dict[str, MathNode] = {}

    def ensure_node(idx: int, role: str = "value", *, raw_override: str | None = None) -> str:
        nid = idx_to_nid.get(idx)
        if nid is not None:
            return nid
        nid = f"cell_{idx}"
        idx_to_nid[idx] = nid
        raw = raw_override if raw_override is not None else cell_texts.get(idx, "")
        parsed = parse_decimal(raw)
        if parsed is None:
            state = "empty" if not str(raw).strip() else "gap"
            obs = None
            dec_places = 2
        elif parsed == 0:
            state = "zero"
            obs = "0"
            dec_places = _decimals_of(parsed)
        else:
            state = "present"
            obs = format(parsed, "f")
            dec_places = _decimals_of(parsed)
        nodes[nid] = MathNode(
            node_id=nid,
            address=default_address("table", nid, page=1, row=idx),
            state=state,
            observed_value=obs,
            raw_lexeme=str(raw) if raw is not None else None,
            decimals=min(12, dec_places),
            rounding_mode=rounding_mode,
            upper_bound="1000000000000000",
            allow_negative=True,
            row_index=idx,
            page=1,
            role=role,
            requires_audit=(state == "gap"),
        )
        return nid

    factors: list[MathFactor] = []
    fid = 0
    for a, b, c in products:
        na, nb, nc = ensure_node(a), ensure_node(b), ensure_node(c, "total")
        if all(nodes[x].state in ("present", "zero") for x in (na, nb, nc)):
            factors.append(MathFactor(
                factor_id=f"prod_{fid}",
                kind="prod_round",
                inputs=(na, nb),
                output=nc,
                decimals=nodes[nc].decimals,
                rounding_mode=rounding_mode,
                sum_policy=policy,
                addresses=(nodes[nc].address,),
            ))
            fid += 1

    for kind_prefix, seq in (("hsum", horizontal_sums), ("vsum", vertical_sums)):
        for parts, total_idx in seq:
            p_ids = tuple(ensure_node(i) for i in parts)
            t_id = ensure_node(total_idx, "total")
            if all(nodes[x].state in ("present", "zero", "empty") for x in (*p_ids, t_id)):
                factors.append(MathFactor(
                    factor_id=f"{kind_prefix}_{fid}",
                    kind="sum",
                    inputs=p_ids,
                    signs=tuple(1 for _ in p_ids),
                    output=t_id,
                    decimals=nodes[t_id].decimals,
                    rounding_mode=rounding_mode,
                    sum_policy=policy,
                    addresses=(nodes[t_id].address,),
                ))
                fid += 1

    for base_idx, rate_idx, amount_idx in percentages:
        rate_raw = str(cell_texts.get(rate_idx, "")).rstrip("%").strip()
        nb = ensure_node(base_idx)
        ensure_node(rate_idx, "rate", raw_override=rate_raw)
        na = ensure_node(amount_idx, "total")
        rate_dec = parse_decimal(rate_raw)
        if rate_dec is not None and nodes[nb].state in ("present", "zero") and nodes[na].state in ("present", "zero"):
            rf = Fraction(rate_dec) / 100
            factors.append(MathFactor(
                factor_id=f"pct_{fid}",
                kind="ratio_round",
                inputs=(nb,),
                output=na,
                ratio=(rf.numerator, rf.denominator),
                decimals=nodes[na].decimals,
                rounding_mode=rounding_mode,
                sum_policy=policy,
                addresses=(nodes[na].address,),
            ))
            fid += 1

    graph = MathGraph(
        graph_id="table_critic",
        nodes=tuple(nodes.values()),
        factors=tuple(factors),
        default_rounding_mode=rounding_mode,
        default_sum_policy=policy,
    )
    return graph, idx_to_nid


def audit_table_arithmetic(
    cell_texts: Mapping[int, str],
    *,
    products: Sequence[tuple[int, int, int]] = (),
    horizontal_sums: Sequence[tuple[Sequence[int], int]] = (),
    vertical_sums: Sequence[tuple[Sequence[int], int]] = (),
    percentages: Sequence[tuple[int, int, int]] = (),
    policy: str = "A",
    rounding_mode: str = "half_up",
    localize: bool = True,
) -> ArithmeticReport:
    """Run exact rational table checks and global math-graph/1 localization."""
    findings: list[ArithmeticFinding] = []
    cell_status: dict[int, str] = {}

    def record(kind: str, involved: tuple[int, ...], status: str) -> None:
        findings.append(ArithmeticFinding(kind, involved, status))
        if status not in ("exact", "rounded", "mismatch"):
            return
        for idx in involved:
            prev = cell_status.get(idx)
            if prev == "mismatch":
                continue
            cell_status[idx] = status

    for a, b, c in products:
        record("product", (a, b, c), check_product(cell_texts.get(a, ""), cell_texts.get(b, ""), cell_texts.get(c, "")))

    for parts, total_idx in horizontal_sums:
        part_tuple = tuple(parts)
        record(
            "horizontal_sum",
            (*part_tuple, total_idx),
            check_sum([cell_texts.get(i, "") for i in part_tuple], cell_texts.get(total_idx, "")),
        )

    for parts, total_idx in vertical_sums:
        part_tuple = tuple(parts)
        record(
            "vertical_sum",
            (*part_tuple, total_idx),
            check_sum([cell_texts.get(i, "") for i in part_tuple], cell_texts.get(total_idx, "")),
        )

    for base_idx, rate_idx, amount_idx in percentages:
        record(
            "percentage",
            (base_idx, rate_idx, amount_idx),
            check_percentage(
                cell_texts.get(base_idx, ""),
                cell_texts.get(rate_idx, ""),
                cell_texts.get(amount_idx, ""),
            ),
        )

    audit_dict: dict[str, Any] | None = None
    if localize:
        graph, _ = _compile_table_math_graph(
            cell_texts,
            products=products,
            horizontal_sums=horizontal_sums,
            vertical_sums=vertical_sums,
            percentages=percentages,
            policy=policy,
            rounding_mode=rounding_mode,
        )
        audit: MathAuditReport = verify_math_graph(graph)
        audit_dict = audit.to_dict()

    checked = sum(1 for f in findings if f.status != "unparsed")
    consistent = sum(1 for f in findings if f.status in ("exact", "rounded"))
    mismatch = sum(1 for f in findings if f.status == "mismatch")
    return ArithmeticReport(tuple(findings), cell_status, checked, consistent, mismatch, audit_dict)


__all__ = [
    "ArithmeticFinding",
    "ArithmeticReport",
    "audit_table_arithmetic",
    "check_percentage",
    "check_product",
    "check_sum",
    "format_fraction",
    "parse_decimal",
    "preimage_interval",
    "round_fraction",
]
