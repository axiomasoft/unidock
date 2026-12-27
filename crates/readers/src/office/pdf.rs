// Pure-Rust structural PDF Gatekeeper on lazy hayro-syntax COS parsing.
use super::*;
use hayro_syntax::{
    Filter, LoadPdfError, Pdf,
    object::{Array, Dict, Name, Object, ObjectIdentifier, Stream},
    xref::XRef,
};
use std::collections::BTreeSet;
use unidock_model::Error;

#[path = "pdf_obj/mod.rs"]
mod objects;

const DOC_OPS_BUDGET: usize = 256 << 20;
const MAX_PDF_PAGES: usize = 100_000;
const MAX_PDF_KIDS_PER_NODE: usize = 100_000;
const MAX_PDF_TREE_NODES: usize = 131_072;
const MAX_PDF_METADATA_BYTES: usize = 128 << 20;
const MAX_PAGE_IMAGES: usize = 4_096;

fn resources(xref: &XRef, dict: &Dict<'_>) -> Result<(Vec<Value>, Vec<Value>)> {
    let mut images = vec![];
    let mut jbig2_audits = vec![];
    let Some(xobjs) = objects::get_dict(dict, b"XObject") else {
        return Ok((images, jbig2_audits));
    };
    for (name, raw_val) in xobjs.entries() {
        let Some((opt_id, Object::Stream(stream))) = objects::resolve_maybe(xref, &raw_val) else {
            continue;
        };
        let d = stream.dict();
        if d.get::<Name<'_>>(b"Subtype").as_deref() != Some(b"Image") {
            continue;
        }
        ensure!(
            images.len() < MAX_PAGE_IMAGES && name.as_ref().len() <= 256,
            Error::Limit
        );
        let w = d
            .get::<i32>(b"Width")
            .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
        let h = d
            .get::<i32>(b"Height")
            .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
        ensure!(w > 0 && h > 0, Error::Ambiguous);

        let filters = stream.filters();
        let mut entry = json!({
            "resource_hex": hex::encode(name.as_ref()),
            "object": opt_id,
            "width": w,
            "height": h,
            "encoded_bytes": stream.raw_data().len(),
        });
        if filters.contains(&Filter::Jbig2Decode) {
            let globals_owned = d
                .get::<Dict<'_>>(b"DecodeParms")
                .and_then(|dp| dp.get::<Stream<'_>>(b"JBIG2Globals"))
                .map(|gs| gs.raw_data().into_owned());
            let audit =
                objects::dos::prescan_jbig2(&stream, w as u64, h as u64, globals_owned.as_deref())?;
            let audit_json = json!({
                "object": opt_id,
                "segment_count": audit.segment_count,
                "has_symbol_dict": audit.has_symbol_dict,
                "has_text_region": audit.has_text_region,
                "has_refinement": audit.has_refinement,
                "lossy_substitution_risk": audit.lossy_substitution_risk,
                "l2_confidence_cap": audit.l2_confidence_cap,
            });
            entry["jbig2"] = audit_json.clone();
            jbig2_audits.push(audit_json);
        }
        images.push(entry);
    }
    Ok((images, jbig2_audits))
}

struct Tree<'a> {
    xref: &'a XRef,
    oc: objects::OcConfig,
    ops_budget: usize,
    seen: BTreeSet<objects::ObjId>,
    parts: Vec<TextPart>,
    bytes: usize,
}

