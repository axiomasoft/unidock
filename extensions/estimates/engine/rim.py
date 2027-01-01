"""Printed resource-index estimates. Reconcile position boundaries before accepting rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from adapters.extensions.base import DomainBlock
from adapters.extensions.lexers import norm_text
from adapters.extensions.structural import table_rows

from extensions.estimates.engine.columns import build_column_definitions
from extensions.estimates.engine.records import new_estimate, record_summary_row
from extensions.estimates.engine.row_builders import record_item_row, record_resource_row
from extensions.estimates.verification.models import round_money

Row = tuple[int, Mapping[int, str]]
ROLES = (
    "pos",
    "code",
    "name",
    "unit",
    "qty_per_unit",
    "qty_coeff",
    "qty",
    "price_base",
    "index_value",
    "price",
    "cost_coeff",
    "total",
)


@dataclass(frozen=True)
class PrintedPolicy:
    position_total: str
    estimate_total: str
    volume: str
    vat: str
    with_vat: str
    current: str
    quantity: str


@dataclass(frozen=True)
class PositionGroup:
    rows: tuple[Row, ...]
    closing: Row
    amount: Decimal


def number(value: str) -> Decimal:
    amount = Decimal(value.replace(" ", "").replace(",", "."))
    if not amount.is_finite():
        raise ValueError("non-finite amount")
    return amount


def position(raw: str) -> bool:
    return all(part.isdecimal() for part in raw.strip().split("."))


def layout(rows: Sequence[Row], policy: PrintedPolicy) -> tuple[int, dict[int, str]] | None:
    for idx, (_, row) in enumerate(rows):
        cols = sorted(c for c, text in row.items() if text.strip())
        if not idx or [row[c].strip() for c in cols] != [str(i) for i in range(1, len(ROLES) + 1)]:
            continue
        header = rows[idx - 1][1]
        if policy.current in norm_text(header.get(cols[-1], "")) and policy.quantity in norm_text(
            header.get(cols[6], "")
        ):
            return idx, dict(zip(cols, ROLES, strict=True))
    return None


def group_rows(rows: Sequence[Row], cols: dict[str, int], policy: PrintedPolicy) -> list[PositionGroup]:
    groups = []
    active: list[Row] = []
    for r, row in rows:
        label = norm_text(row.get(cols["name"], ""))
        if label == policy.position_total:
            if not active:
                raise ValueError("orphan position total")
            # Merged closing rows may anchor the amount one column left.
            amounts = [row[c] for c in sorted(row) if c > cols["price_base"] and row[c].strip()]
            if not amounts:
                raise ValueError("missing amount")
            groups.append(PositionGroup(tuple(active), (r, row), round_money(number(amounts[-1]))))
            active = []
        elif active or position(row.get(cols["pos"], "")):
            active.append((r, row))
    if active or not groups:
        raise ValueError("unclosed position")
    return groups


def mapped_values(row: Mapping[int, str], mapping: dict[int, str]) -> dict[str, str]:
    values = {role: row[c].strip() for c, role in mapping.items() if c in row and row[c].strip()}
    for key in ("qty", "price", "price_base", "total"):
        if key in values:
            amount = number(values[key])
            values[key] = format(round_money(amount) if key == "total" else amount, "f")
    return values


def append_group(est, block, group, mapping, addresses, weights, aliases, policy):
    pos_col = next(c for c, key in mapping.items() if key == "pos")
    expanded = sum(position(row.get(pos_col, "")) for _, row in group.rows) > 1
    subtotal = Decimal(0)
    for r, row in group.rows:
        values = mapped_values(row, mapping)
        label, code = values.get("name", ""), values.get("code", "")
        numbered = position(values.get("pos", ""))
        coded = bool(code and not code.isdecimal() and values.get("unit"))
        volume = norm_text(label).startswith(policy.volume)
        if not (numbered or coded or volume):
            continue
        if not label or not addresses.get(r):
            raise ValueError("unanchored item")
        if not numbered:
            values.pop("pos", None)
        addr = addresses[r]
        loc = f"sheet:{est['source_sheet_name']}:row:{r + 1}"
        if not expanded and not numbered:
            record_resource_row(weights, est, [], label, values, None, aliases, block.page, r, loc, addr)
            continue
        if not expanded and "total" not in values:
            # The printed closing row is the authority for a composite rate.
            values["total"] = str(group.amount)
            values["total_source_row"] = str(group.closing[0] + 1)
        total = number(values["total"]) if "total" in values else None
        subtotal += total or Decimal(0)
        record_item_row(weights, est, [], label, values, {}, total, aliases, block.page, r, loc, addr)
        if "total_source_row" in values:
            est["items"][-1].setdefault("attributes", {})["total_source_address"] = addresses[group.closing[0]]
    if subtotal != group.amount:
        raise ValueError("price components do not reconcile")


def finish(est, rows, cols, addresses, policy, weights, page, pre_tax):
    has_vat_total = any(norm_text(row.get(cols["name"], "")) == policy.with_vat for _, row in rows)
    verified = False
    vat = None
    roots: list[str | None] = [None]
    for r, row in rows:
        label = row.get(cols["name"], "")
        key = norm_text(label)
        if key == policy.estimate_total:
            kind = "subtotal_no_vat" if has_vat_total else "grand_total"
        elif key.startswith(policy.vat):
            kind = "vat"
        elif key == policy.with_vat:
            kind = "grand_total"
        else:
            continue
        amount = round_money(number(row[cols["total"]]))
        if key == policy.estimate_total:
            if verified or amount != pre_tax:
                raise ValueError("unverified estimate total")
            verified = True
        elif kind == "vat":
            vat = amount
        elif vat is None or pre_tax + vat != amount:
            raise ValueError("VAT mismatch")
        record_summary_row(
            weights,
            est,
            roots,
            0,
            label,
            str(amount),
            amount,
            kind,
            page,
            r,
            f"sheet:{est['source_sheet_name']}:row:{r + 1}",
            addresses[r],
        )
    if not verified:
        raise ValueError("no declared total")


def printed_estimate(block: DomainBlock, weights, aliases, ordinal: int):
    config = weights.get("printed_rim")
    if not config or not block.table or not block.metadata.get("sheet_name"):
        return None
    policy = PrintedPolicy(**config)
    rows = table_rows(block.table)
    detected = layout(rows, policy)
    if not detected:
        return None
    idx, mapping = detected
    cols = {role: c for c, role in mapping.items()}
    sheet = str(block.metadata["sheet_name"])
    est = new_estimate(weights, ordinal, sheet, block.page, block.address, 1, source_sheet_name=sheet)
    addresses = {a["row"] - 1: a["address"] for a in block.metadata.get("physical_row_addresses", ())}
    est["columns"], _ = build_column_definitions(block.table, mapping, rows[idx - 1][1], block.block_id)
    body = rows[idx + 1 :]
    try:
        groups = group_rows(body, cols, policy)
        for group in groups:
            append_group(est, block, group, mapping, addresses, weights, aliases, policy)
        finish(est, body, cols, addresses, policy, weights, block.page, sum(g.amount for g in groups))
        if len(groups) == len(est["items"]):
            est["rows_expected"] = len(groups)
    except (ArithmeticError, KeyError, ValueError):
        est["gaps"].append(
            {
                "reason": "unverified_printed_positions",
                "block_id": block.block_id,
                "page": block.page,
                "address": block.address,
            }
        )
    return est


def corroborated_service_blocks(blocks, estimates, weights) -> set[str]:
    """Distinguish typed Smeta.RU backing records from independent tabular estimates.

    Require a reconciled printed sheet, source identification, the declared estimate
    total and matching codes on each auxiliary sheet. Never discard unknown tables.
    """
    if len(estimates) != 1 or estimates[0]["gaps"]:
        return set()
    est = estimates[0]
    codes = {i["code"] for i in est["items"] if i.get("code")}
    amounts = {t["amount"] for t in est["totals"] if t["kind"] in ("grand_total", "subtotal_no_vat")}
    sheets = weights["service_sheets"]
    primary = {norm_text(s) for s in sheets["smeta_ru_primary_sheets"]}
    auxiliary = {norm_text(s) for s in sheets["smeta_ru_resource_sheets"]}
    sources, resources = set(), set()
    for block in blocks:
        name = norm_text(block.metadata.get("sheet_name", ""))
        if name not in primary | auxiliary or not block.table:
            continue
        rows = table_rows(block.table, include_hidden=True)
        if not rows or not all(row.get(0, "").lstrip("-").isdecimal() for _, row in rows):
            continue
        cells = {v for _, row in rows for v in row.values() if v}
        if not cells.intersection(codes):
            continue
        if name in primary and cells.intersection(amounts) and any(norm_text(v) == "smeta.ru" for v in cells):
            sources.add(block.block_id)
        elif name in auxiliary:
            resources.add(block.block_id)
    return sources | resources if len(sources) == 1 else set()
