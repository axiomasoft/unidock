use fasynthes_model::Error;
// Bounded physical PDF object inspection on lopdf 0.48.
// Follows active catalog edges only; a recursion stack distinguishes cycles
// from two legitimate references to the same embedded file.
use super::*;
use lopdf::{Dictionary, Document as Pdf, Object, ObjectId, content::Content};

const LIMIT: usize = 16 << 20;
const ATTACHMENT_LIMIT: usize = 1 << 20;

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
    Ok(json!({
        "files": walk.files,
        "flags": walk.flags,
        "gaps": walk.gaps,
    }))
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
}

fn scan_ops(
    d: &Pdf,
    res: Option<&Dictionary>,
    bytes: &[u8],
    depth: usize,
    counts: &mut OpCounts,
) -> Result<()> {
    ensure!(depth <= 16, Error::Limit);
    let mut stack: Vec<i64> = vec![];
    let mut tr: i64 = 0;
    for op in Content::decode(bytes)?.operations {
        counts.total += 1;
        ensure!(counts.total <= 60_000, Error::Limit);
        match op.operator.as_str() {
            "q" => stack.push(tr),
            "Q" => {
                tr = stack.pop().ok_or_else(|| anyhow::anyhow!("unbalanced Q"))?;
            }
            "Tr" => {
                tr = op
                    .operands
                    .first()
                    .ok_or_else(|| anyhow::anyhow!("Tr"))?
                    .as_i64()?;
            }
            "Tj" | "TJ" | "'" | "\"" => {
                counts.text += 1;
                if tr == 3 {
                    counts.invisible_text += 1;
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
                match m.get(b"Subtype")?.as_name()? {
                    b"Form" => {
                        counts.forms += 1;
                        let nested_res = if m.has(b"Resources") {
                            Some(get(d, m, b"Resources")?.as_dict()?)
                        } else {
                            res
                        };
                        let data = stream.get_plain_content_with_limit(LIMIT)?;
                        scan_ops(d, nested_res, &data, depth + 1, counts)?;
                    }
                    b"Image" => counts.images += 1,
                    _ => bail!("unknown XObject"),
                }
            }
            "W" | "W*" => counts.clips += 1,
            "m" | "l" | "c" | "v" | "y" | "re" | "S" | "s" | "f" | "f*" | "B" | "B*" | "h" => {
                counts.vectors += 1;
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
    let mut counts = OpCounts::default();
    scan_ops(doc, res, &data, 0, &mut counts)?;
    Ok(Some(json!({
        "text_ops": counts.text,
        "invisible_text_ops": counts.invisible_text,
        "image_ops": counts.images,
        "form_ops": counts.forms,
        "vector_ops": counts.vectors,
        "clip_ops": counts.clips,
        "vector_only": counts.images == 0 && counts.vectors >= 8,
    })))
}
