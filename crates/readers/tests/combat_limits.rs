//! Combat D17 limits verification: E01 disk-backed SST arena (>16 MiB) and 500-page PDF scan.
#[cfg(any(feature = "xlsx", feature = "pdf"))]
use anyhow::Result;

#[cfg(feature = "xlsx")]
mod sst_tests {
    use anyhow::Result;
    use std::fs::OpenOptions;
    use std::io::{Cursor, Write};
    use std::path::PathBuf;
    use unidock_model::Error;
    use unidock_reader_api::Reader;
    use unidock_readers::{Office, SstArena};

    fn scratch_file(name: &str) -> PathBuf {
        let base = std::env::var("TMPDIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from(env!("CARGO_TARGET_TMPDIR")));
        base.join(format!("fs-combat-{}-{name}.bin", std::process::id()))
    }

    type ExpectedStrings = Vec<(usize, String)>;

    fn build_large_xlsx(count: usize) -> Result<(Vec<u8>, ExpectedStrings)> {
        let mut sst_xml = String::with_capacity(count * 180 + 256);
        sst_xml.push_str(r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#);
        sst_xml.push_str(&format!(
            r#"<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{count}" uniqueCount="{count}">"#
        ));

        let check_indices = [0usize, 1, count / 2 - 1, count - 1];
        let mut expected = Vec::new();
        let pad = "Позиция каталога ресурсов №";
        for i in 0..count {
            let decoded = if i == 1 {
                format!("{pad}{i:07} — A & B rich text block")
            } else {
                format!("{pad}{i:07} — описание строки таблицы для проверки лимита SST")
            };
            if i == 1 {
                sst_xml.push_str(&format!(
                    "<si><r><t>{pad}{i:07} — A &amp; </t></r><r><t>B rich text block</t></r></si>"
                ));
            } else {
                sst_xml.push_str("<si><t>");
                sst_xml.push_str(&decoded);
                sst_xml.push_str("</t></si>");
            }
            if check_indices.contains(&i) {
                expected.push((i, decoded));
            }
        }
        sst_xml.push_str("</sst>");
        assert!(
            sst_xml.len() > 16 << 20,
            "expected >16 MiB sharedStrings.xml, got {}",
            sst_xml.len()
        );

        let mut sheet_xml = String::from(
            r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>"#,
        );
        for (row_offset, &(idx, _)) in expected.iter().enumerate() {
            let row = row_offset + 1;
            sheet_xml.push_str(&format!(
                r#"<row r="{row}"><c r="A{row}" t="s"><v>{idx}</v></c></row>"#
            ));
        }
        sheet_xml.push_str("</sheetData></worksheet>");

        let content_types = r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>"#;
        let root_rels = r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"#;
        let workbook = r#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="r1"/></sheets></workbook>"#;
        let wb_rels = r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>"#;

        let mut writer = zip::ZipWriter::new(Cursor::new(Vec::new()));
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);
        for (name, body) in [
            ("[Content_Types].xml", content_types.as_bytes()),
            ("_rels/.rels", root_rels.as_bytes()),
            ("xl/workbook.xml", workbook.as_bytes()),
            ("xl/_rels/workbook.xml.rels", wb_rels.as_bytes()),
            ("xl/sharedStrings.xml", sst_xml.as_bytes()),
            ("xl/worksheets/sheet1.xml", sheet_xml.as_bytes()),
        ] {
            writer.start_file(name, opts)?;
            writer.write_all(body)?;
        }
        Ok((writer.finish()?.into_inner(), expected))
    }

    #[test]
    fn e01_disk_sst_arena_over_16mib() -> Result<()> {
        let path = scratch_file("sst");
        let _ = std::fs::remove_file(&path);
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)?;

        let mut arena = SstArena::from_file(file, 32 << 20);
        assert!(arena.is_disk_backed());

        // Generate >16 MiB of unique UTF-8 strings (120,000 rows x ~150 bytes ≈ 18 MiB).
        let count = 120_000usize;
        let pad = "Позиция каталога материалов №";
        for i in 0..count {
            let s = format!("{pad}{i:07} — бетонная смесь конструкционная класса B25 W6 F150");
            let idx = arena.push(&s)?;
            assert_eq!(idx, i);
        }

        let stored = arena.stored_bytes();
        assert!(
            stored > 16 << 20,
            "expected >16 MiB SST arena, got {stored}"
        );
        assert_eq!(arena.len(), count);
        // RAM index holds only (u64, u32) per string — far smaller than the disk payload.
        assert!(arena.ram_index_bytes() < (stored as usize) / 4);

        for check in [0usize, 1, 59_999, count - 1] {
            let expected =
                format!("{pad}{check:07} — бетонная смесь конструкционная класса B25 W6 F150");
            assert_eq!(arena.get(check)?, expected);
        }

        drop(arena);
        let _ = std::fs::remove_file(&path);
        Ok(())
    }