impl<'a> Tree<'a> {
    fn visit(
        &mut self,
        id: objects::ObjId,
        parent: Option<objects::ObjId>,
        depth: usize,
        mut rotate: i64,
        mut res_dict: Option<Dict<'a>>,
    ) -> Result<()> {
        ensure!(
            depth <= objects::MAX_PAGE_TREE_DEPTH && self.seen.len() < MAX_PDF_TREE_NODES,
            Error::Limit
        );
        ensure!(self.seen.insert(id), Error::Ambiguous);
        let d: Dict<'a> = self
            .xref
            .get(objects::to_oid(id))
            .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
        if let Some(p) = parent {
            let p_ref = d
                .get_ref(b"Parent")
                .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
            ensure!(objects::obj_ref_id(p_ref) == p, Error::Ambiguous);
        }
        if let Some(rot) = d.get::<i32>(b"Rotate") {
            rotate = i64::from(rot).rem_euclid(360);
            ensure!(rotate % 90 == 0, Error::Ambiguous);
        }
        if let Some(r) = objects::get_dict(&d, b"Resources") {
            res_dict = Some(r);
        }
        match d.get::<Name<'_>>(b"Type").as_deref() {
            Some(b"Pages") => {
                let before = self.parts.len();
                let kids = d
                    .get::<Array<'a>>(b"Kids")
                    .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
                let mut kid_refs = Vec::new();
                for item in kids.raw_iter().take(MAX_PDF_KIDS_PER_NODE + 1) {
                    ensure!(kid_refs.len() < MAX_PDF_KIDS_PER_NODE, Error::Limit);
                    let obj_ref = item
                        .as_obj_ref()
                        .map(objects::obj_ref_id)
                        .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
                    kid_refs.push(obj_ref);
                }
                ensure!(!kid_refs.is_empty(), Error::Limit);
                for kid in kid_refs {
                    self.visit(kid, Some(id), depth + 1, rotate, res_dict.clone())?;
                }
                let count = d
                    .get::<i32>(b"Count")
                    .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
                ensure!(
                    i64::from(count) == (self.parts.len() - before) as i64,
                    Error::Ambiguous
                );
            }
            Some(b"Page") if parent.is_some() => {
                ensure!(
                    self.parts.len() < MAX_PDF_PAGES && !d.contains_key(b"Kids"),
                    Error::Limit
                );
                let page = self.parts.len() + 1;
                let mut image_gap = None;
                let mut jbig2_audits = vec![];
                let images = match res_dict
                    .as_ref()
                    .map(|r| resources(self.xref, r))
                    .transpose()
                {
                    Ok(Some((imgs, audits))) => {
                        jbig2_audits = audits;
                        imgs
                    }
                    Ok(None) => vec![],
                    Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => return Err(e),
                    Err(_) => {
                        image_gap = Some("invalid_resources");
                        vec![]
                    }
                };
                const MAX_CONTENTS_STREAMS: usize = 4_096;
                let contents = match objects::resolve_entry(self.xref, &d, b"Contents") {
                    Some((Some(cid), Object::Stream(_))) => vec![cid],
                    Some((_, Object::Array(arr))) => {
                        let mut out = vec![];
                        for (seen, item) in
                            arr.raw_iter().take(MAX_CONTENTS_STREAMS + 1).enumerate()
                        {
                            ensure!(seen < MAX_CONTENTS_STREAMS, Error::Limit);
                            if let Some(r) = item.as_obj_ref() {
                                out.push(objects::obj_ref_id(r));
                            }
                        }
                        out
                    }
                    _ => vec![],
                };

                let (annots_val, annot_gap, shx_count) =
                    match objects::annotations_with_oc(self.xref, &d, &self.oc) {
                        Ok(Some(annots)) => {
                            let cnt = annots
                                .get("shx_comments")
                                .and_then(Value::as_array)
                                .map_or(0, Vec::len);
                            (Some(annots), None, cnt)
                        }
                        Ok(None) => (None, None, 0),
                        Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                            (None, Some("limit"), 0)
                        }
                        Err(_) => (None, Some("invalid_annotations"), 0),
                    };

                let mut part = TextPart::new(&format!("/pages/{page}"));
                let mut row = json!({
                    "page": page,
                    "object": id,
                    "rotate": rotate,
                    "contents": contents,
                    "image_resources": images,
                });
                if let Some(g) = image_gap {
                    row["image_gap"] = json!(g);
                }
                if !jbig2_audits.is_empty() {
                    row["jbig2_audit"] = json!(jbig2_audits);
                    if jbig2_audits
                        .iter()
                        .any(|a| a["lossy_substitution_risk"] == true)
                    {
                        row["jbig2_lossy_substitution_risk"] = json!(true);
                    }
                }
                if let Some(geo) = objects::geometry(self.xref, &d)? {
                    row["geometry"] = geo;
                }
                match objects::operator_summary_with_budget(
                    self.xref,
                    &d,
                    &self.oc,
                    &mut self.ops_budget,
                    shx_count,
                ) {
                    Ok(Some(ops)) => row["operators"] = ops,
                    Ok(None) => {}
                    Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                        row["operator_gap"] = json!("limit");
                    }
                    Err(_) => row["operator_gap"] = json!("invalid_content_stream"),
                }
                if let Some(annots) = annots_val {
                    row["annotations"] = annots;
                }
                if let Some(g) = annot_gap {
                    row["annotation_gap"] = json!(g);
                }
                self.bytes += serde_json::to_vec(&row)?.len();
                ensure!(self.bytes <= MAX_PDF_METADATA_BYTES, Error::Limit);
                part.add(row)?;
                part.gap = Some("pdf_structure_only");
                self.parts.push(part);
            }
            _ => bail!(Error::Ambiguous),
        }
        Ok(())
    }
}

pub(super) fn read(input: &[u8], mut inventory: Value, emit: Option<&mut Emit>) -> Result<Value> {
    if objects::dos::has_trailer_encrypt(input) {
        bail!(Error::Encrypted);
    }
    let pdf = match Pdf::new(input.to_vec()) {
        Ok(p) => p,
        Err(LoadPdfError::Decryption(_)) => bail!(Error::Encrypted),
        Err(LoadPdfError::Invalid) => bail!(Error::Unsupported),
    };
    let doc = CosDoc { raw: input, pdf };
    let catalog = doc
        .catalog()
        .ok_or_else(|| anyhow::anyhow!(Error::Unsupported))?;
    if let Ok(pdf_meta) = objects::inventory(&doc)
        && let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("pdf".into(), pdf_meta);
    }
    let oc = objects::oc_config(doc.xref()).unwrap_or_default();
    let root_ref = catalog
        .get_ref(b"Pages")
        .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
    let mut tree = Tree {
        xref: doc.xref(),
        oc,
        ops_budget: DOC_OPS_BUDGET,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    };
    tree.visit(objects::obj_ref_id(root_ref), None, 0, 0, None)?;
    text("pdf", inventory, tree.parts, emit)
}

#[allow(unused_imports)]
use ObjectIdentifier as _KeepOid;
use objects::CosDoc;

#[cfg(test)]
#[path = "pdf_tests/mod.rs"]
mod tests;
