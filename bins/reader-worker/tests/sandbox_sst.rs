#![cfg(feature = "xlsx")]
use anyhow::{Result, ensure};
use serde_json::json;
use std::io::Write;
use std::process::{Command, Stdio};
use unidock_model::{hash, records};
use unidock_reader_api::{read, write};

fn crc32_ieee(data: &[u8]) -> u32 {
    let mut crc = 0xffff_ffffu32;
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xedb8_8320 & mask);
        }
    }
    !crc
}

fn build_stored_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut cd = Vec::new();
    for &(name, body) in entries {
        let name_bytes = name.as_bytes();
        let crc = crc32_ieee(body);
        let len = body.len() as u32;
        let offset = out.len() as u32;

        out.extend_from_slice(&0x0403_4b50u32.to_le_bytes());
        out.extend_from_slice(&20u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&crc.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(name_bytes.len() as u16).to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(name_bytes);
        out.extend_from_slice(body);

        cd.extend_from_slice(&0x0201_4b50u32.to_le_bytes());
        cd.extend_from_slice(&20u16.to_le_bytes());
        cd.extend_from_slice(&20u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&crc.to_le_bytes());
        cd.extend_from_slice(&len.to_le_bytes());
        cd.extend_from_slice(&len.to_le_bytes());
        cd.extend_from_slice(&(name_bytes.len() as u16).to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u16.to_le_bytes());
        cd.extend_from_slice(&0u32.to_le_bytes());
        cd.extend_from_slice(&offset.to_le_bytes());
        cd.extend_from_slice(name_bytes);
    }
    let cd_offset = out.len() as u32;
    let cd_size = cd.len() as u32;
    out.extend_from_slice(&cd);
    out.extend_from_slice(&0x0605_4b50u32.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out.extend_from_slice(&(entries.len() as u16).to_le_bytes());
    out.extend_from_slice(&(entries.len() as u16).to_le_bytes());
    out.extend_from_slice(&cd_size.to_le_bytes());
    out.extend_from_slice(&cd_offset.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out
}

fn build_sandbox_xlsx(count: usize) -> (Vec<u8>, Vec<(usize, String)>) {
    let mut sst = String::with_capacity(count * 120 + 256);
    sst.push_str(r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#);
    sst.push_str(&format!(
        r#"<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{count}" uniqueCount="{count}">"#
    ));
    let checks = [0usize, 1, count / 2, count - 1];
    let mut expected = Vec::new();
    for i in 0..count {
        let decoded = if i == 1 {
            format!("Позиция {i:06} — A & B rich text")
        } else {
            format!("Строка каталога #{i:06} — проверка mapped SST в seccomp-песочнице")
        };
        if i == 1 {
            sst.push_str(&format!(
                "<si><r><t>Позиция {i:06} — A &amp; </t></r><r><t>B rich text</t></r></si>"
            ));
        } else {
            sst.push_str("<si><t>");
            sst.push_str(&decoded);
            sst.push_str("</t></si>");
        }
        if checks.contains(&i) {
            expected.push((i, decoded));
        }
    }
    sst.push_str("</sst>");

    let mut sheet = String::from(
        r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>"#,
    );
    for (row_offset, &(idx, _)) in expected.iter().enumerate() {
        let row = row_offset + 1;
        sheet.push_str(&format!(
            r#"<row r="{row}"><c r="A{row}" t="s"><v>{idx}</v></c></row>"#
        ));
    }
    sheet.push_str("</sheetData></worksheet>");

    let content_types = r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>"#;
    let root_rels = r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"#;
    let workbook = r#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="r1"/></sheets></workbook>"#;
    let wb_rels = r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>"#;

    let zip = build_stored_zip(&[
        ("[Content_Types].xml", content_types.as_bytes()),
        ("_rels/.rels", root_rels.as_bytes()),
        ("xl/workbook.xml", workbook.as_bytes()),
        ("xl/_rels/workbook.xml.rels", wb_rels.as_bytes()),
        ("xl/sharedStrings.xml", sst.as_bytes()),
        ("xl/worksheets/sheet1.xml", sheet.as_bytes()),
    ]);
    (zip, expected)
}

#[test]
fn reader_worker_seccomp_reads_mapped_sst() -> Result<()> {
    let bin = env!("CARGO_BIN_EXE_reader-worker");
    let work = tempfile::tempdir()?;
    let binary_sha = hash(std::fs::read(bin)?);
    let nonce = "sandbox_sst_nonce_1";

    let describe = Command::new(bin)
        .arg("describe")
        .current_dir(work.path())
        .output()?;
    ensure!(describe.status.success(), "describe failed");
    let manifest: serde_json::Value = serde_json::from_slice(&describe.stdout)?;
    assert_eq!(manifest["binary_sha"], binary_sha);
    let hello_msg = json!({
        "op": "hello",
        "nonce": nonce,
        "spec": hash(manifest.to_string()),
        "manifest": manifest,
    });

    let count = 10_000usize;
    let (xlsx, expected) = build_sandbox_xlsx(count);
    let input_sha = hash(&xlsx);

    let mut child = Command::new(bin)
        .current_dir(work.path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()?;
    let mut stdin = child.stdin.take().unwrap();
    let mut stdout = child.stdout.take().unwrap();

    write(&mut stdin, &hello_msg)?;
    let ack = read(&mut stdout)?;
    assert_eq!(ack, hello_msg);

    let cmd = json!({
        "protocol": "reader/1",
        "nonce": nonce,
        "spec": hello_msg["spec"],
        "limits": unidock_reader_api::limits(),
        "bytes": xlsx.len(),
        "input_sha": input_sha,
        "op": "inventory",
        "snap": "snap_sst_1",
    });
    write(&mut stdin, &cmd)?;
    stdin.write_all(&xlsx)?;
    stdin.flush()?;

    let mut seen = Vec::new();
    let mut gaps = Vec::new();
    let end = loop {
        let ev = read(&mut stdout)?;
        match ev["op"].as_str() {
            Some("Checkpoint") => {
                write(&mut stdin, &json!({"resume": ev["layer"]}))?;
            }
            Some("Part") => {
                write(
                    &mut stdin,
                    &json!({
                        "op": "Begin",
                        "version": 1,
                        "spec": cmd["spec"],
                        "snap": cmd["snap"],
                        "input_sha": cmd["input_sha"],
                        "limits": unidock_reader_api::limits(),
                        "part": ev["part"],
                        "fence": 1,
                    }),
                )?;
            }
            Some("Block") => {
                let data = read(&mut stdout)?;
                for row in records(&data) {
                    let rno = row["row"].as_u64().unwrap() as usize;
                    let addr = format!("A{rno}");
                    seen.push((
                        rno,
                        row["cells"][&addr]["sst_index"].as_u64().unwrap() as usize,
                        row["strings"][&addr].as_str().unwrap().to_owned(),
                    ));
                }
                write(&mut stdin, &json!({"ack": ev["n"], "part": ev["part"]}))?;
            }
            Some("Gap") => gaps.push(ev),
            Some("End") => break ev,
            _ => {}
        }
    };
    drop(stdin);
    let status = child.wait()?;
    assert!(status.success(), "reader-worker exited with {status}");
    assert_eq!(end["strings"], count);
    assert!(gaps.is_empty(), "unexpected gaps: {gaps:?}");
    assert_eq!(seen.len(), expected.len());
    for (i, (idx, text)) in expected.iter().enumerate() {
        assert_eq!(seen[i], (i + 1, *idx, text.clone()));
    }
    Ok(())
}
