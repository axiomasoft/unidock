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
mod encoding;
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
    let mut inventory = json!([{"sha":hash(input),"bytes":input.len()}]);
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
    let decoded = encoding::decode_text(input)?;
    let trimmed = decoded.text.trim_start_matches('\u{feff}').trim_start();
    if trimmed.starts_with('<') {
        let xml_bytes = if decoded.is_utf8_exact {
            input
        } else {
            decoded.text.as_bytes()
        };
        let parts = xml(xml_bytes, "/", false)?;
        if let Some(profile) = detect_gge_profile(&parts)
            && let Some(obj) = inventory[0].as_object_mut()
        {
            obj.insert("profile".into(), json!(profile));
            obj.insert("encoding".into(), json!(decoded.encoding));
        }
        return text("xml", inventory, parts, emit);
    }
    let mut offset = 0;
    let mut p = TextPart::new("/");
    for line in decoded.text.split_inclusive('\n') {
        p.add(json!({"range":[offset,offset+line.len()],"encoding":decoded.encoding,"text":line}))?;
        offset += line.len();
    }
    text("txt", inventory, vec![p], emit)
}
const WORD: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const MC: &str = "http://schemas.openxmlformats.org/markup-compatibility/2006";
const MAX_EMBED_DEPTH: usize = 2;
const MAX_EMBED_BYTES: usize = 4 << 20;

