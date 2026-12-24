"""Synthetic transition checks, no private source archive needed."""
from decimal import Decimal
import unittest
import xml.etree.ElementTree as ET

from integrations.agelto.gsfx import decimal, positions, quantity
from integrations.agelto.map import group, references, SERVICES
from experiments.mixed_lines import align, Line


class Transition(unittest.TestCase):
    def test_quantity(self):
        tree = ET.fromstring("""<Document><Chapters><Chapter><Chapter>
            <Position Quantity="formula"><Quantity Result="-1,20"/><Resources>
            <Quantity Result="8"/></Resources><Quantity Fx="x"/></Position>
            <Position Quantity="1"><Quantity Result=""/></Position>
            </Chapter></Chapter></Chapters></Document>""")
        (path, attrs, _, values), (other, fallback, _, empty) = positions(tree)
        self.assertEqual(quantity(path, attrs, values), (path + "/Quantity[1]", "Result", "-1,20"))
        self.assertEqual(quantity(other, fallback, empty)[2], "")
        self.assertEqual(quantity(other, fallback, [])[2], "1")
        self.assertIsNone(quantity(path, {}, []))
        with self.assertRaises(ValueError):
            quantity(other, fallback, values)
        self.assertEqual(decimal(" -1,20"), Decimal("-1.2"))
        for invalid in ("1+1", "3 5", "NaN", "1e2", None, ""):
            self.assertIsNone(decimal(invalid))

    def test_mixed_lines(self):
        native = "  Сумма   12\n\nИтого"
        self.assertEqual(align(native, "Сумма 12\n-1,2\nИтого"), [
            Line("  Сумма   12", 1, 1), Line("-1,2", None, 2), Line("Итого", 3, 3)])
        for body in ("Сумма 120\nИтого", "Сумма 1 2\nИтого", "Итого\nСумма 12\nabc",
                     "Сумма 12\nИтого\nИтого", "Сумма 12\nИтого", "Сумма 12\nextra"):
            self.assertIsNone(align(native, body))
        self.assertIsNone(align("", "ab"))
        self.assertIsNone(align("abc", "abc\n123\0"))
        self.assertEqual(align("", "три"), [Line("три", None, 1)])

    def test_mentions(self):
        source = SERVICES + "Prepare/Gsfx/GsfxXmlParser.php"
        self.assertEqual(group(source), "gsfx")
        self.assertEqual(group(SERVICES + "Screening/Decision.php"), "host")
        self.assertEqual(references([(source, "GsfxXmlParser"), ("user", "GsfxXmlParserOther\n"
                                    "new GsfxXmlParser();\nGsfxXmlParser")], [source]),
                         {source: {"user": 2}})
