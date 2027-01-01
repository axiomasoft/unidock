mod support;

use anyhow::{Result, ensure};
use serde_json::Value;
use sqlx::{Row, query, query_scalar};
use std::collections::BTreeSet;
use std::io::Write;
use support::*;
use unidock_core::{PolicyGate, Probe};
use unidock_model::{Accepted, Address, HostCommand, Selector, hash, records};
use unidock_pg::Cut;
use unidock_pg::blocks::{decode_block, row as read_block_row};

enum Expect<'a> {
    Cell {
        part: &'a str,
        anchor: &'a str,
        cell: &'a str,
        lexeme: &'a str,
        extra_cells: &'a [(&'a str, &'a str)],
    },
    Text(&'a str),
}

struct Case<'a> {
    format: &'a str,
    bytes: Vec<u8>,
    expect: Expect<'a>,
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

fn zip_bytes(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
    let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
    for (name, body) in entries {
        zip.start_file(*name, zip::write::SimpleFileOptions::default())?;
        zip.write_all(body)?;
    }
    Ok(zip.finish()?.into_inner())
}

fn dir_entry(
    name: &str,
    kind: u8,
    color: u8,
    right: u32,
    child: u32,
    start: u32,
    size: u64,
) -> [u8; 128] {
    let mut e = [0u8; 128];
    let units: Vec<u16> = name.encode_utf16().chain(std::iter::once(0)).collect();
    for (i, u) in units.iter().enumerate() {
        e[i * 2..i * 2 + 2].copy_from_slice(&u.to_le_bytes());
    }
    e[64..66].copy_from_slice(&((units.len() * 2) as u16).to_le_bytes());
    e[66] = kind;
    e[67] = color;
    e[68..72].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes()); // left
    e[72..76].copy_from_slice(&right.to_le_bytes());
    e[76..80].copy_from_slice(&child.to_le_bytes());
    e[116..120].copy_from_slice(&start.to_le_bytes());
    e[120..128].copy_from_slice(&size.to_le_bytes());
    e
}

/// Builds a minimal CFBF v3 file with 1 or 2 streams (each padded to >= 4096 bytes,
/// so regular 512-byte sectors only and no mini-stream).
fn cfb_v3(streams: &[(&str, &[u8])]) -> Result<Vec<u8>> {
    ensure!(
        matches!(streams.len(), 1 | 2),
        "cfb_v3 supports 1 or 2 streams"
    );
    const NOSTREAM: u32 = 0xFFFF_FFFF;
    const ENDOFCHAIN: u32 = 0xFFFF_FFFE;
    const FATSECT: u32 = 0xFFFF_FFFD;

    let mut fat = [0xFFFF_FFFFu32; 128];
    fat[0] = FATSECT;
    fat[1] = ENDOFCHAIN; // directory sector 1

    let mut data_sectors = Vec::new();
    let mut dir_entries = vec![dir_entry("Root Entry", 5, 1, NOSTREAM, 1, ENDOFCHAIN, 0)];
    let mut next_sector = 2u32;
    for (idx, (name, raw)) in streams.iter().enumerate() {
        let mut padded = raw.to_vec();
        let target = raw.len().max(4096).next_multiple_of(512);
        padded.resize(target, 0);
        let n_sec = (padded.len() / 512) as u32;
        ensure!((next_sector + n_sec) as usize <= fat.len(), "FAT overflow");
        for s in 0..n_sec {
            fat[(next_sector + s) as usize] = if s + 1 == n_sec {
                ENDOFCHAIN
            } else {
                next_sector + s + 1
            };
        }
        let right = if idx + 1 < streams.len() {
            (idx + 2) as u32
        } else {
            NOSTREAM
        };
        let color = if idx == 0 { 1 } else { 0 };
        dir_entries.push(dir_entry(
            name,
            2,
            color,
            right,
            NOSTREAM,
            next_sector,
            padded.len() as u64,
        ));
        data_sectors.extend_from_slice(&padded);
        next_sector += n_sec;
    }

    let mut hdr = [0u8; 512];
    hdr[0..8].copy_from_slice(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]);
    hdr[24..26].copy_from_slice(&0x003Eu16.to_le_bytes());
    hdr[26..28].copy_from_slice(&0x0003u16.to_le_bytes());
    hdr[28..30].copy_from_slice(&0xFFFEu16.to_le_bytes());
    hdr[30..32].copy_from_slice(&9u16.to_le_bytes());
    hdr[32..34].copy_from_slice(&6u16.to_le_bytes());
    hdr[44..48].copy_from_slice(&1u32.to_le_bytes()); // 1 FAT sector
    hdr[48..52].copy_from_slice(&1u32.to_le_bytes()); // first dir sector
    hdr[56..60].copy_from_slice(&4096u32.to_le_bytes()); // mini stream cutoff
    hdr[60..64].copy_from_slice(&ENDOFCHAIN.to_le_bytes());
    hdr[68..72].copy_from_slice(&ENDOFCHAIN.to_le_bytes());
    hdr[76..80].copy_from_slice(&0u32.to_le_bytes()); // DIFAT[0] = sector 0
    hdr[80..512].fill(0xFF);

    let mut out = Vec::with_capacity(512 * 3 + data_sectors.len());
    out.extend_from_slice(&hdr);
    for e in fat {
        out.extend_from_slice(&e.to_le_bytes());
    }
    let mut dir_sec = [0u8; 512];
    for (i, e) in dir_entries.iter().enumerate() {
        dir_sec[i * 128..(i + 1) * 128].copy_from_slice(e);
    }
    out.extend_from_slice(&dir_sec);
    out.extend_from_slice(&data_sectors);
    Ok(out)
}

