use fasynthes_model::Error;
// Bounded physical PDF object inspection on lopdf 0.48.
// Follows active catalog edges only; a recursion stack distinguishes cycles
// from two legitimate references to the same embedded file.
use super::*;
use lopdf::{Dictionary, Document as Pdf, Object, ObjectId, content::Content};
use std::collections::BTreeSet;

const LIMIT: usize = 16 << 20;
const ATTACHMENT_LIMIT: usize = 1 << 20;
const MAX_OCGS: usize = 4096;
const MAX_ANNOTS: usize = 1024;

fn dict(o: &Object) -> Result<&Dictionary> {
    match o {
        Object::Stream(s) => Ok(&s.dict),
        _ => Ok(o.as_dict()?),
    }
}

fn get<'a>(d: &'a Pdf, m: &'a Dictionary, k: &[u8]) -> Result<&'a Object> {
    Ok(d.dereference(m.get(k)?)?.1)
}

fn inherited<'a>(d: &'a Pdf, mut m: &'a Dictionary, k: &[u8]) -> Result<Option<&'a Object>> {
    for _ in 0..64 {
        if m.has(k) {
            return get(d, m, k).map(Some);
        }
        if !m.has(b"Parent") {
            return Ok(None);
        }
        m = get(d, m, b"Parent")?.as_dict()?;
    }
    bail!("page tree depth")
}

fn numbers(o: &Object) -> Result<Vec<f64>> {
    Ok(o.as_array()?
        .iter()
        .map(Object::as_float_f64)
        .collect::<lopdf::Result<_>>()?)
}

pub(super) fn geometry(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    let page = doc.get_object(id)?.as_dict()?;
    let Some(media_obj) = inherited(doc, page, b"MediaBox")? else {
        return Ok(None);
    };
    let media = numbers(media_obj)?;
    let crop = inherited(doc, page, b"CropBox")?
        .map(numbers)
        .transpose()?
        .unwrap_or_else(|| media.clone());
    let rotate = inherited(doc, page, b"Rotate")?
        .map(Object::as_i64)
        .transpose()?
        .unwrap_or(0);
    let unit = inherited(doc, page, b"UserUnit")?
        .map(Object::as_float_f64)
        .transpose()?
        .unwrap_or(1.);
    Ok(Some(json!({
        "media": media,
        "crop": crop,
        "rotate": rotate,
        "unit": unit,
    })))
}

struct Walk<'a> {
    d: &'a Pdf,
    stack: Vec<ObjectId>,
    left: usize,
    bytes: usize,
    files: Vec<Value>,
    gaps: Vec<String>,
    flags: Vec<String>,
}

