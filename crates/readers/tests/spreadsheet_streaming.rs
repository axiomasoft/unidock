//! Streaming tests for hardened XLSX/XLSM, native ODS (ODF 1.2-1.4), and native XLSB (BIFF12).
#![cfg(feature = "office")]

use anyhow::Result;
use serde_json::Value;
use std::io::{Cursor, Write};
use unidock_reader_api::Reader;
use unidock_readers::Office;

fn make_zip(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
    let mut w = zip::ZipWriter::new(Cursor::new(Vec::new()));
    let opts = zip::write::SimpleFileOptions::default();
    for (name, body) in entries {
        w.start_file(*name, opts)?;
        w.write_all(body)?;
    }
    Ok(w.finish()?.into_inner())
}

fn assert_cell_v1_shape(cell: &Value) {
    let obj = cell.as_object().expect("cell object");
    let required = [
        "v",
        "cell",
        "type",
        "style",
        "formula",
        "cache",
        "raw_ref",
        "visibility",
        "master_cell",
        "master_anchor",
        "sst_index",
        "merge_origin",
    ];
    assert_eq!(obj.len(), required.len(), "unexpected cell keys: {obj:?}");
    for k in required {
        assert!(obj.contains_key(k), "missing cell key {k}");
    }
    assert_eq!(obj["v"], 1);
    let vis = obj["visibility"].as_object().expect("visibility object");
    assert_eq!(vis.len(), 3);
    assert!(matches!(
        vis["sheet"].as_str(),
        Some("visible" | "hidden" | "veryHidden")
    ));
}

fn current_rss_bytes() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            let kb: u64 = rest.split_whitespace().next()?.parse().ok()?;
            return Some(kb * 1024);
        }
    }
    None
}

