use super::*;
use lopdf::{Dictionary, Document as Pdf, Object, ObjectId};
use std::collections::BTreeSet;

pub(super) const LIMIT: usize = 16 << 20;
pub(super) const ATTACHMENT_LIMIT: usize = 1 << 20;
pub(super) const MAX_OCGS: usize = 4096;
pub(super) const MAX_ANNOTS: usize = 1024;

mod catalog;
mod geometry;
mod oc;
mod ops;

pub(super) use catalog::inventory;
pub(super) use geometry::geometry;
pub(super) use oc::{OcConfig, oc_config};
#[cfg(test)]
pub(super) use ops::{annotations, operator_summary};
pub(super) use ops::{annotations_with_oc, operator_summary_with_budget};

pub(super) fn dict(o: &Object) -> Result<&Dictionary> {
    match o {
        Object::Stream(s) => Ok(&s.dict),
        _ => Ok(o.as_dict()?),
    }
}

pub(super) fn get<'a>(d: &'a Pdf, m: &'a Dictionary, k: &[u8]) -> Result<&'a Object> {
    Ok(d.dereference(m.get(k)?)?.1)
}

pub(super) fn inherited<'a>(
    d: &'a Pdf,
    mut m: &'a Dictionary,
    k: &[u8],
) -> Result<Option<&'a Object>> {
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

pub(super) fn collect_refs(doc: &Pdf, raw: &Object, limit: usize) -> Result<Vec<ObjectId>> {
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
