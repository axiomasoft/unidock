"""Unit tests for neutral spreadsheet hidden-zone and print-area partitioning."""

from __future__ import annotations

import unittest
from decimal import Decimal

from adapters.common.sheet_zones import (
    SheetCellRecord,
    SheetZonePolicy,
    extract_declared_hidden_cols,
    parse_print_area_bounds,
    partition_sheet_cells,
)
from benchmarks.corpus.snapshot_completeness import audit_native_completeness
from benchmarks.corpus.snapshot_native_builders import build_sheet_blocks


def _rec(
    row: int,
    col: int,
    text: str,
    *,
    row_hidden: bool = False,
    col_hidden: bool = False,
    dec: Decimal | None = None,
    is_error: bool = False,
) -> SheetCellRecord:
    is_num = dec is not None
    return SheetCellRecord(
        row=row,
        col=col,
        entry={
            "row": row,
            "col": col,
            "text": text,
            "value_state": "gap" if is_error else ("zero" if dec == 0 else "present"),
        },
        row_hidden=row_hidden,
        col_hidden=col_hidden,
        is_numeric=is_num,
        is_nonzero_numeric=(dec is not None and dec != 0),
        is_zero=(dec is not None and dec == 0),
        is_error=is_error,
        decimal_value=dec,
    )


