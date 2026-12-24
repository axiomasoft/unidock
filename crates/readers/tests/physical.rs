#![cfg(feature = "xlsx")]
use anyhow::{Result, ensure};
use fasynthes_reader_api::Reader;
use fasynthes_readers::Office;

#[test]
#[ignore = "run with FS_INPUTS from ops/corpus.py prepare"]
fn physical() -> Result<()> {
    let mut scratch = vec![0; fasynthes_model::EXPANDED as usize];
    let reader = Office(std::cell::RefCell::new(&mut scratch));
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
                        for row in fasynthes_model::records(&event["data"]) {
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
    let mut scratch = vec![0; fasynthes_model::EXPANDED as usize];
    let reader = Office(std::cell::RefCell::new(&mut scratch));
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
                found |= fasynthes_model::records(&event["data"])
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
