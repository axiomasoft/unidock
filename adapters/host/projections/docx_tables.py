"""Read-only projection of DOCX OOXML tables from D18 v1 records. No files, labels or DB access."""
from collections import defaultdict
from dataclasses import dataclass
import re

CELL_TEXT = re.compile(r"(/document\[1\]/body\[1\]/tbl\[([1-9][0-9]*)\])/tr\[([1-9][0-9]*)\]/tc\[([1-9][0-9]*)\]/.*")


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


@dataclass(frozen=True)
class Cell:
    row: int
    column: int
    text: str
    addresses: tuple[dict, ...]


@dataclass(frozen=True)
class DocxTable:
    index: int
    path: str
    rows: tuple[tuple[Cell, ...], ...]

    @property
    def column_count(self):
        return max((len(r) for r in self.rows), default=0)


def extract_tables(items):
    """Reconstruct body tables with exact D18 record addresses from one DOCX part."""
    identity = None
    seen_rows = set()
    table_paths = {}
    grouped = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for item in items:
        addr, val = item["address"], item["value"]
        current = (addr["space"], addr["rev"], addr["snap"], addr["part"])
        identity = identity or current
        rec_row = val["row"]
        _require(
            current == identity
            and addr["v"] == 1
            and rec_row not in seen_rows
            and addr["selector"] == {"kind": "record", "path": [str(rec_row)]},
            "inconsistent_docx_record",
        )
        _require(addr["ref"] == f"{addr['part']}-row{rec_row}", "inconsistent_docx_ref")
        seen_rows.add(rec_row)
        if val.get("hidden") is True:
            continue
        if val.get("tag") != "t":
            continue
        match = CELL_TEXT.fullmatch(val.get("path", ""))
        if not match:
            continue
        tbl_path, tbl_idx, tr_idx, tc_idx = match[1], int(match[2]), int(match[3]), int(match[4])
        table_paths[tbl_idx] = tbl_path
        grouped[tbl_idx][tr_idx][tc_idx].append((addr, val.get("text", "")))

    tables = []
    for tbl_idx in sorted(grouped):
        rows = []
        for tr_idx in sorted(grouped[tbl_idx]):
            cells = []
            for tc_idx in sorted(grouped[tbl_idx][tr_idx]):
                parts = grouped[tbl_idx][tr_idx][tc_idx]
                text = "".join(t for _, t in parts).strip()
                addrs = tuple(a for a, _ in parts)
                cells.append(Cell(tr_idx, tc_idx, text, addrs))
            rows.append(tuple(cells))
        tables.append(DocxTable(tbl_idx, table_paths[tbl_idx], tuple(rows)))
    return tuple(tables)


def is_estimate_header(row):
    """Generic 6-column commercial estimate header check without document identifiers."""
    if len(row) != 6:
        return False
    texts = [c.text.casefold() for c in row]
    return (
        ("№" in texts[0] or "позиц" in texts[0])
        and "наименование" in texts[1]
        and ("ед" in texts[2] or "изм" in texts[2])
        and ("кол" in texts[3] or "объем" in texts[3] or "объём" in texts[3])
        and ("цена" in texts[4] or "расцен" in texts[4] or "стоимость" in texts[4])
        and ("стоимость" in texts[5] or "сумма" in texts[5] or "всего" in texts[5])
    )


def project_estimate_rows(tables):
    """Extract item rows from any table matching the standard 6-column estimate header."""
    items = []
    for table in tables:
        if len(table.rows) < 2 or not is_estimate_header(table.rows[0]):
            continue
        for row in table.rows[1:]:
            if len(row) != 6:
                continue
            if not re.fullmatch(r"[1-9][0-9]*", row[0].text):
                continue
            items.append(dict(
                table=table.index,
                row=row[0].row,
                source_position_number=row[0].text,
                name=row[1].text,
                unit=row[2].text,
                quantity=row[3].text,
                unit_price_curr=row[4].text,
                total_price_curr=row[5].text,
                addresses=tuple(a for c in row for a in c.addresses),
            ))
    return items
