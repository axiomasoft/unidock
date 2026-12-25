use super::*;
use lopdf::content::Content;
use oc::{OcConfig, is_oc_hidden};
use std::collections::BTreeMap;

#[derive(Default)]
struct OpCounts {
    total: usize,
    inflated: usize,
    budget: usize,
    text: usize,
    invisible_text: usize,
    images: usize,
    forms: usize,
    vectors: usize,
    clips: usize,
    hidden_oc_ops: usize,
    hidden_oc_text_ops: usize,
    gaps: Vec<String>,
}

fn push_gap(gaps: &mut Vec<String>, marker: &str) {
    if !gaps.iter().any(|g| g == marker) {
        gaps.push(marker.into());
    }
}

fn scan_ops(
    d: &Pdf,
    res: Option<&Dictionary>,
    bytes: &[u8],
    depth: usize,
    oc: &OcConfig,
    hidden_depth: usize,
    counts: &mut OpCounts,
) -> Result<()> {
    ensure!(depth <= 16, Error::Limit);
    let mut stack: Vec<i64> = vec![];
    let mut oc_stack: Vec<bool> = vec![];
    let mut cur_hidden = hidden_depth;
    let mut tr: i64 = 0;
    for op in Content::decode(bytes)?.operations {
        counts.total += 1;
        ensure!(counts.total <= 60_000, Error::Limit);
        match op.operator.as_str() {
            "q" => stack.push(tr),
            "Q" => {
                tr = stack.pop().ok_or_else(|| anyhow::anyhow!("unbalanced Q"))?;
            }
            "BMC" => oc_stack.push(false),
            "BDC" => {
                let mut entered_hidden = false;
                if op.operands.first().and_then(|o| o.as_name().ok()) == Some(b"OC")
                    && let Some(prop) = op.operands.get(1)
                {
                    let target = match prop {
                        Object::Name(name) => res
                            .and_then(|r| get(d, r, b"Properties").ok())
                            .and_then(|p| p.as_dict().ok())
                            .and_then(|dict| dict.get(name).ok()),
                        Object::Dictionary(_) | Object::Reference(_) => Some(prop),
                        _ => None,
                    };
                    if let Some(oc_obj) = target {
                        if is_oc_hidden(d, oc_obj, oc, &mut counts.gaps)? {
                            entered_hidden = true;
                            cur_hidden += 1;
                        }
                    } else if matches!(prop, Object::Name(_)) {
                        push_gap(&mut counts.gaps, "oc_property_unresolved");
                    }
                }
                oc_stack.push(entered_hidden);
            }
            "EMC" => {
                if oc_stack.pop() == Some(true) {
                    cur_hidden = cur_hidden.saturating_sub(1);
                }
            }
            "Tr" => {
                tr = op
                    .operands
                    .first()
                    .ok_or_else(|| anyhow::anyhow!("Tr"))?
                    .as_i64()?;
            }
            "Tj" | "TJ" | "'" | "\"" => {
                if cur_hidden > 0 {
                    counts.hidden_oc_ops += 1;
                    counts.hidden_oc_text_ops += 1;
                } else {
                    counts.text += 1;
                    if tr == 3 {
                        counts.invisible_text += 1;
                    }
                }
            }
            "Do" => {
                let x = get(
                    d,
                    res.ok_or_else(|| anyhow::anyhow!("resources"))?,
                    b"XObject",
                )?
                .as_dict()?;
                let name = op
                    .operands
                    .first()
                    .ok_or_else(|| anyhow::anyhow!("Do"))?
                    .as_name()?;
                let (_, obj) = d.dereference(x.get(name)?)?;
                let stream = obj.as_stream()?;
                let m = &stream.dict;
                let oc_is_hidden = match m.get(b"OC") {
                    Ok(oc_ref) => is_oc_hidden(d, oc_ref, oc, &mut counts.gaps)?,
                    Err(_) => false,
                };
                let xobj_hidden = cur_hidden > 0 || oc_is_hidden;
                match m.get(b"Subtype")?.as_name()? {
                    b"Form" => {
                        if xobj_hidden {
                            counts.hidden_oc_ops += 1;
                        } else {
                            counts.forms += 1;
                        }
                        let nested_res = if m.has(b"Resources") {
                            Some(get(d, m, b"Resources")?.as_dict()?)
                        } else {
                            res
                        };
                        let left = counts.budget.saturating_sub(counts.inflated);
                        ensure!(left > 0, Error::Limit);
                        let data = stream
                            .get_plain_content_with_limit(left)
                            .map_err(|_| anyhow::anyhow!(Error::Limit))?;
                        counts.inflated += data.len();
                        ensure!(counts.inflated <= counts.budget, Error::Limit);
                        let next_hidden = if xobj_hidden { cur_hidden.max(1) } else { 0 };
                        scan_ops(d, nested_res, &data, depth + 1, oc, next_hidden, counts)?;
                    }
                    b"Image" => {
                        if xobj_hidden {
                            counts.hidden_oc_ops += 1;
                        } else {
                            counts.images += 1;
                        }
                    }
                    _ => bail!("unknown XObject"),
                }
            }
            "W" | "W*" => counts.clips += 1,
            "m" | "l" | "c" | "v" | "y" | "re" | "S" | "s" | "f" | "f*" | "B" | "B*" | "h" => {
                if cur_hidden > 0 {
                    counts.hidden_oc_ops += 1;
                } else {
                    counts.vectors += 1;
                }
            }
            _ => (),
        }
    }
    ensure!(stack.is_empty(), "unbalanced q");
    Ok(())
}

