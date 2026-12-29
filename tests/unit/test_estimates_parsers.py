"""Tests for versioned domain parsers in `extensions/estimates/parsers/` and offline XSD registry."""

from __future__ import annotations

import shutil
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from extensions.estimates.parsers import (
    GSFX_DOC_TYPE_GUID,
    deduplicate_composite_walls,
    lookup_xsd_profile,
    parse_arps_1_10,
    parse_fns_xml,
    parse_gge_xml,
    parse_gsfx_bytes,
    verify_xsd_registry,
)
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _make_gsfx_zip(xml_bytes: bytes, props: bytes = b"Version=1\n", *, encrypt_flag: bool = False) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Properties.txt", props)
        zf.writestr("Data.xml", xml_bytes)
        zf.writestr("Data.sign", b"sig")
    raw = bytearray(buf.getvalue())
    if encrypt_flag:
        # Flip general-purpose bit 0 (encrypted) in both local and central directory headers.
        raw[6] |= 1
        cd_pos = raw.index(b"PK\x01\x02")
        raw[cd_pos + 8] |= 1
    return bytes(raw)


class EstimatesParsersTests(unittest.TestCase):
    def test_gge_and_mge_profiles_and_explicit_gaps(self) -> None:
        rim = (
            "<LocalEstimateResourceIndexMethod><Meta><SchemaVersion>3.01</SchemaVersion></Meta>"
            "<Position><Code>GESN-01</Code><Name>Work</Name><Quantity>2,5</Quantity>"
            "<UnitPrice>100.00</UnitPrice><Total>250.00</Total></Position>"
            "</LocalEstimateResourceIndexMethod>"
        )
        doc = parse_gge_xml(rim)
        self.assertEqual(doc.profile, "gge_federal_3_01")
        self.assertEqual(doc.doc_kind, "lsr_rim")
        self.assertEqual(doc.gaps, ())
        self.assertEqual(doc.items[0]["quantity"]["value"], "2.5")
        self.assertEqual(doc.items[0]["address"]["v"], 1)

        ka = parse_gge_xml('<MarketAnalysis version="4.02"/>')
        self.assertEqual((ka.profile, ka.doc_kind), ("gge_ka_4_02", "ka"))

        pz = parse_gge_xml('<ExplanatoryNote version="4.01"/>')
        self.assertEqual((pz.profile, pz.doc_kind), ("gge_pz_4_01", "pz"))

        mge = parse_gge_xml('<LocalEstimate version="1.09.13"/>', is_mge=True)
        self.assertEqual(mge.profile, "mge_regional_1_09_13")

        v302 = parse_gge_xml('<LocalEstimateResourceIndexMethod version="3.02"/>')
        self.assertTrue(any(g["reason"] == "gge_unsupported_federal_version_3_02" for g in v302.gaps))

        svor = parse_gge_xml('<ComparativeStatement version="3.01"/>')
        self.assertTrue(any(g["reason"] == "gge_svor_no_official_xsd" for g in svor.gaps))

        wrapped = (
            '<Construction xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
            ' xsi:noNamespaceSchemaLocation="LocalEstimateResourceIndexMethod-3_01.xsd">'
            "<Object><Estimate><Sections><Section><Num>1</Num><Name>S1</Name><Items>"
            "<Item><Material><Num>1</Num><Name>Tape</Name><Code>L-1</Code><Unit>m</Unit>"
            "<Consumption>1.25</Consumption><PriceCur>2.50</PriceCur><PriceTotalCur>3.13</PriceTotalCur>"
            "<IsReturnMat>true</IsReturnMat></Material></Item>"
            "<Item><Cost><Num>2</Num><Code>01-01</Code><Name>Mount</Name><Unit>pc</Unit>"
            "<Quantity>2</Quantity><Totals><PriceCur>100.00</PriceCur></Totals></Cost></Item>"
            "</Items></Section></Sections></Estimate></Object></Construction>"
        )
        wdoc = parse_gge_xml(wrapped)
        self.assertEqual((wdoc.profile, wdoc.schema_family, wdoc.doc_kind), ("gge_federal_3_01", "gge_rim", "lsr_rim"))
        self.assertEqual(wdoc.gaps, ())
        self.assertEqual(len(wdoc.items), 2)
        self.assertEqual(wdoc.items[0]["code"], "L-1")
        self.assertEqual(wdoc.items[0]["name"], "Tape")
        self.assertEqual(wdoc.items[0]["unit"], "m")
        self.assertEqual(wdoc.items[0]["quantity"]["value"], "1.25")
        self.assertEqual(wdoc.items[0]["price"]["value"], "2.50")
        self.assertEqual(wdoc.items[0]["total"]["value"], "3.13")
        self.assertTrue(wdoc.items[0]["is_return_material"])
        self.assertEqual(wdoc.items[1]["code"], "01-01")
        self.assertEqual(wdoc.items[1]["total"]["value"], "100.00")

    def test_fns_ks2_ks3_and_upd(self) -> None:
        ks2 = (
            '<?xml version="1.0" encoding="windows-1251"?>'
            '<Файл ВерсФорм="1.00"><Документ КНД="1175001">'
            '<РеквДок НомерДок="12" ДатаДок="01.10.2026"/>'
            '<АктВыпРаб><СведРаб НаимРаб="Монтаж" КолВо="3" Цена="100.50" СтВсего="301.50"/></АктВыпРаб>'
            "</Документ></Файл>"
        ).encode("windows-1251")
        parsed_ks2 = parse_fns_xml(ks2)
        self.assertEqual(parsed_ks2.profile, "fns_ks2_1_00")
        self.assertEqual(parsed_ks2.document_number, "12")
        self.assertEqual(parsed_ks2.rows[0]["total"]["value"], "301.50")

        ks3 = '<Файл ВерсФорм="1.00"><Документ КНД="1175002"><СправкаСтоимРаб><СтрКС3 Наим="Этап 1" СтВсего="0"/></СправкаСтоимРаб></Документ></Файл>'
        parsed_ks3 = parse_fns_xml(ks3)
        self.assertEqual(parsed_ks3.profile, "fns_ks3_1_00")
        self.assertEqual(parsed_ks3.rows[0]["total"]["state"], "zero")

        upd = '<Файл ВерсФорм="5.03"><Документ КНД="1115131"><СвСчФакт НомерСчФ="77" ДатаСчФ="02.10.2026"/><СведТов НаимТов="Кабель" КолТов="10" ЦенаТов="5" СтТовУчНал="50"/></Документ></Файл>'
        parsed_upd = parse_fns_xml(upd)
        self.assertEqual(parsed_upd.profile, "fns_upd_5_03")
        self.assertEqual(parsed_upd.rows[0]["price"]["value"], "5")

    def test_gsfx_parser_and_encrypted_gap(self) -> None:
        xml = (
            f'<?xml version="1.0" encoding="windows-1251"?>'
            f'<Document DocumentType="{GSFX_DOC_TYPE_GUID}">'
            '<Chapters><Chapter Caption="Раздел 1"><Position Caption="Поз 1">'
            '<Quantity Result="1.5"/>'
            '<Resources><Tzm2022 Quantity="2" Price="10"/></Resources>'
            '<Itog><ItogRes><Itog><Itog DataType="Total" TotalCurr="15"/></Itog></ItogRes></Itog>'
            "</Position></Chapter></Chapters>"
            '<Indexes><IndexesRes><Index Code="r1"/></IndexesRes></Indexes>'
            "</Document>"
        ).encode("windows-1251")
        parsed = parse_gsfx_bytes(_make_gsfx_zip(xml, b"Title=Test\n"))
        self.assertEqual(parsed.properties["Title"], "Test")
        self.assertEqual(len(parsed.positions), 1)
        self.assertEqual(parsed.positions[0]["quantities"][0]["value"]["value"], "1.5")
        self.assertEqual(len(parsed.catalog), 1)
        self.assertEqual(parsed.gaps, ())

        enc = parse_gsfx_bytes(_make_gsfx_zip(xml, encrypt_flag=True))
        self.assertTrue(any(g["reason"] == "gsfx_encrypted_container" for g in enc.gaps))

        gs_xml = (
            f'<?xml version="1.0" encoding="windows-1251"?>'
            f'<Document DocumentType="{GSFX_DOC_TYPE_GUID}">'
            '<Chapters><Chapter Caption="Раздел 1"><Position Caption="Поз 1" Units="100 м2">'
            '<Quantity Result="2,035"/>'
            "</Position></Chapter></Chapters>"
            "</Document>"
        ).encode("windows-1251")
        gs_parsed = parse_gsfx_bytes(_make_gsfx_zip(gs_xml, b"Title=GS\nTotal=8984983.08\n"))
        self.assertEqual(gs_parsed.positions[0]["unit"], "100 м2")
        self.assertEqual(len(gs_parsed.totals), 1)
        self.assertEqual(gs_parsed.totals[0]["amount"], "8984983.08")
        self.assertEqual(gs_parsed.gaps, ())

    def test_arps_1_10_encodings_and_empty_coerced_zero(self) -> None:
        text = "1#АРПС 1.10#1\n20#1#C-01#Бетон#м3##120,50#0#\n"
        for enc in ("cp866", "windows-1251"):
            parsed = parse_arps_1_10(text.encode(enc), encoding=enc)
            self.assertTrue(parsed.signature_ok)
            self.assertEqual(parsed.encoding, enc)
            row = parsed.rows[0]
            self.assertEqual(row["quantity"]["state"], "absent")
            self.assertEqual(row["price"]["value"], "120.50")
            self.assertEqual(row["total"]["state"], "zero")
            self.assertTrue(
                any(d["reason"] == "arps_empty_coerced_zero" and d["field"] == "quantity" for d in parsed.diagnostics)
            )

    def test_xsd_registry_integrity_and_tamper_rejection(self) -> None:
        reg = verify_xsd_registry()
        self.assertTrue(reg["offline_only"])
        self.assertIsNotNone(lookup_xsd_profile("gge_federal_3_01"))
        self.assertFalse(lookup_xsd_profile("gge_svor")["official_xsd_available"])

        with Scratch() as folder:
            copy = Path(folder) / "xsd"
            shutil.copytree(ROOT / "extensions/estimates/xsd", copy)
            (copy / "gge-3.01.xsd").write_text("<tampered/>", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "xsd_manifest_sha_mismatch"):
                verify_xsd_registry(copy)

    def test_ifc_composite_wall_deduplication(self) -> None:
        out = deduplicate_composite_walls(
            [
                {"global_id": "w1", "ifc_class": "IfcWall", "qto_net_area": "100.5"},
                {"global_id": "c1", "ifc_class": "IfcCovering", "parent_wall_id": "w1", "qto_net_area": "100.5"},
                {"global_id": "c2", "ifc_class": "IfcCovering", "qto_net_area": "12.5"},
            ]
        )
        self.assertEqual(len(out["accepted"]), 2)
        self.assertEqual(len(out["deduplicated"]), 1)
        self.assertEqual(out["deduplicated"][0]["deduplicated_against"], "w1")
        self.assertEqual(out["total_net_area"], "113.0")


if __name__ == "__main__":
    unittest.main()
