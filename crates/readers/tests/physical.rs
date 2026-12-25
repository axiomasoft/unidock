#![cfg(feature = "xlsx")]
use anyhow::{Result, ensure};
use unidock_reader_api::Reader;
use unidock_readers::Office;

#[test]
#[ignore = "run with FS_INPUTS from benchmarks/corpus.py prepare"]
fn physical() -> Result<()> {
    let mut scratch = vec![0; unidock_model::EXPANDED as usize];
    let reader = Office::new(&mut scratch);
    let mut bad = 0;
    for dir in ["common", "estimates"] {
        for path in std::fs::read_dir(std::path::Path::new(&std::env::var("FS_INPUTS")?).join(dir))?
        {
            let path = path?.path();
            let ext = path.extension().unwrap().to_str().unwrap();
            if !(ext == "xlsx"
                || cfg!(feature = "office")
                    && matches!(ext, "docx" | "doc" | "xls" | "gge" | "rtf" | "txt"))
            {
                continue;
            }
            let input = std::fs::read(&path)?;
            let mut rows = 0;
            let mut parts = 0;
            let mut cells = 0;
            let name = path.file_stem().unwrap().to_str().unwrap();
            let out = reader.visit(&input, &mut |event| {
                match event["op"].as_str() {
                    Some("Part") => parts += 1,
                    Some("Block") => {
                        for row in unidock_model::records(&event["data"]) {
                            rows += 1;
                            cells += row["cells"].as_object().unwrap().len();
                        }
                    }
                    Some("Gap") => {
                        println!("{name} gap {} {}", event["part"], event["reason"]);
                        if event["part"].as_str().unwrap().starts_with("sheet") && ext == "xlsx" {
                            bad += 1;
                        }
                    }
                    _ => {}
                }
                Ok(())
            });
            if let Err(e) = out {
                println!("{name} ERR {e:?}");
                bad += 1;
            }
            println!("{name} {parts} parts {rows} rows {cells} cells");
        }
    }
    ensure!(bad == 0, "{bad} errors");
    Ok(())
}

#[cfg(feature = "office")]
#[test]
fn legacy_and_text() -> Result<()> {
    use std::io::{Cursor, Write};
    let mut scratch = vec![0; unidock_model::EXPANDED as usize];
    let reader = Office::new(&mut scratch);
    let mut cfb = cfb::CompoundFile::create(Cursor::new(vec![]))?;
    let mut doc = vec![0; 1024];
    doc[..2].copy_from_slice(&0xa5ecu16.to_le_bytes());
    doc[0x1a6..0x1aa].copy_from_slice(&21u32.to_le_bytes());
    doc[512..516].copy_from_slice(&[0x2f, 4, 0x21, 0]);
    let mut table = vec![2];
    for n in [16u32, 0, 2] {
        table.extend(n.to_le_bytes())
    }
    table.extend([0, 0, 0, 2, 0, 0, 0, 0]);
    cfb.create_stream("/WordDocument")?.write_all(&doc)?;
    cfb.create_stream("/0Table")?.write_all(&table)?;
    let bytes = cfb.into_inner().into_inner();
    for (input, fmt, value) in [
        (bytes.as_slice(), "doc", "Я!"),
        (
            br"{\rtf1\ansi\ansicpg1251{\fonttbl hidden}\'df\u33?\par}" as &[u8],
            "rtf",
            "Я!",
        ),
        ("<root><leaf>Я&#33;</leaf></root>".as_bytes(), "xml", "Я!"),
        ("Я!".as_bytes(), "txt", "Я!"),
    ] {
        assert_eq!(reader.probe(input)?["format"], fmt);
        let mut found = false;
        reader.visit(input, &mut |event| {
            if event["op"] == "Block" {
                found |= unidock_model::records(&event["data"])
                    .iter()
                    .any(|r| r["text"] == value);
            }
            Ok(())
        })?;
        assert!(found, "{fmt}");
    }
    for bad in [
        br"{\rtf1\bin900 x}" as &[u8],
        b"<!DOCTYPE test><test/>",
        b"<a><b></a>",
        b"\x00\x01",
    ] {
        assert!(reader.probe(bad).is_err());
    }
    Ok(())
}

