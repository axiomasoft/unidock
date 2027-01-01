//! Neutral streaming ZIP+XML/TXT container reader (no domain parsing in core).

use super::*;
use unidock_model::Error;

const MAX_MEMBER_BYTES: usize = 4 << 20;

pub(crate) fn candidate(pkg: &Package) -> bool {
    !pkg.files.contains_key("[Content_Types].xml")
        && ["Properties.txt", "Data.xml", "Data.sign"]
            .iter()
            .all(|n| pkg.files.contains_key(*n))
}

fn read_xml_member(raw: &[u8], path: &str, member_idx: &Value) -> Result<Vec<TextPart>> {
    ensure!(raw.len() <= MAX_MEMBER_BYTES, Error::Limit);
    let decoded = match encoding::decode_text(raw)? {
        encoding::VerificationReceipt::Verified(decoded) => decoded,
        encoding::VerificationReceipt::Uncertain(alternatives) => {
            return Ok(vec![TextPart::encoding_gap(path, alternatives)]);
        }
    };
    let xml_bytes = if decoded.is_utf8_exact {
        raw
    } else {
        decoded.text.as_bytes()
    };
    let mut parts = docx::xml(xml_bytes, path, false)?;
    for part in &mut parts {
        part.note_encoding(&decoded);
        for rec in &mut part.records {
            rec["member"] = member_idx.clone();
            rec["encoding"] = json!(decoded.encoding);
            if !decoded.is_utf8_exact {
                rec["range_basis"] = json!("utf8_transcoded");
            }
        }
    }
    Ok(parts)
}

fn read_txt_member(raw: &[u8], path: &str, member_idx: &Value) -> Result<TextPart> {
    ensure!(raw.len() <= MAX_MEMBER_BYTES, Error::Limit);
    let decoded = match encoding::decode_text(raw)? {
        encoding::VerificationReceipt::Verified(decoded) => decoded,
        encoding::VerificationReceipt::Uncertain(alternatives) => {
            return Ok(TextPart::encoding_gap(path, alternatives));
        }
    };
    let mut part = TextPart::new(path);
    part.note_encoding(&decoded);
    let mut offset = 0usize;
    for line in decoded.text.split_inclusive('\n') {
        part.add(json!({
            "member": member_idx,
            "range": [offset, offset + line.len()],
            "encoding": decoded.encoding,
            "text": line,
        }))?;
        offset += line.len();
    }
    Ok(part)
}

pub(crate) fn read(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let mut parts = vec![];
    for member in &pkg.inventory {
        let path = member["name"].as_str().context("member")?;
        let lower = path.to_ascii_lowercase();
        let raw = pkg.get(path)?;
        if lower.ends_with(".xml") {
            ensure!(raw.len() <= MAX_MEMBER_BYTES, Error::Limit);
            match read_xml_member(raw, path, &member["index"]) {
                Ok(xml_parts) => parts.extend(xml_parts),
                Err(err) if path == "Data.xml" => return Err(err),
                Err(_) => {
                    let mut part = TextPart::new(path);
                    part.gap = Some("invalid_layer");
                    parts.push(part);
                }
            }
        } else if lower.ends_with(".txt") {
            if raw.is_empty() {
                parts.push(TextPart::new(path));
            } else {
                parts.push(read_txt_member(raw, path, &member["index"])?);
            }
        } else {
            let mut part = TextPart::new(path);
            part.gap = Some("unsupported_layer");
            parts.push(part);
        }
    }
    text("gsfx", json!(pkg.inventory), parts, emit)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Cursor, Write};

    fn make_zip(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
        let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
        for (name, body) in entries {
            w.start_file(*name, zip::write::SimpleFileOptions::default())?;
            w.write_all(body)?;
        }
        Ok(w.finish()?.into_inner())
    }

    #[test]
    fn neutral_zip_xml_txt_cp1251_and_gaps() -> Result<()> {
        let xml_src = r#"<?xml version="1.0" encoding="windows-1251"?><Root><Item Name="A &amp; B">Текст</Item></Root>"#;
        let (xml_cp1251, _, _) = encoding_rs::WINDOWS_1251.encode(xml_src);
        let (txt_cp1251, _, _) = encoding_rs::WINDOWS_1251.encode("key=Значение\nline2\n");
        let raw = make_zip(&[
            ("Properties.txt", &txt_cp1251),
            ("Data.xml", &xml_cp1251),
            ("Data.sign", b"\x00\x01\x02sig"),
        ])?;
        let mut scratch = vec![0u8; 65536];
        let pkg = crate::archive::unpack(&raw, &mut scratch)?;
        assert!(candidate(&pkg));
        let catalog = read(&pkg, None)?;
        for i in [0, 1] {
            let check = &catalog["sheets"][i]["encoding_check"];
            assert_eq!(check["method"], "heuristic");
            assert_eq!(check["encoding"], "windows-1251");
        }
        let mut xml_recs = vec![];
        let mut txt_recs = vec![];
        let mut gaps = vec![];
        let out = read(
            &pkg,
            Some(&mut |ev| {
                match ev["op"].as_str() {
                    Some("Block") => {
                        for r in unidock_model::records(&ev["data"]) {
                            if r["tag"].is_string() {
                                xml_recs.push(r.clone());
                            } else if r["text"].is_string() {
                                txt_recs.push(r.clone());
                            }
                        }
                    }
                    Some("Gap") => gaps.push((ev["part"].clone(), ev["reason"].clone())),
                    _ => {}
                }
                Ok(())
            }),
        )?;
        assert_eq!(out["op"], "End");
        assert!(xml_recs.iter().any(|r| r["tag"] == "Item"
            && r["text"] == "Текст"
            && r["encoding"] == "windows-1251"));
        assert_eq!(txt_recs.len(), 2);
        assert_eq!(txt_recs[0]["text"], "key=Значение\n");
        assert_eq!(gaps.len(), 1);
        assert_eq!(gaps[0].1, "unsupported_layer");
        Ok(())
    }

    #[test]
    fn ambiguous_members_keep_own_gaps_and_other_members_readable() -> Result<()> {
        let raw = make_zip(&[
            ("Properties.txt", b"caf\xe9"),
            ("Data.xml", b"<a>Pr\xfcfung</a>"),
            ("more.txt", b"ok"),
            ("Data.sign", b"sig"),
        ])?;
        let mut scratch = vec![0u8; 65536];
        let pkg = crate::archive::unpack(&raw, &mut scratch)?;
        let mut gaps = vec![];
        let mut blocks = vec![];
        read(
            &pkg,
            Some(&mut |event| {
                match event["op"].as_str() {
                    Some("Gap") => gaps.push(event["reason"].clone()),
                    Some("Block") => blocks.push(event["part"].clone()),
                    _ => {}
                }
                Ok(())
            }),
        )?;
        assert_eq!(
            gaps,
            [
                "encoding_uncertain",
                "encoding_uncertain",
                "unsupported_layer"
            ]
        );
        assert_eq!(blocks, ["part3"]);
        Ok(())
    }

    #[test]
    fn rejects_doctype_and_oversized_xml() {
        let bad = br#"<?xml version="1.0"?><!DOCTYPE Root><Root/>"#;
        assert!(read_xml_member(bad, "Data.xml", &json!(1)).is_err());
        let big = vec![b'a'; MAX_MEMBER_BYTES + 1];
        assert_eq!(
            Error::from_anyhow(&read_xml_member(&big, "Data.xml", &json!(1)).err().unwrap()),
            Some(Error::Limit)
        );
    }
}