impl Walk<'_> {
    fn visit(&mut self, raw: &Object, path: String, depth: usize) -> Result<()> {
        ensure!(
            depth <= 64 && self.left > 0 && path.len() <= 2048,
            Error::Limit
        );
        self.left -= 1;
        let (id, obj) = self.d.dereference(raw)?;
        if let Some(i) = id {
            if self.stack.contains(&i) {
                self.gaps.push(format!("cycle:{path}"));
                return Ok(());
            }
            self.stack.push(i);
        }
        if let Object::Array(items) = obj {
            for (i, v) in items.iter().enumerate() {
                self.visit(v, format!("{path}[{i}]"), depth + 1)?;
            }
        } else if let Ok(m) = dict(obj) {
            if m.has(b"EF") {
                let ef = get(self.d, m, b"EF")?.as_dict()?;
                if ef.is_empty() {
                    self.gaps.push(format!("missing EF:{path}"));
                }
                for (key, r) in ef.iter() {
                    let (stream, s) = self.d.dereference(r)?;
                    let body = s
                        .as_stream()?
                        .get_plain_content_with_limit(ATTACHMENT_LIMIT)?;
                    self.bytes += body.len();
                    ensure!(self.bytes <= LIMIT && self.files.len() < 256, Error::Limit);
                    let name = m.get(b"UF").or_else(|_| m.get(b"F"))?.as_str()?;
                    self.files.push(json!({
                        "path": path,
                        "spec": id,
                        "stream": stream,
                        "key_hex": hex::encode(key),
                        "name_hex": hex::encode(name),
                        "sha": hash(&body),
                        "bytes": body.len(),
                        "gap": body.starts_with(b"PK").then_some("requires_expansion"),
                    }));
                }
            } else if path.contains("/AF[")
                && (path.ends_with(']') || m.has(b"AFRelationship"))
                && !m.has(b"Kids")
            {
                self.gaps.push(format!("unresolved:{path}"));
            }
            for (k, v) in m.iter() {
                if matches!(
                    k.as_slice(),
                    b"Parent" | b"P" | b"Pg" | b"Prev" | b"EF" | b"Length"
                ) {
                    continue;
                }
                let name = String::from_utf8_lossy(k);
                if matches!(
                    k.as_slice(),
                    b"JS"
                        | b"JavaScript"
                        | b"AcroForm"
                        | b"3DD"
                        | b"SigFlags"
                        | b"OpenAction"
                        | b"AA"
                ) {
                    self.flags.push(format!("{path}/{name}"));
                }
                if k == b"AF" && self.d.dereference(v)?.1.as_array().is_err() {
                    self.gaps.push(format!("bad AF:{path}"));
                }
                if k == b"Names"
                    && path.contains("/EmbeddedFiles")
                    && self.d.dereference(v)?.1.as_array()?.len() % 2 != 0
                {
                    self.gaps.push(format!("odd names:{path}"));
                }
                if matches!(
                    v,
                    Object::Reference(_)
                        | Object::Dictionary(_)
                        | Object::Stream(_)
                        | Object::Array(_)
                ) {
                    self.visit(v, format!("{path}/{name}"), depth + 1)?;
                }
            }
        }
        if id.is_some() {
            self.stack.pop();
        }
        Ok(())
    }
}

fn collect_refs(doc: &Pdf, raw: &Object, limit: usize) -> Result<Vec<ObjectId>> {
    let mut out = vec![];
    match raw {
        Object::Reference(id) => {
            if let Ok(Object::Array(items)) = doc.get_object(*id) {
                ensure!(items.len() <= limit, Error::Limit);
                for item in items {
                    if let Ok(r) = item.as_reference() {
                        out.push(r);
                    }
                }
            } else {
                out.push(*id);
            }
        }
        Object::Array(items) => {
            ensure!(items.len() <= limit, Error::Limit);
            for item in items {
                if let Ok(r) = item.as_reference() {
                    out.push(r);
                }
            }
        }
        _ => {}
    }
    Ok(out)
}

#[derive(Default)]
pub(super) struct OcConfig {
    pub total: usize,
    pub base_off: bool,
    pub on_set: BTreeSet<ObjectId>,
    pub off_set: BTreeSet<ObjectId>,
}

impl OcConfig {
    pub(super) fn is_ocg_hidden(&self, id: ObjectId) -> bool {
        self.off_set.contains(&id) || (self.base_off && !self.on_set.contains(&id))
    }

    pub(super) fn hidden_count(&self) -> usize {
        self.off_set.len().min(self.total)
    }
}

pub(super) fn oc_config(doc: &Pdf) -> Result<OcConfig> {
    let Ok(catalog) = doc.catalog() else {
        return Ok(OcConfig::default());
    };
    if !catalog.has(b"OCProperties") {
        return Ok(OcConfig::default());
    }
    let props = get(doc, catalog, b"OCProperties")?.as_dict()?;
    let all_ocgs: BTreeSet<ObjectId> = match props.get(b"OCGs") {
        Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
        Err(_) => BTreeSet::new(),
    };
    let mut cfg = OcConfig {
        total: all_ocgs.len(),
        ..OcConfig::default()
    };
    if let Ok(default_cfg_obj) = props.get(b"D") {
        let default_cfg = doc.dereference(default_cfg_obj)?.1.as_dict()?;
        let base_state = default_cfg
            .get(b"BaseState")
            .and_then(Object::as_name)
            .unwrap_or(b"ON");
        cfg.base_off = base_state == b"OFF";
        cfg.on_set = match default_cfg.get(b"ON") {
            Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
            Err(_) => BTreeSet::new(),
        };
        cfg.off_set = match default_cfg.get(b"OFF") {
            Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
            Err(_) => BTreeSet::new(),
        };
        if cfg.base_off {
            for id in &all_ocgs {
                if !cfg.on_set.contains(id) {
                    cfg.off_set.insert(*id);
                }
            }
            // Account for exact hidden count without double subtracting.
            cfg.total = all_ocgs.len();
        }
    }
    Ok(cfg)
}