#[test]
fn xlsx_extended_parts_spill_anchors_and_macro_flag() -> Result<()> {
    let content_types = br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/metadata.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheetMetadata+xml"/>
</Types>"#;
    let root_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"#;
    let wb = br#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="S1" sheetId="1" r:id="r1"/></sheets></workbook>"#;
    let wb_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sheetMetadata" Target="metadata.xml"/>
</Relationships>"#;
    let metadata = br#"<metadata xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:xda="http://schemas.microsoft.com/office/spreadsheetml/2017/dynamicarray">
<metadataTypes count="1"><metadataType name="XLDAPR" minSupportedVersion="120000" copy="1" pasteAll="1"/></metadataTypes>
<futureMetadata name="XLDAPR" count="1"><bk><extLst><ext><xda:dynamicArrayProperties fDynamic="1" fCollapsed="0"/></ext></extLst></bk></futureMetadata>
<cellMetadata count="1"><bk><rc t="1" v="0"/></bk></cellMetadata>
</metadata>"#;
    // Sparse high shared-formula index (si=65000) would blow up a naive Vec.
    let sheet = br#"<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<sheetData>
<row r="1">
  <c r="A1" cm="1"><f t="array" ref="A1:A3">SEQUENCE(3)</f><v>1</v></c>
  <c r="B1"><f t="shared" ref="B1:B2" si="65000">A1*2</f><v>2</v></c>
</row>
<row r="2">
  <c r="B2"><f t="shared" si="65000"/><v>4</v></c>
</row>
</sheetData></worksheet>"#;
    let threaded = br#"<ThreadedComments xmlns="http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments">
<threadedComment ref="A1" id="{1}" personId="{p}" dT="2026-01-01T00:00:00Z"><text>Check</text></threadedComment>
</ThreadedComments>"#;
    let pivot = br#"<pivotCacheDefinition xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<cacheSource type="worksheet"><worksheetSource sheet="S1" ref="A1:B2"/></cacheSource>
<cacheFields count="1"><cacheField name="Amount" numFmtId="2"/></cacheFields>
</pivotCacheDefinition>"#;
    let chart = br#"<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
<c:title><c:tx><c:rich><a:p><a:r><a:t>Series Title</a:t></a:r></a:p></c:rich></c:tx></c:title>
<c:ser><c:val><c:numRef><c:f>S1!$B$1:$B$2</c:f></c:numRef></c:val></c:ser>
</c:chartSpace>"#;
    let ext_link = br#"<externalLink xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<externalBook><sheetNames><sheetName val="ExtSheet"/></sheetNames>
<sheetDataSet><sheetData sheetId="0"><row r="1"><cell r="C1"><v>42.5</v></cell></row></sheetData></sheetDataSet>
</externalBook></externalLink>"#;
    let ext_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="externalLinkPath" Target="https://example.invalid/book.xlsx" TargetMode="External"/>
</Relationships>"#;

    let raw = make_zip(&[
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", root_rels),
        ("xl/workbook.xml", wb),
        ("xl/_rels/workbook.xml.rels", wb_rels),
        ("xl/metadata.xml", metadata),
        ("xl/worksheets/sheet1.xml", sheet),
        ("xl/threadedComments/threadedComment1.xml", threaded),
        ("xl/pivotCache/pivotCacheDefinition1.xml", pivot),
        ("xl/charts/chart1.xml", chart),
        ("xl/externalLinks/externalLink1.xml", ext_link),
        ("xl/externalLinks/_rels/externalLink1.xml.rels", ext_rels),
        ("xl/vbaProject.bin", b"FAKE_VBA_NEVER_EXEC"),
    ])?;

    let mut scratch = vec![0u8; 4 << 20];
    let reader = Office::new(&mut scratch);
    let catalog = reader.probe(&raw)?;
    assert_eq!(catalog["format"], "xlsm");
    assert_eq!(catalog["macro_present_unexecuted"], true);

    let mut saw_spill = false;
    let mut saw_vba_gap = false;
    let mut saw_threaded = false;
    let mut saw_pivot = false;
    let mut saw_chart = false;
    let mut saw_ext_cache = false;
    reader.visit(&raw, &mut |ev| {
        if ev["op"] == "Block" {
            for r in unidock_model::records(&ev["data"]) {
                if r["spill_anchors"]["A1"]["dynamic_array"] == true {
                    saw_spill = true;
                    assert_cell_v1_shape(&r["cells"]["A1"]);
                }
                if r["kind"] == "threaded_comment" && r["text"] == "Check" {
                    saw_threaded = true;
                }
                if r["kind"] == "pivot_field" && r["name"] == "Amount" {
                    saw_pivot = true;
                }
                if r["kind"] == "chart_label" && r["text"] == "Series Title" {
                    saw_chart = true;
                }
                if r["kind"] == "external_link_cache" && r["lexeme"] == "42.5" {
                    saw_ext_cache = true;
                }
            }
        }
        if ev["op"] == "Gap" && ev["reason"] == "macro_present_unexecuted" {
            saw_vba_gap = true;
        }
        Ok(())
    })?;
    assert!(saw_spill);
    assert!(saw_vba_gap);
    assert!(saw_threaded);
    assert!(saw_pivot);
    assert!(saw_chart);
    assert!(saw_ext_cache);
    Ok(())
}

