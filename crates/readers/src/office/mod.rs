use crate::{
    archive::Package,
    dispatch::{Emit, deliver},
    markup::{Token, walk},
};
use anyhow::{Context, Result, bail, ensure};
use fasynthes_model::Error;
use fasynthes_model::hash;
use serde_json::{Value, json};
use std::collections::BTreeMap;
mod binary;
pub(crate) mod gsfx;
#[cfg(feature = "pdf")]
mod pdf;
mod rtf;

#[derive(Default)]
struct TextPart {
    path: String,
    records: Vec<Value>,
    gap: Option<&'static str>,
}
impl TextPart {
    fn new(path: &str) -> Self {
        Self {
            path: path.to_owned(),
            ..Default::default()
        }
    }
    fn add(&mut self, mut record: Value) -> Result<()> {
        ensure!(self.records.len() < 50000, Error::Limit);
        record["row"] = json!(self.records.len() + 1);
        record["cells"] = json!({});
        record["strings"] = json!({});
        self.records.push(record);
        Ok(())
    }
}
fn text(
    fmt: &str,
    inventory: Value,
    mut parts: Vec<TextPart>,
    emit: Option<&mut Emit>,
) -> Result<Value> {
    ensure!((1..=1024).contains(&parts.len()), Error::Limit);
    let mut loc = vec![];
    for (i, p) in parts.iter().enumerate() {
        loc.push(json!({"part":format!("part{}",i+1),"format":fmt,"path":p.path,"ordinal":i,"records":p.records.len(),"grouped":true}));
    }
    loc[0]["package"] = inventory.clone();
    deliver(
        json!({"format":fmt,"inventory":inventory,"sheets":loc}),
        emit,
        |i, _, out| {
            for v in parts[i].records.drain(..) {
                out.push(v)?
            }
            Ok(parts[i].gap)
        },
    )
}
pub fn plain(input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
    if input.starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") {
        return binary::compound(input, emit);
    }
    let inventory = json!([{"sha":hash(input),"bytes":input.len()}]);
    if input.starts_with(b"{\\rtf") {
        return text("rtf", inventory, rtf::parse(input)?, emit);
    }
    if let Some(_pos) = input
        .get(..input.len().min(1024))
        .and_then(|head| head.windows(5).position(|w| w == b"%PDF-"))
    {
        #[cfg(feature = "pdf")]
        return pdf::read(&input[_pos..], inventory, emit);
        #[cfg(not(feature = "pdf"))]
        bail!(Error::Unsupported);
    }
    let s = std::str::from_utf8(input).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
    ensure!(
        !s.is_empty() && !s.chars().any(|c| c.is_control() && !c.is_whitespace()),
        Error::Unsupported
    );
    if s.trim_start_matches('\u{feff}')
        .trim_start()
        .starts_with('<')
    {
        return text("xml", inventory, xml(input, "/", false)?, emit);
    }
    let mut offset = 0;
    let mut p = TextPart::new("/");
    for line in s.split_inclusive('\n') {
        p.add(json!({"range":[offset,offset+line.len()],"encoding":"UTF-8","text":line}))?;
        offset += line.len();
    }
    text("txt", inventory, vec![p], emit)
}
const WORD: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";