fn is_oc_hidden(doc: &Pdf, raw: &Object, cfg: &OcConfig, gaps: &mut Vec<String>) -> Result<bool> {
    if cfg.total == 0
        && cfg.off_set.is_empty()
        && !cfg.base_off
        && !matches!(raw, Object::Dictionary(_) | Object::Reference(_))
    {
        return Ok(false);
    }
    let (opt_id, obj) = doc.dereference(raw)?;
    if let Ok(m) = obj.as_dict()
        && m.get(b"Type").and_then(Object::as_name).ok() == Some(b"OCMD")
    {
        if m.has(b"VE") {
            let marker = "ocmd_visibility_expression";
            if !gaps.iter().any(|g| g == marker) {
                gaps.push(marker.into());
            }
            return Ok(false);
        }
        let ocgs = match m.get(b"OCGs") {
            Ok(list) => collect_refs(doc, list, MAX_OCGS)?,
            Err(_) => return Ok(false),
        };
        if ocgs.is_empty() {
            return Ok(false);
        }
        let policy = m.get(b"P").and_then(Object::as_name).unwrap_or(b"AnyOn");
        return Ok(match policy {
            b"AllOn" => ocgs.iter().any(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOn" => ocgs.iter().all(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOff" => ocgs.iter().all(|id| !cfg.is_ocg_hidden(*id)),
            b"AllOff" => ocgs.iter().any(|id| !cfg.is_ocg_hidden(*id)),
            _ => false,
        });
    }
    Ok(opt_id.is_some_and(|id| cfg.is_ocg_hidden(id)))
}

pub(super) fn inventory(doc: &Pdf) -> Result<Value> {
    let mut walk = Walk {
        d: doc,
        stack: vec![],
        left: 100_000,
        bytes: 0,
        files: vec![],
        gaps: vec![],
        flags: vec![],
    };
    if walk
        .visit(doc.trailer.get(b"Root")?, "Catalog".into(), 0)
        .is_err()
    {
        walk.gaps.push("incomplete_branch".into());
    }
    let mut out = json!({
        "files": walk.files,
        "flags": walk.flags,
        "gaps": walk.gaps,
    });
    match oc_config(doc) {
        Ok(cfg) => {
            if cfg.total > 0 {
                out["ocg"] = json!({
                    "total": cfg.total,
                    "hidden": cfg.hidden_count(),
                    "base_state": if cfg.base_off { "OFF" } else { "ON" },
                });
            }
        }
        Err(_) => {
            out["gaps"]
                .as_array_mut()
                .unwrap()
                .push(json!("oc_properties_invalid"));
        }
    }
    Ok(out)
}

#[derive(Default)]
struct OpCounts {
    total: usize,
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
                    if let Some(oc_obj) = target
                        && is_oc_hidden(d, oc_obj, oc, &mut counts.gaps)?
                    {
                        entered_hidden = true;
                        cur_hidden += 1;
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
                        let data = stream.get_plain_content_with_limit(LIMIT)?;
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

pub(super) fn operator_summary(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    if doc.get_page_contents(id).is_empty() {
        return Ok(None);
    }
    let page = doc.get_object(id)?.as_dict()?;
    let data = doc.get_page_content_with_limit(id, LIMIT)?;
    let res = inherited(doc, page, b"Resources")?
        .map(|o| o.as_dict())
        .transpose()?;
    let oc = oc_config(doc).unwrap_or_default();
    let mut counts = OpCounts::default();
    scan_ops(doc, res, &data, 0, &oc, 0, &mut counts)?;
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

pub(super) fn annotations(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    let page = doc.get_object(id)?.as_dict()?;
    if !page.has(b"Annots") {
        return Ok(None);
    }
    let list = get(doc, page, b"Annots")?.as_array()?;
    ensure!(list.len() <= MAX_ANNOTS, Error::Limit);
    let oc = oc_config(doc).unwrap_or_default();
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
            Ok(oc_ref) => is_oc_hidden(doc, oc_ref, &oc, &mut gaps)?,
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
