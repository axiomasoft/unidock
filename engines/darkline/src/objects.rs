//! Follow current catalog edges only. The recursion stack, unlike a global visited set,
//! distinguishes a cycle from two associations to the same file.
use super::*;
use base64::{Engine, engine::general_purpose::STANDARD};
use lopdf::{Dictionary, Document as Pdf, Object, ObjectId, content::Content};

const LIMIT: usize = 16 << 20;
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
    Err("page tree depth".into())
}
fn numbers(o: &Object) -> Result<Vec<f64>> {
    Ok(o.as_array()?
        .iter()
        .map(Object::as_float_f64)
        .collect::<lopdf::Result<_>>()?)
}
pub fn geometry(d: &Pdf, id: ObjectId) -> Result<Value> {
    let p = d.get_object(id)?.as_dict()?;
    let attr = |k: &[u8]| inherited(d, p, k);
    let media = numbers(attr(b"MediaBox")?.ok_or("media")?)?;
    let crop = attr(b"CropBox")?
        .map(numbers)
        .transpose()?
        .unwrap_or_else(|| media.clone());
    let rotate = attr(b"Rotate")?
        .map(Object::as_i64)
        .transpose()?
        .unwrap_or(0);
    let unit = attr(b"UserUnit")?
        .map(Object::as_float_f64)
        .transpose()?
        .unwrap_or(1.);
    Ok(json!({"object":id,"media":media,"crop":crop,"rotate":rotate,"unit":unit}))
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
        if depth > 64 || self.left == 0 || path.len() > 2048 {
            return Err("inventory limit".into());
        }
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
                    self.gaps.push(format!("missing EF:{path}"))
                }
                for (key, r) in ef.iter() {
                    let (stream, s) = self.d.dereference(r)?;
                    let body = s.as_stream()?.get_plain_content_with_limit(1 << 20)?;
                    self.bytes += body.len();
                    if self.bytes > LIMIT || self.files.len() >= 256 {
                        return Err("attachment limit".into());
                    }
                    let name = m.get(b"UF").or_else(|_| m.get(b"F"))?.as_str()?;
                    self.files.push(json!({"path":path,"spec":id,"stream":stream,"key":STANDARD.encode(key),
                        "name":STANDARD.encode(name),"sha":sha(&body),"bytes":body.len(),"base64":STANDARD.encode(&body),
                        "gap":body.starts_with(b"PK").then_some("requires_expansion")}));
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
                    self.flags.push(format!("{path}/{name}"))
                }
                if k == b"AF" && self.d.dereference(v)?.1.as_array().is_err() {
                    self.gaps.push(format!("bad AF:{path}"))
                }
                if k == b"Names"
                    && path.contains("/EmbeddedFiles")
                    && self.d.dereference(v)?.1.as_array()?.len() % 2 != 0
                {
                    self.gaps.push(format!("odd names:{path}"))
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
pub fn inventory(d: &Pdf) -> Result<Value> {
    let mut walk = Walk {
        d,
        stack: vec![],
        left: 100000,
        bytes: 0,
        files: vec![],
        gaps: vec![],
        flags: vec![],
    };
    if walk
        .visit(d.trailer.get(b"Root")?, "Catalog".into(), 0)
        .is_err()
    {
        walk.gaps.push("incomplete_branch".into())
    }
    let pages = get(d, d.catalog()?, b"Pages")?.as_dict()?;
    let count = get(d, pages, b"Count")?.as_i64()?;
    let physical = d.get_pages();
    let mut seen = std::collections::BTreeSet::new();
    if physical.len() != count as usize || !physical.values().all(|i| seen.insert(*i)) {
        walk.gaps.push("page_tree".into())
    }
    Ok(
        json!({"declared":count,"objects":physical.values().collect::<Vec<_>>(),"files":walk.files,"flags":walk.flags,"gaps":walk.gaps}),
    )
}

// Preserve original cm and Form transitions in operand order (outermost first).
pub fn operators(d: &Pdf, id: ObjectId) -> Result<Value> {
    let page = d.get_object(id)?.as_dict()?;
    let mut out = vec![];
    let data = d.get_page_content_with_limit(id, LIMIT)?;
    let res = inherited(d, page, b"Resources")?
        .map(Object::as_dict)
        .transpose()?;
    scan(d, res, &data, vec![], 0, &mut out)?;
    Ok(json!(out))
}
fn scan(
    d: &Pdf,
    res: Option<&Dictionary>,
    bytes: &[u8],
    mut path: Vec<Value>,
    depth: usize,
    out: &mut Vec<Value>,
) -> Result<()> {
    if depth > 16 {
        return Err("Form cycle".into());
    }
    let mut stack = vec![];
    let mut tr = 0;
    let mut tm = vec![];
    for (index, op) in Content::decode(bytes)?.operations.into_iter().enumerate() {
        if out.len() > 60000 || path.len() > 60 {
            return Err("operator limit".into());
        }
        let args = op.operands;
        let nums = || numbers(&Object::Array(args.clone()));
        match op.operator.as_str() {
            "q" => stack.push((path.len(), tr)),
            "Q" => {
                let (n, t) = stack.pop().ok_or("unbalanced Q")?;
                path.truncate(n);
                tr = t;
            }
            "cm" => path.push(json!({"op":"cm","matrix":nums()?,"index":index})),
            "Tr" => tr = args.first().ok_or("Tr")?.as_i64()?,
            "BT" => tm = vec![],
            "Tm" | "Td" | "TD" | "T*" => {
                if op.operator == "Tm" {
                    tm.clear()
                }
                tm.push(json!([op.operator, nums()?]));
            }
            "Tj" | "TJ" | "'" | "\"" => out
                .push(json!({"index":index,"op":op.operator,"tr":tr,"path":path,"text_state":tm})),
            "Do" => {
                let x = get(d, res.ok_or("resources")?, b"XObject")?.as_dict()?;
                let (oid, obj) = d.dereference(x.get(args.first().ok_or("Do")?.as_name()?)?)?;
                let s = obj.as_stream()?;
                let m = &s.dict;
                match m.get(b"Subtype")?.as_name()? {
                    b"Form" => {
                        let mut nested = path.clone();
                        let mat = if m.has(b"Matrix") {
                            numbers(get(d, m, b"Matrix")?)?
                        } else {
                            vec![1., 0., 0., 1., 0., 0.]
                        };
                        nested.push(json!({"op":"Form","object":oid,"index":index,"matrix":mat,"clip":numbers(get(d,m,b"BBox")?)?}));
                        let r = if m.has(b"Resources") {
                            Some(get(d, m, b"Resources")?.as_dict()?)
                        } else {
                            res
                        };
                        scan(
                            d,
                            r,
                            &s.get_plain_content_with_limit(LIMIT)?,
                            nested,
                            depth + 1,
                            out,
                        )?;
                    }
                    b"Image" => {
                        out.push(json!({"index":index,"op":"Image","object":oid,"path":path}))
                    }
                    _ => return Err("unknown XObject".into()),
                }
            }
            "W" | "W*" | "m" | "l" | "c" | "v" | "y" | "re" | "S" | "s" | "f" | "f*" | "B"
            | "B*" | "h" => {
                out.push(json!({"index":index,"op":op.operator,"args":nums()?,"path":path}))
            }
            _ => (),
        }
    }
    if !stack.is_empty() {
        return Err("unbalanced q".into());
    }
    Ok(())
}