// Namespace and sibling ordinal identify a node even in nested tables and tracked changes.
fn xml(input: &[u8], path: &str, word: bool) -> Result<Vec<TextPart>> {
    let mut parts = vec![TextPart::new(path)];
    let mut names = vec![];
    let mut namespaces = vec![];
    let mut counts = vec![BTreeMap::<String, usize>::new()];
    let mut start = vec![];
    let mut contents = vec![String::new()];
    let mut attrs = vec![];
    let mut split_depth = None;
    let mut bytes = 0;
    let root = (path == "word/document.xml").then_some((WORD, "document"));
    walk(
        input,
        |ns, token, pos| {
            match token {
                Token::Start(tag, a) => {
                    let key = format!("{{{ns}}}{tag}");
                    let count = counts.last_mut().unwrap().entry(key).or_default();
                    *count += 1;
                    // Split generic XML at repeated sibling records, retaining container nodes.
                    if !word && *count > 1 && *split_depth.get_or_insert(names.len()) == names.len()
                    {
                        parts.push(TextPart::new(path));
                    }
                    ensure!(parts.len() <= 1024, Error::Limit);
                    namespaces.push(ns.to_owned());
                    names.push(format!("{tag}[{count}]"));
                    counts.push(BTreeMap::new());
                    start.push(pos);
                    contents.push(String::new());
                    attrs.push(a);
                }
                Token::Text(s) => contents.last_mut().unwrap().push_str(&s),
                Token::End(tag) => {
                    let a = attrs.pop().context("xml")?;
                    let from = start.pop().context("xml")?;
                    let value = contents.pop().context("xml")?;
                    let page = word && ns == WORD && tag == "br" && a["w:type"] == "page";
                    if !word
                        || (ns == WORD
                            && matches!(
                                tag,
                                "p" | "tbl"
                                    | "tc"
                                    | "tr"
                                    | "t"
                                    | "instrText"
                                    | "delText"
                                    | "br"
                                    | "tab"
                                    | "footnoteReference"
                                    | "footnote"
                                    | "endnote"
                                    | "endnoteReference"
                                    | "comment"
                                    | "commentReference"
                                    | "ins"
                                    | "del"
                                    | "hyperlink"
                                    | "drawing"
                                    | "object"
                            ))
                        || a.get("r:embed").is_some()
                        || a.get("r:id").is_some()
                    {
                        let node = format!("/{}", names.join("/"));
                        bytes += namespaces.iter().map(String::len).sum::<usize>()
                            + node.len()
                            + value.len()
                            + a.to_string().len()
                            + 400;
                        ensure!(bytes < 24 << 20, Error::Limit);
                        parts.last_mut().unwrap().add(json!({"path":node,"namespaces":namespaces,"namespace":ns,"tag":tag,"range":[from,pos],"attributes":a,"text":value}))?;
                    }
                    if page {
                        parts.push(TextPart::new(path));
                    }
                    names.pop();
                    namespaces.pop();
                    counts.pop();
                }
            }
            Ok(())
        },
        root,
    )?;
    Ok(parts)
}
pub fn word(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let mut parts = xml(pkg.get("word/document.xml")?, "word/document.xml", true)?;
    for (path, raw) in &pkg.files {
        if path == "_rels/.rels"
            || path == "word/document.xml"
            || path == "[Content_Types].xml"
            || path.ends_with('/')
        {
            continue;
        }
        if path.starts_with("word/header")
            || path.starts_with("word/footer")
            || matches!(
                path.as_str(),
                "word/footnotes.xml" | "word/endnotes.xml" | "word/comments.xml"
            )
        {
            parts.extend(xml(raw, path, true)?);
        } else if path.ends_with(".rels") {
            parts.extend(xml(raw, path, false)?);
        } else if !path.starts_with("docProps/") {
            let mut item = TextPart::new(path);
            item.gap = Some("unsupported_layer");
            parts.push(item);
        }
    }
    text("docx", json!(pkg.inventory), parts, emit)
}

// Preserve XML structure without dereferencing any relationship target.
pub(crate) fn layer(
    pkg: &Package,
    loc: &Value,
    out: &mut crate::dispatch::Blocks,
) -> Result<Option<&'static str>> {
    let path = loc["path"].as_str().context("member")?;
    if !(path.starts_with("xl/drawings/")
        && (path.ends_with(".xml") || path.ends_with(".rels") || path.ends_with(".vml"))
        || path.starts_with("xl/comments") && path.ends_with(".xml"))
    {
        return Ok(Some("unsupported_layer"));
    }
    let Ok(parts) = xml(pkg.get(path)?, path, false) else {
        return Ok(Some("invalid_layer"));
    };
    for (i, mut record) in parts.into_iter().flat_map(|p| p.records).enumerate() {
        record["row"] = json!(i + 1);
        record["member"] = loc["member"]["index"].clone();
        out.push(record)?;
    }
    Ok(None)
}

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
        .map(|(i, (path, _))| json!({"part":format!("member{i}"),"member":{"index":i},"path":path}))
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