fn fixture_xlsx_like(content_type: &str, value: &str) -> Result<Vec<u8>> {
    let rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
    let pkg = "http://schemas.openxmlformats.org/package/2006/relationships";
    let main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
    let ct = format!(
        r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="{content_type}"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>"#
    );
    let root_rels = format!(
        r#"<Relationships xmlns="{pkg}"><Relationship Id="r1" Target="xl/workbook.xml" Type="{rel}/officeDocument"/></Relationships>"#
    );
    let wb = format!(
        r#"<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="S1" sheetId="1" r:id="r1"/></sheets></workbook>"#
    );
    let wb_rels = format!(
        r#"<Relationships xmlns="{pkg}"><Relationship Id="r1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>"#
    );
    let sheet = format!(
        r#"<worksheet xmlns="{main}"><sheetData><row r="1"><c r="A1"><v>{value}</v></c></row></sheetData></worksheet>"#
    );
    zip_bytes(&[
        ("[Content_Types].xml", ct.as_bytes()),
        ("_rels/.rels", root_rels.as_bytes()),
        ("xl/workbook.xml", wb.as_bytes()),
        ("xl/_rels/workbook.xml.rels", wb_rels.as_bytes()),
        ("xl/worksheets/sheet1.xml", sheet.as_bytes()),
    ])
}

fn fixture_xlsb(sheet_name: &str, int_val: i32) -> Result<Vec<u8>> {
    let mut wb = Vec::new();
    let mut sh = Vec::new();
    sh.extend_from_slice(&0u32.to_le_bytes()); // visible
    sh.extend_from_slice(&1u32.to_le_bytes()); // sheetId
    sh.extend_from_slice(&xl_wide("rId1"));
    sh.extend_from_slice(&xl_wide(sheet_name));
    push_biff12_rec(&mut wb, 0x009C, &sh); // BRT_BUNDLE_SH

    let mut sheet = Vec::new();
    push_biff12_rec(&mut sheet, 0x0091, &[]); // BRT_BEGIN_SHEET_DATA
    push_biff12_rec(&mut sheet, 0x0000, &0u32.to_le_bytes()); // BRT_ROW_HDR row 0
    let mut rk = Vec::new();
    rk.extend_from_slice(&0u32.to_le_bytes()); // col 0 (A)
    rk.extend_from_slice(&0u32.to_le_bytes()); // xf 0
    rk.extend_from_slice(&(((int_val << 2) | 2) as u32).to_le_bytes()); // exact int RK
    push_biff12_rec(&mut sheet, 0x0002, &rk); // BRT_CELL_RK
    push_biff12_rec(&mut sheet, 0x0092, &[]); // BRT_END_SHEET_DATA

    let ct = br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/></Types>"#;
    let root_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.bin"/></Relationships>"#;
    let wb_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.bin"/></Relationships>"#;
    zip_bytes(&[
        ("[Content_Types].xml", ct),
        ("_rels/.rels", root_rels),
        ("xl/workbook.bin", &wb),
        ("xl/_rels/workbook.bin.rels", wb_rels),
        ("xl/worksheets/sheet1.bin", &sheet),
    ])
}

