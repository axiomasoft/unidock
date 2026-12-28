use super::*;
use unidock_model::EXPANDED;

const WORD: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const MC: &str = "http://schemas.openxmlformats.org/markup-compatibility/2006";
const MAX_EMBED_DEPTH: usize = 2;
const MAX_EMBED_BYTES: usize = 4 << 20;

// Namespace and sibling ordinal identify a node even in nested tables and tracked changes.
pub(super) fn xml(input: &[u8], path: &str, word: bool) -> Result<Vec<TextPart>> {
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
                                if *saw {
                                    skip_depth = 1;
                                    return Ok(());
                                }
                                *saw = true;
                            }
                        } else if ns == MC && tag == "Fallback" && alt_stack.last() == Some(&true) {
                            skip_depth = 1;
                            return Ok(());
                        } else if ns == WORD && tag == "r" {
                            run_vanish.push(false);
                        } else if ns == WORD && tag == "rPr" {
                            in_rpr += 1;
                        } else if in_rpr > 0 && ns == WORD && tag == "vanish" {
                            let is_off = matches!(
                                a["w:val"].as_str(),
                                Some("0" | "false" | "FALSE" | "off")
                            );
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
                                    | "gridSpan"
                                    | "vMerge"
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

fn embedded_parts(
    embed_path: &str,
    raw: &[u8],
    depth: usize,
    left: &mut usize,
) -> Result<Result<Vec<TextPart>, &'static str>> {
    if depth >= MAX_EMBED_DEPTH || raw.len() > MAX_EMBED_BYTES || raw.len() > *left {
        return Ok(Err("embedded_limit"));
    }
    if raw.starts_with(b"PK\x03\x04") {
        let cap = (raw.len().saturating_mul(8))
            .clamp(65536, MAX_EMBED_BYTES)
            .min(*left);
        let mut scratch = vec![0u8; cap];
        let pkg = match crate::archive::unpack(raw, &mut scratch) {
            Ok(p) => p,
            Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                return Ok(Err("embedded_limit"));
            }
            Err(e) if Error::from_anyhow(&e) == Some(Error::Encrypted) => {
                return Ok(Err("embedded_encrypted"));
            }
            Err(_) => return Ok(Err("unsupported_layer")),
        };
        let used: usize = pkg
            .inventory
            .iter()
            .filter_map(|i| i["bytes"].as_u64())
            .sum::<u64>() as usize;
        if used > *left {
            return Ok(Err("embedded_limit"));
        }
        *left -= used;
        if pkg.files.get("mimetype").copied()
            == Some(b"application/vnd.oasis.opendocument.spreadsheet")
            && pkg.files.contains_key("content.xml")
        {
            return ods::ods_parts(&pkg, embed_path).map(Ok);
        }
        let Ok((fmt, types)) = crate::opc::main_part(&pkg) else {
            return Ok(Err("unsupported_layer"));
        };
        if fmt == "docx" {
            return word_parts(&pkg, embed_path, depth + 1, left).map(Ok);
        }
        if matches!(fmt.as_str(), "xlsx" | "xlsm") {
            let Ok(book) = crate::opc::workbook(
                &pkg,
                &types,
                crate::opc::sst_arena::SstArena::in_memory(MAX_EMBED_BYTES as u64),
                |_, _| Ok(()),
            ) else {
                return Ok(Err("unsupported_layer"));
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
            return Ok(if out.is_empty() {
                Err("unsupported_layer")
            } else {
                Ok(out)
            });
        }
        return Ok(Err("unsupported_layer"));
    }
    let is_structured_plain = raw.starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        || raw.starts_with(b"{\\rtf")
        || raw
            .get(..raw.len().min(1024))
            .is_some_and(|head| head.windows(5).any(|w| w == b"%PDF-"))
        || (embed_path.ends_with(".xml") && raw.contains(&b'<'));
    if !is_structured_plain {
        return Ok(Err("unsupported_layer"));
    }
    *left -= raw.len();
    let mut collected: Vec<TextPart> = vec![];
    let mut collector = |event: Value| -> Result<()> {
        match event["op"].as_str() {
            Some("Part") => {
                let inner = event["locator"]["path"].as_str().unwrap_or("/");
                collected.push(TextPart::new(&format!("{embed_path}#{inner}")));
            }
            Some("Block") => {
                if let Some(part) = collected.last_mut() {
                    if event["data"].get("fragment").is_some() {
                        part.gap = Some("embedded_layer");
                        return Ok(());
                    }
                    for rec in unidock_model::records(&event["data"]) {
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
                        _ => Some("embedded_layer"),
                    };
                }
            }
            _ => {}
        }
        Ok(())
    };
    if plain(raw, Some(&mut collector)).is_ok() && !collected.is_empty() {
        return Ok(Ok(collected));
    }
    Ok(Err("unsupported_layer"))
}

