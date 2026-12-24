use super::*;

pub(crate) fn candidate(pkg: &Package) -> bool {
    !pkg.files.contains_key("[Content_Types].xml")
        && ["Properties.txt", "Data.xml", "Data.sign"]
            .iter()
            .all(|n| pkg.files.contains_key(*n))
}

// Offsets in transcoded XML would not identify the original bytes. Use sibling paths.
fn positions(raw: &[u8], index: &Value) -> Result<TextPart> {
    ensure!(raw.len() <= 4 << 20, "limit");
    ensure!(
        raw.starts_with(br#"<?xml version="1.0" encoding="windows-1251"?>"#),
        "requires_expansion"
    );
    let xml = encoding_rs::WINDOWS_1251
        .decode_without_bom_handling_and_without_replacement(raw)
        .context("ambiguous")?;
    let mut part = TextPart::new("Data.xml");
    let mut stack = Vec::new();
    let mut chapters = 0;
    let mut chapter = 0;
    let mut chapter_attributes = Value::Null;
    let mut expanded = 0;
    let mut position = 0;
    walk(
        xml.as_bytes(),
        |ns, t, _| {
            match t {
                Token::Start(tag, attrs) => {
                    if stack.is_empty() {
                        ensure!(
                            attrs["DocumentType"] == "{2B0470FD-477C-4359-9F34-EEBE36B7D340}",
                            "requires_expansion"
                        );
                    }
                    stack.push(if ns.is_empty() {
                        tag.to_owned()
                    } else {
                        String::new()
                    });
                    if stack == ["Document", "Chapters"] {
                        chapters += 1;
                        ensure!(chapters == 1, "ambiguous");
                    } else if stack == ["Document", "Chapters", "Chapter"] {
                        chapter += 1;
                        chapter_attributes = attrs;
                        position = 0;
                    } else if stack == ["Document", "Chapters", "Chapter", "Position"] {
                        position += 1;
                        expanded += serde_json::to_vec(&chapter_attributes)?.len();
                        ensure!(expanded <= 4 << 20, "limit");
                        part.add(json!({"member":index,"tag":"Position","attributes":attrs,"chapter_attributes":chapter_attributes,"quantities":[],
                        "path":format!("/Document[1]/Chapters[1]/Chapter[{chapter}]/Position[{position}]")}))?;
                    } else if stack == ["Document", "Chapters", "Chapter", "Position", "Quantity"] {
                        let row = part.records.last_mut().context("position")?;
                        let path = row["path"].as_str().context("path")?.to_owned();
                        let q = row["quantities"].as_array_mut().context("quantities")?;
                        q.push(json!({"path":format!("{path}/Quantity[{}]",q.len()+1),"attributes":attrs}));
                    }
                }
                Token::End(_) => {
                    stack.pop();
                }
                Token::Text(_) => (),
            }
            Ok(())
        },
        Some(("", "Document")),
    )?;
    ensure!(!part.records.is_empty(), "requires_expansion");
    part.gap = Some("gsfx_partial_structure");
    Ok(part)
}

pub(crate) fn read(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let mut parts = vec![];
    for member in &pkg.inventory {
        let path = member["name"].as_str().context("member")?;
        if path == "Data.xml" {
            parts.push(positions(pkg.get(path)?, &member["index"])?);
        } else {
            let mut part = TextPart::new(path);
            part.gap = Some("unsupported_layer");
            parts.push(part);
        }
    }
    text("gsfx", json!(pkg.inventory), parts, emit)
}

#[test]
fn reject_lookalikes() {
    let source = r#"<?xml version="1.0" encoding="windows-1251"?><Document DocumentType="{2B0470FD-477C-4359-9F34-EEBE36B7D340}"><Chapters><Chapter><Position Caption="A &amp; B"/></Chapter></Chapters></Document>"#;
    let index = json!(1);
    let valid = positions(source.as_bytes(), &index).unwrap();
    assert_eq!(valid.records[0]["attributes"]["Caption"], "A & B");
    let nested=source.replace("<Chapter>", r#"<Chapter Caption="C">"#)
        .replace("/>",r#"><Quantity Result="1"/><Other><Quantity Result="2"/></Other><Quantity Result="3"/></Position>"#);
    let parsed = positions(nested.as_bytes(), &index).unwrap();
    let row = &parsed.records[0];
    assert_eq!(row["chapter_attributes"]["Caption"], "C");
    assert_eq!(row["quantities"].as_array().unwrap().len(), 2);
    assert_eq!(row["quantities"][1]["attributes"]["Result"], "3");
    assert_eq!(
        row["quantities"][1]["path"],
        "/Document[1]/Chapters[1]/Chapter[1]/Position[1]/Quantity[2]"
    );
    for invalid in [
        source.replace("DocumentType", "Other"),
        source.replace("<Document ", "<!DOCTYPE Document><Document "),
        source.replace("Chapter>", "Section>"),
        source.replace("<Position ", r#"<Position xmlns="other" "#),
        source.replace("</Document>", "<Chapters/></Document>"),
        source.replace("windows-1251", "utf-8"),
    ] {
        assert!(positions(invalid.as_bytes(), &index).is_err());
    }
}
