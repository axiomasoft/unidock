import unittest
from decimal import Decimal

from adapters.host.projections.tables import Reading, Table, decimal, key
from benchmarks.ocr.ocr_fields import correct, score
from tools.progress import baseline, report


class Tables(unittest.TestCase):
    def test_numeric(self):
        self.assertEqual(key("1 987,61"), key("1\u00a0987.61"))
        self.assertEqual(decimal("−73,15"), Decimal("-73.15"))
        self.assertNotEqual(key("−73,15"), key("73,15"))
        for bad in ("12,345", "1.021", "2,76,", "7 01,56", "4,1.3", "100 руб.", ""):
            self.assertIsNone(decimal(bad))

    def test_duplicate_value_in_wrong_column(self):
        # Same row and same number. Only the last column carries the total.
        def amount(x):
            obs = {"pdf_mpt": [[x, y] for x, y in [(x, 495000), (x + 1000, 495000), (x + 1000, 499000), (x, 499000)]]}
            words = (dict(value=dict(observation=obs)),)
            return Reading({"ref": "point"}, "prepared", "21,50", words, False)

        controls = [dict(index=3, role="amount1", kind="number", page=1, box=[1262, 686, 1397, 777])]
        geometry = dict(pdf_size=[1500.0, 1200.0])
        for x, want in [(820000, "value"), (1360000, "pair")]:
            outcomes, counters, _ = score(
                ["", "", "", "21.50"],
                {"amount1": (1, amount(x))},
                controls,
                geometry=geometry,
            )
            self.assertEqual(outcomes[3], want)
            self.assertEqual(counters["address_correct"], want == "pair")

    def test_mixed_version(self):
        def row(n, version):
            return dict(
                address=dict(
                    rev="rev",
                    snap="snap",
                    space="space",
                    part="ocr1",
                    ref=f"ocr1-row{n}",
                    selector=dict(kind="record", path=[str(n)]),
                ),
                value=dict(source_sha="src", method=version, v=1, row=n, page=1, observation=dict(kind="region")),
            )

        with self.assertRaises(ValueError):
            Table([row(1, "a"), row(2, "b")])

    def test_missing_address(self):
        base_rows, _ = baseline()
        sample_code = next(code for code, r in base_rows.items() if r["targets"])
        with self.assertRaises(ValueError):
            report(
                [
                    dict(
                        run="bad",
                        scope="probe",
                        modes={
                            "retry": [
                                dict(
                                    code=sample_code,
                                    targets=["pair"] + ["missing"] * (len(base_rows[sample_code]["targets"]) - 1),
                                    address_correct=0,
                                    address_wrong=1,
                                )
                            ]
                        },
                    )
                ]
            )

    def test_synthetic_stream_table_and_arithmetic(self):
        from extensions.estimates import EstimateExtension
        from extensions.estimates.engine.ocr_projection import (
            EstimateOcrPolicy,
            com_arithmetic_check,
            extract,
            percent_check,
            ssr8_arithmetic_check,
            tables_to_domain_document,
        )

        def w(row_num, text, x0, x1, y_top, crop_h=800):
            y0, y1 = crop_h - y_top - 8, crop_h - y_top
            return dict(
                address=dict(
                    rev="r",
                    snap="s",
                    space="sp",
                    part="ocr1",
                    ref=f"ocr1-row{row_num}",
                    selector=dict(kind="record", path=[str(row_num)]),
                ),
                value=dict(
                    source_sha="src",
                    method="m",
                    v=1,
                    row=row_num,
                    page=1,
                    observation=dict(
                        kind="word",
                        profile="prepared",
                        text=text,
                        pdf_mpt=[
                            [x0 * 1000, y0 * 1000],
                            [x1 * 1000, y0 * 1000],
                            [x1 * 1000, y1 * 1000],
                            [x0 * 1000, y1 * 1000],
                        ],
                    ),
                ),
            )

        recs = [
            dict(
                address=dict(
                    rev="r",
                    snap="s",
                    space="sp",
                    part="ocr1",
                    ref="ocr1-row1",
                    selector=dict(kind="record", path=["1"]),
                ),
                value=dict(
                    source_sha="src",
                    method="m",
                    v=1,
                    row=1,
                    page=1,
                    observation=dict(
                        kind="region", crop=["0", "0", "600", "800"], profiles=dict(prepared=dict(correction=0))
                    ),
                ),
            )
        ]
        row_id = 2
        for text, x0, x1 in [("Сметная", 100, 150), ("стоимость", 160, 220)]:
            recs.append(w(row_id, text, x0, x1, 50))
            row_id += 1
        for k, cx in enumerate([60, 110, 220, 310, 365, 420, 475, 530], 1):
            recs.append(w(row_id, str(k), cx - 4, cx + 4, 80))
            row_id += 1
        # Data row: 100,50 + 20,25 == 120,75
        for text, x0, x1 in [
            ("1", 57, 63),
            ("Код", 95, 120),
            ("Работа", 180, 230),
            ("100,50", 295, 325),
            ("20,25", 350, 380),
            ("120,75", 510, 545),
        ]:
            recs.append(w(row_id, text, x0, x1, 110))
            row_id += 1
        table = Table(recs)
        stream = table.stream_rows(("prepared",))
        self.assertIsNotNone(stream)
        self.assertEqual(stream.columns, 8)
        self.assertEqual(len(stream.rows), 1)
        self.assertEqual(
            ssr8_arithmetic_check({1: table}, ("prepared",)),
            {"checked": 1, "consistent": 1, "mismatch": 0, "status": "consistent"},
        )
        extracted = extract({1: table}, ("prepared",))
        self.assertEqual(extracted["ssr8_pos1"][1].text, "1")
        self.assertEqual(extracted["ssr8_total1"][1].text, "120,75")
        policy = EstimateOcrPolicy()
        # Dispatch must not depend on document ID.
        self.assertEqual(
            policy.check_arithmetic("arbitrary-doc-999", {1: table}, ("prepared",), extracted)["status"],
            "consistent",
        )
        doc = tables_to_domain_document("ssr-test", {1: table}, ("prepared",))
        self.assertEqual(len(doc.blocks), 2)
        self.assertEqual(doc.blocks[0].address["ref"], "ocr1-row12")
        self.assertIsInstance(EstimateExtension().analyze(doc).stats["pages_seen"], int)

        # Verify neutral normalization in correct() driven by explicit kind.
        self.assertTrue(correct("Раздел 1: Работы", "Раздел 1. Работы", kind="heading"))
        self.assertTrue(correct("Section 2: Works", "Section 2. Works", kind="heading"))
        self.assertTrue(correct("НДС (20%)", "НДС 20%", kind="percent_label"))
        self.assertTrue(correct("VAT (10%)", "VAT 10%", kind="percent_label"))
        self.assertTrue(correct("12,50", "12.50", kind="number"))
        self.assertTrue(correct("1.", "1", kind="index"))

        # Verify percent_check & com_arithmetic_check dispatch without doc IDs.
        fake_addr = {"ref": "r1"}
        sel_pct = {
            "amount1": (1, Reading(fake_addr, "prepared", "1 000,00", (), False)),
            "name2": (1, Reading(fake_addr, "prepared", "НДС 22%", (), False)),
            "amount2": (1, Reading(fake_addr, "prepared", "220,00", (), False)),
        }
        self.assertEqual(percent_check(sel_pct), "consistent")
        self.assertEqual(policy.check_arithmetic("any-id", {}, ("prepared",), sel_pct), "consistent")
        sel_com = {
            "com_qty1": (1, Reading(fake_addr, "prepared", "2", (), False)),
            "com_price1": (1, Reading(fake_addr, "prepared", "150,50", (), False)),
            "com_total1": (1, Reading(fake_addr, "prepared", "301,00", (), False)),
            "com_grand_total": (1, Reading(fake_addr, "prepared", "301,00", (), False)),
        }
        self.assertEqual(com_arithmetic_check(sel_com)["status"], "consistent")
        self.assertEqual(policy.check_arithmetic("any-id", {}, ("prepared",), sel_com)["status"], "consistent")