#[cfg(feature = "office")]
#[test]
fn biff_records() -> Result<()> {
    use std::io::{Cursor, Write};
    fn append(b: &mut Vec<u8>, kind: u16, body: &[u8]) {
        b.extend(kind.to_le_bytes());
        b.extend((body.len() as u16).to_le_bytes());
        b.extend(body);
    }
    let mut b = vec![];
    let mut bof = [0u8; 16];
    bof[1] = 6;
    bof[2] = 5;
    append(&mut b, 0x809, &bof);
    append(&mut b, 0x41e, b"\xa4\0\x05\0\x0000000");
    for fmt in [0, 164, 14] {
        let mut xf = [0; 20];
        xf[2] = fmt;
        append(&mut b, 0xe0, &xf);
    }
    append(&mut b, 0x22, &[1, 0]);
    let offset = b.len() + 4;
    append(&mut b, 0x85, b"\0\0\0\0\0\0\x01\0S");
    append(&mut b, 10, &[]);
    let start = b.len() as u32;
    b[offset..offset + 4].copy_from_slice(&start.to_le_bytes());
    bof[2] = 16;
    append(&mut b, 0x809, &bof);
    // One MULRK holds two different XFs and a negative scaled integer.
    let mut pair = vec![0, 0, 0, 0, 1, 0];
    pair.extend((42i32 * 4 + 2).to_le_bytes());
    pair.extend([0, 0]);
    pair.extend((-123i32 * 4 + 3).to_le_bytes());
    pair.extend([1, 0]);
    let pair_start = b.len();
    append(&mut b, 0xbd, &pair);
    let pair_end = b.len();
    let mut date = vec![0, 0, 2, 0, 2, 0];
    date.extend(1234.5f64.to_le_bytes());
    append(&mut b, 0x203, &date);
    append(&mut b, 0x205, &[0, 0, 3, 0, 0, 0, 7, 1]);
    for (col, tag) in [(4, 3), (5, 0)] {
        let mut formula = vec![0, 0, col, 0, 0, 0, tag, 0, 0, 0, 0, 0, 255, 255];
        formula.extend([0; 6]);
        formula.extend([3, 0, 0x1e, 42, 0]);
        append(&mut b, 6, &formula);
    }
    // No following STRING for F1. The zero-length result in E1 is distinct.
    let blanks = b.len();
    append(&mut b, 0xbe, &[10, 0, 0, 0, 1, 0, 2, 0, 1, 0]);
    append(&mut b, 0xe5, &[1, 0, 10, 0, 10, 0, 0, 0, 1, 0]);
    append(&mut b, 10, &[]);
    b.resize(4096, 0);
    fn workbook(bytes: &[u8]) -> Result<Vec<u8>> {
        let mut cfb = cfb::CompoundFile::create(Cursor::new(vec![]))?;
        cfb.create_stream("/Workbook")?.write_all(bytes)?;
        Ok(cfb.into_inner().into_inner())
    }
    let bytes = workbook(&b)?;
    let mut scratch = vec![0; unidock_model::EXPANDED as usize];
    let reader = Office::new(&mut scratch);
    let loc = reader.probe(&bytes)?;
    assert_eq!(loc["sheets"][0]["date1904"], true);
    let mut rows = vec![];
    let mut gap = None;
    reader.visit(&bytes, &mut |event| {
        if event["op"] == "Block" {
            rows.extend_from_slice(unidock_model::records(&event["data"]));
        }
        if event["op"] == "Gap" {
            gap = Some(event["reason"].clone());
        }
        Ok(())
    })?;
    assert_eq!(rows.len(), 2);
    let cells = &rows[0]["cells"];
    for (name, style) in [("A1", 1), ("B1", 0)] {
        assert_eq!(
            rows[0]["ranges"][name],
            serde_json::json!([pair_start, pair_end, 0xbd, style])
        );
        assert_eq!(rows[0]["raw"][name], hex::encode(&b[pair_start..pair_end]));
    }
    assert_eq!(cells["A1"]["cache"]["lexeme"], "42");
    assert_eq!(rows[0]["display"]["A1"], "00042");
    assert_eq!(cells["B1"]["cache"]["lexeme"], "-1.23");
    assert_eq!(cells["C1"]["type"], "d");
    assert_eq!(cells["C1"]["cache"]["lexeme"], "1234.5");
    assert_eq!(cells["D1"]["cache"]["lexeme"], "#DIV/0!");
    assert_eq!(cells["E1"]["cache"]["state"], "empty_string");
    assert_eq!(cells["F1"]["cache"]["state"], "absent");
    assert_eq!(cells["F1"]["formula"]["source"], "42");
    assert_eq!(cells["F1"]["formula"]["attributes"]["tokens"], "1e2a00");
    assert_eq!(gap.unwrap(), "biff_missing_value");
    assert_eq!(rows[1]["cells"]["B11"]["merge_origin"], "A11");
    assert_eq!(rows[1]["cells"]["B11"]["style"], 2);
    // The advertised run cannot consume bytes of the following record.
    b[blanks + 12] = 2;
    assert!(reader.visit(&workbook(&b)?, &mut |_| Ok(())).is_err());
    // A second record for A1 must not overwrite the first.
    b[blanks + 12] = 1;
    b[blanks + 4] = 0;
    assert!(reader.visit(&workbook(&b)?, &mut |_| Ok(())).is_err());
    Ok(())
}

