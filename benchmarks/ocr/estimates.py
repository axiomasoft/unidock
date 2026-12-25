"""Example host policy over the generic D18 projection. No source, labels or network."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import re

from adapters.host.projections.tables import decimal


def _is_com_header(by_cell, header_row, columns):
    if columns != 6 or header_row is None or header_row < 1:
        return False
    hdr = {c: " ".join(by_cell[(header_row - 1, c)].text.split()).casefold()
           for c in range(columns) if (header_row - 1, c) in by_cell}
    return (
        len(hdr) == 6
        and "№" in hdr[0]
        and "наименование" in hdr[1]
        and ("объем" in hdr[3] or "объём" in hdr[3] or "кол" in hdr[3])
        and ("расцен" in hdr[4] or "цена" in hdr[4])
        and ("стоимость" in hdr[5] or "сумма" in hdr[5])
    )


def _extract_com_table(result, n, table, by_cell, header_row):
    item_idx = 0
    for r in range(header_row + 1, len(table.layout["y"]) - 1):
        row_cells = {c: by_cell[(r, c)] for c in range(6) if (r, c) in by_cell}
        if not row_cells:
            continue
        label = " ".join(row_cells[1].text.split()) if 1 in row_cells else ""
        if 0 not in row_cells and 5 in row_cells and label.casefold().startswith("итого"):
            result["com_grand_label"].append((n, row_cells[1]))
            result["com_grand_total"].append((n, row_cells[5]))
            continue
        if 0 in row_cells and re.fullmatch(r"[1-9][0-9]*", row_cells[0].text.strip()):
            item_idx += 1
            for role, col in (
                ("com_pos", 0),
                ("com_name", 1),
                ("com_unit", 2),
                ("com_qty", 3),
                ("com_price", 4),
                ("com_total", 5),
            ):
                if col in row_cells:
                    result[role + str(item_idx)].append((n, row_cells[col]))


def _is_ssr8_stream(stream):
    if stream is None or stream.columns != 8:
        return False
    hdr = stream.above_text.casefold()
    return "сметная стоимость" in hdr


def _extract_ssr8_stream(result, n, stream):
    """Extract numbered items from a borderless 8-column SSR stream table."""
    item_idx = 0
    for _, cells, full in stream.rows:
        if 7 not in cells or decimal(cells[7].text) is None:
            continue
        c2 = " ".join(cells[2].text.split()).casefold() if 2 in cells else ""
        if c2.startswith(("итого по главе", "итого по главам", "всего по главам")):
            continue
        c0_raw = cells[0].text.strip() if 0 in cells else ""
        pos_match = re.fullmatch(r"([1-9][0-9]*)\.?", c0_raw)
        if (
            pos_match
            and 1 in cells
            and not full.strip().casefold().startswith(("итого по главе", "итого по главам"))
        ):
            item_idx += 1
            result[f"ssr8_pos{item_idx}"].append((n, cells[0]))
            result[f"ssr8_total{item_idx}"].append((n, cells[7]))


def ssr8_arithmetic_check(tables, profiles):
    """Verify horizontal row sums col3 + col4 + col5 + col6 == col7 across 8-col SSR stream rows."""
    checked, consistent, mismatch = 0, 0, 0
    for table in tables.values():
        stream = table.stream_rows(profiles)
        if not _is_ssr8_stream(stream):
            continue
        for _, cells, _ in stream.rows:
            if 7 not in cells:
                continue
            total = decimal(cells[7].text)
            comps = [decimal(cells[c].text) for c in (3, 4, 5, 6) if c in cells]
            if total is None or not comps or any(v is None for v in comps):
                continue
            checked += 1
            if sum(comps, Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == total:
                consistent += 1
            else:
                mismatch += 1
    if not checked:
        return {"status": "missing", "checked": 0, "consistent": 0, "mismatch": 0}
    status = "consistent" if mismatch == 0 else ("partial" if consistent else "mismatch")
    return {"status": status, "checked": checked, "consistent": consistent, "mismatch": mismatch}


def extract(tables, profiles):
    """Host rules on complete tables, without document identifier, boxes or target strings."""
    result = defaultdict(list)
    for n, table in tables.items():
        if not table.layout:
            stream = table.stream_rows(profiles)
            if _is_ssr8_stream(stream):
                _extract_ssr8_stream(result, n, stream)
            continue
        by_cell = dict(table.project(profiles))
        header_row = table.layout.get("column_index_row")
        if _is_com_header(by_cell, header_row, table.columns):
            _extract_com_table(result, n, table, by_cell, header_row)
            continue
        stream = table.stream_rows(profiles)
        if _is_ssr8_stream(stream):
            _extract_ssr8_stream(result, n, stream)
            continue
        lines = set()
        total = None
        for (r, c), reading in by_cell.items():
            text = " ".join(reading.text.split())
            span = table.cells[r, c]["value"]["observation"]["columns"]
            if span == [0, table.columns]:
                match = re.fullmatch(r"Раздел ([0-9]+)[.:] .+", text)
                if match:
                    result["section" + match[1]].append((n, reading))
                if re.fullmatch(r"Глава [0-9]+[.:] .+", text):
                    result["chapter"].append((n, reading))
            if re.fullmatch(r"НДС \([0-9]+%\)", text):
                result["tax"].append((n, reading))
            if c == table.columns - 1 and text.casefold() == "всего":
                total = r
            if c == 1 and (r, 2) in by_cell:
                lines.add(r)
        if total is None:
            continue
        for i, r in enumerate(sorted(r for r in lines if r > total), 1):
            for role, col in (("position", 0), ("name", 2), ("amount", table.columns - 1)):
                if (r, col) in by_cell:
                    result[role + str(i)].append((n, by_cell[r, col]))
    return {k: v[0] for k, v in result.items() if len(v) == 1}


def percent_check(selected):
    # Independent arithmetic consistency of the two proposed rows, not a proof of semantics.
    if not {"amount1", "name2", "amount2"} <= selected.keys():
        return "missing"
    rate = re.search(r"([0-9]+(?:,[0-9]+)?)%$", selected["name2"][1].text)
    base, amount = (decimal(selected[k][1].text) for k in ("amount1", "amount2"))
    if not rate or base is None or amount is None or decimal(rate[1]) is None:
        return "unparsed"
    expected = (base * decimal(rate[1]) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return "consistent" if expected == amount else "mismatch"


def com_arithmetic_check(selected):
    # Verify qty * unit_price == total per item and sum(totals) == grand total.
    indices = sorted(int(k[9:]) for k in selected if k.startswith("com_total"))
    if not indices:
        return {"status": "missing", "rows": {}, "grand": "missing"}
    row_checks = {}
    running = Decimal(0)
    all_totals = True
    for i in indices:
        qty = decimal(selected[f"com_qty{i}"][1].text) if f"com_qty{i}" in selected else None
        price = decimal(selected[f"com_price{i}"][1].text) if f"com_price{i}" in selected else None
        tot = decimal(selected[f"com_total{i}"][1].text) if f"com_total{i}" in selected else None
        if tot is None:
            all_totals = False
            row_checks[str(i)] = "unparsed"
            continue
        running += tot
        if qty is None or price is None:
            row_checks[str(i)] = "unparsed"
        else:
            calc = (qty * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            row_checks[str(i)] = "consistent" if calc == tot else "mismatch"
    if "com_grand_total" not in selected:
        grand = "missing"
    elif not all_totals:
        grand = "unparsed"
    else:
        gt = decimal(selected["com_grand_total"][1].text)
        grand = "unparsed" if gt is None else ("consistent" if running == gt else "mismatch")
    status = "consistent" if grand == "consistent" and all(v == "consistent" for v in row_checks.values()) else (
        "partial" if grand == "consistent" and any(v == "consistent" for v in row_checks.values()) else "mismatch"
    )
    return {"status": status, "rows": row_checks, "grand": grand}
