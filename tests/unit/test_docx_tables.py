"""Unit checks for generic DOCX table projection over synthetic D18 records."""

import unittest

from adapters.host.projections.docx_tables import extract_tables, project_rows

_HEADER = (
    ("№", "позиц"),
    ("наименование",),
    ("ед", "изм"),
    ("кол", "объем", "объём"),
    ("цена", "расцен", "стоимость"),
    ("стоимость", "сумма", "всего"),
)
_FIELDS = (
    "source_position_number",
    "name",
    "unit",
    "quantity",
    "unit_price_curr",
    "total_price_curr",
)


def _rec(row_num, path, text="", tag="t", part="part1", snap="s1"):
    return dict(
        address=dict(
            v=1,
            space="local",
            rev="r1",
            snap=snap,
            part=part,
            ref=f"{part}-row{row_num}",
            selector=dict(kind="record", path=[str(row_num)]),
        ),
        value=dict(row=row_num, tag=tag, path=path, text=text),
    )


class DocxTables(unittest.TestCase):
    def test_extract_and_project_generic_table(self):
        hdr = ["№", "Наименование", "Ед. изм.", "Кол-во", "Цена, руб.", "Стоимость, руб."]
        val = ["1", "Позиция А", "шт", "2", "100,50", "201,00"]
        recs = []
        n = 1
        for tr, cells in ((1, hdr), (2, val)):
            for tc, text in enumerate(cells, 1):
                recs.append(_rec(n, f"/document[1]/body[1]/tbl[1]/tr[{tr}]/tc[{tc}]/p[1]/r[1]/t[1]", text))
                n += 1
        tables = extract_tables(recs)
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].column_count, 6)
        items = project_rows(tables, header=_HEADER, fields=_FIELDS)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["quantity"], "2")
        self.assertEqual(items[0]["total_price_curr"], "201,00")
        self.assertEqual(len(items[0]["addresses"]), 6)

    def test_negative_non_estimate_table(self):
        recs = [
            _rec(1, "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "Параметр"),
            _rec(2, "/document[1]/body[1]/tbl[1]/tr[1]/tc[2]/p[1]/r[1]/t[1]", "Значение"),
            _rec(3, "/document[1]/body[1]/tbl[1]/tr[2]/tc[1]/p[1]/r[1]/t[1]", "1"),
            _rec(4, "/document[1]/body[1]/tbl[1]/tr[2]/tc[2]/p[1]/r[1]/t[1]", "Да"),
        ]
        self.assertEqual(project_rows(extract_tables(recs), header=_HEADER, fields=_FIELDS), [])

    def test_mixed_snapshot_rejected(self):
        recs = [
            _rec(1, "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "a", snap="s1"),
            _rec(2, "/document[1]/body[1]/tbl[1]/tr[1]/tc[2]/p[1]/r[1]/t[1]", "b", snap="s2"),
        ]
        with self.assertRaises(ValueError):
            extract_tables(recs)

    def test_vanished_text_skipped(self):
        visible = _rec(1, "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "Видимый")
        hidden = _rec(2, "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[2]/t[1]", "Скрытый")
        hidden["value"]["hidden"] = True
        hidden["value"]["hidden_reason"] = "w:vanish"
        tables = extract_tables([visible, hidden])
        self.assertEqual(tables[0].rows[0][0].text, "Видимый")
