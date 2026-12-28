use crate::{
    archive::Package,
    dispatch::{Emit, deliver},
    markup::{Token, walk},
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use unidock_model::Error;
use unidock_model::hash;

mod binary;
mod docx;
mod encoding;
pub(crate) mod gsfx;
mod ods;
#[cfg(feature = "pdf")]
mod pdf;
mod rtf;
mod text;
pub(crate) mod xlsb;
mod xlsb_biff12;

pub(crate) use docx::layer;
pub use docx::word;
pub(crate) use ods::ods;
pub use text::plain;
use text::{TextPart, text};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separate_comment_link_and_binary_layers() -> Result<()> {
        let parts = [
            (
                "xl/comments1.xml",
                r#"<comments><commentList><comment ref="B7" authorId="0"><text><t>note</t></text></comment></commentList></comments>"#,
            ),
            (
                "xl/drawings/_rels/drawing1.xml.rels",
                r#"<Relationships><Relationship Id="rId1" TargetMode="External" Target="https://invalid.invalid/"/></Relationships>"#,
            ),
            ("xl/drawings/drawing1.xml", "<drawing><shape/></wrong>"),
            ("xl/media/image1.png", "binary"),
        ];
        let pkg = Package {
            files: parts
                .iter()
                .map(|(p, body)| (p.to_string(), body.as_bytes()))
                .collect(),
            inventory: vec![],
        };
        let sheets: Vec<_> = parts
            .iter()
            .enumerate()
            .map(|(i, (path, _))| {
                json!({"part":format!("member{i}"),"member":{"index":i},"path":path})
            })
            .collect();
        let mut rows = vec![];
        let mut gaps = vec![];
        deliver(
            json!({"sheets":sheets}),
            Some(&mut |event| {
                match event["op"].as_str() {
                    Some("Block") => rows.push(event["data"].clone()),
                    Some("Gap") => gaps.push(event["reason"].clone()),
                    _ => (),
                }
                Ok(())
            }),
            |_, loc, out| layer(&pkg, loc, out),
        )?;
        assert_eq!(gaps, ["invalid_layer", "unsupported_layer"]);
        assert_eq!(rows.len(), 7);
        assert_eq!(rows[0]["text"], "note");
        assert_eq!(rows[2]["attributes"]["ref"], "B7");
        assert_eq!(rows[5]["attributes"]["TargetMode"], "External");
        assert_eq!(rows[5]["member"], 1);
        assert_eq!(rows[5]["row"], 1);
        Ok(())
    }

    #[test]
    fn docx_alternate_content_vanish_and_embeddings() -> Result<()> {
        use std::io::{Cursor, Write};
        fn make_zip(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
            let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
            for (name, body) in entries {
                w.start_file(*name, zip::write::SimpleFileOptions::default())?;
                w.write_all(body)?;
            }
            Ok(w.finish()?.into_inner())
        }
        let doc_xml = concat!(
            r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" "#,
            r#"xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><w:body>"#,
            r#"<mc:AlternateContent><mc:Choice Requires="wps"><w:p><w:r><w:t>choice_only</w:t></w:r></w:p></mc:Choice>"#,
            r#"<mc:Fallback><w:p><w:r><w:t>fallback_dup</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent>"#,
            r#"<mc:AlternateContent><mc:Fallback><w:p><w:r><w:t>fallback_sole</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent>"#,
            r#"<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>secret</w:t></w:r>"#,
            r#"<w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t>shown</w:t></w:r></w:p>"#,
            r#"</w:body></w:document>"#
        );
        let parts = docx::xml(doc_xml.as_bytes(), "word/document.xml", true)?;
        let recs: Vec<_> = parts.iter().flat_map(|p| &p.records).collect();
        let texts: Vec<_> = recs
            .iter()
            .filter(|r| r["tag"] == "t")
            .map(|r| (r["text"].as_str().unwrap(), r["hidden"].as_bool()))
            .collect();
        assert_eq!(
            texts,
            vec![
                ("choice_only", None),
                ("fallback_sole", None),
                ("secret", Some(true)),
                ("shown", None),
            ]
        );

        let nested_docx = make_zip(&[
            ("[Content_Types].xml", br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>"#),
            ("_rels/.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"#),
            ("word/document.xml", br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>inside_embed</w:t></w:r></w:p></w:body></w:document>"#),
        ])?;
        let nested_xlsx = make_zip(&[
            ("[Content_Types].xml", br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>"#),
            ("_rels/.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"#),
            ("xl/workbook.xml", br#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>"#),
            ("xl/_rels/workbook.xml.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>"#),
            ("xl/worksheets/sheet1.xml", br#"<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><v>1.250</v></c></row></sheetData></worksheet>"#),
        ])?;
        let outer_docx = make_zip(&[
            ("[Content_Types].xml", br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>"#),
            ("_rels/.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"#),
            ("word/document.xml", br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>outer</w:t></w:r></w:p></w:body></w:document>"#),
            ("word/embeddings/nested.docx", &nested_docx),
            ("word/embeddings/nested.xlsx", &nested_xlsx),
            ("word/embeddings/note.rtf", br"{\rtf1\ansi\ansicpg1251 HelloRTF\par}"),
            ("word/embeddings/data.bin", b"attachment"),
        ])?;
        let mut scratch = vec![0u8; 131072];
        let pkg = crate::archive::unpack(&outer_docx, &mut scratch)?;
        let mut saw_embed = false;
        let mut saw_xlsx_cell = false;
        let mut saw_rtf = false;
        let mut saw_opaque_gap = false;
        word(
            &pkg,
            Some(&mut |ev| {
                if ev["op"] == "Block" {
                    for r in unidock_model::records(&ev["data"]) {
                        if r["text"] == "inside_embed" {
                            saw_embed = true;
                        }
                        if r["cells"]["A1"]["cache"]["lexeme"] == "1.250"
                            && r["embedded_in"] == "word/embeddings/nested.xlsx"
                        {
                            saw_xlsx_cell = true;
                        }
                        if r["text"] == "HelloRTF" && r["embedded_in"] == "word/embeddings/note.rtf"
                        {
                            saw_rtf = true;
                        }
                    }
                }
                if ev["op"] == "Gap" && ev["reason"] == "unsupported_layer" {
                    saw_opaque_gap = true;
                }
                Ok(())
            }),
        )?;
        assert!(saw_embed, "nested DOCX in word/embeddings/ must be parsed");
        assert!(
            saw_xlsx_cell,
            "nested XLSX cells and embedded_in must be preserved without overwriting"
        );
        assert!(saw_rtf, "nested RTF in word/embeddings/ must be parsed");
        assert!(saw_opaque_gap, "opaque word/embeddings/data.bin keeps gap");
        Ok(())
    }

    #[test]
    fn ods_and_generic_xml_neutrality() -> Result<()> {
        use std::io::{Cursor, Write};
        let xml_doc = "<Document><Meta><SchemaVersion>1.0</SchemaVersion></Meta></Document>";
        let (xml_bytes, _, _) = encoding_rs::WINDOWS_1251.encode(xml_doc);
        let out = plain(&xml_bytes, None)?;
        assert_eq!(out["format"], "xml");
        assert!(out["inventory"][0].get("profile").is_none());
        assert_eq!(out["inventory"][0]["encoding"], "UTF-8");

        let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
        for (name, body) in [
            ("mimetype", b"application/vnd.oasis.opendocument.spreadsheet".as_slice()),
            ("content.xml", br#"<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"><office:body><office:spreadsheet><table:table xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"/></office:spreadsheet></office:body></office:document-content>"#),
        ] {
            w.start_file(name, zip::write::SimpleFileOptions::default())?;
            w.write_all(body)?;
        }
        let ods_raw = w.finish()?.into_inner();
        let mut scratch = vec![0u8; 65536];
        let pkg = crate::archive::unpack(&ods_raw, &mut scratch)?;
        let out = ods(&pkg, None)?;
        assert_eq!(out["format"], "ods");
        assert_eq!(out["inventory"][0]["profile"], "ods");
        Ok(())
    }

    #[test]
    fn txt_splits_over_50000_lines_and_tracks_cp1251_source_range() -> Result<()> {
        let big = "a\n".repeat(50_001);
        let out = plain(big.as_bytes(), None)?;
        assert_eq!(out["format"], "txt");
        assert_eq!(out["sheets"].as_array().unwrap().len(), 2);

        let (cp1251, _, _) = encoding_rs::WINDOWS_1251.encode("Смета\n2\n");
        let mut recs = vec![];
        plain(
            &cp1251,
            Some(&mut |ev| {
                if ev["op"] == "Block" {
                    for r in unidock_model::records(&ev["data"]) {
                        recs.push(r.clone());
                    }
                }
                Ok(())
            }),
        )?;
        assert_eq!(recs[0]["source_range"], json!([0, 6]));
        assert_eq!(recs[1]["source_range"], json!([6, 8]));
        Ok(())
    }

    #[test]
    fn docx_emits_spans_and_skips_bookkeeping_metadata() -> Result<()> {
        use std::io::{Cursor, Write};
        fn make_zip(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
            let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
            for (name, body) in entries {
                w.start_file(*name, zip::write::SimpleFileOptions::default())?;
                w.write_all(body)?;
            }
            Ok(w.finish()?.into_inner())
        }
        let doc_xml = concat!(
            r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>"#,
            r#"<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>H</w:t></w:r></w:p></w:tc></w:tr>"#,
            r#"<w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p><w:r><w:t/></w:r></w:p></w:tc></w:tr>"#,
            r#"</w:tbl></w:body></w:document>"#
        );
        let raw = make_zip(&[
            ("[Content_Types].xml", br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>"#),
            ("_rels/.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"#),
            ("word/document.xml", doc_xml.as_bytes()),
            ("word/styles.xml", b"<w:styles/>"),
            ("word/settings.xml", b"<w:settings/>"),
            ("word/fontTable.xml", b"<w:fonts/>"),
            ("word/webSettings.xml", b"<w:webSettings/>"),
            ("word/numbering.xml", b"<w:numbering/>"),
            ("word/theme/theme1.xml", b"<a:theme/>"),
            ("customXml/itemProps1.xml", b"<ds:datastoreItem/>"),
            ("customXml/item1.xml", b"<Sources><Title>Ref</Title></Sources>"),
        ])?;
        let mut scratch = vec![0u8; 65536];
        let pkg = crate::archive::unpack(&raw, &mut scratch)?;
        let mut gaps = vec![];
        let mut tags = vec![];
        let mut saw_custom = false;
        word(
            &pkg,
            Some(&mut |ev| {
                if ev["op"] == "Gap" {
                    gaps.push(ev["reason"].clone());
                }
                if ev["op"] == "Block" {
                    for r in unidock_model::records(&ev["data"]) {
                        if let Some(t) = r["tag"].as_str() {
                            tags.push(t.to_owned());
                        }
                        if r["text"] == "Ref" {
                            saw_custom = true;
                        }
                    }
                }
                Ok(())
            }),
        )?;
        assert!(gaps.is_empty(), "unexpected metadata gaps: {gaps:?}");
        assert!(tags.iter().any(|t| t == "gridSpan"));
        assert!(tags.iter().any(|t| t == "vMerge"));
        assert!(saw_custom, "customXml/item1.xml content should be parsed");
        Ok(())
    }

    #[test]
    fn xlsx_skips_printer_settings_and_external_link_rels() -> Result<()> {
        use std::io::{Cursor, Write};
        let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
        for (name, body) in [
            ("[Content_Types].xml", br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>"#.as_slice()),
            ("_rels/.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"#),
            ("xl/workbook.xml", br#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>"#),
            ("xl/_rels/workbook.xml.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>"#),
            ("xl/worksheets/sheet1.xml", br#"<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData></worksheet>"#),
            ("xl/printerSettings/printerSettings1.bin", b"\x01\x02\x03"),
            ("xl/externalLinks/_rels/externalLink1.xml.rels", br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" TargetMode="External" Target="book.xlsx"/></Relationships>"#),
            ("xl/externalLinks/externalLink1.xml", br#"<externalLink xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><externalBook r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetNames><sheetName val="Ext"/></sheetNames></externalBook></externalLink>"#),
        ] {
            w.start_file(name, zip::write::SimpleFileOptions::default())?;
            w.write_all(body)?;
        }
        let raw = w.finish()?.into_inner();
        let mut scratch = vec![0u8; 65536];
        let office = crate::Office::new(&mut scratch);
        let mut gaps = vec![];
        unidock_reader_api::Reader::visit(&office, &raw, &mut |ev| {
            if ev["op"] == "Gap" {
                gaps.push(ev["reason"].clone());
            }
            Ok(())
        })?;
        assert!(gaps.is_empty(), "unexpected xlsx gaps: {gaps:?}");
        Ok(())
    }
}