#[test]
fn ods_native_streaming_exact_decimal_rle_bomb_and_covered_cells() -> Result<()> {
    let content = concat!(
        r#"<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" "#,
        r#"xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" "#,
        r#"xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" "#,
        r#"xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" "#,
        r#"xmlns:number="urn:oasis:names:tc:opendocument:xmlns:number:1.0">"#,
        r#"<office:automatic-styles>"#,
        r#"<number:number-style style:name="N1"><number:number number:display-factor="1000" number:decimal-places="2"/></number:number-style>"#,
        r#"<style:style style:name="ce1" style:family="table-cell" style:data-style-name="N1"/>"#,
        r#"<style:style style:name="ro_hid" style:family="table-row"><style:table-row-properties table:visibility="collapse"/></style:style>"#,
        r#"</office:automatic-styles>"#,
        r#"<office:body><office:spreadsheet><table:table table:name="Data">"#,
        r#"<table:table-column table:number-columns-repeated="2"/>"#,
        // Row 1: exact high-precision decimal (exceeds f64 53-bit precision) + merged span
        r#"<table:table-row>"#,
        r#"<table:table-cell table:style-name="ce1" office:value-type="float" office:value="12345678901234567890.123456789" table:number-columns-spanned="2"/>"#,
        r#"<table:covered-table-cell/>"#,
        r#"</table:table-row>"#,
        // Row 2: hidden row with formula and zero value
        r#"<table:table-row table:style-name="ro_hid">"#,
        r#"<table:table-cell office:value-type="float" office:value="0" table:formula="of:=SUM([.A1:.A1])"/>"#,
        r#"<table:table-cell office:value-type="string" office:string-value=""><text:p></text:p></table:table-cell>"#,
        r#"</table:table-row>"#,
        // Empty repeated bomb: 1,048,570 rows x 16,384 empty cells -> O(1) skip
        r#"<table:table-row table:number-rows-repeated="1048570">"#,
        r#"<table:table-cell table:number-columns-repeated="16384"/>"#,
        r#"</table:table-row>"#,
        r#"</table:table>"#,
        // Second sheet: hostile non-empty RLE bomb -> clean ods_rle_limit gap
        r#"<table:table table:name="Bomb">"#,
        r#"<table:table-row table:number-rows-repeated="50000">"#,
        r#"<table:table-cell office:value-type="float" office:value="1"/>"#,
        r#"</table:table-row>"#,
        r#"</table:table>"#,
        r#"</office:spreadsheet></office:body></office:document-content>"#,
    );
    let raw = make_zip(&[
        (
            "mimetype",
            b"application/vnd.oasis.opendocument.spreadsheet",
        ),
        ("content.xml", content.as_bytes()),
    ])?;

    let mut scratch = vec![0u8; 4 << 20];
    let reader = Office::new(&mut scratch);
    let catalog = reader.probe(&raw)?;
    assert_eq!(catalog["format"], "ods");
    let mut rows = Vec::new();
    let mut gaps = Vec::new();
    reader.visit(&raw, &mut |ev| {
        if ev["op"] == "Block" {
            rows.extend_from_slice(unidock_model::records(&ev["data"]));
        } else if ev["op"] == "Gap" {
            gaps.push((ev["part"].clone(), ev["reason"].clone()));
        }
        Ok(())
    })?;
    assert_eq!(rows.len(), 2);
    assert_cell_v1_shape(&rows[0]["cells"]["A1"]);
    assert_eq!(
        rows[0]["cells"]["A1"]["cache"]["lexeme"],
        "12345678901234567890.123456789"
    );
    assert_eq!(rows[0]["display_factors"]["A1"], "1000");
    assert_eq!(rows[0]["cells"]["B1"]["merge_origin"], "A1");
    assert_eq!(rows[1]["cells"]["A2"]["visibility"]["row"], true);
    assert_eq!(rows[1]["cells"]["A2"]["cache"]["lexeme"], "0");
    assert_eq!(
        rows[1]["cells"]["A2"]["formula"]["attributes"]["syntax"],
        "openformula"
    );
    assert_eq!(rows[1]["cells"]["B2"]["cache"]["state"], "empty_string");
    assert_eq!(
        gaps,
        vec![(
            serde_json::json!("sheet2"),
            serde_json::json!("ods_rle_limit")
        )]
    );
    if let Some(rss) = current_rss_bytes() {
        assert!(rss <= unidock_model::RSS, "RSS exceeded 256 MiB: {rss}");
    }
    Ok(())
}

