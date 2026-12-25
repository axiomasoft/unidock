use super::*;
pub(super) use hayro_syntax::{
    Filter, Pdf,
    content::UntypedIter,
    object::{
        Array, Dict, MaybeRef, Name, ObjRef, Object, ObjectIdentifier, Rect, Stream,
        String as PdfString,
    },
    xref::XRef,
};
use std::collections::BTreeSet;

pub(super) const LIMIT: usize = 16 << 20;
pub(super) const ATTACHMENT_LIMIT: usize = 16 << 20;
pub(super) const MAX_ATTACHMENTS: usize = 256;
pub(super) const MAX_OCGS: usize = 4096;
pub(super) const MAX_ANNOTS: usize = 1024;
pub(super) const MAX_PAGE_TREE_DEPTH: usize = 64;

pub(super) type ObjId = (i32, i32);

pub(super) struct CosDoc<'a> {
    pub raw: &'a [u8],
    pub pdf: Pdf,
}

impl<'a> CosDoc<'a> {
    pub(super) fn xref(&self) -> &XRef {
        self.pdf.xref()
    }

    pub(super) fn catalog(&self) -> Option<Dict<'_>> {
        self.xref().get::<Dict<'_>>(self.xref().root_id())
    }
}

pub(super) mod attachments;
pub(super) mod catalog;
pub(super) mod dos;
pub(super) mod geometry;
pub(super) mod gstate;
pub(super) mod oc;
pub(super) mod ops;
pub(super) mod shx;
pub(super) mod sig;

pub(super) use catalog::inventory;
pub(super) use geometry::geometry;
pub(super) use oc::{OcConfig, oc_config};
#[cfg(test)]
pub(super) use ops::{annotations, operator_summary};
pub(super) use ops::{annotations_with_oc, operator_summary_with_budget};

pub(super) fn id_of(oid: ObjectIdentifier) -> ObjId {
    (oid.obj_number, oid.gen_number)
}

pub(super) fn to_oid(id: ObjId) -> ObjectIdentifier {
    ObjectIdentifier::new(id.0, id.1)
}

pub(super) fn obj_ref_id(r: ObjRef) -> ObjId {
    (r.obj_number, r.gen_number)
}

pub(super) fn resolve_maybe<'a>(
    xref: &'a XRef,
    raw: &MaybeRef<Object<'a>>,
) -> Option<(Option<ObjId>, Object<'a>)> {
    match raw {
        MaybeRef::Ref(r) => {
            let oid = ObjectIdentifier::from(*r);
            let obj = xref.get::<Object<'a>>(oid)?;
            Some((Some(id_of(oid)), obj))
        }
        MaybeRef::NotRef(obj) => {
            let oid = match obj {
                Object::Dict(d) => d.obj_id().map(id_of),
                Object::Stream(s) => s.dict().obj_id().map(id_of),
                _ => None,
            };
            Some((oid, obj.clone()))
        }
    }
}

pub(super) fn resolve_entry<'a>(
    xref: &'a XRef,
    dict: &Dict<'a>,
    key: &[u8],
) -> Option<(Option<ObjId>, Object<'a>)> {
    let raw = dict.get_raw::<Object<'a>>(key)?;
    resolve_maybe(xref, &raw)
}

pub(super) fn get_dict<'a>(d: &Dict<'a>, key: &[u8]) -> Option<Dict<'a>> {
    d.get::<Dict<'a>>(key)
}

pub(super) fn get_inherited<'a>(
    xref: &'a XRef,
    start: &Dict<'a>,
    key: &[u8],
) -> Result<Option<(Option<ObjId>, Object<'a>)>> {
    let mut current = start.clone();
    for _ in 0..MAX_PAGE_TREE_DEPTH {
        if let Some(found) = resolve_entry(xref, &current, key) {
            return Ok(Some(found));
        }
        let Some(parent_ref) = current.get_ref(b"Parent") else {
            return Ok(None);
        };
        let Some(parent) = xref.get::<Dict<'a>>(ObjectIdentifier::from(parent_ref)) else {
            return Ok(None);
        };
        current = parent;
    }
    bail!(Error::Limit)
}

pub(super) fn collect_refs(
    xref: &XRef,
    raw: MaybeRef<Object<'_>>,
    limit: usize,
) -> Result<Vec<ObjId>> {
    let mut out = vec![];
    match raw {
        MaybeRef::Ref(r) => {
            let oid = ObjectIdentifier::from(r);
            if let Some(Object::Array(items)) = xref.get::<Object<'_>>(oid) {
                for item in items.raw_iter() {
                    ensure!(out.len() < limit, Error::Limit);
                    if let Some(elem_ref) = item.as_obj_ref() {
                        out.push(obj_ref_id(elem_ref));
                    }
                }
            } else {
                out.push(obj_ref_id(r));
            }
        }
        MaybeRef::NotRef(Object::Array(items)) => {
            for item in items.raw_iter() {
                ensure!(out.len() < limit, Error::Limit);
                if let Some(elem_ref) = item.as_obj_ref() {
                    out.push(obj_ref_id(elem_ref));
                }
            }
        }
        _ => {}
    }
    Ok(out)
}

pub(super) fn push_gap(gaps: &mut Vec<String>, marker: &str) {
    if !gaps.iter().any(|g| g == marker) {
        gaps.push(marker.into());
    }
}

pub(super) fn dict_of_obj<'a>(obj: &'a Object<'a>) -> Option<&'a Dict<'a>> {
    match obj {
        Object::Dict(d) => Some(d),
        Object::Stream(s) => Some(s.dict()),
        _ => None,
    }
}

pub(super) fn pdf_string_to_lossy(s: &PdfString<'_>) -> String {
    let bytes = s.as_bytes();
    if bytes.starts_with(&[0xFE, 0xFF]) {
        let u16s: Vec<u16> = bytes[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&u16s);
    }
    if bytes.starts_with(&[0xFF, 0xFE]) {
        let u16s: Vec<u16> = bytes[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_le_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&u16s);
    }
    String::from_utf8_lossy(bytes).into_owned()
}