fn fixture_ods() -> Result<Vec<u8>> {
    let content = concat!(
        r#"<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" "#,
        r#"xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" "#,
        r#"xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">"#,
        r#"<office:body><office:spreadsheet><table:table table:name="S1"><table:table-row>"#,
        r#"<table:table-cell office:value-type="float" office:value="45"><text:p>45</text:p></table:table-cell>"#,
        r#"<table:table-cell office:value-type="float" office:value="46"/>"#,
        r#"<table:table-cell table:number-columns-repeated="2" office:value-type="float" office:value="47"/>"#,
        r#"</table:table-row></table:table></office:spreadsheet></office:body></office:document-content>"#
    );
    zip_bytes(&[
        (
            "mimetype",
            b"application/vnd.oasis.opendocument.spreadsheet",
        ),
        ("content.xml", content.as_bytes()),
    ])
}

fn fixture_docx() -> Result<Vec<u8>> {
    let ct = br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>"#;
    let rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"#;
    let doc = br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>docx-hello</w:t></w:r></w:p></w:body></w:document>"#;
    zip_bytes(&[
        ("[Content_Types].xml", ct),
        ("_rels/.rels", rels),
        ("word/document.xml", doc),
    ])
}

fn fixture_xls() -> Result<Vec<u8>> {
    fn append(b: &mut Vec<u8>, kind: u16, body: &[u8]) {
        b.extend(kind.to_le_bytes());
        b.extend((body.len() as u16).to_le_bytes());
        b.extend(body);
    }
    let mut b = Vec::new();
    let mut bof = [0u8; 16];
    bof[1] = 6;
    bof[2] = 5;
    append(&mut b, 0x809, &bof);
    append(&mut b, 0x00E0, &[0u8; 20]); // default XF 0
    let offset = b.len() + 4;
    append(&mut b, 0x0085, b"\0\0\0\0\0\0\x01\0S");
    append(&mut b, 0x000A, &[]); // EOF
    let start = b.len() as u32;
    b[offset..offset + 4].copy_from_slice(&start.to_le_bytes());
    bof[2] = 16;
    append(&mut b, 0x809, &bof);
    let mut mulrk = vec![0, 0, 0, 0, 0, 0];
    mulrk.extend(((42i32 << 2) | 2).to_le_bytes());
    mulrk.extend([0, 0]);
    append(&mut b, 0x00BD, &mulrk);
    append(&mut b, 0x000A, &[]); // EOF
    cfb_v3(&[("Workbook", &b)])
}

fn fixture_doc() -> Result<Vec<u8>> {
    let text = b"doc-hello";
    let mut doc = vec![0u8; 1024];
    doc[..2].copy_from_slice(&0xA5ECu16.to_le_bytes());
    doc[0x1A6..0x1AA].copy_from_slice(&21u32.to_le_bytes());
    doc[512..512 + text.len()].copy_from_slice(text);
    let mut table = vec![2u8];
    for n in [16u32, 0, text.len() as u32] {
        table.extend(n.to_le_bytes());
    }
    let fc_compressed = (512u32 * 2) | 0x4000_0000;
    table.extend(0u16.to_le_bytes());
    table.extend(fc_compressed.to_le_bytes());
    table.extend(0u16.to_le_bytes());
    // "0Table" < "WordDocument" (length order in CFBF BST).
    cfb_v3(&[("0Table", &table), ("WordDocument", &doc)])
}

fn fixture_gsfx() -> Result<Vec<u8>> {
    zip_bytes(&[
        ("Properties.txt", b"k=v\n"),
        ("Data.xml", b"<Root><Item>gsfx-hello</Item></Root>"),
        ("Data.sign", b"sig"),
    ])
}