fn detect_gge_profile(parts: &[TextPart]) -> Option<&'static str> {
    // `xml()` emits records on End tags, so the root element is the final record.
    let root = parts.last()?.records.last()?["tag"].as_str()?;
    let is_gge_root = matches!(
        root,
        "Construction"
            | "ObjectEstimate"
            | "LocalEstimate"
            | "SummaryEstimate"
            | "LocalEstimateBaseIndexMethod"
            | "LocalEstimateResourceIndexMethod"
    );
    if !is_gge_root {
        return None;
    }
    let has_meta_or_version = parts.iter().flat_map(|p| &p.records).any(|r| {
        matches!(r["tag"].as_str(), Some("Meta" | "SchemaVersion"))
            || r["attributes"]["version"].is_string()
    });
    has_meta_or_version.then_some("gge_minstroy_3_01")
}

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
    let mut alt_stack: Vec<bool> = vec![];
    let mut skip_depth: usize = 0;
    let mut run_vanish: Vec<bool> = vec![];
    let mut in_rpr: usize = 0;
    let root = (path == "word/document.xml").then_some((WORD, "document"));
    walk(
        input,
        |ns, token, pos| {
            if word && skip_depth > 0 {
                match token {
                    Token::Start(_, _) => skip_depth += 1,
                    Token::End(_) => skip_depth -= 1,
                    Token::Text(_) => {}
                }
                return Ok(());
            }
            match token {
                Token::Start(tag, a) => {
                    if word {
                        if ns == MC && tag == "AlternateContent" {
                            alt_stack.push(false);
                        } else if ns == MC && tag == "Choice" {
                            if let Some(saw) = alt_stack.last_mut() {
                                *saw = true;
                            }
                        } else if ns == MC && tag == "Fallback" && alt_stack.last() == Some(&true) {
                            // Prefer mc:Choice over mc:Fallback to prevent duplicate content.
                            skip_depth = 1;
                            return Ok(());
                        } else if ns == WORD && tag == "r" {
                            run_vanish.push(false);
                        } else if ns == WORD && tag == "rPr" {
                            in_rpr += 1;
                        } else if in_rpr > 0 && ns == WORD && tag == "vanish" {
                            let is_off =
                                matches!(a["w:val"].as_str(), Some("0" | "false" | "FALSE"));
                            if !is_off && let Some(v) = run_vanish.last_mut() {
                                *v = true;
                            }
                        }
                    }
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
                    let hidden_vanish = word
                        && ns == WORD
                        && matches!(tag, "t" | "delText" | "instrText")
                        && run_vanish.last() == Some(&true);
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
                        let mut record = json!({"path":node,"namespaces":namespaces,"namespace":ns,"tag":tag,"range":[from,pos],"attributes":a,"text":value});
                        if hidden_vanish {
                            record["hidden"] = json!(true);
                            record["hidden_reason"] = json!("w:vanish");
                        }
                        parts.last_mut().unwrap().add(record)?;
                    }
                    if word {
                        if ns == MC && tag == "AlternateContent" {
                            alt_stack.pop();
                        } else if ns == WORD && tag == "rPr" {
                            in_rpr = in_rpr.saturating_sub(1);
                        } else if ns == WORD && tag == "r" {
                            run_vanish.pop();
                        }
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

fn ods_parts(pkg: &Package, prefix: &str) -> Result<Vec<TextPart>> {
    let mut parts = vec![];
    for name in ["content.xml", "meta.xml", "styles.xml"] {
        if let Ok(raw) = pkg.get(name) {
            let full = if prefix.is_empty() {
                name.to_owned()
            } else {
                format!("{prefix}#{name}")
            };
            let mut extracted = xml(raw, &full, false)?;
            for p in &mut extracted {
                p.gap = Some("ods_structure_only");
            }
            parts.extend(extracted);
        }
    }
    ensure!(!parts.is_empty(), Error::Ambiguous);
    Ok(parts)
}

pub(crate) fn ods(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let parts = ods_parts(pkg, "")?;
    let mut inventory = json!(pkg.inventory);
    if let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("profile".into(), json!("ods"));
    }
    text("xml", inventory, parts, emit)
}

fn embedded_parts(embed_path: &str, raw: &[u8], depth: usize) -> Result<Option<Vec<TextPart>>> {
    if depth >= MAX_EMBED_DEPTH || raw.len() > MAX_EMBED_BYTES {
        return Ok(None);
    }
    if raw.starts_with(b"PK\x03\x04") {
        let cap = (raw.len().saturating_mul(8)).clamp(65536, MAX_EMBED_BYTES);
        let mut scratch = vec![0u8; cap];
        let Ok(pkg) = crate::archive::unpack(raw, &mut scratch) else {
            return Ok(None);
        };
        if pkg.files.get("mimetype").copied()
            == Some(b"application/vnd.oasis.opendocument.spreadsheet")
            && pkg.files.contains_key("content.xml")
        {
            return ods_parts(&pkg, embed_path).map(Some);
        }
        let Ok((fmt, types)) = crate::opc::main_part(&pkg) else {
            return Ok(None);
        };
        if fmt == "docx" {
            return word_parts(&pkg, embed_path, depth + 1).map(Some);
        }
        if matches!(fmt.as_str(), "xlsx" | "xlsm") {
            let Ok(book) = crate::opc::workbook(&pkg, &types, |_, _| Ok(())) else {
                return Ok(None);
            };
            let mut out = vec![];
            for (i, sheet) in book.sheets.iter().enumerate() {
                if sheet["kind"] != "worksheet" {
                    continue;
                }
                let Ok(sheet_path) = crate::opc::field(sheet, "path") else {
                    continue;
                };
                let Ok(bytes) = pkg.get(sheet_path) else {
                    continue;
                };
                let mut part = TextPart::new(&format!("{embed_path}#{sheet_path}"));
                let part_id = format!("sheet{}", i + 1);
                let mut rows = vec![];
                if crate::xlsx::rows(bytes, &book, sheet, &part_id, |mut row| {
                    row["embedded_in"] = json!(embed_path);
                    rows.push(row);
                    Ok(())
                })
                .is_ok()
                {
                    for row in rows {
                        ensure!(part.records.len() < 50000, Error::Limit);
                        part.records.push(row);
                    }
                    out.push(part);
                }
            }
            return Ok((!out.is_empty()).then_some(out));
        }
        return Ok(None);
    }
    let is_structured_plain = raw.starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        || raw.starts_with(b"{\\rtf")
        || raw
            .get(..raw.len().min(1024))
            .is_some_and(|head| head.windows(5).any(|w| w == b"%PDF-"))
        || (embed_path.ends_with(".xml") && raw.contains(&b'<'));
    if !is_structured_plain {
        return Ok(None);
    }
    let mut collected: Vec<TextPart> = vec![];
    let mut collector = |event: Value| -> Result<()> {
        match event["op"].as_str() {
            Some("Part") => {
                let inner = event["locator"]["path"].as_str().unwrap_or("/");
                collected.push(TextPart::new(&format!("{embed_path}#{inner}")));
            }
            Some("Block") => {
                if let Some(part) = collected.last_mut() {
                    for rec in fasynthes_model::records(&event["data"]) {
                        let mut r = rec.clone();
                        r["embedded_in"] = json!(embed_path);
                        part.records.push(r);
                    }
                }
            }
            Some("Gap") => {
                if let Some(part) = collected.last_mut() {
                    part.gap = match event["reason"].as_str() {
                        Some("pdf_structure_only") => Some("pdf_structure_only"),
                        Some("doc_formatting") => Some("doc_formatting"),
                        Some("embedded_layer") => Some("embedded_layer"),
                        Some("gsfx_partial_structure") => Some("gsfx_partial_structure"),
                        _ => Some("embedded_layer"),
                    };
                }
            }
            _ => {}
        }
        Ok(())
    };
    if plain(raw, Some(&mut collector)).is_ok() && !collected.is_empty() {
        return Ok(Some(collected));
    }
    Ok(None)
}

fn word_parts(pkg: &Package, prefix: &str, depth: usize) -> Result<Vec<TextPart>> {
    let label = |p: &str| {
        if prefix.is_empty() {
            p.to_owned()
        } else {
            format!("{prefix}#{p}")
        }
    };
    let mut parts = xml(
        pkg.get("word/document.xml")?,
        &label("word/document.xml"),
        true,
    )?;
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
            parts.extend(xml(raw, &label(path), true)?);
        } else if path.ends_with(".rels") {
            parts.extend(xml(raw, &label(path), false)?);
        } else if path.starts_with("word/embeddings/") {
            if let Some(nested) = embedded_parts(&label(path), raw, depth)? {
                parts.extend(nested);
            } else {
                let mut item = TextPart::new(&label(path));
                item.gap = Some("unsupported_layer");
                parts.push(item);
            }
        } else if !path.starts_with("docProps/") {
            let mut item = TextPart::new(&label(path));
            item.gap = Some("unsupported_layer");
            parts.push(item);
        }
    }
    Ok(parts)
}

pub fn word(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let parts = word_parts(pkg, "", 0)?;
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
    let parts = xml(doc_xml.as_bytes(), "word/document.xml", true)?;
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
                for r in fasynthes_model::records(&ev["data"]) {
                    if r["text"] == "inside_embed" {
                        saw_embed = true;
                    }
                    if r["cells"]["A1"]["cache"]["lexeme"] == "1.250"
                        && r["embedded_in"] == "word/embeddings/nested.xlsx"
                    {
                        saw_xlsx_cell = true;
                    }
                    if r["text"] == "HelloRTF" && r["embedded_in"] == "word/embeddings/note.rtf" {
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
fn ods_and_gge_xml_profiles() -> Result<()> {
    use std::io::{Cursor, Write};
    let gge = "<LocalEstimate><Meta><SchemaVersion>3.01</SchemaVersion></Meta></LocalEstimate>";
    let (gge_bytes, _, _) = encoding_rs::WINDOWS_1251.encode(gge);
    let out = plain(&gge_bytes, None)?;
    assert_eq!(out["format"], "xml");
    assert_eq!(out["inventory"][0]["profile"], "gge_minstroy_3_01");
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
    assert_eq!(out["format"], "xml");
    assert_eq!(out["inventory"][0]["profile"], "ods");
    Ok(())
}
