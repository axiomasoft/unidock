use super::*;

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

pub(crate) fn inventory(doc: &Pdf) -> Result<Value> {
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
    match oc::oc_config(doc) {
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