    #[test]
    fn e01_xlsx_stream_over_16mib_via_sst_arena() -> Result<()> {
        let count = 150_000usize;
        let (xlsx_bytes, expected) = build_large_xlsx(count)?;

        let mut zip_scratch = vec![0u8; 28 << 20];
        let mut sst_scratch = vec![0u8; 24 << 20];
        let reader = Office::with_sst(&mut zip_scratch, &mut sst_scratch);
        let catalog = reader.probe(&xlsx_bytes)?;
        assert_eq!(catalog["format"], "xlsx");
        assert_eq!(catalog["strings"], count);

        let mut seen = Vec::new();
        let mut gaps = Vec::new();
        reader.visit(&xlsx_bytes, &mut |ev| {
            if ev["op"] == "Gap" {
                gaps.push(ev);
            } else if ev["op"] == "Block" {
                for row in unidock_model::records(&ev["data"]) {
                    let rno = row["row"].as_u64().unwrap() as usize;
                    let addr = format!("A{rno}");
                    seen.push((
                        rno,
                        row["cells"][&addr]["sst_index"].as_u64().unwrap() as usize,
                        row["strings"][&addr].as_str().unwrap().to_owned(),
                    ));
                }
            }
            Ok(())
        })?;
        assert!(gaps.is_empty(), "unexpected gaps: {gaps:?}");
        assert_eq!(seen.len(), expected.len());
        for (i, (idx, text)) in expected.iter().enumerate() {
            assert_eq!(seen[i], (i + 1, *idx, text.clone()));
        }

        // Undersized SST mapping must fail cleanly with Error::Limit.
        let mut tiny_sst = vec![0u8; 64 << 10];
        let tiny_reader = Office::with_sst(&mut zip_scratch, &mut tiny_sst);
        let err = tiny_reader.probe(&xlsx_bytes).unwrap_err();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Limit));
        Ok(())
    }
}

#[cfg(feature = "pdf")]
fn build_minimal_pdf(pages: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(pages * 180 + 512);
    out.extend_from_slice(b"%PDF-1.4\n");
    // 1 = Catalog, 2 = Pages, 3..3+pages-1 = Page objects, 3+pages = single shared content stream
    let content_id = 3 + pages;
    let total_objs = content_id;
    let mut offsets = vec![0usize; total_objs + 1];

    let push_obj = |buf: &mut Vec<u8>, offsets: &mut [usize], id: usize, body: &str| {
        offsets[id] = buf.len();
        buf.extend_from_slice(format!("{id} 0 obj\n{body}\nendobj\n").as_bytes());
    };

    push_obj(
        &mut out,
        &mut offsets,
        1,
        "<< /Type /Catalog /Pages 2 0 R >>",
    );
    let kids: String = (0..pages)
        .map(|i| format!("{} 0 R", 3 + i))
        .collect::<Vec<_>>()
        .join(" ");
    push_obj(
        &mut out,
        &mut offsets,
        2,
        &format!("<< /Type /Pages /Count {pages} /Kids [ {kids} ] >>"),
    );
    for i in 0..pages {
        push_obj(
            &mut out,
            &mut offsets,
            3 + i,
            &format!(
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_id} 0 R >>"
            ),
        );
    }
    let stream_body = b"q Q";
    push_obj(
        &mut out,
        &mut offsets,
        content_id,
        &format!(
            "<< /Length {} >>\nstream\n{}\nendstream",
            stream_body.len(),
            std::str::from_utf8(stream_body).unwrap()
        ),
    );

    let xref_pos = out.len();
    out.extend_from_slice(format!("xref\n0 {}\n", total_objs + 1).as_bytes());
    out.extend_from_slice(b"0000000000 65535 f \n");
    for offset in offsets.iter().skip(1) {
        out.extend_from_slice(format!("{offset:010} 00000 n \n").as_bytes());
    }
    out.extend_from_slice(
        format!(
            "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n",
            total_objs + 1
        )
        .as_bytes(),
    );
    out
}

#[cfg(feature = "pdf")]
#[test]
fn pdf_500_pages_structural_scan() -> Result<()> {
    use unidock_reader_api::Reader;
    use unidock_readers::Office;

    let pdf_bytes = build_minimal_pdf(500);
    let mut scratch = vec![0u8; 1 << 20];
    let reader = Office::new(&mut scratch);
    let catalog = reader.probe(&pdf_bytes)?;
    assert_eq!(catalog["format"], "pdf");
    let sheets = catalog["sheets"].as_array().expect("pdf pages array");
    assert_eq!(sheets.len(), 500);
    Ok(())
}
