"""Printed positions, independent totals and bounded gap repair."""

import unittest
from decimal import Decimal

from extensions.estimates import build_position_manifest
from extensions.estimates.engine.rim import PrintedPolicy, group_rows, layout


class PrintedPositionsTest(unittest.TestCase):
    def test_positions_and_gaps_share_the_window_limit(self):
        items = [{"source_position_number": str(i), "row_index": i} for i in [*range(1, 41), *range(83, 125)]]
        plan = build_position_manifest({"items": items, "rows_expected": 124}, window_size=500)
        self.assertEqual([len(w.expected_positions) for w in plan.windows], [40, 40, 40, 4])
        self.assertEqual(
            [p for w in plan.plan_backfill_windows() for p in w.missing_positions], [str(i) for i in range(41, 83)]
        )
        self.assertEqual(plan.windows[1].start_row, 40)
        self.assertEqual(plan.windows[1].end_row, 83)

    def test_offset_columns_and_position_total(self):
        policy = PrintedPolicy("итог", "смета", "объем", "ндс", "итого", "цена", "количество")
        header = [(0, {15: "Цена", 10: "Количество"}), (1, {i + 3: str(i) for i in range(1, 13)})]
        self.assertIsNone(layout(header[1:], policy))
        _, mapping = layout(header, policy)
        columns = {v: k for k, v in mapping.items()}
        rows = [(2, {4: "8.1", 6: "Работа"}), (3, {6: "Материал", 15: "10"}), (4, {6: "Итог", 14: "12 300,52"})]
        (group,) = group_rows(rows, columns, policy)
        self.assertEqual(group.amount, Decimal("12300.52"))
        self.assertEqual(len(group.rows), 2)
        for incomplete in [rows[:-1], rows[1:], rows + rows[-1:], rows[:-1] + [(4, {6: "Итог", 15: "NaN"})]]:
            with self.assertRaises(ValueError):
                group_rows(incomplete, columns, policy)