fn word_parts(
    pkg: &Package,
    prefix: &str,
    depth: usize,
    left: &mut usize,
) -> Result<Vec<TextPart>> {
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
            match embedded_parts(&label(path), raw, depth, left)? {
                Ok(nested) => parts.extend(nested),
                Err(reason) => {
                    let mut item = TextPart::new(&label(path));
                    item.gap = Some(reason);
                    parts.push(item);
                }
            }
        } else if path.starts_with("customXml/")
            && path.ends_with(".xml")
            && !path.contains("itemProps")
        {
            parts.extend(xml(raw, &label(path), false)?);
        } else if !path.starts_with("docProps/")
            && !path.starts_with("word/theme/")
            && !path.starts_with("customXml/itemProps")
            && !matches!(
                path.as_str(),
                "word/styles.xml"
                    | "word/stylesWithEffects.xml"
                    | "word/settings.xml"
                    | "word/webSettings.xml"
                    | "word/fontTable.xml"
                    | "word/numbering.xml"
            )
        {
            let mut item = TextPart::new(&label(path));
            item.gap = Some("unsupported_layer");
            parts.push(item);
        }
    }
    Ok(parts)
}

pub fn word(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let mut left = EXPANDED as usize;
    let parts = word_parts(pkg, "", 0, &mut left)?;
    text("docx", json!(pkg.inventory), parts, emit)
}

// Preserve XML structure without dereferencing any relationship target.
pub(crate) fn layer(
    pkg: &Package,
    loc: &Value,
    out: &mut crate::dispatch::Blocks,
) -> Result<Option<&'static str>> {
    let path = loc["path"].as_str().context("member")?;
    if path.eq_ignore_ascii_case("xl/vbaProject.bin") {
        return Ok(Some("macro_present_unexecuted"));
    }
    let supplementary = if path.starts_with("xl/threadedComments/") && path.ends_with(".xml") {
        crate::xlsx::parts::parse_threaded_comments(pkg.get(path)?, path)
    } else if path.starts_with("xl/pivotCache/") && path.ends_with(".xml") {
        crate::xlsx::parts::parse_pivot_cache(pkg.get(path)?, path)
    } else if path.starts_with("xl/charts/") && path.ends_with(".xml") {
        crate::xlsx::parts::parse_chart_labels(pkg.get(path)?, path)
    } else if path.starts_with("xl/externalLinks/") && path.ends_with(".xml") {
        let rels_path = path
            .rsplit_once('/')
            .map(|(dir, file)| format!("{dir}/_rels/{file}.rels"));
        let rels_bytes = rels_path.as_deref().and_then(|p| pkg.get(p).ok());
        crate::xlsx::parts::parse_external_link(pkg.get(path)?, rels_bytes, path)
    } else {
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
        return Ok(None);
    };
    let Ok(records) = supplementary else {
        return Ok(Some("invalid_layer"));
    };
    for (i, mut record) in records.into_iter().enumerate() {
        record["row"] = json!(i + 1);
        record["member"] = loc["member"]["index"].clone();
        record["cells"] = json!({});
        record["strings"] = json!({});
        out.push(record)?;
    }
    Ok(None)
}
