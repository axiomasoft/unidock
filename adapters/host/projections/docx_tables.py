"""Read-only projection of DOCX OOXML tables from D18 v1 records. No files, labels or DB access."""

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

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
    grouped: dict[int, dict[int, dict[int, list[tuple[dict[str, Any], str]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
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


def match_header(row, columns: Sequence[Sequence[str]]) -> bool:
    """Neutral positional header matcher driven by caller-supplied column keywords."""
    if len(row) != len(columns):
        return False
    texts = [c.text.casefold() for c in row]
    return all(any(k in text for k in keys) for text, keys in zip(texts, columns, strict=False))


def project_rows(
    tables,
    *,
    header: Sequence[Sequence[str]],
    fields: Sequence[str],
    index: re.Pattern[str] = re.compile(r"[1-9][0-9]*"),
):
    """Extract row dicts from any table matching caller-supplied header rules and field names."""
    if len(header) != len(fields):
        raise ValueError("header_fields_length_mismatch")
    items = []
    width = len(fields)
    for table in tables:
        if len(table.rows) < 2 or not match_header(table.rows[0], header):
            continue
        for row in table.rows[1:]:
            if len(row) != width:
                continue
            if not index.fullmatch(row[0].text):
                continue
            record = dict(zip(fields, (c.text for c in row), strict=False))
            record["table"] = table.index
            record["row"] = row[0].row
            record["addresses"] = tuple(a for c in row for a in c.addresses)
            items.append(record)
    return items