pub(crate) fn operator_summary_with_budget(
    doc: &Pdf,
    id: ObjectId,
    oc: &OcConfig,
    doc_budget: &mut usize,
) -> Result<Option<Value>> {
    if doc.get_page_contents(id).is_empty() {
        return Ok(None);
    }
    ensure!(*doc_budget > 0, Error::Limit);
    let page_budget = LIMIT.min(*doc_budget);
    let page = doc.get_object(id)?.as_dict()?;
    let data = doc
        .get_page_content_with_limit(id, page_budget)
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    let res = inherited(doc, page, b"Resources")?
        .map(|o| o.as_dict())
        .transpose()?;
    let mut counts = OpCounts {
        inflated: data.len(),
        budget: page_budget,
        ..OpCounts::default()
    };
    scan_ops(doc, res, &data, 0, oc, 0, &mut counts)?;
    *doc_budget = doc_budget.saturating_sub(counts.inflated);
    let mut summary = json!({
        "text_ops": counts.text,
        "invisible_text_ops": counts.invisible_text,
        "image_ops": counts.images,
        "form_ops": counts.forms,
        "vector_ops": counts.vectors,
        "clip_ops": counts.clips,
        "hidden_oc_ops": counts.hidden_oc_ops,
        "hidden_oc_text_ops": counts.hidden_oc_text_ops,
        "vector_only": counts.images == 0 && counts.vectors >= 8,
    });
    if !counts.gaps.is_empty() {
        summary["gaps"] = json!(counts.gaps);
    }
    Ok(Some(summary))
}

#[cfg(test)]
pub(crate) fn operator_summary(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    let oc = oc::oc_config(doc).unwrap_or_default();
    let mut budget = LIMIT;
    operator_summary_with_budget(doc, id, &oc, &mut budget)
}

pub(crate) fn annotations_with_oc(doc: &Pdf, id: ObjectId, oc: &OcConfig) -> Result<Option<Value>> {
    let page = doc.get_object(id)?.as_dict()?;
    if !page.has(b"Annots") {
        return Ok(None);
    }
    let list = get(doc, page, b"Annots")?.as_array()?;
    ensure!(list.len() <= MAX_ANNOTS, Error::Limit);
    let mut total = 0usize;
    let mut visible = 0usize;
    let mut hidden = 0usize;
    let mut with_text = 0usize;
    let mut with_appearance = 0usize;
    let mut file_attachments = 0usize;
    let mut subtypes = BTreeMap::<String, usize>::new();
    let mut gaps = Vec::<String>::new();
    for item in list {
        let (_, obj) = doc.dereference(item)?;
        let m = obj.as_dict()?;
        total += 1;
        let subtype = m
            .get(b"Subtype")
            .and_then(Object::as_name)
            .map(|n| String::from_utf8_lossy(n).into_owned())
            .unwrap_or_else(|_| "Unknown".into());
        *subtypes.entry(subtype.clone()).or_default() += 1;
        let flags = m.get(b"F").and_then(Object::as_i64).unwrap_or(0);
        let oc_hidden = match m.get(b"OC") {
            Ok(oc_ref) => is_oc_hidden(doc, oc_ref, oc, &mut gaps)?,
            Err(_) => false,
        };
        if (flags & (0x02 | 0x20)) != 0 || oc_hidden {
            hidden += 1;
        } else {
            visible += 1;
        }
        if let Ok(contents) = m.get(b"Contents")
            && let Ok(bytes) = doc.dereference(contents)?.1.as_str()
            && !bytes.is_empty()
        {
            with_text += 1;
        }
        if m.has(b"AP") {
            with_appearance += 1;
        }
        if subtype == "FileAttachment" && m.has(b"FS") {
            file_attachments += 1;
        }
    }
    let mut out = json!({
        "total": total,
        "visible": visible,
        "hidden": hidden,
        "with_text": with_text,
        "with_appearance": with_appearance,
        "file_attachments": file_attachments,
        "subtypes": subtypes,
    });
    if !gaps.is_empty() {
        out["gaps"] = json!(gaps);
    }
    Ok(Some(out))
}

#[cfg(test)]
pub(crate) fn annotations(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    let oc = oc::oc_config(doc).unwrap_or_default();
    annotations_with_oc(doc, id, &oc)
}