#[cfg(feature = "office")]
#[test]
#[ignore = "run with FS_INPUTS from benchmarks/corpus.py prepare"]
fn gsfx() -> Result<()> {
    let mut scratch = vec![0; unidock_model::EXPANDED as usize];
    let reader = Office::new(&mut scratch);
    for suffix in ["002", "001"] {
        let file = std::path::Path::new(&std::env::var("FS_INPUTS")?)
            .join(format!("estimates/EST-GSFX-LSR-{suffix}.gsfx"));
        let bytes = std::fs::read(&file)?;
        let catalog = reader.probe(&bytes)?;
        let inv = catalog["inventory"].as_array().unwrap();
        let data_xml = catalog["sheets"]
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["path"] == "Data.xml");
        ensure!(
            catalog["format"] == "gsfx"
                && data_xml.is_some()
                && inv.iter().any(|m| m["name"] == "Data.sign"),
            "GSFX neutral container {suffix}"
        );
        let data_part = data_xml.unwrap()["part"].as_str().unwrap().to_owned();
        let mut data_xml_rows = 0usize;
        reader.visit(&bytes, &mut |ev| {
            if ev["op"] == "Block" && ev["part"] == data_part {
                data_xml_rows += unidock_model::records(&ev["data"]).len();
            }
            Ok(())
        })?;
        ensure!(data_xml_rows > 0, "GSFX Data.xml rows {suffix}");
    }
    Ok(())
}

#[cfg(feature = "office")]
#[test]
fn gsfx_member_identity() -> Result<()> {
    use std::io::{Cursor, Write};
    let mut scratch = vec![0; unidock_model::EXPANDED as usize];
    let reader = Office::new(&mut scratch);
    let xml = r#"<?xml version="1.0" encoding="windows-1251"?><Document DocumentType="{2B0470FD-477C-4359-9F34-EEBE36B7D340}"><Chapters><Chapter><Position Caption="A"/></Chapter></Chapters></Document>"#;
    let mut zip = zip::ZipWriter::new(Cursor::new(vec![]));
    for (name, body) in [
        ("Properties.txt", "p"),
        ("Data.xml", xml),
        ("Data.sign", "s"),
        ("dir/файл", "x"),
        ("More.xml", "y"),
    ] {
        zip.start_file(name, zip::write::SimpleFileOptions::default())?;
        zip.write_all(body.as_bytes())?;
    }
    let bytes = zip.finish()?.into_inner();
    let catalog = reader.probe(&bytes)?;
    assert_eq!(catalog["inventory"][3]["name"], "dir/файл");
    let mut bad = bytes.clone();
    let at = bad.windows(4).position(|w| w == b"dir/").unwrap();
    bad[at] = b'x';
    assert!(reader.probe(&bad).is_err());
    let mut duplicate = bytes;
    for i in 0..duplicate.len() - 7 {
        if duplicate[i..].starts_with(b"More.xml") {
            duplicate[i..i + 4].copy_from_slice(b"Data");
        }
    }
    assert!(reader.probe(&duplicate).is_err());
    Ok(())
}