fn push_biff12_rec(buf: &mut Vec<u8>, id: u16, body: &[u8]) {
    if id < 0x80 {
        buf.push(id as u8);
    } else {
        buf.push(((id & 0x7F) | 0x80) as u8);
        buf.push((id >> 7) as u8);
    }
    let mut len = body.len();
    loop {
        let mut b = (len & 0x7F) as u8;
        len >>= 7;
        if len > 0 {
            b |= 0x80;
        }
        buf.push(b);
        if len == 0 {
            break;
        }
    }
    buf.extend_from_slice(body);
}

fn xl_wide(s: &str) -> Vec<u8> {
    let units: Vec<u16> = s.encode_utf16().collect();
    let mut out = (units.len() as u32).to_le_bytes().to_vec();
    for u in units {
        out.extend_from_slice(&u.to_le_bytes());
    }
    out
}

#[test]
fn xlsb_native_biff12_rk_decimal_visibility_and_bigname() -> Result<()> {
    let mut wb = Vec::new();
    push_biff12_rec(&mut wb, 0x0099, &[0x01, 0, 0, 0]); // date1904=true
    let mut sh1 = Vec::new();
    sh1.extend_from_slice(&0u32.to_le_bytes()); // visible
    sh1.extend_from_slice(&1u32.to_le_bytes());
    sh1.extend_from_slice(&xl_wide("rId1"));
    sh1.extend_from_slice(&xl_wide("Main"));
    push_biff12_rec(&mut wb, 0x009C, &sh1);
    let mut sh2 = Vec::new();
    sh2.extend_from_slice(&2u32.to_le_bytes()); // veryHidden
    sh2.extend_from_slice(&2u32.to_le_bytes());
    sh2.extend_from_slice(&xl_wide("rId2"));
    sh2.extend_from_slice(&xl_wide("Secret"));
    push_biff12_rec(&mut wb, 0x009C, &sh2);
    push_biff12_rec(&mut wb, 0x016A, &3u32.to_le_bytes()); // BrtExternSheet count=3
    push_biff12_rec(&mut wb, 0x0271, &[0x55; 16]); // BrtBigName (code 625)

    let mut sst = Vec::new();
    push_biff12_rec(&mut sst, 0x009F, &[1, 0, 0, 0, 1, 0, 0, 0]);
    let mut si = vec![0u8];
    si.extend_from_slice(&xl_wide("SharedItem"));
    push_biff12_rec(&mut sst, 0x0013, &si);

    let mut sheet1 = Vec::new();
    let mut col_info = vec![0u8; 18];
    col_info[0..4].copy_from_slice(&2u32.to_le_bytes()); // col C
    col_info[4..8].copy_from_slice(&2u32.to_le_bytes());
    col_info[16] = 1; // hidden
    push_biff12_rec(&mut sheet1, 0x003C, &col_info);
    push_biff12_rec(&mut sheet1, 0x0091, &[]); // BrtBeginSheetData
    let mut row0 = vec![0u8; 16];
    row0[11] = 0x10; // fDyZero (hidden)
    push_biff12_rec(&mut sheet1, 0x0000, &row0);
    // A1: integer RK scaled by 100 -> exact "123.45" (NO binary_f64 tag)
    let mut rk = vec![];
    rk.extend_from_slice(&0u32.to_le_bytes());
    rk.extend_from_slice(&0u32.to_le_bytes());
    rk.extend_from_slice(&(((12345i32 << 2) | 3) as u32).to_le_bytes());
    push_biff12_rec(&mut sheet1, 0x0002, &rk);
    // B1: BrtCellReal -> tagged numeric_source="binary_f64"
    let mut real = vec![];
    real.extend_from_slice(&1u32.to_le_bytes());
    real.extend_from_slice(&0u32.to_le_bytes());
    real.extend_from_slice(&2.75f64.to_le_bytes());
    push_biff12_rec(&mut sheet1, 0x0005, &real);
    // C1: BrtCellIsst -> resolved via SstArena, hidden col
    let mut isst = vec![];
    isst.extend_from_slice(&2u32.to_le_bytes());
    isst.extend_from_slice(&0u32.to_le_bytes());
    isst.extend_from_slice(&0u32.to_le_bytes());
    push_biff12_rec(&mut sheet1, 0x0007, &isst);
    // D1: BrtFmlaNum -> tagged numeric_source="binary_f64"
    let mut fnum = vec![];
    fnum.extend_from_slice(&3u32.to_le_bytes());
    fnum.extend_from_slice(&0u32.to_le_bytes());
    fnum.extend_from_slice(&9.5f64.to_le_bytes());
    fnum.extend_from_slice(&[0u8; 6]); // grbitFlags + cce
    fnum.extend_from_slice(&[0x1E, 0x01, 0x00]); // sample tokens
    push_biff12_rec(&mut sheet1, 0x0009, &fnum);
    push_biff12_rec(&mut sheet1, 0x0092, &[]); // BrtEndSheetData

    let content_types = br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/>
</Types>"#;
    let root_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.bin"/>
</Relationships>"#;
    let wb_rels =
        br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.bin"/>
<Relationship Id="rId2" Type="worksheet" Target="worksheets/sheet2.bin"/>
</Relationships>"#;

    let mut sheet2 = Vec::new();
    push_biff12_rec(&mut sheet2, 0x0091, &[]);
    push_biff12_rec(&mut sheet2, 0x0092, &[]);

    let raw = make_zip(&[
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", root_rels),
        ("xl/workbook.bin", &wb),
        ("xl/_rels/workbook.bin.rels", wb_rels),
        ("xl/sharedStrings.bin", &sst),
        ("xl/worksheets/sheet1.bin", &sheet1),
        ("xl/worksheets/sheet2.bin", &sheet2),
    ])?;

    let mut scratch = vec![0u8; 4 << 20];
    let mut sst_buf = vec![0u8; 1 << 20];
    let reader = Office::with_sst(&mut scratch, &mut sst_buf);
    let catalog = reader.probe(&raw)?;
    assert_eq!(catalog["format"], "xlsb");
    assert_eq!(catalog["sheets"][0]["visibility"], "visible");
    assert_eq!(catalog["sheets"][1]["visibility"], "veryHidden");
    assert_eq!(catalog["sheets"][0]["date1904"], true);
    assert_eq!(catalog["extern_sheets"], 3);
    assert_eq!(catalog["big_names"].as_array().unwrap().len(), 1);
    assert_eq!(catalog["big_names"][0]["len"], 16);

    let mut rows = Vec::new();
    reader.visit(&raw, &mut |ev| {
        if ev["op"] == "Block" {
            rows.extend_from_slice(unidock_model::records(&ev["data"]));
        }
        Ok(())
    })?;
    assert_eq!(rows.len(), 1);
    let r = &rows[0];
    assert_cell_v1_shape(&r["cells"]["A1"]);
    assert_cell_v1_shape(&r["cells"]["B1"]);
    assert_cell_v1_shape(&r["cells"]["C1"]);
    assert_cell_v1_shape(&r["cells"]["D1"]);
    assert_eq!(r["cells"]["A1"]["cache"]["lexeme"], "123.45");
    assert!(r["numeric_source"].get("A1").is_none());
    assert_eq!(r["cells"]["A1"]["visibility"]["row"], true);
    assert_eq!(r["numeric_source"]["B1"], "binary_f64");
    assert_eq!(r["cells"]["B1"]["cache"]["lexeme"], "2.75");
    assert_eq!(r["strings"]["C1"], "SharedItem");
    assert_eq!(r["cells"]["C1"]["visibility"]["col"], true);
    assert_eq!(r["numeric_source"]["D1"], "binary_f64");
    assert_eq!(
        r["cells"]["D1"]["formula"]["attributes"]["syntax"],
        "biff12"
    );
    if let Some(rss) = current_rss_bytes() {
        assert!(rss <= unidock_model::RSS, "RSS exceeded 256 MiB: {rss}");
    }
    Ok(())
}
