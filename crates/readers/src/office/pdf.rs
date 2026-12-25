use unidock_model::Error;
// Physical inventory only. A resource is not evidence that an image was painted.
use super::*;
use lopdf::{Dictionary, Document, ObjectId};
use std::collections::BTreeSet;

#[path = "pdf_obj/mod.rs"]
mod objects;

const DOC_OPS_BUDGET: usize = 256 << 20;
const MAX_PDF_PAGES: usize = 100_000;
const MAX_PDF_KIDS_PER_NODE: usize = 100_000;
const MAX_PDF_TREE_NODES: usize = 131_072;
const MAX_PDF_METADATA_BYTES: usize = 128 << 20;
const MAX_PAGE_IMAGES: usize = 4_096;

fn resources(doc: &Document, dict: &Dictionary) -> Result<Vec<Value>> {
    let mut images = vec![];
    if dict.has(b"XObject") {
        for (name, value) in doc.get_dict_in_dict(dict, b"XObject")?.iter() {
            let id = value.as_reference()?;
            let stream = doc.get_object(id)?.as_stream()?;
            let d = &stream.dict;
            if d.get(b"Subtype")?.as_name()? == b"Image" {
                ensure!(
                    images.len() < MAX_PAGE_IMAGES && name.len() <= 256,
                    Error::Limit
                );
                let w = d.get_deref(b"Width", doc)?.as_i64()?;
                let h = d.get_deref(b"Height", doc)?.as_i64()?;
                ensure!(w > 0 && h > 0, Error::Ambiguous);
                images.push(json!({"resource_hex":hex::encode(name),"object":id,
                    "width":w,"height":h,"encoded_bytes":stream.content.len()}));
            }
        }
    }
    Ok(images)
}

struct Tree<'a> {
    doc: &'a Document,
    oc: objects::OcConfig,
    ops_budget: usize,
    seen: BTreeSet<ObjectId>,
    parts: Vec<TextPart>,
    bytes: usize,
}

impl<'a> Tree<'a> {
    fn visit(
        &mut self,
        id: ObjectId,
        parent: Option<ObjectId>,
        depth: usize,
        mut rotate: i64,
        mut dict: Option<&'a Dictionary>,
    ) -> Result<()> {
        ensure!(
            depth <= 64 && self.seen.len() < MAX_PDF_TREE_NODES,
            Error::Limit
        );
        ensure!(self.seen.insert(id), Error::Ambiguous);
        let d = self.doc.get_dictionary(id)?;
        if let Some(p) = parent {
            ensure!(d.get(b"Parent")?.as_reference()? == p, Error::Ambiguous);
        }
        if d.has(b"Rotate") {
            rotate = d.get_deref(b"Rotate", self.doc)?.as_i64()?.rem_euclid(360);
            ensure!(rotate % 90 == 0, Error::Ambiguous);
        }
        if d.has(b"Resources") {
            dict = Some(self.doc.get_dict_in_dict(d, b"Resources")?);
        }
        match d.get(b"Type")?.as_name()? {
            b"Pages" => {
                let before = self.parts.len();
                let kids = d.get_deref(b"Kids", self.doc)?.as_array()?;
                ensure!(
                    !kids.is_empty() && kids.len() <= MAX_PDF_KIDS_PER_NODE,
                    Error::Limit
                );
                for kid in kids {
                    self.visit(kid.as_reference()?, Some(id), depth + 1, rotate, dict)?;
                }
                ensure!(
                    d.get_deref(b"Count", self.doc)?.as_i64()?
                        == (self.parts.len() - before) as i64,
                    Error::Ambiguous
                );
            }
            b"Page" if parent.is_some() => {
                ensure!(
                    self.parts.len() < MAX_PDF_PAGES && !d.has(b"Kids"),
                    Error::Limit
                );
                let page = self.parts.len() + 1;
                let mut image_gap = None;
                let images = match dict.map(|r| resources(self.doc, r)).transpose() {
                    Ok(v) => v.unwrap_or_default(),
                    Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => return Err(e),
                    Err(_) => {
                        image_gap = Some("invalid_resources");
                        vec![]
                    }
                };
                let contents = self.doc.get_page_contents(id);
                ensure!(contents.len() <= 4096, Error::Limit);
                for stream in &contents {
                    self.doc.get_object(*stream)?.as_stream()?;
                }
                let mut part = TextPart::new(&format!("/pages/{page}"));
                let mut row = json!({"page":page,"object":id,"rotate":rotate,"contents":contents,"image_resources":images});
                if let Some(g) = image_gap {
                    row["image_gap"] = json!(g);
                }
                if let Some(geo) = objects::geometry(self.doc, id)? {
                    row["geometry"] = geo;
                }
                match objects::operator_summary_with_budget(
                    self.doc,
                    id,
                    &self.oc,
                    &mut self.ops_budget,
                ) {
                    Ok(Some(ops)) => row["operators"] = ops,
                    Ok(None) => {}
                    Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                        row["operator_gap"] = json!("limit");
                    }
                    Err(_) => row["operator_gap"] = json!("invalid_content_stream"),
                }
                match objects::annotations_with_oc(self.doc, id, &self.oc) {
                    Ok(Some(annots)) => row["annotations"] = annots,
                    Ok(None) => {}
                    Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                        row["annotation_gap"] = json!("limit");
                    }
                    Err(_) => row["annotation_gap"] = json!("invalid_annotations"),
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
    let doc = Document::load_mem(input).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
    ensure!(!doc.trailer.has(b"Encrypt"), Error::Encrypted);
    if doc.was_encrypted()
        && let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("pdf_encryption".into(), json!("empty_user_password"));
    }
    if let Ok(pdf_meta) = objects::inventory(&doc)
        && let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("pdf".into(), pdf_meta);
    }
    let oc = objects::oc_config(&doc).unwrap_or_default();
    let root = doc.catalog()?.get(b"Pages")?.as_reference()?;
    let mut tree = Tree {
        doc: &doc,
        oc,
        ops_budget: DOC_OPS_BUDGET,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    };
    tree.visit(root, None, 0, 0, None)?;
    text("pdf", inventory, tree.parts, emit)
}

#[cfg(test)]
#[path = "pdf_tests.rs"]
mod tests;