class TestSheetZones(unittest.TestCase):
    def test_parse_print_area_bounds_single_and_multi_range(self) -> None:
        self.assertEqual(parse_print_area_bounds("'Sheet 1'!$A$1:$K$740"), (0, 0, 739, 10))
        self.assertEqual(parse_print_area_bounds("'It''s, Sheet'!$A$1:$D$20"), (0, 0, 19, 3))
        self.assertEqual(parse_print_area_bounds("Sheet1!A1:B2"), (0, 0, 1, 1))
        self.assertEqual(parse_print_area_bounds("$A$1"), (0, 0, 0, 0))
        self.assertEqual(parse_print_area_bounds("$B$2:$D$10,$C$5:$F$20"), (1, 1, 19, 5))
        self.assertIsNone(parse_print_area_bounds(""))
        self.assertIsNone(parse_print_area_bounds(None))
        self.assertIsNone(parse_print_area_bounds("INVALID"))
        self.assertIsNone(parse_print_area_bounds("''!A1:B2"))
        self.assertIsNone(parse_print_area_bounds("!A1:B2"))
        self.assertIsNone(parse_print_area_bounds("'Bad'Name'!A1:B2"))
        self.assertIsNone(parse_print_area_bounds("C5:A1"))
        self.assertIsNone(parse_print_area_bounds("A5:A1"))
        self.assertIsNone(parse_print_area_bounds("A0:B2"))
        self.assertIsNone(parse_print_area_bounds("ABCD1:E2"))
        self.assertIsNone(parse_print_area_bounds("A12345678"))

    def test_extract_declared_hidden_cols(self) -> None:
        records = [
            {
                "columns": [
                    {"min": "2", "max": "3", "hidden": "1"},
                    {"min": "5", "max": "5", "hidden": "0"},
                    {"min": "12", "max": "14", "hidden": "true"},
                ]
            }
        ]
        self.assertEqual(extract_declared_hidden_cols(records), {1, 2, 11, 12, 13})

    def test_classifies_hidden_noise_ordinal_only_vs_hidden_nonzero(self) -> None:
        records = [
            _rec(0, 0, "1", dec=Decimal("1")),
            _rec(0, 1, "Header"),
            # Hidden template noise: leftmost ordinal index + zero + error
            _rec(1, 0, "1", row_hidden=True, dec=Decimal("1")),
            _rec(1, 1, "Zero item", row_hidden=True),
            _rec(1, 2, "0", row_hidden=True, dec=Decimal("0")),
            _rec(2, 0, "1", row_hidden=True, dec=Decimal("1")),
            _rec(2, 2, "#N/A", row_hidden=True, is_error=True),
            # Hidden row with real nonzero amount in visible col
            _rec(3, 0, "Sub", row_hidden=True),
            _rec(3, 2, "18842.58", row_hidden=True, dec=Decimal("18842.58")),
            # Hidden column cell on a visible row
            _rec(4, 0, "Total", dec=None),
            _rec(4, 2, "864770.52", dec=Decimal("864770.52")),
            _rec(4, 3, "formula_cache", col_hidden=True),
        ]
        part = partition_sheet_cells(records, declared_hidden_cols={3})
        self.assertEqual([(c["row"], c["col"]) for c in part.visible_cells], [(0, 0), (0, 1), (4, 0), (4, 2)])
        self.assertEqual([(c["row"], c["col"]) for c in part.hidden_nonzero_cells], [(3, 0), (3, 2)])
        self.assertEqual(part.hidden_cols, [3])
        self.assertEqual(part.hidden_col_cell_count, 1)
        self.assertEqual(len(part.hidden_bands), 2)
        self.assertEqual(part.hidden_bands[0]["kind"], "hidden_noise")
        self.assertEqual(part.hidden_bands[0]["row_start"], 1)
        self.assertEqual(part.hidden_bands[0]["row_end"], 2)
        self.assertEqual(part.hidden_bands[0]["cell_count"], 5)
        self.assertEqual(part.hidden_bands[0]["error_count"], 1)
        self.assertEqual(part.hidden_bands[1]["kind"], "hidden_nonzero")
        self.assertEqual(part.hidden_bands[1]["nonzero_count"], 1)
        # Exact conservation invariant
        noise_cells = sum(b["cell_count"] for b in part.hidden_bands if b["kind"] == "hidden_noise")
        total = (
            len(part.visible_cells)
            + noise_cells
            + part.hidden_col_cell_count
            + len(part.hidden_nonzero_cells)
            + len(part.outside_print_cells)
        )
        self.assertEqual(total, len(records))

    def test_splits_distant_outside_print_area_but_keeps_adjacent_headers(self) -> None:
        records = [
            _rec(0, 0, "Approval header above PA"),  # gap 8 <= 20 -> stays in main
            _rec(8, 0, "Inside PA"),
            _rec(10, 10, "Corner inside PA"),
            _rec(0, 40, "Distant right note"),  # col gap 30 > 5 -> split
            _rec(500, 6, "Distant scratchpad"),  # row gap 480 > 20 -> split
        ]
        part = partition_sheet_cells(records, print_area="'S'!$A$9:$K$20", policy=SheetZonePolicy())
        self.assertEqual({(c["row"], c["col"]) for c in part.visible_cells}, {(0, 0), (8, 0), (10, 10)})
        self.assertEqual({(c["row"], c["col"]) for c in part.outside_print_cells}, {(0, 40), (500, 6)})

    def test_outside_print_area_guard_never_empties_sheet(self) -> None:
        records = [_rec(100, 0, "Real data outside stale PA")]
        part = partition_sheet_cells(records, print_area="'S'!$A$1:$C$10")
        self.assertEqual(len(part.visible_cells), 1)
        self.assertEqual(part.outside_print_cells, [])

    def test_audit_native_completeness_conserves_zoned_cells(self) -> None:
        raw_records = [
            {
                "row": 1,
                "hidden": False,
                "columns": [{"min": "3", "max": "3", "hidden": "1"}],
                "cells": {
                    "A1": {
                        "cell": "A1",
                        "type": "s",
                        "cache": {"state": "present", "lexeme": "Title"},
                        "visibility": {"row": False, "col": False},
                    },
                    "C1": {
                        "cell": "C1",
                        "type": "n",
                        "cache": {"state": "present", "lexeme": "99"},
                        "visibility": {"row": False, "col": True},
                    },
                },
            },
            {
                "row": 2,
                "hidden": True,
                "cells": {
                    "A2": {
                        "cell": "A2",
                        "type": "n",
                        "cache": {"state": "present", "lexeme": "0"},
                        "visibility": {"row": True, "col": False},
                    },
                    "B2": {
                        "cell": "B2",
                        "type": "e",
                        "cache": {"state": "error", "lexeme": "#N/A"},
                        "visibility": {"row": True, "col": False},
                    },
                },
            },
            {
                "row": 3,
                "hidden": True,
                "cells": {
                    "A3": {
                        "cell": "A3",
                        "type": "s",
                        "cache": {"state": "present", "lexeme": "Sub"},
                        "visibility": {"row": True, "col": False},
                    },
                    "B3": {
                        "cell": "B3",
                        "type": "n",
                        "cache": {"state": "present", "lexeme": "42.5"},
                        "visibility": {"row": True, "col": False},
                    },
                },
            },
            {
                "row": 60,
                "hidden": False,
                "cells": {
                    "B60": {
                        "cell": "B60",
                        "type": "n",
                        "cache": {"state": "present", "lexeme": "7"},
                        "visibility": {"row": False, "col": False},
                    },
                },
            },
        ]
        blocks = build_sheet_blocks(
            "sheet1", raw_records, {"name": "S1", "visibility": "visible", "print_area": "'S1'!$A$1:$B$10"}
        )
        self.assertEqual(
            [b["block_id"] for b in blocks], ["sheet1:table", "sheet1:hidden_nonzero", "sheet1:outside_print_area"]
        )
        issues = audit_native_completeness(
            "xlsx",
            [{"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}}],
            {"sheet1": raw_records},
            [{"page": 1, "blocks": blocks}],
        )
        self.assertEqual(issues, [])

    def test_table_rows_excludes_hidden_cells_by_default(self) -> None:
        from adapters.extensions.structural import table_rows

        tbl = {
            "rows": 3,
            "cols": 2,
            "cells": [
                {"row": 0, "col": 0, "text": "Visible", "visibility": "visible"},
                {"row": 0, "col": 1, "text": "HiddenCol", "visibility": "hidden"},
                {"row": 1, "col": 0, "text": "HiddenRow", "visibility": "hidden"},
                {"row": 2, "col": 0, "text": "OcgOff", "visibility": "ocg_off"},
                {"row": 2, "col": 1, "text": "NoFlag"},
            ],
        }
        self.assertEqual(table_rows(tbl), [(0, {0: "Visible"}), (2, {1: "NoFlag"})])
        self.assertEqual(
            table_rows(tbl, include_hidden=True),
            [(0, {0: "Visible", 1: "HiddenCol"}), (1, {0: "HiddenRow"}), (2, {0: "OcgOff", 1: "NoFlag"})],
        )


if __name__ == "__main__":
    unittest.main()
