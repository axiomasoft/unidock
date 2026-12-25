use super::*;
use fasynthes_model::Error;

pub(crate) fn candidate(pkg: &Package) -> bool {
    !pkg.files.contains_key("[Content_Types].xml")
        && ["Properties.txt", "Data.xml", "Data.sign"]
            .iter()
            .all(|n| pkg.files.contains_key(*n))
}

// Preserve attributes without evaluating formulas, choosing prices or applying indices.
// Namespaced lookalikes and implementation acts are not part of this layer.
fn selected(names: &[&str]) -> bool {
    matches!(
        names,
        ["PriceBase" | "PriceCurr" | "Total" | "ExcludedKfs"]
            | ["Koefficients", "K"]
            | [
                "Resources",
                "Mat" | "Mch" | "Equipment" | "Work" | "Tzr" | "Tzm"
            ]
            | [
                "Resources",
                "Mat" | "Mch" | "Equipment" | "Work" | "Tzr" | "Tzm",
                "PriceBase" | "PriceCurr" | "Tzm2022"
            ]
            | ["Itog", "ItogRes", "Itog", "Itog"]
    )
}

// Offsets in transcoded XML would not identify the original bytes. Use sibling paths.
fn positions(raw: &[u8], index: &Value) -> Result<TextPart> {
    ensure!(raw.len() <= 4 << 20, Error::Limit);
    ensure!(
        raw.starts_with(br#"<?xml version="1.0" encoding="windows-1251"?>"#),
        Error::RequiresExpansion
    );
    let xml = encoding_rs::WINDOWS_1251
        .decode_without_bom_handling_and_without_replacement(raw)
        .context(Error::Ambiguous)?;
    let mut part = TextPart::new("Data.xml");
    let mut stack = Vec::<String>::new();
    let mut ordinals = vec![BTreeMap::<String, usize>::new()];
    let mut path = vec![];
    let mut catalog = vec![];
    let mut chapter_attributes = Value::Null;
    let mut expanded = 0;
    let mut repeated = 0;
    walk(
        xml.as_bytes(),
        |ns, t, _| {
            match t {
                Token::Start(tag, attrs) => {
                    if stack.is_empty() {
                        ensure!(
                            attrs["DocumentType"] == "{2B0470FD-477C-4359-9F34-EEBE36B7D340}",
                            Error::RequiresExpansion
                        );
                    }
                    // Bound sibling counters even for hostile XML with many distinct names.
                    let name = if ns.is_empty() && tag.len() <= 32 {
                        tag
                    } else {
                        ""
                    };
                    let siblings = ordinals.last_mut().context("parent")?;
                    let n = siblings.entry(name.to_owned()).or_default();
                    *n += 1;
                    path.push(format!("{name}[{n}]"));
                    ensure!(siblings.len() <= 1024, Error::Limit);
                    ordinals.push(BTreeMap::new());
                    stack.push(name.to_owned());
                    let names: Vec<_> = stack.iter().map(String::as_str).collect();
                    let field = || json!({"path":format!("/{}",path.join("/")),"attributes":attrs});
                    match names.as_slice() {
                        ["Document", "Chapters"] => {
                            ensure!(path[1] == "Chapters[1]", Error::Ambiguous)
                        }
                        ["Document", "Chapters", "Chapter"] => chapter_attributes = attrs,
                        ["Document", "Chapters", "Chapter", "Position"] => {
                            repeated += serde_json::to_vec(&chapter_attributes)?.len();
                            ensure!(repeated <= 4 << 20, Error::Limit);
                            part.add(json!({"member":index,"tag":"Position","attributes":attrs,
                                "chapter_attributes":chapter_attributes,"quantities":[],
                                "path":format!("/{}",path.join("/")), "nodes_v1":[]}))?;
                        }
                        ["Document", "Chapters", "Chapter", "Position", rest @ ..]
                            if rest == ["Quantity"] || selected(rest) =>
                        {
                            let key = if rest == ["Quantity"] {
                                "quantities"
                            } else {
                                "nodes_v1"
                            };
                            let row = part.records.last_mut().context("position")?;
                            let entry = field();
                            expanded += serde_json::to_vec(&entry)?.len();
                            ensure!(expanded <= 12 << 20, Error::Limit);
                            row[key].as_array_mut().context("nodes")?.push(entry);
                        }
                        ["Document", "Indexes", "IndexesPos" | "IndexesRes", "Index"]
                        | ["Document", "Koefficients", "K"] => {
                            let entry = field();
                            expanded += serde_json::to_vec(&entry)?.len();
                            ensure!(expanded <= 12 << 20, Error::Limit);
                            catalog.push(entry);
                        }
                        _ => (),
                    }
                }
                Token::End(_) => {
                    stack.pop();
                    ordinals.pop();
                    path.pop();
                }
                Token::Text(_) => (),
            }
            Ok(())
        },
        Some(("", "Document")),
    )?;
    // One catalog per member, discoverable by record 1 even if it follows Chapters.
    part.records.first_mut().context(Error::RequiresExpansion)?["catalog_v1"] =
        Value::Array(catalog);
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

#[test]
fn scoped_cost_nodes() {
    let source = r#"<?xml version="1.0" encoding="windows-1251"?>
<Document DocumentType="{2B0470FD-477C-4359-9F34-EEBE36B7D340}">
<Chapters><Chapter><Position>
<Resources><Tzr Quantity="1"/><Tzr xmlns="z"/><Tzr Quantity="2"><PriceCurr Value="7"/></Tzr></Resources>
<Resources><Mch><Tzm2022 Quantity="1" Price="2"/></Mch></Resources>
<Koefficients><K Value_OZ="5"/></Koefficients>
<Implementation_V2><Item><PriceCurr MT="999"/></Item></Implementation_V2>
<Itog><ItogRes><Itog><Itog DataType="TotalWithNP" TotalCurr="10"/></Itog></ItogRes></Itog>
</Position><Position><PriceCurr MT="11"/></Position></Chapter></Chapters>
<Indexes><IndexesRes><Index Code="r"/></IndexesRes></Indexes>
<ImplemActs><Indexes><IndexesRes><Index Code="ignore"/></IndexesRes></Indexes></ImplemActs>
</Document>"#;
    let valid = positions(source.as_bytes(), &json!(3)).unwrap();
    let row = &valid.records[0];
    let nodes = row["nodes_v1"].as_array().unwrap();
    assert_eq!(nodes.len(), 7);
    let path = row["path"].as_str().unwrap();
    assert_eq!(
        nodes[2]["path"],
        format!("{path}/Resources[1]/Tzr[2]/PriceCurr[1]")
    );
    assert_eq!(
        nodes[4]["path"],
        format!("{path}/Resources[2]/Mch[1]/Tzm2022[1]")
    );
    assert_eq!(nodes[6]["attributes"]["TotalCurr"], "10");
    assert_eq!(row["catalog_v1"].as_array().unwrap().len(), 1);
    assert_eq!(row["catalog_v1"][0]["attributes"]["Code"], "r");
    assert!(valid.records[1].get("catalog_v1").is_none());
    assert_eq!(valid.records[1]["nodes_v1"][0]["attributes"]["MT"], "11");
}