fn all_cases() -> Result<Vec<Case<'static>>> {
    Ok(vec![
        Case {
            format: "xlsx",
            bytes: fixture_xlsx_like(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                "41",
            )?,
            expect: Expect::Cell {
                part: "sheet1",
                anchor: "row1",
                cell: "A1",
                lexeme: "41",
                extra_cells: &[],
            },
        },
        Case {
            format: "xlsm",
            bytes: fixture_xlsx_like("application/vnd.ms-excel.sheet.macroEnabled.main+xml", "43")?,
            expect: Expect::Cell {
                part: "sheet1",
                anchor: "row1",
                cell: "A1",
                lexeme: "43",
                extra_cells: &[],
            },
        },
        Case {
            format: "xlsb",
            bytes: fixture_xlsb("Sheet1", 44)?,
            expect: Expect::Cell {
                part: "sheet1",
                anchor: "row1",
                cell: "A1",
                lexeme: "44",
                extra_cells: &[],
            },
        },
        Case {
            format: "ods",
            bytes: fixture_ods()?,
            expect: Expect::Cell {
                part: "sheet1",
                anchor: "row1",
                cell: "A1",
                lexeme: "45",
                extra_cells: &[("B1", "46"), ("C1", "47"), ("D1", "47")],
            },
        },
        Case {
            format: "docx",
            bytes: fixture_docx()?,
            expect: Expect::Text("docx-hello"),
        },
        Case {
            format: "xls",
            bytes: fixture_xls()?,
            expect: Expect::Cell {
                part: "sheet1",
                anchor: "row1",
                cell: "A1",
                lexeme: "42",
                extra_cells: &[],
            },
        },
        Case {
            format: "doc",
            bytes: fixture_doc()?,
            expect: Expect::Text("doc-hello"),
        },
        Case {
            format: "rtf",
            bytes: br"{\rtf1\ansi\ansicpg1251 rtf-hello\par}".to_vec(),
            expect: Expect::Text("rtf-hello"),
        },
        Case {
            format: "xml",
            bytes: b"<root><leaf>xml-hello</leaf></root>".to_vec(),
            expect: Expect::Text("xml-hello"),
        },
        Case {
            format: "txt",
            bytes: b"txt-hello\n".to_vec(),
            expect: Expect::Text("txt-hello"),
        },
        Case {
            format: "gsfx",
            bytes: fixture_gsfx()?,
            expect: Expect::Text("gsfx-hello"),
        },
    ])
}

async fn read_snapshot_text(db: &mut sqlx::PgConnection, snap: &str) -> Result<Vec<String>> {
    let rows = query(
        "SELECT b.codec, b.body, b.raw_size, b.raw_sha::bytea, b.packed_sha::bytea
         FROM lib_block b WHERE b.snap = $1 ORDER BY b.part, b.n",
    )
    .bind(snap)
    .fetch_all(db)
    .await?;
    let mut texts = Vec::new();
    for r in rows {
        let data = decode_block(
            r.try_get::<&str, _>(0)?,
            r.try_get::<&[u8], _>(1)?,
            r.try_get::<i32, _>(2)?,
            r.try_get::<&[u8], _>(3)?,
            r.try_get::<&[u8], _>(4)?,
        )?;
        let body: Value = serde_json::from_slice(&data)?;
        for rec in records(&body) {
            if let Some(t) = rec["text"].as_str() {
                texts.push(t.to_owned());
            }
        }
    }
    Ok(texts)
}

fn cmd_for(format: &str, payload: &[u8]) -> HostCommand {
    let mut cmd = command(false);
    cmd.delivery_key = format!("fmt-{format}");
    cmd.external.object_key = format!("obj-{format}");
    cmd.bytes = payload.len() as u64;
    cmd.sha = hash(payload);
    cmd
}

#[tokio::test]
async fn format_registry_e2e_covers_all_manifest_formats() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let ready = lab.worker.ready()?;
    let manifest_formats: BTreeSet<String> = ready["formats"]
        .as_array()
        .expect("manifest formats")
        .iter()
        .map(|v| v.as_str().expect("format str").to_owned())
        .collect();
    let api_formats: BTreeSet<String> = unidock_reader_api::ALL
        .iter()
        .filter(|&&f| f != "pdf")
        .map(|&f| f.to_owned())
        .collect();
    assert_eq!(
        manifest_formats, api_formats,
        "manifest formats must match unidock_reader_api::ALL (without pdf)"
    );

    let cases = all_cases()?;
    let covered: BTreeSet<String> = cases.iter().map(|c| c.format.to_owned()).collect();
    let missing: Vec<_> = manifest_formats.difference(&covered).cloned().collect();
    let extra: Vec<_> = covered.difference(&manifest_formats).cloned().collect();
    assert!(
        missing.is_empty() && extra.is_empty(),
        "format coverage mismatch: missing={missing:?} extra={extra:?}"
    );

    let mut failures = Vec::new();
    for case in cases {
        let probed = lab.worker.probe(&case.bytes)?;
        assert_eq!(
            probed["format"], case.format,
            "unexpected probed format for {}",
            case.format
        );
        let cmd = cmd_for(case.format, &case.bytes);
        let reply = lab
            .exchange(packet(&cmd, false), Some(case.bytes), Cut::None, false)
            .await?;
        if reply["status"] != "ok" || reply["data"]["state"] != "accepted" {
            failures.push(format!("{}: ingest failed: {reply}", case.format));
            continue;
        }
        let acc: Accepted = serde_json::from_value(reply["data"].clone())?;
        let built = unidock_cli::Runtime {
            db: &mut lab.db,
            files: &lab.files,
            worker: &lab.worker,
            policy: &lab.gate,
        }
        .build(&cmd, &acc, false)
        .await;
        let snap = match built {
            Ok(s) => s,
            Err(e) => {
                failures.push(format!("{}: build failed: {e:#}", case.format));
                continue;
            }
        };
        let state: String = query_scalar("SELECT state FROM lib_snapshot WHERE snap = $1")
            .bind(&snap)
            .fetch_one(&mut lab.db)
            .await?;
        assert_eq!(state, "sealed", "snapshot not sealed for {}", case.format);

        match case.expect {
            Expect::Cell {
                part,
                anchor,
                cell,
                lexeme,
                extra_cells,
            } => {
                let addr = Address {
                    v: 1,
                    space: lab.space.clone(),
                    rev: acc.rev,
                    snap,
                    part: part.into(),
                    anchor: anchor.into(),
                    selector: Selector { cell: cell.into() },
                };
                let permit = lab.gate.require(&cmd, "read")?;
                let row = read_block_row(&mut lab.db, &permit, &cmd, &addr).await?;
                for (k, exp) in std::iter::once((cell, lexeme)).chain(extra_cells.iter().copied()) {
                    assert_eq!(
                        row["cells"][k]["cache"]["lexeme"], exp,
                        "{} cell {k} lexeme mismatch",
                        case.format
                    );
                    let raw = row["raw"][k]
                        .as_str()
                        .unwrap_or_else(|| panic!("{} cell {k} raw is not string", case.format));
                    assert!(!raw.is_empty(), "{} cell {k} raw is empty", case.format);
                }
            }
            Expect::Text(needle) => {
                let texts = read_snapshot_text(&mut lab.db, &snap).await?;
                assert!(
                    texts.iter().any(|t| t.contains(needle)),
                    "{} text {needle:?} not found in {texts:?}",
                    case.format
                );
            }
        }
    }
    ensure!(
        failures.is_empty(),
        "format_registry_e2e failures:\n{}",
        failures.join("\n")
    );
    Ok(())
}

#[tokio::test]
async fn xlsb_nul_sheet_name_rejected_at_ingest() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let xlsb = fixture_xlsb("a\0b", 1)?;
    let cmd = cmd_for("xlsb-nul", &xlsb);
    let reply = lab
        .exchange(packet(&cmd, false), Some(xlsb), Cut::None, false)
        .await?;
    assert_eq!(
        reply["status"], "error",
        "expected error reply, got {reply}"
    );
    let rev_count: i64 = query_scalar("SELECT count(*)::bigint FROM lib_revision")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(rev_count, 0, "lib_revision must remain empty on reject");
    Ok(())
}
